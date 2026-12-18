# 部署說明

## 準備

安裝 Docker Engine 與 Docker Compose，從乾淨版本取得程式碼。
將 `.env.example` 複製為 `.env`，填寫真正的部署設定；`.env` 不得提交或放進映像。

必要設定：

| 變數 | 用途 |
| --- | --- |
| `POSTGRES_PASSWORD` | PostgreSQL 密碼 |
| `CAD_ADMIN_EMAIL` | 首次建立的管理員帳號 |
| `CAD_ADMIN_PASSWORD` | 首次建立的管理員密碼 |
| `CAD_CREDENTIAL_ENCRYPTION_KEY` | Fernet 金鑰，需穩定保存及備份 |
| `CAD_COMPANY_EMAIL_DOMAINS` | 允許的公司 Email 網域 |
| `CAD_CORS_ORIGINS` | 實際前端來源 |
| `CAD_COOKIE_SECURE` | HTTPS 部署設定為 `1` |

Fernet 金鑰可在已安裝 cryptography 的環境中產生：

```sh
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

## 私有資料掛載

| 主機位置／Volume | 容器位置 | 內容 |
| --- | --- | --- |
| `./models` | `/data/models` | 私有上傳模型 |
| `./auto_2d_drawing/output` | `/data/output` | 產圖、標註與系統狀態 |
| `./auto_2d_drawing/templates` | `/data/templates` | 通用繪圖預設與受控自訂設定 |
| `./auto_2d_drawing/tolerance/data` | `/data/tolerance` | 舊版公差案例庫（封存引擎相容用） |
| `CAD_COMPANY_DATA_DIR` | `/data/company-reference` | 唯讀公司參考 DXF 原圖目錄 |
| `CAD_V3_HISTORICAL_DIR` | `/data/v3-historical` | V3 AAG 唯讀公司歷史圖庫（`v3_historical_tolerances.db`） |
| `forcecon_v3_memory` | `/data/v3-memory` | V3 AAG 個人／客戶持續學習記憶庫（`v3_personal_memory.db`） |
| `forcecon_postgres_data` | PostgreSQL data directory | 帳號、稽核紀錄與系統併發設定 |

程式碼不附任何公司 STEP 模型或公差資料庫。部署至公司伺服器時，請由內部安全管道將 `v3_historical_tolerances.db` 放入 `CAD_V3_HISTORICAL_DIR` 對應目錄；若需使用「原圖預覽」溯源功能，請同時掛載唯讀公司 DXF 目錄。
請勿把模型、資料庫備份、簡報檔或真實資料放進 Docker build context 或 Git。

## 啟動與檢查（Linux 伺服器）

### 方式 A：一鍵部署腳本（建議，自動偵測 GPU 與產生 `.env` 金鑰）

```bash
chmod +x tools/deploy_linux.sh
./tools/deploy_linux.sh
```

### 方式 B：手動 Docker Compose 啟動

```bash
# 一般 Linux CPU 伺服器（CAD 繪圖引擎預設不依賴 GPU）
docker compose up -d --build

# 若 Linux 主機配有 NVIDIA GPU 且已安裝 NVIDIA Container Toolkit（啟用儀表板 GPU 監測）
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build

docker compose ps
docker compose logs --tail=100 backend
```

### 內網離線伺服器交付（無外網環境）

在可連網的建置機先建置並匯出映像，再搬運至業主內網 Linux 伺服器載入：

```bash
# 建置機
docker compose build
docker save -o forcecon-step-to-2d.tar forcecon-step-to-2d-backend:latest postgres:17-bookworm

# 業主內網 Linux 伺服器
docker load -i forcecon-step-to-2d.tar
docker compose up -d --no-build
```

## Linux 資源監測（CPU / RAM / GPU）說明

- **CPU 與記憶體**：後端原生支援 Linux `/proc/stat`、`/proc/meminfo`、`/proc/loadavg` 與 **Docker cgroup v2／v1 限額**（若 IT 對容器設定記憶體／CPU 上限，`/admin/system` 儀表板與壓測安全紅線會自動以容器實際上限為準）。
- **GPU**：
  - 配有 NVIDIA GPU 時，搭配 `docker-compose.gpu.yml` 會自動透傳 `nvidia-smi`，於 `/admin/system` 顯示 GPU 使用率、VRAM 與溫度。
  - 配有 AMD／Intel Linux GPU 且掛載 `/sys/class/drm` 時，自動以 DRM sysfs 讀取使用率、VRAM 與溫度。
  - 若為純 CPU 伺服器，系統會正常以 CPU 運作並清楚標示純 CPU 模式，不影響任何出圖或公差推薦功能。
- **跨平台原圖溯源**：`v3_historical_tolerances.db` 內建置於 Windows 的原始路徑在 Linux 容器內會自動依檔名對應至 `/data/company-reference`（`CAD_COMPANY_DATA_DIR`）掛載目錄，免轉檔即可預覽原圖。

健康檢查：`GET /api/health`。管理與監控入口：`/admin/system`、`/admin/stress-test`。
全新環境會建立資料表與設定的管理員帳號；不會匯入原主機的使用者、模型或案例內容。

## 維運

- 以受控方式備份 PostgreSQL、模型、輸出、公差案例與加密金鑰。
- 不要任意更換 `CAD_CREDENTIAL_ENCRYPTION_KEY`，否則既有加密資料可能無法解密。
- Docker 程序重啟使用 `docker compose restart backend`；本機 Windows 模式使用外部 supervisor。
- 對外部署使用 HTTPS，明確設定反向代理信任來源；不要信任任意來源的轉送 IP 標頭。
- 更新前先確認沒有執行中的 CAD 工作，依工作負載規劃維護時間。
- 容量測試結論需以部署主機與實際模型重新驗證。

## 發布檢查

```sh
python tools/check_release_content.py --tree HEAD
python tools/generate_system_api_graph.py --check
```

發布檢查會拒絕模型、圖面、資料庫、私有資料目錄與開發進度紀錄。
已提交過的敏感資料不會因刪除目前檔案而自動從舊提交、其他分支或遠端快取消失。
