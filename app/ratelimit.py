"""簡單的每 IP 固定視窗限流（單一 process，記憶體內計數）。

部署在 Caddy 後面時，uvicorn 以 --proxy-headers 從 X-Forwarded-For 取得真實 IP。
"""

from __future__ import annotations

import json
import time

from starlette.types import ASGIApp, Receive, Scope, Send

EXEMPT_PATHS = frozenset({"/healthz"})


class RateLimitMiddleware:
    def __init__(self, app: ASGIApp, per_minute: int, clock=time.monotonic) -> None:
        self.app = app
        self.per_minute = per_minute
        self.clock = clock
        self.window = -1
        self.counts: dict[str, int] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.per_minute <= 0 or scope["path"] in EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return

        now = self.clock()
        window = int(now // 60)
        if window != self.window:  # 新的一分鐘：整個計數表重置，記憶體不會無限成長
            self.window = window
            self.counts.clear()
        client = scope.get("client")
        ip = client[0] if client else "unknown"
        count = self.counts.get(ip, 0) + 1
        self.counts[ip] = count

        if count > self.per_minute:
            retry_after = str(max(1, int(60 - now % 60)))
            body = json.dumps({"detail": "rate limit exceeded"}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode()),
                        (b"retry-after", retry_after.encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)
