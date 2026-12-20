"""API 回應模型（同時用來產生 OpenAPI 文件給 App 端參考）。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Supplier = Literal["cpc", "fpcc", "costco"]
Fuel = Literal["92", "95", "98", "diesel"]

PRICES_DESC = "油品 → 元/公升。key 為 92、95、98、diesel；缺值的油品不會出現。"


class PricePeriod(BaseModel):
    effective_at: str = Field(description="生效時間（ISO 8601，+08:00）")
    prices: dict[str, float] = Field(description=PRICES_DESC)


class NationalSupplier(BaseModel):
    current: PricePeriod | None = Field(description="effective_at <= now 中最新的一期；沒有資料時為 null")
    upcoming: PricePeriod | None = Field(description="effective_at > now 的下一期（例如週日看得到週一的新價），沒有時為 null")
    change: dict[str, float] = Field(description="current 減上一期，四捨五入到小數第 2 位；沒有上一期的油品不會出現")


class CostcoStation(BaseModel):
    station_id: str
    name: str
    lat: float | None
    lng: float | None
    observed_since: str | None = Field(description="目前價格首次被觀測到的時間（好市多沒有公告生效時間）")
    prices: dict[str, float] = Field(description=PRICES_DESC)
    diff_vs_cpc: dict[str, float] = Field(description="與中油目前牌價的差額（負數 = 比中油便宜）")


class CostcoSupplier(BaseModel):
    stations: list[CostcoStation]


class Suppliers(BaseModel):
    cpc: NationalSupplier
    fpcc: NationalSupplier
    costco: CostcoSupplier


class SourceState(BaseModel):
    ok: bool = Field(description="最近一次抓取是否成功")
    last_success_at: str | None
    stale: bool = Field(description="超過預期間隔 3 倍沒有成功抓到資料")


class PricesResponse(BaseModel):
    generated_at: str
    suppliers: Suppliers
    sources: dict[str, SourceState] = Field(description="key：moeaea、cpc_opendata、costco")
    notice: str


class PriceAtResponse(BaseModel):
    supplier: Supplier
    station_id: str = Field(description="好市多賣場 name；中油/台塑化為空字串")
    fuel: Fuel
    time: str = Field(description="查詢的時間點")
    price: float
    effective_at: str
    source: str


class HistoryItem(BaseModel):
    effective_at: str
    price: float
    source: str


class HistoryResponse(BaseModel):
    supplier: Supplier
    station_id: str
    fuel: Fuel
    items: list[HistoryItem] = Field(description="依 effective_at 由舊到新")


class WeeklyHours(BaseModel):
    weekDay: str | None = Field(None, description="例如 星期日")
    closed: bool
    open: str | None = Field(description="HH:MM（24 小時制）")
    close: str | None = Field(description="HH:MM（24 小時制）")


class SpecialHours(BaseModel):
    date: str | None = None
    formattedDate: str | None = None
    name: str | None = None
    comment: str | None = None
    closed: bool
    open: str | None = Field(description="HH:MM（24 小時制）")
    close: str | None = Field(description="HH:MM（24 小時制）")


class StationHours(BaseModel):
    weekly: list[WeeklyHours]
    special: list[SpecialHours] = Field(description="特殊營業日（例如過年），格式依上游而定")


class Station(BaseModel):
    station_id: str
    name: str | None
    lat: float | None
    lng: float | None
    active: bool = Field(description="目前是否有加油站（gasTypes 變空或賣場消失時為 false）")
    fuels: list[str]
    hours: StationHours | None
    updated_at: str | None


class StationsResponse(BaseModel):
    stations: list[Station]


class SourceHealth(BaseModel):
    ok: bool
    stale: bool
    last_success_at: str | None
    last_failure_at: str | None
    last_error: str | None
    consecutive_failures: int


class HealthResponse(BaseModel):
    status: Literal["ok"]
    time: str
    sources: dict[str, SourceHealth]


class ErrorResponse(BaseModel):
    detail: str
