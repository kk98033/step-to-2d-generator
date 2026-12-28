# 手動標註 UX 進階打磨：UX-3 Phase 2（2D 工程圖直接點選線段新增標註）詳細技術規格與執行手冊

> **適用對象**：接手維護與打磨 DrawBridge 手動標註體驗之前後端工程師  
> **程式碼基準**：GitHub `origin/main`（`@ 4ee45a8`，所有底層程式碼均已合併上線，前端僅由單一開關暫隱）  
> **總開關位置**：[V3AagWorkbenchPanel.tsx](../../web_app/frontend/src/V3AagWorkbenchPanel.tsx) 第 `1753` 行 → `const ENABLE_2D_EDGE_PICK = false;`

---

## 1. 背景與功能目標

在 DrawBridge V5.9.1 中，手動標註體驗（UX-1 ~ UX-5）已完成絕大多數功能並於力致線上啟用：
- **已上線功能**：
  - 3 層折疊特徵清單（已選／建議核心 Top 25／更多候選）與 3D 點面雙向捲動定位。
  - 3D 自由點面量測（含「僅鎖定平面與圓柱面」濾鏡與即時 3D 虛線距離預覽）。
  - **UX-3 Phase 1 & Phase 3**：在 2D 工程圖直接點選「既有尺寸文字」即可原地修改公差、呼叫單項智慧公差推薦、切換 CPK、移除，並雙向高亮 3D 模型對應面。
- **尚未對公司開放（本規格書目標 — UX-3 Phase 2）**：
  - 讓工程師切換到 **「2D 選線新增標註」** 模式，像使用 AutoCAD / SolidWorks 工程圖一樣，**直接在 2D 圖面上點選 1 條線段（標長度）、2 條平行線（標間距）、或 1 個圓／圓弧（標直徑 `Ø`／半徑 `R`）**，自動比對既有 3D 特徵意圖或建立新的手動標註並即時入圖。

> **為何目前暫設 `ENABLE_2D_EDGE_PICK = false`？**  
> 在 V5.9.0 實測複雜零件（如鼓風機底座 `1FP3D6000H`）時，發現圓弧覆蓋、密線點擊容差與視覺回饋尚有打磨空間；因此先於 V5.9.1 保留完整底層架構並透過開關隱藏按鈕，待完成本文件所列之 5 項打磨後即可一鍵開啟上線。

---

## 2. 現有實作架構與檔案位置（全數已在 GitHub `main`）

### 2.1 資料流總覽
```text
[OpenCASCADE HLR 投影]
   ↓  v3_renderer.py (L10338-10345)
[_build_interactive_2d_edges_paper()]  ← v3_renderer_overlays.py (L3639-3906)
   │  輸出最多 max_edges=600 條可見 2D 線段 / 圓 / 圓弧：
   │  - 同時含 1:1 mm Model Space 與 A3 Paper Space mm 座標
   │  - 透過 LogicalCylinder 與平面 AAG 反查 3D face_ids（確保可回連 3D 高亮與個人記憶學習）
   ↓  v3_aag_api.py (L2844-2845)
[POST /api/v3/render 結果 JSON]
   │  result.dimension_hotspots[]       (Phase 1 既有標註熱區)
   │  result.interactive_2d_edges[]     (Phase 2 可點選 2D 邊緣清單)
   ↓  v3AagApi.ts (L667-668)
[V3AagWorkbenchPanel.tsx]
   ├─ L1112-1345  幾何工具：distanceToInteractiveEdgePaper / computeParallelLineDistance2D /
   │                        findMatchingExistingCircleOrArcIntent / findMatchingExistingLinearIntent
   ├─ L1753       總開關：const ENABLE_2D_EDGE_PICK = false;
   ├─ L1954-2099  點擊狀態機：processPicked2DEdge / handlePick2DCanvasClick（含重疊候選選單 selectOtherPopup）
   ├─ L2182-2270  SVG 疊層渲染：line / arc (<polyline>) / circle (<circle>) 的懸停高亮與感應線
   ├─ L2407-2465  工具列模式切換按鈕（僅在 ENABLE_2D_EDGE_PICK === true 時顯示）
   └─ L3452+      選線後彈出確認卡（selectOtherPopup / pick2DActionPopup）
```

### 2.2 `V3Interactive2DEdge` 資料契約（已定義於 `v3AagApi.ts`）
- **共同欄位**：`edge_id`（`e_{view}_{idx}` 或 `c_{view}_{idx}`）、`view`（`front`/`back`/`top`/`bottom`/`left`/`right`）、`kind`（`'line' | 'circle' | 'arc'`）、`face_ids: string[]`。
- **`line`**：`p1_paper_mm`, `p2_paper_mm`, `p1_model_mm`, `p2_model_mm`, `length_mm`, `orientation`（`'H' | 'V' | 'O'`）。
- **`circle`**：`center_paper_mm`, `center_model_mm`, `radius_paper_mm`, `radius_mm`, `diameter_mm`。
- **`arc`**：同 `circle`，另附 `arc_points_paper_mm: [number, number][]`（16 點以下紙張座標採樣折線，供前端以 `<polyline>` 繪製實際弧段，避免畫出整圈 360° 巨圓）。

---

## 3. 已知技術缺陷與詳細打磨執行清單（共 5 個子任務）

請接手工程師依序完成以下 5 項任務（均在本機 `:8004` 驗證，不影響現有線上功能）：

### 任務 1（P0 必修）：修正「大曲率圓弧因圓心在 A3 紙外而被誤丟棄」缺陷
- **問題定位**：[v3_renderer_overlays.py](../../drawing_v3_aag/engine/v3_renderer_overlays.py) 約 **L3729–3734**：
  ```python
  cx, cy = float(edge["center"][0]), float(edge["center"][1])
  p_cx, p_cy = _m2p(cx, cy)
  p_r = r * vs
  if not (0.0 <= p_cx <= 420.0 and 0.0 <= p_cy <= 297.0):
      continue
  ```
- **根因**：鼓風機外殼、流道與折彎件常有大曲率緩弧，其**弧段本體完全在視圖內，但曲率圓心 `(p_cx, p_cy)` 落在 A3 `[0..420] × [0..297]` 之外**；目前程式在尚未區分 `circle` vs `arc` 前就檢查圓心位置，導致大量合法外殼弧邊直接消失點不到！
- **修改方式**：
  1. 先呼叫 `is_full, _span = _is_full_circle_hlr_edge(edge)` 區分 `circle` 與 `arc`。
  2. **僅對 `kind_c == "circle"`** 檢查圓心與合理半徑是否位於 A3 紙張範圍內（並加上 `p_r <= 210.0` 防呆，杜絕任何異常 360° 巨圓）。
  3. **對 `kind_c == "arc"`** 不限制圓心位置，只檢查採樣點 `valid_pts` 至少 2 點落在 A3 紙張內且 `arc_points_paper_mm` 非空（這也呼應 V5.9.2 的 3D 包絡框圓弧保護邏輯）。
  4. 同步確認前端 `distanceToInteractiveEdgePaper()`（`V3AagWorkbenchPanel.tsx` L1112）針對 `kind === 'arc'` 計算的是點到 `arc_points_paper_mm` 各折線段的最短距離，而非點到整個圓周的距離。

### 任務 2（P0 必修）：點擊容差與感應線寬隨縮放倍率動態自適應
- **問題定位**：[V3AagWorkbenchPanel.tsx](../../web_app/frontend/src/V3AagWorkbenchPanel.tsx) **L2079**（`h.dist <= 2.6`）與 **L2201 / L2229 / L2259**（`strokeWidth={2.8}`）。
- **問題現象**：目前感應半徑寫死為紙張 `2.6 mm`。當工程師在複雜模型（如散熱鰭片或馬達底座）將圖面放大到 `300%–500%` 精準點某條邊時，`2.6 mm` 在螢幕上相當於數十像素寬，導致點一次就同時命中 6–8 條線，不斷彈出 `selectOtherPopup` 重疊選單、操作顯得雜亂。
- **修改方式**：
  1. 讀取當前 2D 檢視器的縮放倍率 `zoom`（預設 `1.0`），計算動態紙張容差：
     ```ts
     const dynamicTolMm = Math.max(0.45, Math.min(2.6, 2.2 / Math.max(zoom, 0.5)));
     ```
  2. 將 `handlePick2DCanvasClick` 的篩選門檻與 SVG 透明感應線的 `strokeWidth` 一併改用 `dynamicTolMm`；高亮顯示線寬亦隨 `zoom` 微調（例如 `Math.max(0.35, 0.85 / Math.sqrt(Math.max(zoom, 1)))`），確保放大檢視時線條依然俐落。
  3. 在 `selectOtherPopup` 中加入「懸停候選項目即同步於 2D 圖面高亮該邊（橘色）」的預覽效果，讓工程師一眼分辨重疊線哪一條是哪一條。

### 任務 3（P1 重要）：選線手感升級 — 即時預覽尺寸線（Rubber-band Preview）與清晰提示條
- **問題現象**：目前點選第 1 條線後，只將該線變橘色並跳出確認卡；若工程師想點第 2 條平行線量距，游標移動到第 2 條平行線上時沒有任何即時尺寸線預覽，無法預判兩條線是不是平行、量出來是多少 mm。
- **修改方式**：
  1. 在 `V3AagWorkbenchPanel.tsx` 的 `interactiveOverlaySvg` 中，當 `interaction2DMode === 'pick_2d'` 且已選定 `pickedLine1`、且目前 `hoveredEdge` 為同視圖另一條 `line` 時：
     - 即時呼叫 `computeParallelLineDistance2D(pickedLine1, hoveredEdge)`。
     - 若 `parallel === true && distMm >= 0.05`，在 SVG 疊層即時繪製一條 **青色虛線雙箭頭預覽線＋實時距離標籤（如 `22.85 mm`）**。
     - 若不平行，則在游標旁微提示「非平行線段」（不跳干擾性 alert）。
  2. 進入 `pick_2d` 模式時，於 2D 檢視器上方顯示一條單行精簡操作提示列（深色純色風格，使用 `lucide-react` 圖示、禁用 Emoji）：
     - 未選取：`點擊圓／弧標註直徑半徑；點擊單一線段標長度，或依序點擊兩條平行線標間距（Esc 取消）`
     - 已選第 1 條線：`已選取基準線（X.XX mm）— 請點選同視圖另一條平行線量距，或點擊確認單邊長度（Esc 取消）`
  3. 綁定 `Escape` 快捷鍵一鍵清除 `pickedLine1`、`pick2DActionPopup` 與 `selectOtherPopup`。

### 任務 4（P1 重要）：擴大候選邊覆蓋率（支援圓心距＋短邊視圖公平配額＋可選 `spline` 近似邊）
- **問題定位**：[v3_renderer_overlays.py](../../drawing_v3_aag/engine/v3_renderer_overlays.py) **L3815**（僅收 `seg_l >= 1.0` 且 `et == "line"`）與 **L3869**（`max_edges = 600`）。
- **建議改進**：
  1. **孔心對孔心（Pitch / 中心距）量測**：在前端點擊狀態機新增支援「先點圓 1 → 再點同視圖圓 2」選項（或於圓 1 確認卡增加「再點另一圓量中心距」按鈕），計算兩圓心在 Model Space 的水平距 `ΔX`、垂直距 `ΔY` 或直線中心距 `L`，直接對應力致圖面最常見的鎖附孔距標註！
  2. **放寬短邊門檻**：對放大比例高的零件（如微型軸心 `scale >= 5:1`），`seg_l >= 1.0` 會漏掉 `0.60 mm`、`0.75 mm` 的槽寬與台階，建議改為動態門檻 `min_seg_mm = min(1.0, max(0.25, 1.5 / max(vs, 0.2)))`。
  3. **多邊形外框保留**：對 `et == "spline"` 且實質為直線段組成的輪廓，可選擇性抽取長直段納入候選，但務必套用去重與 `max_edges` 配額（可依測試評估是否放寬至 `800`，同時壓低 JSON 體積）。

### 任務 5（P1 必做）：驗證「2D 手動新增標註 → 儲存個人／客戶參考庫 → 同類模型重現」閉環
- **重點目標**：確保工程師透過 2D 選線新增的尺寸**不是一次性繪圖裝飾**，而是真正能進入學習閉環：
  1. 確認由 2D 選線建立的 `manual` intent，若有對應到 `face_ids`（來自 `cyl_lookup` / `plane_lookup`）或命中既有 3D AAG intent，優先直接勾選該 3D AAG intent（100% 保留完整 3D 語意與角色）。
  2. 若為全新自訂 2D 標註（未命中既有 intent），確認其 payload 帶有 `preferred_view`、`dim_type`、`nominal_value`、`face_ids` 與標準化錨點，且能正確被 `archive_to_personal`／「納入個人／客戶參考庫」保存。
  3. 實測閉環：用同一顆 STEP 重開並套用剛存入的個人快照，驗證 2D 新增之尺寸可 **100% 重現**，且 DXF 匯出在 AutoCAD Web 開啟零報錯。

---

## 4. 驗收標準與上線開啟步驟

完成上述 5 項任務後，請依序執行以下驗收才可將 `ENABLE_2D_EDGE_PICK` 切為 `true`：

1. **自動化測試**：
   - 在 `drawing_v3_aag/tests/test_v59_balloons_and_hotspots.py` 新增單元測試，驗證：
     - 圓心落在 A3 外的合法緩弧**不會被丟棄**，且 `arc_points_paper_mm` 全部落在 `[0..420] × [0..297]` 內；
     - 異常巨圓（`radius_paper_mm > 210`）必定被攔截，畫面絕不再出現滿版 360° 藍圈；
     - 放大比例零件（如軸心）的 `< 1.0 mm` 合法短邊可正確產出。
   - 執行 `npm run build` 零錯誤、以及手冊第 3.2 節全部 pytest 與 CI 檢核皆為綠燈。
2. **4 類力致實模人工端對端測試（於本機 `:8004`）**：
   - **鼓風機底座**（如 `1FP3D6000H`）：驗證外殼弧邊可點、密肋區放大至 300% 點擊不亂跳、無滿版藍圈。
   - **軸流風扇葉片**（如 `1AC085000H`）：驗證中心孔與外徑圓點擊精準命中既有特徵。
   - **微型軸心**（如 `SHAFT-2AC085010H`）：驗證 `0.60–0.75 mm` 短槽段可點選標註。
   - **大型散熱模組**（如 `0DM390000H`）：驗證兩平行邊即時預覽距離、確認入圖後 14 閘門不退化，且存入個人庫後重新套用可完整重現。
3. **正式開啟**：
   - 將 [V3AagWorkbenchPanel.tsx](../../web_app/frontend/src/V3AagWorkbenchPanel.tsx) 第 `1753` 行改為 `const ENABLE_2D_EDGE_PICK = true;`。
   - 重新 `npm run build`、commit 並 push 至 GitHub，再依 [TEAM_HANDOVER_GUIDE.md](./TEAM_HANDOVER_GUIDE.md) 第 4 節 SOP 於無人時段部署至 VM108。
