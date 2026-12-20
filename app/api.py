"""對外 API（唯讀、不需驗證）。"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from .config import Settings
from .db import Database
from .models import (
    ErrorResponse,
    Fuel,
    HealthResponse,
    HistoryResponse,
    PriceAtResponse,
    PricesResponse,
    StationsResponse,
    Supplier,
)
from .responses import UTF8JSONResponse, dumps
from .sources.base import FUELS
from .timeutil import iso, parse_time

log = logging.getLogger(__name__)

router = APIRouter()

SOURCES = ("moeaea", "cpc_opendata", "costco")
NOTICE = "實際價格以各加油站公告為準；好市多僅限會員。資料來源：經濟部能源署、台灣中油、台塑石化、好市多官網。"


def _db(request: Request) -> Database:
    return request.app.state.db


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _now(request: Request) -> datetime:
    return request.app.state.clock()


# ---- 組裝 ----------------------------------------------------------------


def national_snapshot(db: Database, supplier: str, now: str) -> dict:
    current: dict[str, float] = {}
    current_eff: list[str] = []
    change: dict[str, float] = {}
    upcoming_rows: dict[str, tuple[str, float]] = {}
    for fuel in FUELS:
        rows = db.latest_at_or_before(supplier, "", fuel, now, limit=2)
        if rows:
            current[fuel] = rows[0]["price"]
            current_eff.append(rows[0]["effective_at"])
            if len(rows) == 2:
                change[fuel] = round(rows[0]["price"] - rows[1]["price"], 2)
        nxt = db.earliest_after(supplier, "", fuel, now)
        if nxt is not None:
            upcoming_rows[fuel] = (nxt["effective_at"], nxt["price"])

    upcoming = None
    if upcoming_rows:
        eff = min(e for e, _ in upcoming_rows.values())
        upcoming = {"effective_at": eff, "prices": {f: p for f, (e, p) in upcoming_rows.items() if e == eff}}
    return {
        "current": {"effective_at": max(current_eff), "prices": current} if current else None,
        "upcoming": upcoming,
        "change": change,
    }


def costco_snapshot(db: Database, now: str, cpc_current: dict[str, float]) -> dict:
    stations = []
    for st in db.stations(active_only=True):
        prices: dict[str, float] = {}
        effs: list[str] = []
        for fuel in filter(None, st["fuels"].split(",")):
            rows = db.latest_at_or_before("costco", st["station_id"], fuel, now)
            if rows:
                prices[fuel] = rows[0]["price"]
                effs.append(rows[0]["effective_at"])
        stations.append(
            {
                "station_id": st["station_id"],
                "name": st["name"] or st["station_id"],
                "lat": st["lat"],
                "lng": st["lng"],
                "observed_since": max(effs) if effs else None,
                "prices": prices,
                "diff_vs_cpc": {f: round(p - cpc_current[f], 2) for f, p in prices.items() if f in cpc_current},
            }
        )
    return {"stations": stations}


def source_states(db: Database, settings: Settings, now: datetime, full: bool = False) -> dict[str, dict]:
    status = db.source_status()
    out = {}
    for name in SOURCES:
        row = status.get(name) or {}
        last_ok = row.get("last_success_at")
        limit = timedelta(seconds=settings.interval_for(name) * settings.stale_factor)
        stale = last_ok is None or now - datetime.fromisoformat(last_ok) > limit
        state = {
            "ok": bool(last_ok) and row.get("consecutive_failures", 0) == 0,
            "last_success_at": last_ok,
            "stale": stale,
        }
        if full:
            state.update(
                last_failure_at=row.get("last_failure_at"),
                last_error=row.get("last_error"),
                consecutive_failures=row.get("consecutive_failures", 0),
            )
        out[name] = state
    return out


def _etag(payload: dict) -> str:
    """以實際送出的序列化 bytes 計算（同一個 encoder），但不含 generated_at。

    generated_at 每次請求都不同，若列入 hash，ETag 永遠不會命中、也就不會有 304。
    """
    body = dumps({k: v for k, v in payload.items() if k != "generated_at"})
    return f'W/"{hashlib.sha256(body).hexdigest()[:32]}"'


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    target = etag.removeprefix("W/").strip('"')
    for tag in header.split(","):
        tag = tag.strip()
        if tag == "*":
            return True
        value = tag.removeprefix("W/").strip('"')
        # 經過反向代理壓縮時 ETag 可能被加上編碼後綴
        for suffix in ("-gzip", "-zstd", "-br"):
            value = value.removesuffix(suffix)
        if value == target:
            return True
    return False


# ---- 端點 ----------------------------------------------------------------


@router.get(
    "/v1/prices",
    response_model=PricesResponse,
    summary="目前油價總覽（App 主要呼叫這支）",
    description="支援 `If-None-Match`：內容沒變時回 304。回應帶 `Cache-Control: public, max-age=300`。",
    responses={304: {"description": "內容沒有變動"}},
)
async def get_prices(request: Request):
    db, settings, now_dt = _db(request), _settings(request), _now(request)
    now = iso(now_dt)
    cpc = national_snapshot(db, "cpc", now)
    payload = {
        "generated_at": now,
        "suppliers": {
            "cpc": cpc,
            "fpcc": national_snapshot(db, "fpcc", now),
            "costco": costco_snapshot(db, now, (cpc["current"] or {}).get("prices", {})),
        },
        "sources": source_states(db, settings, now_dt),
        "notice": NOTICE,
    }
    etag = _etag(payload)
    headers = {"ETag": etag, "Cache-Control": "public, max-age=300"}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return UTF8JSONResponse(payload, headers=headers)


def _check_station(supplier: str, station_id: str | None) -> str:
    if supplier == "costco":
        if not station_id:
            raise HTTPException(400, "station_id is required for supplier=costco")
        return station_id
    return ""


@router.get(
    "/v1/prices/at",
    response_model=PriceAtResponse,
    summary="某時間點的有效價格（新增加油記錄時帶入單價用）",
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse, "description": "該時間點沒有價格資料"}},
)
async def get_price_at(
    request: Request,
    supplier: Supplier,
    fuel: Fuel,
    time: str = Query(description="ISO 8601，例如 2026-11-03T08:30:00+08:00；沒有時區時視為台北時間"),
    station_id: str | None = Query(None, description="supplier=costco 時必填"),
):
    sid = _check_station(supplier, station_id)
    try:
        at = iso(parse_time(time))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    rows = _db(request).latest_at_or_before(supplier, sid, fuel, at)
    if not rows:
        raise HTTPException(404, "no price found at or before the given time")
    row = rows[0]
    return {
        "supplier": supplier, "station_id": sid, "fuel": fuel, "time": at,
        "price": row["price"], "effective_at": row["effective_at"], "source": row["source"],
    }


@router.get(
    "/v1/prices/history",
    response_model=HistoryResponse,
    summary="價格歷史",
    description="`from`、`to` 可給日期（YYYY-MM-DD，`to` 含當天整天）或 ISO 8601 時間（含端點）。",
    responses={400: {"model": ErrorResponse}},
)
async def get_history(
    request: Request,
    supplier: Supplier,
    fuel: Fuel,
    from_: str | None = Query(None, alias="from"),
    to: str | None = Query(None),
    station_id: str | None = Query(None, description="supplier=costco 時必填"),
):
    sid = _check_station(supplier, station_id)
    try:
        start = iso(parse_time(from_)) if from_ else None
        end = None
        if to:
            end_dt = parse_time(to)
            # 純日期 → 含當天整天；時間 → 含該時間點
            end_dt += timedelta(days=1) if len(to.strip()) == 10 else timedelta(seconds=1)
            end = iso(end_dt)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    rows = _db(request).history(supplier, sid, fuel, start, end)
    return {
        "supplier": supplier, "station_id": sid, "fuel": fuel,
        "items": [{"effective_at": r["effective_at"], "price": r["price"], "source": r["source"]} for r in rows],
    }


@router.get("/v1/stations", response_model=StationsResponse, summary="好市多加油站清單")
async def get_stations(request: Request):
    out = []
    for st in _db(request).stations():
        out.append(
            {
                "station_id": st["station_id"],
                "name": st["name"],
                "lat": st["lat"],
                "lng": st["lng"],
                "active": bool(st["active"]),
                "fuels": [f for f in st["fuels"].split(",") if f],
                "hours": json.loads(st["hours_json"]) if st["hours_json"] else None,
                "updated_at": st["updated_at"],
            }
        )
    return {"stations": out}


@router.get(
    "/healthz",
    response_model=HealthResponse,
    summary="健康檢查",
    description="DB 能連上就回 200；各來源狀態放在 sources。DB 異常回 503。",
    responses={503: {"model": ErrorResponse}},
)
async def healthz(request: Request):
    db, now = _db(request), _now(request)
    try:
        db.ping()
        sources = source_states(db, _settings(request), now, full=True)
    except Exception as exc:  # noqa: BLE001
        log.error("healthz db check failed: %s", exc)
        return UTF8JSONResponse({"detail": "database unavailable"}, status_code=503)
    return {"status": "ok", "time": iso(now), "sources": sources}
