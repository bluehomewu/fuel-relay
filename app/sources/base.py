"""各來源共通的資料結構、例外與 HTTP 重試。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime

import httpx

log = logging.getLogger(__name__)

SUPPLIERS = ("cpc", "fpcc", "costco")
FUELS = ("92", "95", "98", "diesel")


class SourceError(Exception):
    """上游回應無法使用（HTTP 錯誤、業務錯誤碼等）。"""


class SchemaError(SourceError):
    """上游回應的格式和預期不符。整批資料都不寫入。"""


@dataclass(frozen=True)
class PriceRecord:
    supplier: str  # cpc | fpcc | costco
    station_id: str  # costco 賣場 name；cpc/fpcc 為 ''
    fuel: str  # 92 | 95 | 98 | diesel
    price: float  # 元/公升
    effective_at: datetime  # 帶時區
    source: str  # moeaea | cpc_opendata | costco

    def __post_init__(self) -> None:
        if self.supplier not in SUPPLIERS:
            raise SchemaError(f"unknown supplier {self.supplier!r}")
        if self.fuel not in FUELS:
            raise SchemaError(f"unknown fuel {self.fuel!r}")
        if self.effective_at.tzinfo is None:
            raise SchemaError("effective_at must be timezone-aware")
        # 合理範圍檢查：避免把 0、負數或單位錯誤（例如元/公秉）的值寫進資料庫
        if not (1.0 <= self.price <= 200.0):
            raise SchemaError(f"price out of range: {self.price!r} ({self.supplier}/{self.fuel})")


@dataclass(frozen=True)
class StationInfo:
    """好市多加油站基本資料。"""

    station_id: str
    name: str
    lat: float | None
    lng: float | None
    fuels: tuple[str, ...]


@dataclass
class FetchResult:
    records: list[PriceRecord]
    # 只有好市多會用到：本次看到「有加油站」的賣場；None 表示此來源不管理 stations
    stations: list[StationInfo] | None = None
    # 只有好市多會用到：station_id → 營業時間（已正規化的 dict）
    hours: dict[str, dict] = field(default_factory=dict)


def parse_number(value: object, what: str) -> float | None:
    """數字欄位：null → None（缺值，不是 0）；數字或數字字串 → float；其他 → SchemaError。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise SchemaError(f"{what}: unexpected boolean")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if s == "":
            return None
        try:
            return float(s)
        except ValueError:
            raise SchemaError(f"{what}: not a number: {value!r}") from None
    raise SchemaError(f"{what}: unexpected type {type(value).__name__}")


async def request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    retries: int,
    backoff_base: float,
    **kwargs,
) -> httpx.Response:
    """送出請求；連線錯誤、逾時、5xx、429 會以指數退避重試，最多 `retries` 次。

    4xx（429 以外）不重試，直接拋出 SourceError。
    """
    attempt = 0
    while True:
        try:
            resp = await client.request(method, url, **kwargs)
            if resp.status_code >= 500 or resp.status_code == 429:
                raise SourceError(f"HTTP {resp.status_code} from {resp.request.url.host}")
            if resp.status_code >= 400:
                raise _NoRetry(f"HTTP {resp.status_code} from {resp.request.url.host}")
            return resp
        except _NoRetry as exc:
            raise SourceError(str(exc)) from None
        except (httpx.TransportError, SourceError) as exc:
            if attempt >= retries:
                if isinstance(exc, SourceError):
                    raise
                raise SourceError(f"{type(exc).__name__}: {exc or 'request failed'}") from exc
            delay = backoff_base * (2**attempt)
            log.warning("request failed, retrying: url=%s attempt=%d error=%r delay=%.1fs", url, attempt + 1, exc, delay)
            attempt += 1
            if delay > 0:
                await asyncio.sleep(delay)


class _NoRetry(Exception):
    pass


def decode_json(resp: httpx.Response, what: str) -> object:
    try:
        return resp.json()
    except ValueError:
        snippet = resp.text[:120].replace("\n", " ")
        raise SchemaError(f"{what}: response is not JSON (content-type={resp.headers.get('content-type')!r}, body={snippet!r})") from None
