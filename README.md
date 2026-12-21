# fuel-relay

台灣油價中轉服務。定時抓取經濟部能源署（台灣中油、台塑石化）、台灣中油開放資料、好市多官網的油價，
正規化後存進 SQLite，再以單一 HTTPS API 提供給 App。

- 一個來源失敗不影響其他來源；API 回傳最後一次成功的資料，並以 `ok` / `stale` 標示來源狀態。
- 上游 URL、抓取間隔等設定都在 `.env`，上游改版時通常只需改設定。
- 完整 API 規格見 [`openapi.json`](openapi.json)，服務啟動後也可開 `/docs`。

## API

| 端點 | 說明 |
|---|---|
| `GET /v1/prices` | 目前油價總覽（含下一期價格、漲跌、好市多各站與中油價差）。支援 `ETag` / `If-None-Match` |
| `GET /v1/prices/at?supplier=cpc&fuel=95&time=...` | 某時間點的有效價格 |
| `GET /v1/prices/history?supplier=fpcc&fuel=diesel&from=...&to=...` | 價格歷史 |
| `GET /v1/stations` | 好市多加油站清單（座標、營業時間、是否營運中） |
| `GET /healthz` | 服務與各來源狀態 |

- 供油商：`cpc`（台灣中油）、`fpcc`（台塑石化）、`costco`（好市多，需帶 `station_id`）。
- 油品：`92`、`95`、`98`、`diesel`；單位：元/公升；時間：ISO 8601（+08:00）。
- 每個 IP 每分鐘 60 次，超過回 429。

另外提供靜態網頁（不列入 OpenAPI，GET / HEAD 不受限流）：

- `/vehiclelog/privacy/`：愛車日誌 VehicleLog 的隱私權政策，內容在 `app/pages/vehiclelog_privacy.html`。無尾斜線會 301 導向此網址。

## 開發

需要 Python 3.12。

```bash
python3.12 -m venv .venv            # 或 uv venv -p 3.12 .venv
.venv/bin/pip install -r requirements-dev.txt
cp .env.example .env

.venv/bin/pytest                                     # 單元測試（不連網）
.venv/bin/python scripts/live_check.py               # 實際呼叫上游，印出解析結果
.venv/bin/uvicorn app.main:app --port 8000 --workers 1
```

修改 API 後請執行 `.venv/bin/python scripts/export_openapi.py` 更新 `openapi.json`（測試會檢查）。

## 部署

以 Docker Compose 執行 fuel-relay 與 Caddy（自動申請 HTTPS 憑證）：

```bash
cp .env.example .env    # 設定 FUEL_DOMAIN 等
docker compose up -d --build
```

- 需要對外開放 TCP 80、443，且網域的 DNS 已指向主機。
- `ACME_EMAIL` 建議填自己的信箱，用於 Let's Encrypt 帳號與到期通知；留空也能啟動。
- 本機測試可用 `FUEL_DOMAIN=localhost HTTP_PORT=8080 HTTPS_PORT=8443`，Caddy 會改用內部憑證。
- uvicorn 必須只跑 1 個 worker（排程在 app 內執行）。
- 記憶體上限：fuel-relay 160 MB、Caddy 64 MB；實測常駐約 50 MB + 25 MB。
- 首次啟動時資料庫為空，會自動從能源署回填歷史資料。

## 維護

- 狀態：`/healthz` 可看到每個來源最後成功時間、錯誤訊息與連續失敗次數。
- 監控：在 [healthchecks.io](https://healthchecks.io) 為三個來源各建一個 check，把 ping URL 填進
  `HEALTHCHECK_PING_URL_MOEAEA`、`HEALTHCHECK_PING_URL_CPC_OPENDATA`、`HEALTHCHECK_PING_URL_COSTCO`。
  抓取成功時 ping `<URL>`，失敗時 POST `<URL>/fail`（附錯誤摘要）會立即告警。
  建議的 Period / Grace：能源署與中油 6 小時 / 1 小時，好市多 30 分鐘 / 30 分鐘。
- Log：`docker compose logs -f fuel-relay`。
- 上游失效：先用 `scripts/live_check.py` 確認；URL 變更改 `.env`，格式變更再修 parser 並補測試。
- 備份（WAL 模式請用 SQLite backup API，不要直接複製檔案）：
  ```bash
  docker compose exec fuel-relay python -c "import sqlite3; sqlite3.connect('/data/fuel.db').backup(sqlite3.connect('/data/backup.db'))"
  docker compose cp fuel-relay:/data/backup.db ./fuel-backup.db
  ```

## 注意事項

- 能源署與好市多的介面不是公開文件化的 API，可能隨網站改版失效。本服務只做低頻率讀取。
- 價格僅供參考，實際以各加油站公告為準；好市多加油站僅限會員使用。
- 中油資料依[政府資料開放授權條款](https://data.gov.tw/license)使用。
