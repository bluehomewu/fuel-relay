from __future__ import annotations

import logging
from datetime import datetime

from app.db import Database
from app.sources import costco, cpc_opendata, moeaea
from app.sources.base import PriceRecord
from app.timeutil import TPE

from .conftest import load_fixture

T0 = datetime(2026, 12, 18, 1, 0, tzinfo=TPE)
T1 = datetime(2026, 12, 18, 1, 30, tzinfo=TPE)


def count(db, where="1=1", args=()):
    return db.conn.execute(f"SELECT COUNT(*) FROM prices WHERE {where}", args).fetchone()[0]


def test_wal_and_schema(tmp_path):
    db = Database(str(tmp_path / "x.db"))
    assert db.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.conn.execute("PRAGMA user_version").fetchone()[0] == 1
    db.close()
    # 再開一次不會重跑 migration
    Database(str(tmp_path / "x.db")).close()


def test_upsert_is_idempotent(tmp_path):
    db = Database(str(tmp_path / "x.db"))
    records = moeaea.parse(load_fixture("moeaea_init.json"))
    assert db.upsert_prices(records, T0) == 240
    assert db.upsert_prices(records, T1) == 0
    assert count(db) == 240
    assert db.has_national_prices()


def test_cpc_opendata_wins_over_moeaea(tmp_path, caplog):
    db = Database(str(tmp_path / "x.db"))
    eff = datetime(2026, 12, 21, tzinfo=TPE)
    db.upsert_prices([PriceRecord("cpc", "", "95", 32.7, eff, "cpc_opendata")], T0)
    with caplog.at_level(logging.WARNING):
        db.upsert_prices([PriceRecord("cpc", "", "95", 32.9, eff, "moeaea")], T1)
    assert "price mismatch" in caplog.text
    row = db.latest_at_or_before("cpc", "", "95", "2026-12-21T00:00:00+08:00")[0]
    assert (row["price"], row["source"]) == (32.7, "cpc_opendata")

    # 反過來：能源署先寫入，中油官方後到 → 以中油官方為準
    db.upsert_prices([PriceRecord("cpc", "", "92", 31.0, eff, "moeaea")], T0)
    db.upsert_prices(cpc_opendata.parse(load_fixture("cpc_opendata.json")), T1)
    row = db.latest_at_or_before("cpc", "", "92", "2026-12-21T00:00:00+08:00")[0]
    assert (row["price"], row["source"]) == (31.2, "cpc_opendata")


def test_costco_only_inserts_on_change_and_deactivates(tmp_path):
    db = Database(str(tmp_path / "x.db"))
    first = costco.parse_stores(load_fixture("costco_stores.json"), T0)
    first.hours["Chungli"] = costco.parse_hours(load_fixture("costco_store_chungli.json"))
    assert db.record_costco(first, T0) == 7
    assert {r["station_id"]: r["active"] for r in db.stations()} == {"Chungli": 1, "North_Taichung": 1, "Xinzhuang": 1}

    # 價格相同 → 不新增
    assert db.record_costco(costco.parse_stores(load_fixture("costco_stores.json"), T1), T1) == 0
    assert count(db, "supplier='costco'") == 7

    # 中壢柴油漲價、新莊 gasTypes 變空、北台中消失
    changed = costco.parse_stores(load_fixture("costco_stores_changed.json"), T1)
    assert db.record_costco(changed, T1) == 1
    rows = db.history("costco", "Chungli", "diesel", None, None)
    assert [(r["price"], r["effective_at"]) for r in rows] == [
        (28.6, "2026-12-18T01:00:00+08:00"),
        (28.9, "2026-12-18T01:30:00+08:00"),
    ]
    st = {r["station_id"]: r for r in db.stations()}
    assert {k: v["active"] for k, v in st.items()} == {"Chungli": 1, "North_Taichung": 0, "Xinzhuang": 0}
    # 停用的站資料保留，營業時間也不會被清掉
    assert st["Chungli"]["hours_json"] and st["Xinzhuang"]["name"] == "新莊店"

    # 新莊恢復 → 重新啟用
    db.record_costco(costco.parse_stores(load_fixture("costco_stores.json"), T1), T1)
    assert all(r["active"] == 1 for r in db.stations())


def test_source_status(tmp_path):
    db = Database(str(tmp_path / "x.db"))
    db.mark_failure("costco", T0, "boom")
    db.mark_failure("costco", T1, "boom2")
    s = db.source_status()["costco"]
    assert (s["consecutive_failures"], s["last_error"], s["last_success_at"]) == (2, "boom2", None)
    db.mark_success("costco", T1)
    s = db.source_status()["costco"]
    assert (s["consecutive_failures"], s["last_success_at"], s["last_error"]) == (0, "2026-12-18T01:30:00+08:00", "boom2")
