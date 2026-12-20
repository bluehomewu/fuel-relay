"""實際呼叫三個上游，印出正規化後的結果。手動執行，不放在 CI。

用法：
  python scripts/live_check.py              # 三個來源各抓一次
  python scripts/live_check.py --backfill   # 另外測試能源署歷史回填（資料量較大）
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections import Counter, defaultdict
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import load_settings  # noqa: E402
from app.sources import costco, cpc_opendata, moeaea  # noqa: E402
from app.sources.base import FetchResult  # noqa: E402
from app.timeutil import iso, now_tpe  # noqa: E402

PAUSE_SECONDS = 5


def show_latest(title: str, result: FetchResult, periods: int = 2) -> None:
    print(f"\n== {title}: {len(result.records)} records")
    grouped: dict[tuple, dict[str, dict[str, float]]] = defaultdict(lambda: defaultdict(dict))
    for r in result.records:
        grouped[(r.supplier, r.station_id)][iso(r.effective_at)][r.fuel] = r.price
    for (supplier, station), by_time in sorted(grouped.items()):
        label = supplier + (f"/{station}" if station else "")
        for eff in sorted(by_time, reverse=True)[:periods]:
            prices = by_time[eff]
            row = "  ".join(f"{f}={prices[f]}" for f in ("92", "95", "98", "diesel") if f in prices)
            print(f"  {label:<22} {eff}  {row}")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backfill", action="store_true", help="也測試能源署歷史回填")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    settings = load_settings()
    failures = 0
    async with httpx.AsyncClient(
        timeout=settings.http_timeout, headers={"User-Agent": settings.user_agent}, follow_redirects=True
    ) as client:
        jobs = {
            "moeaea (init)": lambda: moeaea.fetch(client, settings),
            "cpc_opendata": lambda: cpc_opendata.fetch(client, settings),
            "costco": lambda: costco.fetch(client, settings, now_tpe()),
        }
        if args.backfill:
            jobs["moeaea (backfill)"] = lambda: moeaea.fetch(
                client, settings, settings.moeaea_backfill_start, now_tpe().strftime("%Y/%m/%d")
            )
        # 依序執行並間隔幾秒：能源署在短時間內連續收到大查詢會暫時回 res=00
        results: list = []
        for i, job in enumerate(jobs.values()):
            if i:
                await asyncio.sleep(PAUSE_SECONDS)
            try:
                results.append(await job())
            except Exception as exc:  # noqa: BLE001
                results.append(exc)

    for title, result in zip(jobs, results):
        if isinstance(result, Exception):
            failures += 1
            print(f"\n== {title}: FAILED {type(result).__name__}: {result}")
            continue
        if title == "moeaea (backfill)":
            times = sorted({iso(r.effective_at) for r in result.records})
            per_fuel = Counter((r.supplier, r.fuel) for r in result.records)
            print(f"\n== {title}: {len(result.records)} records, {len(times)} periods, {times[0]} ~ {times[-1]}")
            for key, n in sorted(per_fuel.items()):
                print(f"  {key[0]:<5} {key[1]:<7} {n}")
            continue
        show_latest(title, result, periods=3 if title.startswith("moeaea") else 1)
        if result.stations is not None:
            for st in result.stations:
                hours = result.hours.get(st.station_id)
                sunday = hours["weekly"][0] if hours and hours["weekly"] else None
                print(f"  station {st.station_id:<16} {st.name}  ({st.lat}, {st.lng})  fuels={','.join(st.fuels)}  hours[0]={sunday}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
