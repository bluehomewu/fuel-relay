from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.config import load_settings

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def settings(tmp_path):
    # 不讀專案的 .env，測試完全不連網、不等待
    return load_settings(
        env={},
        dotenv=tmp_path / "none.env",
        db_path=str(tmp_path / "test.db"),
        http_backoff_base=0.0,
        scheduler_enabled=False,
        moeaea_url="https://moeaea.test/load",
        cpc_opendata_url="https://cpc.test/opendata/mainprodlistprice",
        costco_stores_url="https://costco.test/stores",
        costco_store_url="https://costco.test/stores/{name}",
    )
