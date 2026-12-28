# DrawBridge 系統開發與維運交接手冊（Team Handover Guide）

> **交接基準日期**：2026-12-28  
> **GitHub 儲存庫**：`https://github.com/kk98033/step-to-2d-generator`（主分支 `main`）  
> **目前線上正式版本（VM108）**：DrawBridge **V5.9.2**（引擎 `5.9.2` / `e44eaee`）＋ BOM 微服務（`4ee45a8` 已同步進 `bom_service_app/`）  
> **線上服務入口**：公司 VM108 正式主機（Port `:8000`，支援 Tailscale 與公司內網 LAN 存取，實際 IP／SSH 金鑰請向管理員或專案負責人領取）

---

## 1. 系統總覽與雙服務架構

DrawBridge 是專為力致（Forcecon）機械與散熱工程師設計的 **STEP 3D → 2D 自動工程圖生成、智慧公差／球標推薦、3D 版本差異比對與 BOM 對帳系統**，由兩個獨立本地服務組成：

| 服務 | 埠號 | 程式碼路徑 | 職責 |
|---|---|---|---|
| **DrawBridge 主系統** | `:8000`（本機 `:8004`） | `web_app/backend/` ＋ `web_app/frontend/` ＋ `drawing_v3_aag/` | 登入／權限、STEP 解析、V3/V5.9 AAG 智慧出圖引擎、歷史圖庫檢索與個人記憶、3D 高精度版本比對、管理中心與 24/7 監控 |
| **Backend Supervisor** | `127.0.0.1:8765` | `tools/backend_supervisor.py` | 監護主站 uvicorn，支援管理員遠端重啟與異常閃退秒級自動拉起 |
| **BOM 輔助微服務** | `127.0.0.1:8010`（由主站 `/bom/` 反向代理） | `bom_service_app/`（VM108 運行於 `~/drawbridge-bom/`） | 歷史 BOM 查詢、力致官方 BOM 準則檢核（`bom_rules.py`）、黃底設變比對、與 3D 組合件對帳 |

### 核心設計原則（維護鐵律，請所有接手組員嚴守）
1. **舊版標註引擎零改動**：嚴禁修改 `auto_2d_drawing/dimension_engine.py` 與 `extractors/` 內任何舊版邏輯；所有新標註／繪圖功能皆在 `drawing_v3_aag/` 進行。
2. **禁止寫死 3D 座標或特定料號規則**：所有幾何定位、視角對齊與包絡計算必須透過 OpenCASCADE `Bnd_Box`／主軸動態計算，且提交前必須通過 `python tools/check_generality_invariants.py`。
3. **工業級深色 CAD UI 規範**：前端維持深色純色風格（`#101010`, `#171717`, `#262626`, `#2563eb`），**嚴禁使用裝飾性 Emoji**（一律使用 `lucide-react` 向量圖示）與 **`linear-gradient` 彩色漸層**。
4. **品質閘門契約相容**：`drawing_v3_aag/engine/quality_audit.py` 維持 canonical **`14` 道品質閘門**（`gates_total == 14`），新增健檢項目以附加欄位＋連動既有閘門（如 `scale_bbox_sanity_ok` 連動 `gate_08`）實作，避免破壞既有資料庫與測試契約。

---

## 2. 程式碼目錄地圖（接手快速定位）

### 2.1 2D 工程圖引擎（`drawing_v3_aag/`）
- `drawing_v3_aag/__init__.py`：`ENGINE_VERSION`（目前 `"5.9.2"`；升版後前端會自動略過舊版快取強制重算）。
- `drawing_v3_aag/engine/brep_aag.py`：OpenCASCADE B-Rep 屬性鄰接圖（AAG）解析與特徵辨識。
- `drawing_v3_aag/engine/v3_main.py`：核心服務 `V3EngineService`（分析快取、公司／個人歷史圖庫檢索、`map_company_drawing_rules` 規則對映、`render_and_optionally_archive`）。
- `drawing_v3_aag/engine/v3_renderer.py`：多視圖投影（`V3ViewProjector`）、**三層 HLR 數值防爆守衛**（`_compute_robust_shape_bbox_3d` / `_filter_hlr_edges_by_3d_bbox` / `_enforce_projected_views_3d_envelope`）、排版比例尺計算、DXF/SVG/PNG/PDF 產出。
- `drawing_v3_aag/engine/v3_renderer_overlays.py`：力致雙軌球標（黃色 CPK `<01>` ＋ 紅色 FAI `(01)`）、BOM 零件球標、表面塗漆／導熱區、以及 **UX-3 互動標註熱區與 2D 可點選邊緣（`_build_dimension_hotspots_paper`、`_build_interactive_2d_edges_paper`）**。
- `drawing_v3_aag/engine/special_views_v5.py` / `stepped_section_renderer.py` / `view_alignment.py`：輔助視圖、等角 ISO、階梯剖面與 3D-to-2D 視角自動對齊（均已接入 3D 包絡框防爆守衛）。
- `drawing_v3_aag/engine/quality_audit.py`：14 道確定性品質閘門＋`scale_bbox_sanity_ok`＋`hlr_outliers_dropped`。
- `drawing_v3_aag/engine/model_diff_v2.py`：新舊版本 3D 模型比對引擎（支援 `0.005 mm` 精密／`0.05 mm` 標準門檻、自動對齊質心與 3–4 位小數輸出）。
- `drawing_v3_aag/engine/personalization_store.py`：工程師個人／客戶圖庫快照、公差記憶與出圖歷史紀錄 SQLite 層。

### 2.2 Web 後端（`web_app/backend/`）
- `server.py`：FastAPI 主入口、STEP 上傳與重新解析（`_run_isolated_batch_generate` 獨立子行程隔離）、3D 版本比對非同步佇列、24/7 背景監控採樣執行緒（`system-metrics-sampler`）、`/api/admin/monitoring/history`、`/bom/` 反向代理。
- `v3_aag_api.py` & `v3_isolated_worker.py`：V3 分析／比對／出圖獨立子行程派工與崩潰隔離、動態併發上限控制、Watchdog 逾時自動釋放、隔離重跑（`submit_v3_replay_job`）、端對端遙測紀錄。
- `identity_store.py` & `account_api.py`：帳號／角色 RBAC、公司 Email 網域、回收桶、`system_metrics_snapshots` 監控快照表、以及 **可調式監控與稽核 Log 自動清理政策**（`GET/PUT /api/admin/settings/log-retention`、`POST .../cleanup`）。
- `db_backup_manager.py` & `tools/backup_drawbridge_dbs.py`：SQLite Online Backup API 原子熱備份（每小時／每日／DR 異地硬碟）與 Cron 同步。

### 2.3 Web 前端（`web_app/frontend/src/`）
- `App.tsx`：主工作區、左側零件樹、全站頂部斷線／重連／維護狀態橫幅、上傳與背景任務狀態追蹤。
- `V3AagWorkbenchPanel.tsx`：智慧出圖主工作台、3 層特徵清單、自由點面量測、2D 互動預覽（UX-3 Phase 1 原地編輯＋單項智慧公差推薦已上線；Phase 2 選線新增標註由 `ENABLE_2D_EDGE_PICK = false` 控制，詳見專屬規格書）。
- `V3Viewport3D.tsx`：Three.js 3D 檢視器、雙向高亮與自由點面量測。
- `ModelDiffWorkbench.tsx`：新舊版本 3D 差異比對工作台。
- `SystemStatus.tsx` & `v3AagApi.ts`：心跳偵測（含瀏覽器 `offline`/`online` 監聽）、輪詢短暫斷線自動重試（最多 12 次）與伺服器重啟友善中文提示。
- `AdminCenter.tsx` / `AdminWorkforceDashboard.tsx` / `AdminAccountPage.tsx` / `AdminOperationReplayPage.tsx` / `AdminSystemPage.tsx` / `AdminStressTestPage.tsx`：管理中心、24/7 長期監控與歷史高峰圖表、系統設定（容量／備份／Log 清理）、CAD Log 重現檢視與壓測中心。

### 2.4 BOM 輔助服務（`bom_service_app/`）
- `app.py` / `bom_parse.py` / `bom_rules.py` / `bom_service.py` / `rebuild_library.py` / `index.html`：已於 `4ee45a8` 完整與 VM108 線上最新版對齊。

---

## 3. 本機開發環境與標準驗證指令

### 3.1 啟動本機開發站（Windows PowerShell 5.1）
1. **Python 環境**：使用預建之 OpenCASCADE Conda 環境（內含 `pythonocc-core`、`ezdxf`、`fastapi`、`sqlalchemy`、`pytest`）：
   - 路徑範例：`..\step-to-2d-generator\pyoccenv\python.exe`（或依 `environment.yml` 建立新 Conda 環境）。
2. **啟動本機後端（Port 8004）**：
   ```powershell
   $env:CAD_REFERENCE_DXF_DIRS = "<公司DXF原圖路徑1>;<公司DXF原圖路徑2>"
   $env:BOM_SERVICE_URL = "http://127.0.0.1:8010"
   & ".\tools\start_v4_lab.ps1" -Port 8004
   ```
3. **啟動本機 BOM 服務（選配，Port 8010）**：
   ```powershell
   & ".\tools\start_bom_lab.ps1" -DrawbridgePort 8004
   ```
4. **建置前端靜態檔**（修改 `web_app/frontend/src/` 後必跑）：
   ```powershell
   Set-Location ".\web_app\frontend"
   npm install   # 首次建置
   npm run build # 必須 0 TypeScript / Vite 錯誤
   ```

### 3.2 提交前必跑測試與防呆檢核（GitHub Actions CI 同款）
```powershell
$py = "..\step-to-2d-generator\pyoccenv\python.exe"

# 1. 核心後端＋引擎回歸測試（注意：test_account_api_v2.py 必須列在第一位以正確綁定測試 DB 環境變數）
& $py -m pytest -q `
  tests/test_account_api_v2.py `
  tests/test_v592_production_hotfixes.py `
  tests/test_admin_monitoring_history.py `
  tests/test_v59_telemetry_log.py `
  tests/test_model_diff_v2.py `
  tests/test_api_graph_generator.py `
  tests/test_job_concurrency_controls.py `
  drawing_v3_aag/tests/test_v4_phase_g4.py `
  drawing_v3_aag/tests/test_v5_m6_audit14.py

# 2. 若有增減前後端 API 路由，務必先重新生成 API Graph
& $py tools/generate_system_api_graph.py

# 3. CI 三大防呆檢核（全部必須回傳 0）
& $py tools/generate_system_api_graph.py --check
& $py tools/check_generality_invariants.py
& $py tools/check_release_content.py

# 4. 舊版引擎保護確認（輸出必須為空）
git diff --stat -- auto_2d_drawing/dimension_engine.py extractors/ auto_2d_drawing/extractors/
```

---

## 4. VM108 線上主機拓撲與安全部署／秒級回退 SOP

### 4.1 VM108 關鍵路徑（SSH Host 別名 `DrawBridge`，帳號由管理員配發）
- **主系統程式碼版本庫**：`/data/drawbridge/builds/<short-hash>-<tag>/`（每個版本獨立目錄，不覆蓋舊版）。
- **目前生效連結**：`~/drawbridge-build/current -> /data/drawbridge/builds/e44eaee-v592`。
- **持久化資料（嚴禁刪除，升級時完全不動）**：
  - `/data/drawbridge/db/identity.db`（帳號、稽核、24/7 監控快照）
  - `/data/drawbridge/db/v3_personal_memory.db`（工程師個人／客戶圖庫快照與公差記憶）
  - `/data/drawbridge/v3_historical/`（`v5_historical_tolerances.db` ＋ 5,125 份公司原圖 DXF）
  - `/data/drawbridge/models/` 與 `/data/drawbridge/output/`（已上傳模型與出圖成品）
  - `/data/drawbridge/bom_library/` 與 `/data/drawbridge/bom_uploads/`（BOM 原檔與索引）
  - `/data/drawbridge/backups/auto_db/` ＋ `~/drawbridge-db-dr-backups/`（每小時／每日／異地備份）
- **環境變數與啟動腳本**：`~/drawbridge-data/runtime.env`、`/data/drawbridge/start_all.sh`。
- **BOM 服務**：`~/drawbridge-bom/`（由 `~/drawbridge-bom/ctl.sh start|stop|restart|status` 管理；若組員更新線上 BOM，**務必同步回 GitHub `bom_service_app/`**）。

### 4.2 標準上線流程（建議於下班後無人時段執行）
1. **確認無人運算**：SSH 進 VM108 確認無進行中 CAD 子行程：
   ```bash
   ps -eo pid,cmd | grep -E "v3_isolated|model_reanalysis|annotation_worker" | grep -v grep | wc -l
   ```
2. **本機打包並上傳**：
   ```powershell
   git archive --format=tar.gz -o source_<hash>.tar.gz HEAD
   tar -czf frontend_dist_<hash>.tar.gz -C web_app/frontend/dist .
   scp source_<hash>.tar.gz frontend_dist_<hash>.tar.gz DrawBridge:/data/drawbridge/builds/
   ```
3. **VM108 解壓、切換連結並重啟**（斷線窗口 < 2 秒）：
   ```bash
   mkdir -p /data/drawbridge/builds/<hash>-<tag>/web_app/frontend/dist
   tar -xzf /data/drawbridge/builds/source_<hash>.tar.gz -C /data/drawbridge/builds/<hash>-<tag>
   tar -xzf /data/drawbridge/builds/frontend_dist_<hash>.tar.gz -C /data/drawbridge/builds/<hash>-<tag>/web_app/frontend/dist
   ln -sfn /data/drawbridge/builds/<hash>-<tag> ~/drawbridge-build/current
   /data/drawbridge/start_all.sh
   curl -fsS http://127.0.0.1:8000/api/health
   ```
4. **緊急秒級回退（Rollback）**：若新版本發現異常，只需將軟連結切回前一穩定版並重啟：
   ```bash
   ln -sfn /data/drawbridge/builds/e44eaee-v592 ~/drawbridge-build/current
   /data/drawbridge/start_all.sh
   ```

---

## 5. 目前開發進度與接手優先順序建議

| 優先級 | 項目 | 狀態／說明 |
|---|---|---|
| **P1（推薦接手主線）** | **手動標註 UX 進階打磨（UX-3 Phase 2：2D 選線新增標註）** | 前後端底層皆已推送至 `origin/main`（由 `ENABLE_2D_EDGE_PICK = false` 暫隱），詳細缺口分析與分步開發計畫見 [UX3_PHASE2_2D_DIRECT_PICKING_SPEC.md](./UX3_PHASE2_2D_DIRECT_PICKING_SPEC.md) |
| **P1（線上回饋精修）** | **`PROD-1` 高密度散熱模組細節** | 修補薄型 `TOP VIEW` 跨視圖錨點超框（如 `M26275` 的 `195.88`）、凹型模組塗漆斜線裁切與 `28.4500` 多餘尾零 |
| **P2（效能優化）** | **`PROD-2` 超大複雜總成出圖提速** | 調降高面數總成自動切換 `HLRBRep_PolyAlgo` 門檻，改善 `P95 = 301s` 與避免極端總成撞 420 秒上限 |
| **P2（正式化部署）** | **Docker 雙容器封裝 ＋ 容器內建 `ODAFileConverter`** | 保留 `/data/drawbridge` bind-mount 零重建，並讓公司 `.dwg` 原圖投稿自動轉檔入庫 |
| **暫緩（目前不急）** | **高併發共用總算力池、`PROD-3` 空殼子組件防呆、GPU 向量檢索／地端 VLM** | 實測 12/25–12/28 線上峰值僅 3–5 人、硬體餘量極高，目前無吞吐瓶頸，待上線規模擴大後再排入 |
