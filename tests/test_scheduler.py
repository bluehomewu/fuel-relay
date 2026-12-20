from __future__ import annotations

import asyncio
from datetime import datetime

import httpx
import pytest

from app.db import Database
from app.scheduler import Scheduler, in_adjust_window, next_delay
from app.timeutil import TPE

from .conftest import load_fixture


def tpe(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=TPE)


@pytest.mark.parametrize(
    "now, expected",
    [
        ("2026-12-20T11:59:59", False),  # 週日中午前
        ("2026-12-20T12:00:00", True),
        ("2026-12-20T23:00:00", True),
        ("2026-12-21T01:59:59", True),  # 週一凌晨
        ("2026-12-21T02:00:00", False),
        ("2026-12-23T12:00:00", False),
    ],
)
def test_adjust_window(now, expected):
    assert in_adjust_window(tpe(now)) is expected


@pytest.mark.parametrize(
    "source, now, ok, expected",
    [
        ("moeaea", "2026-12-23T10:00:00", True, 21600),  # 平日
        ("moeaea", "2026-12-20T10:00:00", True, 7200),  # 週日 10:00 → 不睡過 12:00
        ("cpc_opendata", "2026-12-20T13:00:00", True, 900),  # 調價時段
        ("cpc_opendata", "2026-12-21T01:50:00", True, 900),
        ("cpc_opendata", "2026-12-21T02:00:00", True, 21600),
        ("costco", "2026-12-20T13:00:00", True, 1800),  # 好市多不加速
        ("costco", "2026-12-23T10:00:00", True, 1800),
        ("moeaea", "2026-12-23T10:00:00", False, 900),  # 失敗 → 15 分鐘後再試
        ("costco", "2026-12-23T10:00:00", False, 900),
    ],
)
def test_next_delay(settings, source, now, ok, expected):
    assert next_delay(source, tpe(now), settings, ok) == expected


def test_backfill_once_when_db_empty(settings):
    bodies: list[bytes] = []

    def handler(request: httpx.Request):
        bodies.append(request.read())
        return httpx.Response(200, json=load_fixture("moeaea_init.json"))

    async def run():
        db = Database(settings.db_path)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sched = Scheduler(settings, db, client, lambda: tpe("2026-12-21T00:40:00"))
            assert sched.need_backfill
            assert await sched.run_once("moeaea")
            assert await sched.run_once("moeaea")
            # 重啟後資料庫已有資料 → 不再回填
            assert not Scheduler(settings, db, client, lambda: tpe("2026-12-21T00:40:00")).need_backfill

    asyncio.run(run())
    assert b"2000/01/01" in bodies[0] and b"2026/12/21" in bodies[0]
    # 第一輪只回填，第二輪才是一般抓取
    assert b"init" in bodies[1] and len(bodies) == 2


def test_backfill_failure_retries_next_time(settings):
    calls = {"n": 0}

    def handler(request: httpx.Request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json=load_fixture("moeaea_error.json"))
        return httpx.Response(200, json=load_fixture("moeaea_init.json"))

    async def run():
        db = Database(settings.db_path)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sched = Scheduler(settings, db, client, lambda: tpe("2026-12-21T00:40:00"))
            assert not await sched.run_once("moeaea")
            assert not db.has_national_prices()  # 失敗時不寫入任何資料
            assert sched.need_backfill
            assert await sched.run_once("moeaea")
            assert not sched.need_backfill
            assert db.source_status()["moeaea"]["consecutive_failures"] == 0

    asyncio.run(run())


def test_healthcheck_ping(settings):
    import dataclasses

    pinged = []

    def handler(request: httpx.Request):
        if request.url.host == "hc.test":
            pinged.append(str(request.url))
            return httpx.Response(200)
        return httpx.Response(200, json=load_fixture("cpc_opendata.json"))

    s = dataclasses.replace(settings, healthcheck_ping_url="https://hc.test/ping/abc")

    async def run():
        db = Database(s.db_path)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await Scheduler(s, db, client, lambda: tpe("2026-12-21T00:40:00")).run_once("cpc_opendata")

    asyncio.run(run())
    assert pinged == ["https://hc.test/ping/abc"]


def test_loop_survives_internal_errors(settings, monkeypatch):
    import app.scheduler as sched_mod

    calls = {"n": 0}

    async def run():
        db = Database(settings.db_path)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
            sched = Scheduler(settings, db, client, lambda: tpe("2026-12-23T10:00:00"))

            async def broken(source):
                calls["n"] += 1
                if calls["n"] >= 3:
                    raise asyncio.CancelledError
                raise RuntimeError("db is locked")

            monkeypatch.setattr(sched, "run_once", broken)
            monkeypatch.setattr(sched_mod.asyncio, "sleep", _no_sleep)
            with pytest.raises(asyncio.CancelledError):
                await sched._loop("costco")

    asyncio.run(run())
    assert calls["n"] == 3


async def _no_sleep(_delay):
    return None
