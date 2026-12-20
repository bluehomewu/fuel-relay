from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_openapi_json_is_up_to_date():
    spec = importlib.util.spec_from_file_location("export_openapi", ROOT / "scripts" / "export_openapi.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    committed = (ROOT / "openapi.json").read_text(encoding="utf-8")
    assert committed == mod.render(), "openapi.json 過期，請執行 python scripts/export_openapi.py"
