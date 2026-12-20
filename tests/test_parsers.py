from __future__ import annotations

import asyncio
from datetime import date, datetime

import httpx
import pytest

from app.sources import costco, cpc_opendata, moeaea
from app.sources.base import SchemaError, SourceError, parse_number
from app.timeutil import TPE, iso, roc_to_date

from .conftest import load_fixture


def by_key(records):
    return {(r.supplier, r.station_id, r.fuel, iso(r.effective_at)): r.price for r in records}


# ---- 共通 ----------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [("1151214", date(2026, 12, 14)), ("1150101", date(2026, 1, 1)), (" 0890301 ", date(2000, 3, 1)), ("991231", date(2010, 12, 31))],
)
def test_roc_to_date(raw, expected):
    assert roc_to_date(raw) == expected


@pytest.mark.parametrize("raw", ["", "115121", "11512140", "115/12/14", "1151332"])
def test_roc_to_date_invalid(raw):
    with pytest.raises(ValueError):
        roc_to_date(raw)


def test_parse_number_null_is_missing_not_zero():
    assert parse_number(None, "x") is None
    assert parse_number(32.7, "x") == 32.7
    assert parse_number("32.7", "x") == 32.7
    with pytest.raises(SchemaError):
        parse_number("abc", "x")
    with pytest.raises(SchemaError):
        parse_number(True, "x")


# ---- 能源署 --------------------------------------------------------------


def test_moeaea_parse_real_sample():
    records = moeaea.parse(load_fixture("moeaea_init.json"))
    got = by_key(records)
    assert got[("cpc", "", "92", "2026-12-21T00:00:00+08:00")] == 31.2
    assert got[("cpc", "", "95", "2026-12-21T00:00:00+08:00")] == 32.7
    assert got[("cpc", "", "98", "2026-12-21T00:00:00+08:00")] == 34.7
    assert got[("cpc", "", "diesel", "2026-12-21T00:00:00+08:00")] == 29.9
    # 台塑化 Bstart=1 → 01:00 生效
    assert got[("fpcc", "", "diesel", "2026-12-21T01:00:00+08:00")] == 29.7
    assert got[("fpcc", "", "92", "2026-12-21T01:00:00+08:00")] == 31.2
    assert len(records) == 30 * 8


def test_moeaea_null_is_skipped_not_zero():
    records = moeaea.parse(load_fixture("moeaea_null.json"))
    got = by_key(records)
    assert ("cpc", "", "diesel", "2026-12-28T00:00:00+08:00") not in got
    assert ("fpcc", "", "98", "2026-12-28T01:00:00+08:00") not in got
    assert got[("cpc", "", "95", "2026-12-28T00:00:00+08:00")] == 33.0
    assert all(r.price > 0 for r in records)


def test_moeaea_duplicate_dates(caplog):
    payload = load_fixture("moeaea_null.json")
    rows = payload["data"]["gasoline"]
    rows.insert(2, dict(rows[1]))  # 內容相同的重複列 → 靜默略過
    conflict = dict(rows[1], A95=99.9)
    rows.insert(2, conflict)  # 價格不同的重複列 → 保留第一筆並警告
    records = moeaea.parse(payload)
    assert len(records) == 22
    assert by_key(records)[("cpc", "", "95", "2026-12-21T00:00:00+08:00")] == 32.7
    assert "conflicting duplicate" in caplog.text


def test_moeaea_res_not_01_raises_with_msg():
    with pytest.raises(SourceError, match="查詢區間錯誤"):
        moeaea.parse(load_fixture("moeaea_error.json"))


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"res": "01", "data": None},
        {"res": "01", "data": {"gasoline": []}},
        {"res": "01", "data": {"gasoline": [{"Date": "2026-12-21", "Astart": "0", "Bstart": "1"}]}},
        {"res": "01", "data": {"gasoline": [{"Date": "2026/12/21", "Astart": "x", "A92": 1, "A95": 1, "A98": 1, "Achai": 1}]}},
        # 缺欄位
        {"res": "01", "data": {"gasoline": [{"Date": "2026/12/21", "Astart": "0", "A92": 31.2, "Bstart": "1"}]}},
        # 價格型別錯
        {"res": "01", "data": {"gasoline": [{"Date": "2026/12/21", "Astart": "0", "A92": "N/A", "A95": 1, "A98": 1, "Achai": 1,
                                              "Bstart": "1", "B92": 1, "B95": 1, "B98": 1, "Bchai": 1}]}},
    ],
)
def test_moeaea_schema_errors(payload):
    with pytest.raises(SchemaError):
        moeaea.parse(payload)


def test_moeaea_fetch_sends_multipart(settings):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["ctype"] = request.headers["content-type"]
        seen["body"] = request.read()
        return httpx.Response(200, json=load_fixture("moeaea_init.json"))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await moeaea.fetch(client, settings, start="2000/01/01", end="2026/12/21")

    result = asyncio.run(run())
    assert seen["ctype"].startswith("multipart/form-data")
    assert b'name="start"' in seen["body"] and b"2000/01/01" in seen["body"]
    assert len(result.records) == 240


def test_fetch_retries_then_fails(settings):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(500, text="<html>error</html>")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await moeaea.fetch(client, settings)

    with pytest.raises(SourceError, match="HTTP 500"):
        asyncio.run(run())
    assert calls["n"] == 1 + settings.http_retries


def test_fetch_retry_recovers(settings):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectTimeout("boom")
        return httpx.Response(200, json=load_fixture("cpc_opendata.json"))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await cpc_opendata.fetch(client, settings)

    assert len(asyncio.run(run()).records) == 4
    assert calls["n"] == 2


def test_html_error_page_is_schema_error(settings):
    def handler(request):
        return httpx.Response(200, text="<html>maintenance</html>", headers={"content-type": "text/html"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await moeaea.fetch(client, settings)

    with pytest.raises(SchemaError, match="not JSON"):
        asyncio.run(run())


# ---- 中油 openData -------------------------------------------------------


def test_cpc_filters_products():
    records = cpc_opendata.parse(load_fixture("cpc_opendata.json"))
    got = {r.fuel: r.price for r in records}
    # 酒精汽油、95E3、海運柴油、燃料油都要被排除
    assert got == {"92": 31.2, "95": 32.7, "98": 34.7, "diesel": 29.9}
    assert {iso(r.effective_at) for r in records} == {"2026-12-21T00:00:00+08:00"}
    assert {r.source for r in records} == {"cpc_opendata"}


def test_cpc_trailing_spaces():
    got = {r.fuel: r.price for r in cpc_opendata.parse(load_fixture("cpc_opendata_spaces.json"))}
    assert got == {"92": 31.2, "95": 32.7, "98": 34.7, "diesel": 29.9}


def test_cpc_spec_example():
    payload = [{"型別名稱": "汽柴油零售", "產品名稱": "95無鉛汽油", "銷售對象": "一般自用客戶 ", "參考牌價_金額": 32.7000, "牌價生效日期": "1151214"}]
    (r,) = cpc_opendata.parse(payload)
    assert (r.fuel, r.price, iso(r.effective_at)) == ("95", 32.7, "2026-12-14T00:00:00+08:00")


@pytest.mark.parametrize(
    "payload",
    [
        {},
        [],
        [{"型別名稱": "燃料油", "產品名稱": "低硫燃料油", "參考牌價_金額": 25265.0, "牌價生效日期": "1151206"}],
        [{"型別名稱": "汽柴油零售", "產品名稱": "95無鉛汽油", "參考牌價_金額": None, "牌價生效日期": "1151214"}],
        [{"型別名稱": "汽柴油零售", "產品名稱": "95無鉛汽油", "參考牌價_金額": 32.7, "牌價生效日期": "2026-12-14"}],
        [{"型別名稱": "汽柴油零售", "產品名稱": "95無鉛汽油", "參考牌價_金額": 32700, "牌價生效日期": "1151214"}],
    ],
)
def test_cpc_schema_errors(payload):
    with pytest.raises(SchemaError):
        cpc_opendata.parse(payload)


# ---- 好市多 --------------------------------------------------------------

OBS = datetime(2026, 12, 18, 1, 0, tzinfo=TPE)


@pytest.mark.parametrize("raw, expected", [("$30.1", 30.1), ("$ 28.6", 28.6), (" 31.6 ", 31.6), ("$1,030.5", 1030.5)])
def test_costco_price_string(raw, expected):
    assert costco.parse_price(raw) == expected


@pytest.mark.parametrize("raw", ["", "$", "NT$30", "30.1元", None, 30.1])
def test_costco_price_invalid(raw):
    with pytest.raises(SchemaError):
        costco.parse_price(raw)


def test_costco_stores_only_with_gas():
    result = costco.parse_stores(load_fixture("costco_stores.json"), OBS)
    assert sorted(s.station_id for s in result.stations) == ["Chungli", "North_Taichung", "Xinzhuang"]
    got = by_key(result.records)
    obs = iso(OBS)
    assert got[("costco", "Chungli", "95", obs)] == 30.1
    assert got[("costco", "Chungli", "98", obs)] == 31.6
    assert got[("costco", "Chungli", "diesel", obs)] == 28.6
    assert ("costco", "Xinzhuang", "diesel", obs) not in got
    chungli = next(s for s in result.stations if s.station_id == "Chungli")
    assert chungli.name == "桃園中壢店" and chungli.lat and chungli.lng
    assert set(chungli.fuels) == {"95", "98", "diesel"}


def test_costco_unknown_gas_type_skipped():
    result = costco.parse_stores(load_fixture("costco_stores_changed.json"), OBS)
    chungli = by_key(r for r in result.records if r.station_id == "Chungli")
    assert len(chungli) == 3  # LPG 被跳過
    assert sorted(s.station_id for s in result.stations) == ["Chungli"]


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"stores": []},
        {"stores": [{"name": "A", "gasTypes": []}]},  # 全部都沒有加油站 → 視為格式異常
        {"stores": [{"name": "A", "gasTypes": [{"name": "95", "price": "abc"}]}]},
        {"stores": [{"gasTypes": [{"name": "95", "price": "$30"}]}]},
    ],
)
def test_costco_schema_errors(payload):
    with pytest.raises(SchemaError):
        costco.parse_stores(payload, OBS)


def test_costco_hours_12h_to_24h():
    hours = costco.parse_hours(load_fixture("costco_store_chungli.json"))
    assert len(hours["weekly"]) == 7
    sunday = hours["weekly"][0]
    # 上游 hour=11 但 formattedHour 是「下午 11:00」，必須轉成 23:00
    assert sunday == {"weekDay": "星期日", "closed": False, "open": "07:00", "close": "23:00"}
    assert hours["special"] == []


def test_costco_hours_edge_cases():
    payload = {"gasStationHours": {"weekDayOpeningList": [
        {"weekDay": "星期一", "closed": False, "openingTime": {"formattedHour": "上午 12:30", "hour": 12, "minute": 30},
         "closingTime": {"formattedHour": "下午 12:00", "hour": 12, "minute": 0}},
        {"weekDay": "星期二", "closed": True},
    ], "specialDayOpeningList": [{"date": "2027-01-28", "name": "除夕", "closed": True}]}}
    hours = costco.parse_hours(payload)
    assert hours["weekly"][0]["open"] == "00:30" and hours["weekly"][0]["close"] == "12:00"
    assert hours["weekly"][1] == {"weekDay": "星期二", "closed": True, "open": None, "close": None}
    assert hours["special"] == [{"date": "2027-01-28", "name": "除夕", "closed": True, "open": None, "close": None}]
    assert costco.parse_hours({"name": "x"}) is None


def test_costco_fetch_hours_failure_does_not_fail_prices(settings):
    def handler(request: httpx.Request):
        if request.url.path == "/stores":
            assert request.headers["accept"] == "application/json"
            return httpx.Response(200, json=load_fixture("costco_stores.json"))
        if request.url.path == "/stores/Chungli":
            return httpx.Response(200, json=load_fixture("costco_store_chungli.json"))
        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await costco.fetch(client, settings, OBS)

    result = asyncio.run(run())
    assert len(result.records) == 7
    assert list(result.hours) == ["Chungli"]
