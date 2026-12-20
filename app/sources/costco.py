"""好市多台灣：官網 SAP Commerce 的非官方 REST API。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime

import httpx

from ..config import Settings
from .base import FetchResult, PriceRecord, SchemaError, StationInfo, decode_json, request_with_retry

log = logging.getLogger(__name__)

SOURCE = "costco"
GAS_NAMES = {"95": "95", "98": "98", "diesel": "diesel"}
_PRICE_RE = re.compile(r"^\$?\s*(\d+(?:\.\d+)?)$")
_HOUR_RE = re.compile(r"(上午|下午|AM|PM|am|pm)\s*(\d{1,2}):(\d{2})")


def parse_price(value: object) -> float:
    """'$30.1' → 30.1。去掉 $ 與空白後必須是數字。"""
    if not isinstance(value, str):
        raise SchemaError(f"costco: price is not a string: {value!r}")
    m = _PRICE_RE.match(value.replace(",", "").strip())
    if not m:
        raise SchemaError(f"costco: invalid price {value!r}")
    return float(m.group(1))


def _gas_types(store: dict, where: str) -> list:
    gas = store.get("gasTypes")
    if gas is None:  # 欄位不存在時視同沒有加油站
        return []
    if not isinstance(gas, list):
        raise SchemaError(f"{where}: gasTypes is not a list")
    return gas


def parse_stores(payload: object, observed_at: datetime) -> FetchResult:
    """解析賣場列表。`gasTypes` 非空的賣場才算加油站。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("stores"), list):
        raise SchemaError("costco: response has no 'stores' list")
    stores = payload["stores"]
    if not stores:
        raise SchemaError("costco: 'stores' is empty")

    records: list[PriceRecord] = []
    stations: list[StationInfo] = []
    for i, store in enumerate(stores):
        if not isinstance(store, dict):
            raise SchemaError(f"costco store {i}: not an object")
        name = store.get("name")
        if not isinstance(name, str) or not name.strip():
            raise SchemaError(f"costco store {i}: missing name")
        station_id = name.strip()
        where = f"costco store {station_id}"
        gas = _gas_types(store, where)
        if not gas:
            continue

        fuels: list[str] = []
        for g in gas:
            if not isinstance(g, dict) or not isinstance(g.get("name"), str):
                raise SchemaError(f"{where}: invalid gasTypes entry {g!r}")
            fuel = GAS_NAMES.get(g["name"].strip().lower())
            if fuel is None:
                log.warning("costco unknown gas type skipped: station=%s name=%r", station_id, g["name"])
                continue
            records.append(PriceRecord("costco", station_id, fuel, parse_price(g.get("price")), observed_at, SOURCE))
            fuels.append(fuel)
        if not fuels:
            continue

        geo = store.get("geoPoint") or {}
        if not isinstance(geo, dict):
            raise SchemaError(f"{where}: geoPoint is not an object")
        lat, lng = geo.get("latitude"), geo.get("longitude")
        display = store.get("displayName")
        stations.append(
            StationInfo(
                station_id=station_id,
                name=display.strip() if isinstance(display, str) and display.strip() else station_id,
                lat=float(lat) if isinstance(lat, (int, float)) else None,
                lng=float(lng) if isinstance(lng, (int, float)) else None,
                fuels=tuple(fuels),
            )
        )

    if not stations:
        # 全部賣場同時沒有加油站，幾乎可以確定是上游格式變了；不要因此把所有站停用
        raise SchemaError("costco: no store has gasTypes (format change?)")
    return FetchResult(records=records, stations=stations)


def _fmt_time(t: object) -> str | None:
    """SAP 的時間物件 → 'HH:MM'（24 小時制）。

    注意：上游的 `hour` 是 12 小時制（「下午 11:00」的 hour 是 11），
    所以優先解析 `formattedHour` 的上午/下午。
    """
    if not isinstance(t, dict):
        return None
    fh = t.get("formattedHour")
    if isinstance(fh, str):
        m = _HOUR_RE.search(fh)
        if m:
            h = int(m.group(2)) % 12
            if m.group(1) in ("下午", "PM", "pm"):
                h += 12
            return f"{h:02d}:{int(m.group(3)):02d}"
    hour, minute = t.get("hour"), t.get("minute")
    if isinstance(hour, int) and isinstance(minute, int):
        return f"{hour:02d}:{minute:02d}"
    return None


def _norm_day(d: dict, extra_keys: tuple[str, ...]) -> dict:
    out = {k: d.get(k) for k in extra_keys if d.get(k) is not None}
    closed = bool(d.get("closed"))
    out["closed"] = closed
    out["open"] = None if closed else _fmt_time(d.get("openingTime"))
    out["close"] = None if closed else _fmt_time(d.get("closingTime"))
    return out


def parse_hours(payload: object) -> dict | None:
    """單店 API 的 gasStationHours → {"weekly": [...], "special": [...]}；沒有資料回 None。"""
    if not isinstance(payload, dict):
        raise SchemaError("costco store detail: not an object")
    gsh = payload.get("gasStationHours")
    if gsh is None:
        return None
    if not isinstance(gsh, dict):
        raise SchemaError("costco store detail: gasStationHours is not an object")
    weekly = gsh.get("weekDayOpeningList") or []
    special = gsh.get("specialDayOpeningList") or []
    if not isinstance(weekly, list) or not isinstance(special, list):
        raise SchemaError("costco store detail: opening lists are not lists")
    return {
        "weekly": [_norm_day(d, ("weekDay",)) for d in weekly if isinstance(d, dict)],
        "special": [_norm_day(d, ("date", "formattedDate", "name", "comment")) for d in special if isinstance(d, dict)],
    }


async def fetch(
    client: httpx.AsyncClient,
    settings: Settings,
    observed_at: datetime,
    need_hours: Callable[[str], bool] = lambda _sid: True,
) -> FetchResult:
    headers = {"Accept": "application/json"}
    resp = await request_with_retry(
        client,
        "GET",
        settings.costco_stores_url,
        retries=settings.http_retries,
        backoff_base=settings.http_backoff_base,
        headers=headers,
    )
    result = parse_stores(decode_json(resp, "costco"), observed_at)

    # 營業時間是次要資訊：抓失敗只記 log，不影響價格
    for st in result.stations or []:
        if not need_hours(st.station_id):
            continue
        try:
            detail = await request_with_retry(
                client,
                "GET",
                settings.costco_store_url.format(name=st.station_id),
                retries=settings.http_retries,
                backoff_base=settings.http_backoff_base,
                headers=headers,
            )
            hours = parse_hours(decode_json(detail, "costco store detail"))
            if hours is not None:
                result.hours[st.station_id] = hours
        except Exception as exc:  # noqa: BLE001
            log.warning("costco hours fetch failed: station=%s error=%s", st.station_id, exc)
    return result
