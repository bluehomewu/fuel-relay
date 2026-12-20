"""SQLite 存取層：連線、schema、migration 與查詢。

整個服務只有一個 process、一個 event loop，查詢都很小，所以直接在 event loop 裡同步執行，
不另開執行緒；寫入一律包在交易裡，一批資料要嘛全寫、要嘛全不寫。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from .sources.base import FetchResult, PriceRecord
from .timeutil import iso

log = logging.getLogger(__name__)

# 同一個 (supplier, station, fuel, effective_at) 有多個來源時的優先序；數字大者為準
SOURCE_PRIORITY = {"moeaea": 1, "cpc_opendata": 2, "costco": 1}

MIGRATIONS: list[str] = [
    # v1：初始 schema。之後的 schema 變更請新增一個元素，不要改舊的
    """
    CREATE TABLE prices (
      supplier     TEXT NOT NULL,
      station_id   TEXT NOT NULL DEFAULT '',
      fuel         TEXT NOT NULL,
      price        REAL NOT NULL,
      effective_at TEXT NOT NULL,
      source       TEXT NOT NULL,
      fetched_at   TEXT NOT NULL,
      PRIMARY KEY (supplier, station_id, fuel, effective_at)
    );
    CREATE TABLE stations (
      station_id TEXT PRIMARY KEY, name TEXT, lat REAL, lng REAL,
      hours_json TEXT, active INTEGER NOT NULL DEFAULT 1, updated_at TEXT,
      -- 目前販售的油品（逗號分隔）：某油品從 gasTypes 消失時就不再顯示它的舊價格
      fuels TEXT NOT NULL DEFAULT '',
      hours_updated_at TEXT
    );
    CREATE TABLE source_status (
      source TEXT PRIMARY KEY, last_success_at TEXT, last_failure_at TEXT,
      last_error TEXT, consecutive_failures INTEGER NOT NULL DEFAULT 0
    );
    """,
]


class Database:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    # ---- 基礎 ----

    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            log.info("applying db migration v%d", i)
            self.conn.execute("BEGIN")
            try:
                for stmt in filter(str.strip, sql.split(";")):
                    self.conn.execute(stmt)  # 註解以 -- 開頭、不含分號
                self.conn.execute(f"PRAGMA user_version={i}")
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def _tx(self):
        return _Transaction(self.conn)

    def close(self) -> None:
        self.conn.close()

    def ping(self) -> bool:
        return self.conn.execute("SELECT 1").fetchone()[0] == 1

    def has_national_prices(self) -> bool:
        row = self.conn.execute("SELECT 1 FROM prices WHERE supplier IN ('cpc','fpcc') LIMIT 1").fetchone()
        return row is not None

    # ---- 寫入 ----

    def upsert_prices(self, records: Iterable[PriceRecord], fetched_at: datetime) -> int:
        """中油/台塑化牌價 upsert。回傳新增或價格有變動的筆數。

        同一筆若已由較高優先序的來源寫入（中油官方 > 能源署），不覆蓋；
        兩個來源數值不一致時記 warning。
        """
        changed = 0
        fetched = iso(fetched_at)
        with self._tx():
            for r in records:
                eff = iso(r.effective_at)
                key = (r.supplier, r.station_id, r.fuel, eff)
                old = self.conn.execute(
                    "SELECT price, source FROM prices WHERE supplier=? AND station_id=? AND fuel=? AND effective_at=?", key
                ).fetchone()
                if old is None:
                    self.conn.execute(
                        "INSERT INTO prices (supplier, station_id, fuel, price, effective_at, source, fetched_at) VALUES (?,?,?,?,?,?,?)",
                        (*key[:3], r.price, eff, r.source, fetched),
                    )
                    changed += 1
                    continue
                same = abs(old["price"] - r.price) < 1e-9
                if not same and old["source"] != r.source:
                    log.warning(
                        "price mismatch between sources: supplier=%s fuel=%s effective_at=%s %s=%s %s=%s",
                        r.supplier, r.fuel, eff, old["source"], old["price"], r.source, r.price,
                    )
                if SOURCE_PRIORITY.get(r.source, 0) < SOURCE_PRIORITY.get(old["source"], 0):
                    continue
                self.conn.execute(
                    "UPDATE prices SET price=?, source=?, fetched_at=? WHERE supplier=? AND station_id=? AND fuel=? AND effective_at=?",
                    (r.price, r.source, fetched, *key),
                )
                if not same:
                    changed += 1
        return changed

    def record_costco(self, result: FetchResult, observed_at: datetime) -> int:
        """寫入好市多觀測結果。價格和該站該油品最新一筆不同時才新增一筆。

        本次有加油站的賣場 → active=1；其他（gasTypes 變空或賣場消失）→ active=0，不刪除。
        回傳價格有變動的筆數。
        """
        now = iso(observed_at)
        changed = 0
        with self._tx():
            for r in result.records:
                last = self.conn.execute(
                    "SELECT price FROM prices WHERE supplier=? AND station_id=? AND fuel=? ORDER BY effective_at DESC LIMIT 1",
                    (r.supplier, r.station_id, r.fuel),
                ).fetchone()
                if last is not None and abs(last["price"] - r.price) < 1e-9:
                    continue
                self.conn.execute(
                    "INSERT OR REPLACE INTO prices (supplier, station_id, fuel, price, effective_at, source, fetched_at) VALUES (?,?,?,?,?,?,?)",
                    (r.supplier, r.station_id, r.fuel, r.price, iso(r.effective_at), r.source, now),
                )
                changed += 1

            seen = []
            for st in result.stations or []:
                seen.append(st.station_id)
                self.conn.execute(
                    """
                    INSERT INTO stations (station_id, name, lat, lng, active, updated_at, fuels)
                    VALUES (?,?,?,?,1,?,?)
                    ON CONFLICT(station_id) DO UPDATE SET
                      name=excluded.name, lat=excluded.lat, lng=excluded.lng,
                      active=1, updated_at=excluded.updated_at, fuels=excluded.fuels
                    """,
                    (st.station_id, st.name, st.lat, st.lng, now, ",".join(st.fuels)),
                )
            placeholders = ",".join("?" * len(seen)) or "''"
            for row in self.conn.execute(
                f"SELECT station_id FROM stations WHERE active=1 AND station_id NOT IN ({placeholders})", seen
            ).fetchall():
                log.warning("costco station deactivated: station=%s", row["station_id"])
            self.conn.execute(
                f"UPDATE stations SET active=0, updated_at=? WHERE active=1 AND station_id NOT IN ({placeholders})",
                (now, *seen),
            )
            for sid, hours in result.hours.items():
                self.conn.execute(
                    "UPDATE stations SET hours_json=?, hours_updated_at=? WHERE station_id=?",
                    (json.dumps(hours, ensure_ascii=False), now, sid),
                )
        return changed

    def hours_updated_at(self, station_id: str) -> str | None:
        row = self.conn.execute("SELECT hours_updated_at FROM stations WHERE station_id=?", (station_id,)).fetchone()
        return row["hours_updated_at"] if row else None

    def mark_success(self, source: str, at: datetime) -> None:
        with self._tx():
            self.conn.execute(
                """
                INSERT INTO source_status (source, last_success_at, consecutive_failures) VALUES (?,?,0)
                ON CONFLICT(source) DO UPDATE SET last_success_at=excluded.last_success_at, consecutive_failures=0
                """,
                (source, iso(at)),
            )

    def mark_failure(self, source: str, at: datetime, error: str) -> None:
        with self._tx():
            self.conn.execute(
                """
                INSERT INTO source_status (source, last_failure_at, last_error, consecutive_failures) VALUES (?,?,?,1)
                ON CONFLICT(source) DO UPDATE SET last_failure_at=excluded.last_failure_at,
                  last_error=excluded.last_error, consecutive_failures=consecutive_failures+1
                """,
                (source, iso(at), error[:500]),
            )

    # ---- 查詢 ----

    def source_status(self) -> dict[str, dict]:
        return {row["source"]: dict(row) for row in self.conn.execute("SELECT * FROM source_status")}

    def latest_at_or_before(self, supplier: str, station_id: str, fuel: str, at: str, limit: int = 1) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT price, effective_at, source FROM prices
            WHERE supplier=? AND station_id=? AND fuel=? AND effective_at<=?
            ORDER BY effective_at DESC LIMIT ?
            """,
            (supplier, station_id, fuel, at, limit),
        ).fetchall()

    def earliest_after(self, supplier: str, station_id: str, fuel: str, at: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """
            SELECT price, effective_at, source FROM prices
            WHERE supplier=? AND station_id=? AND fuel=? AND effective_at>?
            ORDER BY effective_at ASC LIMIT 1
            """,
            (supplier, station_id, fuel, at),
        ).fetchone()

    def history(self, supplier: str, station_id: str, fuel: str, start: str | None, end: str | None) -> list[sqlite3.Row]:
        sql = "SELECT price, effective_at, source FROM prices WHERE supplier=? AND station_id=? AND fuel=?"
        args: list = [supplier, station_id, fuel]
        if start is not None:
            sql += " AND effective_at>=?"
            args.append(start)
        if end is not None:
            sql += " AND effective_at<?"
            args.append(end)
        return self.conn.execute(sql + " ORDER BY effective_at ASC", args).fetchall()

    def stations(self, active_only: bool = False) -> list[sqlite3.Row]:
        sql = "SELECT * FROM stations"
        if active_only:
            sql += " WHERE active=1"
        return self.conn.execute(sql + " ORDER BY station_id").fetchall()


class _Transaction:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        return False
