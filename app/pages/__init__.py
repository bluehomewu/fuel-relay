"""靜態網頁：App 上架用的隱私權政策等，不列入 OpenAPI。

HTML 跟著 `COPY app ./app` 進映像，路徑以本檔所在位置解析，執行時不依賴其他目錄。
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import RedirectResponse, Response

HERE = Path(__file__).resolve().parent

VEHICLELOG_PRIVACY_PATH = "/vehiclelog/privacy/"
VEHICLELOG_PRIVACY_ALIAS = "/vehiclelog/privacy"

# 限流豁免只認這兩個精確路徑的 GET / HEAD（見 ratelimit.py）
PAGE_PATHS = frozenset({VEHICLELOG_PRIVACY_PATH, VEHICLELOG_PRIVACY_ALIAS})

HTML_CONTENT_TYPE = "text/html; charset=utf-8"


def build_router() -> APIRouter:
    # 啟動時讀一次；檔案缺少時讓服務直接啟動失敗，不要上線後才 500
    privacy_html = (HERE / "vehiclelog_privacy.html").read_bytes()
    privacy_html.decode("utf-8")  # 確認是合法 UTF-8

    router = APIRouter(include_in_schema=False)

    @router.api_route(VEHICLELOG_PRIVACY_PATH, methods=["GET", "HEAD"])
    def vehiclelog_privacy() -> Response:
        # HEAD 時 uvicorn 只送標頭、不送本文
        return Response(
            content=privacy_html,
            headers={
                "Content-Type": HTML_CONTENT_TYPE,
                "Cache-Control": "public, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.api_route(VEHICLELOG_PRIVACY_ALIAS, methods=["GET", "HEAD"])
    def vehiclelog_privacy_alias() -> RedirectResponse:
        # 相對路徑的 Location：不依賴 Host / X-Forwarded-Proto，一次導向正式網址
        return RedirectResponse(VEHICLELOG_PRIVACY_PATH, status_code=301)

    return router
