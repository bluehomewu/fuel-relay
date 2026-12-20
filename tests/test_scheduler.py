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


PING_URLS = {
    "moeaea": "https://hc.test/ping/moeaea-uuid",
    "cpc_opendata": "https://hc.test/ping/cpc-uuid/",  # 結尾斜線也要能處理
    "costco": "https://hc.test/ping/costco-uuid",
}


def ping_settings(settings):
    import dataclasses

    return dataclasses.replace(
        settings,
        healthcheck_ping_url_moeaea=PING_URLS["moeaea"],
        healthcheck_ping_url_cpc_opendata=PING_URLS["cpc_opendata"],
        healthcheck_ping_url_costco=PING_URLS["costco"],
    )


def run_with_pings(settings, upstream, sources, ping_status=200, ping_raises=False):
    """執行指定來源各一次；回傳 (結果, 收到的 ping 請求, db)。"""
    pings: list[httpx.Request] = []

    def handler(request: httpx.Request):
        if request.url.host == "hc.test":
            pings.append(request)
            request.read()
            if ping_raises:
                raise httpx.ConnectError("cannot reach https://hc.test/ping/secret")
            return httpx.Response(ping_status)
        return upstream(request)

    async def run():
        db = Database(settings.db_path)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sched = Scheduler(settings, db, client, lambda: tpe("2026-12-21T00:40:00"))
            sched.need_backfill = False
            return [await sched.run_once(s) for s in sources], db

    results, db = asyncio.run(run())
    return results, pings, db


def ok_upstream(request: httpx.Request):
    host = request.url.host
    if host == "moeaea.test":
        return httpx.Response(200, json=load_fixture("moeaea_init.json"))
    if host == "cpc.test":
        return httpx.Response(200, json=load_fixture("cpc_opendata.json"))
    if request.url.path == "/stores":
        return httpx.Response(200, json=load_fixture("costco_stores.json"))
    return httpx.Response(200, json=load_fixture("costco_store_chungli.json"))


def test_ping_success_is_get_to_own_url(settings):
    results, pings, _ = run_with_pings(ping_settings(settings), ok_upstream, ["moeaea", "cpc_opendata", "costco"])
    assert results == [True, True, True]
    assert [(p.method, str(p.url)) for p in pings] == [
        ("GET", PING_URLS["moeaea"]),
        ("GET", PING_URLS["cpc_opendata"]),
        ("GET", PING_URLS["costco"]),
    ]


def test_ping_failure_posts_to_fail_with_summary(settings):
    def upstream(request: httpx.Request):
        if request.url.host == "cpc.test":
            return httpx.Response(200, json={"unexpected": "x" * 5000})
        return ok_upstream(request)

    results, pings, _ = run_with_pings(ping_settings(settings), upstream, ["cpc_opendata", "costco"])
    assert results == [False, True]
    fail, ok = pings
    assert (fail.method, str(fail.url)) == ("POST", "https://hc.test/ping/cpc-uuid/fail")
    assert fail.headers["content-type"].startswith("text/plain")
    assert fail.content.startswith(b"SchemaError: cpc_opendata")
    assert len(fail.content) <= 1024
    assert (ok.method, str(ok.url)) == ("GET", PING_URLS["costco"])


def test_ping_body_truncated_on_utf8_boundary():
    from app.scheduler import _truncate_utf8

    out = _truncate_utf8("錯" * 1000, 1024)
    assert len(out) <= 1024 and out.decode("utf-8") == "錯" * (1024 // 3)


def test_ping_skipped_when_url_not_set(settings):
    import dataclasses

    s = dataclasses.replace(settings, healthcheck_ping_url_costco=PING_URLS["costco"])
    _, pings, _ = run_with_pings(s, ok_upstream, ["moeaea", "cpc_opendata", "costco"])
    assert [str(p.url) for p in pings] == [PING_URLS["costco"]]


@pytest.mark.parametrize("ping_status, ping_raises", [(500, False), (200, True)])
def test_ping_problems_do_not_affect_status_and_hide_url(settings, caplog, ping_status, ping_raises):
    results, pings, db = run_with_pings(
        ping_settings(settings), ok_upstream, ["cpc_opendata"], ping_status=ping_status, ping_raises=ping_raises
    )
    assert results == [True] and len(pings) == 1
    st = db.source_status()["cpc_opendata"]
    assert (st["consecutive_failures"], st["last_error"]) == (0, None)
    assert "healthcheck ping" in caplog.text
    assert "hc.test" not in caplog.text and "uuid" not in caplog.text


def test_ping_urls_not_in_logs_or_healthz(settings, caplog):
    import logging

    from fastapi.testclient import TestClient

    from app.main import create_app

    s = ping_settings(settings)
    pinged = []

    def handler(request: httpx.Request):
        if request.url.host == "hc.test":
            pinged.append(str(request.url))
            return httpx.Response(200)
        return ok_upstream(request)

    caplog.set_level(logging.DEBUG)
    app = create_app(s, clock=lambda: tpe("2026-12-21T00:40:00"), transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        for source in ("moeaea", "cpc_opendata", "costco"):
            asyncio.run(app.state.scheduler.run_once(source))
        body = client.get("/healthz").text
    assert len(pinged) == 3
    for url in PING_URLS.values():
        assert url.rstrip("/") not in body
        assert url.rstrip("/") not in caplog.text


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
