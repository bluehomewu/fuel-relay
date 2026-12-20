from __future__ import annotations

import asyncio
import dataclasses
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.sources import costco, moeaea
from app.timeutil import TPE

from .conftest import load_fixture


class Clock:
    def __init__(self, dt: datetime) -> None:
        self.dt = dt

    def __call__(self) -> datetime:
        return self.dt


class Upstream:
    """模擬三個上游；fail 集合裡的 host 一律回 500。"""

    def __init__(self) -> None:
        self.fail: set[str] = set()
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        host = request.url.host
        if host in self.fail:
            return httpx.Response(500, text="<html>error</html>")
        if host == "moeaea.test":
            return httpx.Response(200, json=load_fixture("moeaea_null.json"))
        if host == "cpc.test":
            return httpx.Response(200, json=load_fixture("cpc_opendata.json"))
        if host == "costco.test":
            if request.url.path == "/stores":
                return httpx.Response(200, json=load_fixture("costco_stores.json"))
            return httpx.Response(200, json=load_fixture("costco_store_chungli.json"))
        return httpx.Response(404)


@pytest.fixture
def env(settings):
    clock = Clock(datetime(2026, 12, 21, 0, 40, tzinfo=TPE))
    upstream = Upstream()
    app = create_app(settings, clock=clock, transport=httpx.MockTransport(upstream))
    with TestClient(app) as client:
        yield app, client, clock, upstream


def run_all(app, *sources):
    sched = app.state.scheduler
    return [asyncio.run(sched.run_once(s)) for s in (sources or ("moeaea", "cpc_opendata", "costco"))]


def test_prices_full(env):
    app, client, clock, _ = env
    assert run_all(app) == [True, True, True]
    r = client.get("/v1/prices")
    assert r.status_code == 200
    body = r.json()
    assert body["generated_at"] == "2026-12-21T00:40:00+08:00"
    cpc = body["suppliers"]["cpc"]
    assert cpc["current"] == {"effective_at": "2026-12-21T00:00:00+08:00", "prices": {"92": 31.2, "95": 32.7, "98": 34.7, "diesel": 29.9}}
    assert cpc["change"] == {"92": 0.2, "95": 0.2, "98": 0.2, "diesel": 0.3}
    fpcc = body["suppliers"]["fpcc"]
    # 00:40 時台塑化新價（01:00）還沒生效
    assert fpcc["current"]["effective_at"] == "2026-12-14T01:00:00+08:00"
    assert fpcc["upcoming"]["effective_at"] == "2026-12-21T01:00:00+08:00"
    stations = {s["station_id"]: s for s in body["suppliers"]["costco"]["stations"]}
    assert set(stations) == {"Chungli", "Xinzhuang", "North_Taichung"}
    ch = stations["Chungli"]
    assert ch["prices"] == {"95": 30.1, "98": 31.6, "diesel": 28.6}
    assert ch["diff_vs_cpc"] == {"95": -2.6, "98": -3.1, "diesel": -1.3}
    assert ch["observed_since"] == "2026-12-21T00:40:00+08:00"
    assert ch["name"] == "桃園中壢店"
    assert "diesel" not in stations["Xinzhuang"]["prices"]
    assert all(s["ok"] and not s["stale"] for s in body["sources"].values())
    assert body["notice"].startswith("實際價格以各加油站公告為準")
    assert r.headers["cache-control"] == "public, max-age=300"


@pytest.mark.parametrize(
    "now, cpc_eff, cpc_up, fpcc_eff, fpcc_up",
    [
        # 週日晚上：兩家下週價格都已公告
        ("2026-12-27T23:59:59", "2026-12-21T00:00:00", "2026-12-28T00:00:00", "2026-12-21T01:00:00", "2026-12-28T01:00:00"),
        # 中油 00:00 生效邊界（含等號）
        ("2026-12-28T00:00:00", "2026-12-28T00:00:00", None, "2026-12-21T01:00:00", "2026-12-28T01:00:00"),
        ("2026-12-28T00:59:59", "2026-12-28T00:00:00", None, "2026-12-21T01:00:00", "2026-12-28T01:00:00"),
        # 台塑化 01:00 生效邊界
        ("2026-12-28T01:00:00", "2026-12-28T00:00:00", None, "2026-12-28T01:00:00", None),
    ],
)
def test_current_upcoming_boundaries(env, now, cpc_eff, cpc_up, fpcc_eff, fpcc_up):
    app, client, clock, _ = env
    run_all(app, "moeaea")
    clock.dt = datetime.fromisoformat(now).replace(tzinfo=TPE)
    s = client.get("/v1/prices").json()["suppliers"]
    tz = "+08:00"
    assert s["cpc"]["current"]["effective_at"] == cpc_eff + tz
    assert (s["cpc"]["upcoming"] or {}).get("effective_at") == (cpc_up and cpc_up + tz)
    assert s["fpcc"]["current"]["effective_at"] == fpcc_eff + tz
    assert (s["fpcc"]["upcoming"] or {}).get("effective_at") == (fpcc_up and fpcc_up + tz)


def test_upcoming_and_null_prices(env):
    app, client, clock, _ = env
    run_all(app, "moeaea")
    clock.dt = datetime(2026, 12, 27, 13, 0, tzinfo=TPE)
    s = client.get("/v1/prices").json()["suppliers"]
    # 12/28 中油柴油、台塑化 98 是 null → 不出現在 upcoming
    assert s["cpc"]["upcoming"]["prices"] == {"92": 31.5, "95": 33.0, "98": 35.0}
    assert s["fpcc"]["upcoming"]["prices"] == {"92": 31.5, "95": 33.0, "diesel": 30.0}

    clock.dt = datetime(2026, 12, 28, 9, 0, tzinfo=TPE)
    cpc = client.get("/v1/prices").json()["suppliers"]["cpc"]
    # 柴油最新一期是 null → 沿用上一期價格，不會變成 0
    assert cpc["current"]["prices"] == {"92": 31.5, "95": 33.0, "98": 35.0, "diesel": 29.9}
    assert cpc["change"] == {"92": 0.3, "95": 0.3, "98": 0.3, "diesel": 0.3}


def test_upstream_failure_still_200(env):
    app, client, clock, upstream = env
    run_all(app)
    # 之後能源署與好市多都壞掉
    upstream.fail |= {"moeaea.test", "costco.test"}
    clock.dt += timedelta(minutes=30)
    assert run_all(app) == [False, True, False]
    r = client.get("/v1/prices")
    assert r.status_code == 200
    body = r.json()
    assert body["sources"]["moeaea"]["ok"] is False
    assert body["sources"]["costco"]["ok"] is False
    assert body["sources"]["cpc_opendata"]["ok"] is True
    # 仍回傳最後一次成功的資料
    assert body["suppliers"]["fpcc"]["current"]["prices"]["95"] == 32.7
    assert body["suppliers"]["fpcc"]["current"]["effective_at"] == "2026-12-21T01:00:00+08:00"
    assert len(body["suppliers"]["costco"]["stations"]) == 3
    assert body["sources"]["costco"]["stale"] is False

    # 好市多超過 90 分鐘沒成功 → stale
    clock.dt += timedelta(minutes=61)
    assert client.get("/v1/prices").json()["sources"]["costco"]["stale"] is True
    health = client.get("/healthz").json()
    assert health["sources"]["moeaea"]["consecutive_failures"] == 1
    assert "HTTP 500" in health["sources"]["moeaea"]["last_error"]


def test_first_run_all_sources_failing(env):
    app, client, _, upstream = env
    upstream.fail |= {"moeaea.test", "cpc.test", "costco.test"}
    assert run_all(app) == [False, False, False]
    r = client.get("/v1/prices")
    assert r.status_code == 200
    body = r.json()
    assert body["suppliers"]["cpc"] == {"current": None, "upcoming": None, "change": {}}
    assert body["suppliers"]["costco"]["stations"] == []
    assert all(not s["ok"] and s["stale"] for s in body["sources"].values())


def test_etag_and_304(env):
    app, client, clock, upstream = env
    run_all(app)
    r1 = client.get("/v1/prices")
    etag = r1.headers["etag"]
    assert etag.startswith('W/"')

    # generated_at 改變不影響 ETag
    clock.dt += timedelta(seconds=5)
    r2 = client.get("/v1/prices", headers={"If-None-Match": etag})
    assert r2.status_code == 304 and r2.content == b""
    assert r2.headers["etag"] == etag
    # 經過壓縮代理後被加上後綴的 ETag 也能比對
    gz = etag[:-1] + '-gzip"'
    assert client.get("/v1/prices", headers={"If-None-Match": f'"other", {gz}'}).status_code == 304
    assert client.get("/v1/prices", headers={"If-None-Match": '"other"'}).status_code == 200

    # 資料變動 → ETag 改變
    upstream_payload = load_fixture("costco_stores_changed.json")
    db = app.state.db
    db.record_costco(costco.parse_stores(upstream_payload, clock.dt), clock.dt)
    r3 = client.get("/v1/prices", headers={"If-None-Match": etag})
    assert r3.status_code == 200 and r3.headers["etag"] != etag


def test_utf8_json_and_charset(env):
    app, client, _, _ = env
    run_all(app)
    for path in ("/v1/prices", "/v1/stations", "/healthz"):
        r = client.get(path)
        assert r.headers["content-type"] == "application/json; charset=utf-8", path
        assert b"\\u" not in r.content, path
    r = client.get("/v1/prices")
    assert "桃園中壢店".encode() in r.content
    assert "實際價格以各加油站公告為準".encode() in r.content
    assert b'":' in r.content and b'": ' not in r.content  # 緊湊格式
    # ETag / 304 行為不變
    etag = r.headers["etag"]
    r304 = client.get("/v1/prices", headers={"If-None-Match": etag})
    assert r304.status_code == 304 and r304.headers["etag"] == etag
    # 錯誤回應也一樣
    err = client.get("/v1/prices/at", params={"supplier": "costco", "fuel": "95", "time": "2026-12-21"})
    assert err.status_code == 400 and err.headers["content-type"] == "application/json; charset=utf-8"
    err = client.get("/v1/prices/at", params={"supplier": "x", "fuel": "95", "time": "2026-12-21"})
    assert err.status_code == 422 and err.headers["content-type"] == "application/json; charset=utf-8"


def test_price_at(env):
    app, client, _, _ = env
    run_all(app)
    r = client.get("/v1/prices/at", params={"supplier": "cpc", "fuel": "95", "time": "2026-12-21T00:30:00+08:00"})
    assert r.status_code == 200
    assert r.json() | {} == {
        "supplier": "cpc", "station_id": "", "fuel": "95", "time": "2026-12-21T00:30:00+08:00",
        "price": 32.7, "effective_at": "2026-12-21T00:00:00+08:00", "source": "cpc_opendata",
    }
    # 台塑化 01:00 才生效；同一時間點還是舊價
    r = client.get("/v1/prices/at", params={"supplier": "fpcc", "fuel": "95", "time": "2026-12-21T00:30:00"})
    assert (r.json()["price"], r.json()["effective_at"]) == (32.5, "2026-12-14T01:00:00+08:00")
    # 其他時區的輸入會換算成 +08:00
    r = client.get("/v1/prices/at", params={"supplier": "fpcc", "fuel": "95", "time": "2026-12-20T17:00:00Z"})
    assert r.json()["effective_at"] == "2026-12-21T01:00:00+08:00"

    r = client.get("/v1/prices/at", params={"supplier": "costco", "fuel": "95", "time": "2026-12-21T01:00:00+08:00", "station_id": "Chungli"})
    assert r.json()["price"] == 30.1
    assert client.get("/v1/prices/at", params={"supplier": "costco", "fuel": "95", "time": "2026-12-21T01:00:00"}).status_code == 400
    assert client.get("/v1/prices/at", params={"supplier": "cpc", "fuel": "95", "time": "1999-01-01"}).status_code == 404
    assert client.get("/v1/prices/at", params={"supplier": "cpc", "fuel": "95", "time": "yesterday"}).status_code == 400
    assert client.get("/v1/prices/at", params={"supplier": "shell", "fuel": "95", "time": "2026-12-21"}).status_code == 422


def test_history(env):
    app, client, _, _ = env
    run_all(app, "moeaea")
    r = client.get("/v1/prices/history", params={"supplier": "fpcc", "fuel": "diesel", "from": "2026-12-14", "to": "2026-12-21"})
    assert r.status_code == 200
    assert r.json()["items"] == [
        {"effective_at": "2026-12-14T01:00:00+08:00", "price": 29.5, "source": "moeaea"},
        {"effective_at": "2026-12-21T01:00:00+08:00", "price": 29.7, "source": "moeaea"},
    ]
    r = client.get("/v1/prices/history", params={"supplier": "fpcc", "fuel": "diesel", "to": "2026-12-21T00:59:59+08:00"})
    assert [i["price"] for i in r.json()["items"]] == [29.5]
    r = client.get("/v1/prices/history", params={"supplier": "cpc", "fuel": "92"})
    assert len(r.json()["items"]) == 3


def test_stations(env):
    app, client, clock, _ = env
    run_all(app, "costco")
    app.state.db.record_costco(costco.parse_stores(load_fixture("costco_stores_changed.json"), clock.dt), clock.dt)
    stations = {s["station_id"]: s for s in client.get("/v1/stations").json()["stations"]}
    assert {k: v["active"] for k, v in stations.items()} == {"Chungli": True, "North_Taichung": False, "Xinzhuang": False}
    ch = stations["Chungli"]
    assert ch["hours"]["weekly"][0] == {"weekDay": "星期日", "closed": False, "open": "07:00", "close": "23:00"}
    assert ch["fuels"] == ["diesel", "95", "98"]
    # /v1/prices 只列 active 的站
    listed = [s["station_id"] for s in client.get("/v1/prices").json()["suppliers"]["costco"]["stations"]]
    assert listed == ["Chungli"]


def test_healthz(env):
    app, client, _, _ = env
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert set(r.json()["sources"]) == {"moeaea", "cpc_opendata", "costco"}


def test_rate_limit(settings):
    app = create_app(dataclasses.replace(settings, rate_limit_per_minute=3), transport=httpx.MockTransport(Upstream()))
    with TestClient(app) as client:
        assert [client.get("/v1/stations").status_code for _ in range(4)] == [200, 200, 200, 429]
        r = client.get("/v1/prices")
        assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
        assert r.headers["content-type"] == "application/json; charset=utf-8"
        assert client.get("/healthz").status_code == 200


def test_user_agent_sent(env):
    app, _, _, upstream = env
    run_all(app, "cpc_opendata")
    assert upstream.calls[-1].headers["user-agent"] == "fuel-relay/1.0 (+https://edwardwu23.com)"


def test_moeaea_fixture_sanity():
    # 確保 moeaea_null fixture 跟測試預期一致
    assert len(moeaea.parse(load_fixture("moeaea_null.json"))) == 22
