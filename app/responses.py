"""JSON 回應：直接輸出 UTF-8（中文不跳脫成 \\uXXXX），並明確標示 charset。"""

from __future__ import annotations

import json
from typing import Any

from fastapi.responses import JSONResponse

CONTENT_TYPE = "application/json; charset=utf-8"


def dumps(content: Any) -> bytes:
    return json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


class UTF8JSONResponse(JSONResponse):
    # OpenAPI 文件裡維持 application/json（client 產生器比對的是這個 key），
    # 實際送出的 header 才加上 charset。
    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return dumps(content)

    def init_headers(self, headers=None) -> None:
        super().init_headers(headers)
        self.raw_headers = [
            (k, CONTENT_TYPE.encode()) if k == b"content-type" and v == b"application/json" else (k, v)
            for k, v in self.raw_headers
        ]
