"""把 FastAPI 產生的 OpenAPI 文件匯出成 repo 根目錄的 openapi.json（交給 App 端整合用）。

用法：python scripts/export_openapi.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.main import create_app  # noqa: E402


def render() -> str:
    spec = create_app().openapi()
    spec["servers"] = [{"url": "https://fuel.edwardwu23.com"}]
    return json.dumps(spec, ensure_ascii=False, indent=2) + "\n"


if __name__ == "__main__":
    (ROOT / "openapi.json").write_text(render(), encoding="utf-8")
    print(f"wrote {ROOT / 'openapi.json'}")
