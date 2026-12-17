# V3 AAG 隔離測試工作台 — 功能與 API 對照暨正式網站部署地圖

> **定位說明**：`DRAWING_V3_AAG/workbench_ui` 與 `workbench_api/server.py`（Port `8003`）為 V3 獨立實驗與驗收工作台（拔除了正式站排隊佇列、多工 Worker、登入權限、管理員後台與垃圾桶）。  
> 本文件完整記錄**每一個前端功能對應的 API、輸入／輸出契約、底層資料庫與模組，以及未來整合部署進正式版網站 (`web_app/`) 時的接軌點**。

---

## 一、三套資料庫邊界（隔離原則）

| 資料庫 | 檔案位置 | 責任 | 部署至正式站時 |
| :--- | :--- | :--- | :--- |
| **舊版公司庫（唯讀）** | `auto_2d_drawing/tolerance/data/feature_case_base.json` | 舊版主系統使用（保護零改動） | 僅作為 A/B 比對或退場過渡 |
| **V3 智能歷史公司庫** | `DRAWING_V3_AAG/runs/historical_v3/v3_historical_tolerances.db` | 力致歷史 2D/3D 智能重抽資料庫（含四類 `drawing_domain` 閘門，僅 `CORE_MECHANICAL` 進推薦） | 正式站所有工程師**共用唯讀知識庫**（可排程或管理員觸發增量掃描新歷史圖） |
| **V3 個人與客戶記憶庫** | `DRAWING_V3_AAG/runs/workbench/v3_personal.db` | 工程師個人偏好、客戶分類、個人歸檔公差案例、貝氏自動勾選習慣、相似舊圖快照、示範學習規則 | 以正式站登入帳號的 `user_id` 對應 `profile_id` 即可天然支援**多工程師隔離** |

---

## 二、功能 ↔ API 完整對照表

### 1. 模型載入、AAG 幾何分析與 3D 互動檢視
| 前端功能 | HTTP API | 核心引擎模組 | 正式站接軌說明 |
| :--- | :--- | :--- | :--- |
| 取得模型列表 | `GET /api/v3/models` | `workbench_api/server.py` | 正式站改接 `web_app` 現有專案／檔案清單 |
| 上傳 STEP 模型（同名覆寫自動清快取） | `POST /api/v3/upload` (`multipart/form-data`) | `server.py` (`_shape_cache.pop`) | 接回 `web_app` 上傳管線與儲存路徑 |
| **統一 B-Rep AAG 分析 + 貝氏自動勾選 + 多來源相似舊圖** | `GET /api/v3/models/{model_id}/analyse?profile_id=&customer_id=` | `engine/brep_aag.py` → `primitive_extractors.py` → `semantic_extractors.py` → `intent_builder.py` → `v3_main.py` | 取代舊版「新版標註系統」分析端點；`profile_id` 改由正式站 JWT/Session `current_user.id` 注入 |
| 取得面索引 3D 三角網格（支援精準 Face Highlight & Pick） | `GET /api/v3/models/{model_id}/mesh` | `engine/brep_aag.py` (`export_face_indexed_mesh`) | 取代舊版無面索引的 STL/mesh 傳遞 |

### 2. 3D 自由點面量測與示範學習（Learn-by-Demonstration）
| 前端功能 | HTTP API | 核心引擎模組 | 正式站接軌說明 |
| :--- | :--- | :--- | :--- |
| 3D 自由點選 1～2 個面即時量測（直徑／平行面距／夾角／同軸總跨距／圓柱中心距／面到圓柱） | `POST /api/v3/models/{model_id}/measure-faces` (`{face_ids: string[]}`) | `engine/face_measurement.py` (`measure_faces`) | 直接掛入正式站 3D Viewer 的「自由點面」模式 |
| 查詢工程師／客戶已記憶的示範學習規則 | `GET /api/v3/demonstration-rules?profile_id=&customer_id=` | `engine/personalization_store.py` (`v3_demonstration_rules`) | 正式站可集中放進「個人規則管理」分頁 |
| 刪除不要的示範學習規則 | `DELETE /api/v3/demonstration-rules/{rule_id}?profile_id=` | `engine/personalization_store.py` | 同上 |

### 3. 五層個人化公差推薦與歷史原圖溯源
| 前端功能 | HTTP API | 核心引擎模組 | 正式站接軌說明 |
| :--- | :--- | :--- | :--- |
| **智慧公差推薦（含個人／客戶優先 + 整顆雙胞胎原圖加權 + 跨家族防污染隔離 + V3 智能歷史庫 / 舊版庫 A/B 切換 + ISO 286 備援）** | `POST /api/v3/models/{model_id}/recommend-tolerances` (`{profile_id, customer_id, material_process, fit_functions, extra_intents, include_company_cases, company_source}`) | `engine/tolerance_engine.py` + `historical_v3/schema_store.py` | 正式站預設固定使用 `company_source="v3_historical"`，自動串入整顆相似原圖加權並隔離含油軸承／矽鋼片／套筒跨家族污染 |
| **公司發行原圖一鍵套用規則（三層安全映射 + 預覽確認）** | `POST /api/v3/models/{model_id}/apply-company-drawing` (`{drawing_ref, profile_id, customer_id}`) | `engine/v3_main.py` (`map_company_drawing_rules`) + `historical_v3/schema_store.py` (`get_drawing_cases`) | 將公司 2D 歷史圖的已核實特徵與公差依 Tier A/B/C 安全對應至目前 3D 驗證特徵，前端以預覽確認窗套用 |
| 查詢 V3 智能歷史資料庫統計（總圖數、分域數、可用筆數） | `GET /api/v3/historical-db/stats` | `historical_v3/schema_store.py` (`get_stats`) | 正式站可放進管理員系統健康度儀表板 |
| **檢視參考舊圖／力致發行原圖／個人 V3 歸檔圖**（支援 `source=auto\|personal\|company` 與 `render_id`） | `GET /api/v3/reference-drawing/{drawing_ref}?render_id=&source=` | `server.py` (`_find_historical_drawing_file` + `_find_latest_personal_render_png`) | 正式站掛入靜態快取或物件儲存；支援在預覽視窗切換「個人 V3 歸檔圖」vs「力致發行原圖」 |

### 4. 1:1 mm 工程圖生成、品質稽核與自動學習歸檔
| 前端功能 | HTTP API | 核心引擎模組 | 正式站接軌說明 |
| :--- | :--- | :--- | :--- |
| **生成 1:1 mm V3 工程圖（DXF/SVG/PDF/PNG）+ 品質稽核 + 自動歸檔個人習慣／快照／公差／示範規則** | `POST /api/v3/models/{model_id}/render` (`{part_name, profile_id, customer_id, material_process, include_section, simplified_views, archive_to_personal, selections}`) | `engine/v3_main.py` → `engine/v3_renderer.py` → `engine/quality_audit.py` | **部署關鍵**：正式站併發高時，將此處包裝進現有 `cad_annotation_worker.py` 新增一個 `action="render_v3_aag"`，前端只需輪詢既有任務狀態即可無痛支援排隊！ |
| 下載 DXF／瀏覽器內嵌預覽 PDF 與 PNG | `GET /api/v3/files/{render_id}/{filename}` | `server.py` (`FileResponse`) | 正式站改走權限驗證後的檔案下載端點 |

### 5. 個人化設定、客戶分類與歸檔案例管理
| 前端功能 | HTTP API | 核心引擎模組 | 正式站接軌說明 |
| :--- | :--- | :--- | :--- |
| 讀取／更新工程師個人偏好（極限值 vs ISO 代號、預設製程、預設客戶） | `GET /api/v3/profile`, `PUT /api/v3/profile` | `personalization_store.py` (`v3_profiles`) | 正式站綁定登入帳號 `user_id` |
| 列出／新增客戶分類（獨立公差排序、自動勾選習慣、示範學習作用域） | `GET /api/v3/customers`, `POST /api/v3/customers` | `personalization_store.py` (`v3_customers`) | 正式站可與 ERP／專案客戶清單連動 |
| 檢視／刪除個人已歸檔公差案例 | `GET /api/v3/personal-cases`, `DELETE /api/v3/personal-cases/{case_id}` | `personalization_store.py` (`v3_personal_cases`) | 正式站放進「我的公差庫」管理頁 |

---

## 三、正式版網站部署檢查清單（未來整合步驟）

1. **身份接軌**：將所有端點的 `profile_id: str = "default_engineer"` 改由正式站登入 Session 取得 `current_user.id`。
2. **背景佇列接軌**：在 `tools/cad_annotation_worker.py` 新增 `v3_analyse` / `v3_render` 兩個 action，直接呼叫 `V3EngineService`，**零改動**舊版 `dimension_engine.py` 與 `extractors/`。
3. **歷史資料庫擴充**：執行 `python -m experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.historical_v3.build_v3_corpus --all-cached`，即可透過四類閘門自動掃描全公司 1,744+ 張歷史 DXF（自動排除泡棉／標籤／導線／螺絲／總成，只收純機構件）。
4. **前端元件移植**：`ThreeViewport.tsx`、`DrawingViewport2D.tsx` 與右側控制台 API 呼叫（`api.ts`）均已完全解耦，可直接作為正式站「V3 智能工程圖」頁籤或取代現有「新版標註系統」。
