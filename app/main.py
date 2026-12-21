"""FastAPI 進入點：`uvicorn app.main:app --workers 1`。"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder

from . import api, pages
from .config import DEPRECATED_KEYS, Settings, load_settings
from .db import Database
from .ratelimit import RateLimitMiddleware
from .responses import UTF8JSONResponse
from .scheduler import Scheduler
from .timeutil import TPE, now_tpe

DESCRIPTION = """
台灣油價中轉服務：彙整經濟部能源署（中油、台塑化）、台灣中油開放資料、好市多官網的油價。

- 所有時間皆為 ISO 8601（+08:00）。
- 價格單位：元/公升。油品代碼：`92`、`95`、`98`、`diesel`。
- 供油商代碼：`cpc`（台灣中油）、`fpcc`（台塑石化）、`costco`（好市多，依賣場）。
- 每個 IP 每分鐘最多 60 次請求，超過回 429。
"""


def create_app(
    settings: Settings | None = None,
    clock: Callable[[], datetime] = now_tpe,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Database(settings.db_path)
        client = httpx.AsyncClient(
            timeout=settings.http_timeout,
            headers={"User-Agent": settings.user_agent},
            follow_redirects=True,
            transport=transport,
        )
        app.state.db = db
        app.state.http = client
        scheduler = Scheduler(settings, db, client, clock)
        app.state.scheduler = scheduler
        if settings.scheduler_enabled:
            scheduler.start()
        try:
            yield
        finally:
            await scheduler.stop()
            await client.aclose()
            db.close()

    app = FastAPI(
        title="fuel-relay",
        version="1.0.0",
        description=DESCRIPTION,
        lifespan=lifespan,
        default_response_class=UTF8JSONResponse,
    )

    # 錯誤回應也用同一種 JSON 格式（FastAPI 內建的處理器固定用 JSONResponse）
    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException):
        return UTF8JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, exc: RequestValidationError):
        return UTF8JSONResponse({"detail": jsonable_encoder(exc.errors())}, status_code=422)

    app.state.settings = settings
    app.state.clock = clock
    app.add_middleware(RateLimitMiddleware, per_minute=settings.rate_limit_per_minute)
    app.include_router(api.router)
    app.include_router(pages.build_router())
    return app


def _setup_logging() -> Settings:
    settings = load_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # 容器內是 UTC 且沒有 tzdata；log 時間固定用台北時間，方便和資料對照
    logging.Formatter.converter = staticmethod(lambda ts: datetime.fromtimestamp(ts, TPE).timetuple())
    # httpx 的 INFO log 會印出完整 URL（含 healthcheck ping URL），只保留 WARNING 以上
    logging.getLogger("httpx").setLevel(logging.WARNING)
    for key in DEPRECATED_KEYS:
        if os.environ.get(key):
            logging.getLogger(__name__).warning("setting %s is no longer used; see .env.example", key)
    return settings


app = create_app(_setup_logging())
