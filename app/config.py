"""設定：全部來自環境變數，或專案根目錄的 `.env`（環境變數優先）。

上游 URL 都放在這裡，不寫死在 fetcher 裡；上游改版時只要改 `.env` 就能修好。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path

DEFAULTS: dict[str, str] = {
    # 上游
    "MOEAEA_URL": "https://www2.moeaea.gov.tw/oil111/Gasoline/RetailPrice/load",
    "MOEAEA_BACKFILL_START": "2000/01/01",
    "CPC_OPENDATA_URL": "https://vipmbr.cpc.com.tw/opendata/mainprodlistprice",
    "COSTCO_STORES_URL": (
        "https://www.costco.com.tw/rest/v2/taiwan/stores"
        "?fields=stores(name,displayName,gasTypes,geoPoint,warehouseCode)&pageSize=50&lang=zh_TW"
    ),
    # {name} 會被替換成賣場 name
    "COSTCO_STORE_URL": "https://www.costco.com.tw/rest/v2/taiwan/stores/{name}?fields=FULL&lang=zh_TW",
    # HTTP
    "HTTP_TIMEOUT": "10",
    "HTTP_RETRIES": "3",
    "HTTP_BACKOFF_BASE": "1.0",
    "USER_AGENT": "fuel-relay/1.0 (+https://edwardwu23.com)",
    # 儲存
    "DB_PATH": "data/fuel.db",
    # 排程（秒）
    "SCHEDULER_ENABLED": "1",
    "MOEAEA_INTERVAL": "21600",
    "CPC_OPENDATA_INTERVAL": "21600",
    "COSTCO_INTERVAL": "1800",
    "ADJUST_WINDOW_INTERVAL": "900",
    "COSTCO_HOURS_INTERVAL": "86400",
    "STALE_FACTOR": "3",
    # 各來源各自的 healthchecks.io ping URL：成功 GET <URL>，失敗 POST <URL>/fail。留空不 ping
    "HEALTHCHECK_PING_URL_MOEAEA": "",
    "HEALTHCHECK_PING_URL_CPC_OPENDATA": "",
    "HEALTHCHECK_PING_URL_COSTCO": "",
    # API
    "RATE_LIMIT_PER_MINUTE": "60",
    "LOG_LEVEL": "INFO",
}


@dataclass(frozen=True)
class Settings:
    moeaea_url: str
    moeaea_backfill_start: str
    cpc_opendata_url: str
    costco_stores_url: str
    costco_store_url: str
    http_timeout: float
    http_retries: int
    http_backoff_base: float
    user_agent: str
    db_path: str
    scheduler_enabled: bool
    moeaea_interval: int
    cpc_opendata_interval: int
    costco_interval: int
    adjust_window_interval: int
    costco_hours_interval: int
    stale_factor: float
    healthcheck_ping_url_moeaea: str
    healthcheck_ping_url_cpc_opendata: str
    healthcheck_ping_url_costco: str
    rate_limit_per_minute: int
    log_level: str

    def interval_for(self, source: str) -> int:
        """各來源「平常」的抓取間隔，用來判斷 stale。"""
        return {
            "moeaea": self.moeaea_interval,
            "cpc_opendata": self.cpc_opendata_interval,
            "costco": self.costco_interval,
        }[source]


    def ping_url_for(self, source: str) -> str:
        """該來源的 healthcheck ping URL（視同機密，不要寫進 log 或 API 回應）。"""
        return getattr(self, f"healthcheck_ping_url_{source}", "")


# 已移除、但舊的 .env 可能還留著的設定
DEPRECATED_KEYS = ("HEALTHCHECK_PING_URL",)


def _read_dotenv(path: Path) -> dict[str, str]:
    """極簡 .env 解析：KEY=VALUE，忽略空行與 # 註解，可用單/雙引號包住值。"""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _to_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def load_settings(env: dict[str, str] | None = None, dotenv: Path | None = None, **overrides) -> Settings:
    """依序合併：預設值 < .env < 環境變數 < overrides（測試用，key 為欄位名稱）。"""
    merged = dict(DEFAULTS)
    if dotenv is None:
        dotenv = Path(__file__).resolve().parent.parent / ".env"
    merged.update({k: v for k, v in _read_dotenv(dotenv).items() if k in DEFAULTS})
    source_env = os.environ if env is None else env
    merged.update({k: v for k, v in source_env.items() if k in DEFAULTS})

    kwargs = {}
    for f in fields(Settings):
        raw = merged[f.name.upper()]
        if f.type == "bool":
            kwargs[f.name] = _to_bool(raw)
        elif f.type == "int":
            kwargs[f.name] = int(raw)
        elif f.type == "float":
            kwargs[f.name] = float(raw)
        else:
            kwargs[f.name] = raw
    kwargs.update(overrides)
    return Settings(**kwargs)
