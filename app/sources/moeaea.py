"""經濟部能源署：中油（A*）與台塑化（B*）的牌價，含下週價格與歷史。"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

import httpx

from ..config import Settings
from ..timeutil import TPE
from .base import FetchResult, PriceRecord, SchemaError, SourceError, decode_json, parse_number, request_with_retry

log = logging.getLogger(__name__)

SOURCE = "moeaea"
# 欄位前綴 → supplier
PREFIXES = {"A": "cpc", "B": "fpcc"}
# 欄位後綴 → fuel
FUEL_SUFFIXES = {"92": "92", "95": "95", "98": "98", "chai": "diesel"}
_DATE_RE = re.compile(r"^\d{4}/\d{2}/\d{2}$")


def _parse_start_hour(value: object, what: str) -> int:
    if isinstance(value, bool) or value is None:
        raise SchemaError(f"{what}: missing start hour")
    if isinstance(value, int):
        hour = value
    elif isinstance(value, str) and value.strip().isdigit():
        hour = int(value.strip())
    else:
        raise SchemaError(f"{what}: invalid start hour {value!r}")
    if not 0 <= hour <= 23:
        raise SchemaError(f"{what}: start hour out of range {hour}")
    return hour


def parse(payload: object) -> list[PriceRecord]:
    """解析能源署回應。任何一列格式不符就整批拋出 SchemaError。"""
    if not isinstance(payload, dict):
        raise SchemaError("moeaea: top-level is not an object")
    res = payload.get("res")
    if res != "01":
        raise SourceError(f"moeaea: res={res!r} msg={payload.get('msg')!r}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise SchemaError("moeaea: 'data' is not an object")
    rows = data.get("gasoline")
    if not isinstance(rows, list):
        raise SchemaError("moeaea: 'data.gasoline' is not a list")
    if not rows:
        raise SchemaError("moeaea: 'data.gasoline' is empty")

    records: list[PriceRecord] = []
    seen: dict[tuple, float] = {}
    for i, row in enumerate(rows):
        where = f"moeaea row {i}"
        if not isinstance(row, dict):
            raise SchemaError(f"{where}: not an object")
        date_str = row.get("Date")
        if not isinstance(date_str, str) or not _DATE_RE.match(date_str.strip()):
            raise SchemaError(f"{where}: invalid Date {date_str!r}")
        try:
            day = datetime.strptime(date_str.strip(), "%Y/%m/%d").replace(tzinfo=TPE)
        except ValueError:
            raise SchemaError(f"{where}: invalid Date {date_str!r}") from None

        for prefix, supplier in PREFIXES.items():
            hour = _parse_start_hour(row.get(f"{prefix}start"), f"{where} {prefix}start")
            effective_at = day + timedelta(hours=hour)
            for suffix, fuel in FUEL_SUFFIXES.items():
                key = f"{prefix}{suffix}"
                if key not in row:
                    raise SchemaError(f"{where}: missing field {key}")
                price = parse_number(row[key], f"{where} {key}")
                if price is None:  # null 是缺值，不是 0
                    continue
                # 歷史資料裡有重複的日期（實測 2013/11/04 出現 4 次，內容相同）
                dedup_key = (supplier, fuel, effective_at)
                if dedup_key in seen:
                    if seen[dedup_key] != price:
                        log.warning("moeaea conflicting duplicate kept first: %s %s %s %s vs %s",
                                    supplier, fuel, effective_at.isoformat(), seen[dedup_key], price)
                    continue
                seen[dedup_key] = price
                records.append(PriceRecord(supplier, "", fuel, price, effective_at, SOURCE))
    if not records:
        raise SchemaError("moeaea: no prices at all in response")
    return records


async def fetch(client: httpx.AsyncClient, settings: Settings, start: str = "init", end: str = "init") -> FetchResult:
    # 一定要用 multipart 並帶 start/end；空 body 會讓上游回 HTTP 500
    resp = await request_with_retry(
        client,
        "POST",
        settings.moeaea_url,
        retries=settings.http_retries,
        backoff_base=settings.http_backoff_base,
        files={"start": (None, start), "end": (None, end)},
    )
    return FetchResult(records=parse(decode_json(resp, "moeaea")))
