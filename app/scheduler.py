"""背景排程：每個來源一個 asyncio task，互不影響。

uvicorn 只能跑 1 個 worker，否則同一個排程會被執行好幾次。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import httpx

from .config import Settings
from .db import Database
from .sources import costco, cpc_opendata, moeaea
from .sources.base import FetchResult
from .timeutil import iso

log = logging.getLogger(__name__)

PING_TIMEOUT = 5.0
PING_BODY_LIMIT = 1024  # bytes


def _truncate_utf8(text: str, limit: int) -> bytes:
    """截到最多 limit bytes，不切斷多位元組字元。"""
    return text.encode("utf-8")[:limit].decode("utf-8", "ignore").encode("utf-8")


# 調價時段：週日 12:00 ～ 週一 02:00（台北時間）。這段期間中油/台塑化會公告下週價格
ADJUST_SOURCES = frozenset({"moeaea", "cpc_opendata"})


def in_adjust_window(now: datetime) -> bool:
    wd = now.weekday()  # 週一 = 0 … 週日 = 6
    return (wd == 6 and now.hour >= 12) or (wd == 0 and now.hour < 2)


def next_adjust_window_start(now: datetime) -> datetime:
    days = (6 - now.weekday()) % 7
    start = (now + timedelta(days=days)).replace(hour=12, minute=0, second=0, microsecond=0)
    if start <= now:
        start += timedelta(days=7)
    return start


def next_delay(source: str, now: datetime, settings: Settings, ok: bool) -> float:
    """下次抓取前要等幾秒。

    - 調價時段內，能源署與中油 openData 改為 ADJUST_WINDOW_INTERVAL。
    - 平常時段不會睡過調價時段的開始。
    - 抓取失敗時，最晚 ADJUST_WINDOW_INTERVAL 後再試一次（請求本身已有重試）。
    """
    normal = float(settings.interval_for(source))
    fast = float(settings.adjust_window_interval)
    if source in ADJUST_SOURCES:
        if in_adjust_window(now):
            delay = min(normal, fast)
        else:
            delay = min(normal, max(1.0, (next_adjust_window_start(now) - now).total_seconds()))
    else:
        delay = normal
    if not ok:
        delay = min(delay, fast)
    return delay


class Scheduler:
    def __init__(self, settings: Settings, db: Database, client: httpx.AsyncClient, clock: Callable[[], datetime]) -> None:
        self.settings = settings
        self.db = db
        self.client = client
        self.clock = clock
        self.tasks: list[asyncio.Task] = []
        # 啟動時資料庫沒有任何中油/台塑化資料 → 能源署先回填歷史
        self.need_backfill = not db.has_national_prices()
        self.jobs: dict[str, Callable[[], Awaitable[int]]] = {
            "moeaea": self.run_moeaea,
            "cpc_opendata": self.run_cpc_opendata,
            "costco": self.run_costco,
        }

    # ---- 各來源 ----

    async def run_moeaea(self) -> int:
        if self.need_backfill:
            # 回填資料量大，這一輪只做回填，不緊接著再打一次（實測連續大查詢會被上游暫時擋下，回 res=00）。
            # 回填範圍到今天為止；已公告的下週價格由下一輪的一般抓取補上。
            end = self.clock().strftime("%Y/%m/%d")
            log.info("moeaea backfill start=%s end=%s", self.settings.moeaea_backfill_start, end)
            result = await moeaea.fetch(self.client, self.settings, self.settings.moeaea_backfill_start, end)
            changed = self.db.upsert_prices(result.records, self.clock())
            self.need_backfill = False
            return changed
        # 一般抓取：最近約 30 週，含已公告的下週價格
        result = await moeaea.fetch(self.client, self.settings)
        return self.db.upsert_prices(result.records, self.clock())

    async def run_cpc_opendata(self) -> int:
        result = await cpc_opendata.fetch(self.client, self.settings)
        return self.db.upsert_prices(result.records, self.clock())

    async def run_costco(self) -> int:
        now = self.clock()
        max_age = timedelta(seconds=self.settings.costco_hours_interval)

        def need_hours(station_id: str) -> bool:
            updated = self.db.hours_updated_at(station_id)
            return updated is None or now - datetime.fromisoformat(updated) >= max_age

        result: FetchResult = await costco.fetch(self.client, self.settings, now, need_hours)
        return self.db.record_costco(result, now)

    # ---- 執行框架 ----

    async def run_once(self, source: str) -> bool:
        """執行一次抓取；任何例外都只會影響這個來源。回傳是否成功。"""
        started = time.monotonic()
        try:
            changed = await self.jobs[source]()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
            log.error("fetch failed: source=%s error=%s", source, err)
            self.db.mark_failure(source, self.clock(), err)
            await self._ping(source, error=err)
            return False
        self.db.mark_success(source, self.clock())
        log.info(
            "fetch ok: source=%s changed=%d elapsed=%.2fs",
            source, changed, time.monotonic() - started,
        )
        await self._ping(source)
        return True

    async def _ping(self, source: str, error: str | None = None) -> None:
        """通知 healthchecks.io：成功 GET <URL>；失敗 POST <URL>/fail，body 為錯誤摘要。

        URL 視同機密，log 只記來源名稱與錯誤類型。ping 失敗不影響抓取結果與 source_status。
        """
        url = self.settings.ping_url_for(source)
        if not url:
            return
        try:
            if error is None:
                resp = await self.client.get(url, timeout=PING_TIMEOUT)
            else:
                resp = await self.client.post(
                    url.rstrip("/") + "/fail",
                    content=_truncate_utf8(error, PING_BODY_LIMIT),
                    headers={"Content-Type": "text/plain; charset=utf-8"},
                    timeout=PING_TIMEOUT,
                )
            if resp.status_code >= 400:
                log.warning("healthcheck ping rejected: source=%s status=%d", source, resp.status_code)
        except Exception as exc:  # noqa: BLE001  例外訊息可能含 URL，只記類型
            log.warning("healthcheck ping failed: source=%s error=%s", source, type(exc).__name__)

    async def _loop(self, source: str) -> None:
        while True:
            try:
                ok = await self.run_once(source)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001  例如記錄狀態時 DB 出錯；不能讓排程就此停掉
                log.exception("scheduler loop error: source=%s", source)
                ok = False
            delay = next_delay(source, self.clock(), self.settings, ok)
            log.debug("next fetch: source=%s in %.0fs (at %s)", source, delay, iso(self.clock() + timedelta(seconds=delay)))
            await asyncio.sleep(delay)

    def start(self) -> None:
        for source in self.jobs:
            self.tasks.append(asyncio.create_task(self._loop(source), name=f"fetch-{source}"))

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
