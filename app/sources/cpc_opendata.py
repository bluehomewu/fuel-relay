"""台灣中油官方開放資料：中油牌價的備援與交叉驗證。"""

from __future__ import annotations

import logging

import httpx

from ..config import Settings
from ..timeutil import start_of_day, roc_to_date
from .base import FetchResult, PriceRecord, SchemaError, decode_json, parse_number, request_with_retry

log = logging.getLogger(__name__)

SOURCE = "cpc_opendata"
CATEGORY = "汽柴油零售"
PRODUCTS = {
    "92無鉛汽油": "92",
    "95無鉛汽油": "95",
    "98無鉛汽油": "98",
    "超級柴油": "diesel",
}


def _s(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def parse(payload: object) -> list[PriceRecord]:
    if not isinstance(payload, list):
        raise SchemaError("cpc_opendata: top-level is not a list")

    found: dict[str, PriceRecord] = {}
    for i, item in enumerate(payload):
        if not isinstance(item, dict):
            raise SchemaError(f"cpc_opendata item {i}: not an object")
        if _s(item.get("型別名稱")) != CATEGORY:
            continue
        fuel = PRODUCTS.get(_s(item.get("產品名稱")))
        if fuel is None:
            continue
        where = f"cpc_opendata item {i} ({fuel})"
        price = parse_number(item.get("參考牌價_金額"), f"{where} 參考牌價_金額")
        if price is None:
            raise SchemaError(f"{where}: missing price")
        raw_date = item.get("牌價生效日期")
        if not isinstance(raw_date, str):
            raise SchemaError(f"{where}: invalid 牌價生效日期 {raw_date!r}")
        try:
            effective_at = start_of_day(roc_to_date(raw_date))  # 中油 00:00 生效
        except ValueError as exc:
            raise SchemaError(f"{where}: {exc}") from None
        record = PriceRecord("cpc", "", fuel, price, effective_at, SOURCE)
        prev = found.get(fuel)
        if prev is not None and prev != record:
            raise SchemaError(f"{where}: conflicting duplicate rows ({prev.price} vs {price})")
        found[fuel] = record

    if not found:
        raise SchemaError("cpc_opendata: no retail gasoline/diesel products found")
    missing = set(PRODUCTS.values()) - found.keys()
    if missing:
        log.warning("cpc_opendata missing products: %s", sorted(missing))
    return list(found.values())


async def fetch(client: httpx.AsyncClient, settings: Settings) -> FetchResult:
    resp = await request_with_retry(
        client,
        "GET",
        settings.cpc_opendata_url,
        retries=settings.http_retries,
        backoff_base=settings.http_backoff_base,
    )
    return FetchResult(records=parse(decode_json(resp, "cpc_opendata")))
