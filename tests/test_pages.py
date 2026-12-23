from __future__ import annotations

import dataclasses

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app

from .test_api import Upstream

PRIVACY = "/vehiclelog/privacy/"
EMAIL = "bluehome.wu@gmail.com"


@pytest.fixture
def page_env(settings):
    upstream = Upstream()
    app = create_app(settings, transport=httpx.MockTransport(upstream))
    with TestClient(app) as client:
        yield app, client, upstream


def test_privacy_get(page_env):
    _, client, upstream = page_env
    r = client.get(PRIVACY)
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/html; charset=utf-8"
    html = r.content.decode("utf-8")
    assert "<title>隱私權政策 | VehicleLog Privacy Policy</title>" in html
    assert "<h1>隱私權政策</h1>" in html and "<h1>Privacy policy</h1>" in html
    assert 'id="zh-Hant"' in html and 'id="en"' in html
    assert 'href="#zh-Hant"' in html and 'href="#en"' in html
    assert f'href="mailto:{EMAIL}"' in html
    assert "2026 年 12 月 23 日" in html and "December 23, 2026" in html
    assert "<h2>支持者方案會保存哪些資料？</h2>" in html
    assert "<h2>What do supporter plans store?</h2>" in html
    assert "「更新於」" in html and "「首次觀測於」" in html
    assert "“Updated”" in html and "“First seen”" in html
    assert "https://developers.google.com/ml-kit/android-data-disclosure" in html
    assert "https://policies.google.com/privacy" in html
    # 不得帶入外部資源或腳本
    assert "<script" not in html.lower()
    assert "<link rel=\"stylesheet\"" not in html and "@import" not in html
    assert upstream.calls == []


def test_privacy_head(page_env):
    _, client, upstream = page_env
    get = client.get(PRIVACY)
    r = client.head(PRIVACY)
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/html; charset=utf-8"
    assert r.headers["content-length"] == str(len(get.content))
    assert r.content == b""
    assert upstream.calls == []


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_privacy_without_trailing_slash_redirects_once(page_env, method):
    _, client, _ = page_env
    r = client.request(method, "/vehiclelog/privacy", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"] == PRIVACY
    final = client.request(method, "/vehiclelog/privacy")
    assert final.status_code == 200 and len(final.history) == 1


def test_privacy_other_methods_not_allowed(page_env):
    _, client, _ = page_env
    assert client.post(PRIVACY).status_code == 405


def test_privacy_not_in_openapi(page_env):
    _, client, _ = page_env
    paths = client.get("/openapi.json").json()["paths"]
    assert not any(p.startswith("/vehiclelog") for p in paths)
    assert client.get("/").status_code == 404  # 不改首頁


def test_privacy_readable_when_api_rate_limited(settings):
    app = create_app(dataclasses.replace(settings, rate_limit_per_minute=2), transport=httpx.MockTransport(Upstream()))
    with TestClient(app) as client:
        assert [client.get("/v1/stations").status_code for _ in range(3)] == [200, 200, 429]
        # API 已被限流，政策頁仍可讀，而且讀政策頁不消耗 API 額度
        for _ in range(5):
            assert client.get(PRIVACY).status_code == 200
            assert client.head(PRIVACY).status_code == 200
            assert client.get("/vehiclelog/privacy", follow_redirects=False).status_code == 301
        assert client.get("/v1/stations").status_code == 429
        # 豁免只限精確路徑的 GET / HEAD
        assert client.post(PRIVACY).status_code == 429
        assert client.get("/vehiclelog/privacy/x").status_code == 429
        assert client.get("/vehiclelog/").status_code == 429
