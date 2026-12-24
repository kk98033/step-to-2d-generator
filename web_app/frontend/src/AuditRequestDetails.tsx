export const auditActionLabels: Record<string, string> = {
  LOGIN: '登入成功', LOGIN_FAILED: '登入失敗', LOGOUT: '登出', LOGOUT_FAILED: '登出失敗',
  SESSION_EXPIRED: '工作階段到期', AUTH_REJECTED: '登入狀態失效／未登入', ACCESS_DENIED: '權限拒絕',
  PASSWORD_CHANGED: '變更密碼', PASSWORD_CHANGE_FAILED: '變更密碼失敗',
  INITIAL_PASSWORDS_EXPORTED: '匯出帳號初始密碼',
  V3_ANALYSIS_SUBMITTED: 'V5.8 3D 幾何分析',
  V3_ANALYSE_COMPLETED: 'V5.9 3D 幾何分析完成',
  V3_ANALYSE_FAILED: 'V5.9 3D 幾何分析失敗',
  V3_REFERENCE_APPLIED: 'V5.8 套用歷史參考圖規則',
  V3_APPLY_COMPANY_COMPLETED: 'V5.9 套用參考圖規則完成',
  V3_APPLY_COMPANY_FAILED: 'V5.9 套用參考圖規則失敗',
  V3_RENDER_SUBMITTED: 'V5.8 多視圖 2D 自動出圖',
  V3_RENDER_COMPLETED: 'V5.9 多視圖 2D 出圖完成',
  V3_RENDER_FAILED: 'V5.9 多視圖 2D 出圖失敗',
  V3_REFERENCE_SAVED: 'V5.8 儲存圖面至參考資料庫',
  V3_SAVE_REFERENCE_DB: 'V5.9 儲存參考圖庫完成',
  V3_E2E_TIMING: 'V5.9 端對端畫面呈現遙測',
  V3_HABITS_RESET: '重設個人標註習慣',
  V3_CUSTOMER_CREATED: '建立個人客戶分類',
  V3_CUSTOMER_UPDATED: '更新／刪除個人客戶分類',
  V3_DEMO_RULE_SAVED: '儲存示範標註規則',
  V3_HISTORY_DELETED: '刪除歷史出圖紀錄',
  V3_TOLERANCE_RECOMMENDED: 'V5.8 智慧公差推薦',
  V3_FACES_MEASURED: 'V5.8 3D 面距量測',
  V3_KB_SUBMISSION_UPLOADED: '上傳參考圖庫／公司投稿',
  V3_KB_SUBMISSION_APPROVED: '核准公司圖庫投稿入庫',
  V3_KB_SUBMISSION_REJECTED: '退回公司圖庫投稿',
  V3_KB_BATCH_INGESTED: '批次入庫公司原圖',
  V4_NOTES_GENERATED: '生成工程 Notes 註記',
  V4_DERIVED_MATERIALS_GENERATED: '生成 BOM 衍生包材',
  MODEL_UPLOAD: '上傳 3D STEP 模型',
  MODEL_RENAMED: '修改模型名稱',
  MODEL_DELETED: '刪除模型（含圖庫連帶處理）',
  MODEL_DIFF_COMPARED: '新舊版本 3D 模型比對',
  'model_diff.complete': '3D 版本比對完成',
  'model_diff.recompute': '3D 版本比對重算',
  BOM_EXPORTED: '輸出 BOM 表',
  STRESS_TEST_STARTED: '啟動 CAD 壓力測試',
  STRESS_TEST_STOPPED: '停止 CAD 壓力測試',
  STRESS_TEST_APPLIED: '套用壓測建議容量',
  OPERATION_REPLAYED: '管理員建立標註重現副本',
  CAD_JOB_CANCELLED_BY_AUTH: '登出／改密強制釋放背景任務',
  CAD_JOB_WATCHDOG_RELEASED: '系統定時巡檢自動釋放逾時任務',
  DB_BACKUP_SETTINGS_UPDATED: '更新資料庫自動備份排程設定',
  DB_BACKUP_MANUAL_TRIGGERED: '管理員手動觸發資料庫原子備份',
  LOG_RETENTION_UPDATED: '更新監控與系統 Log 保留天數',
  LOG_RETENTION_PRUNED: '手動執行過期監控與系統 Log 清理',
  API_OPERATION: '系統操作', FILE_DOWNLOAD: '下載檔案',
};

export function requestInfo(details: any) {
  return { ...(details?.request || {}), ...(details || {}) };
}

function formatMsInline(value: any): string | null {
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  return value >= 1000 ? `${(value / 1000).toFixed(2)} s` : `${value.toFixed(0)} ms`;
}

export function AuditRequestDetails({ details }: { details: any }) {
  const info = requestInfo(details);
  const timingParts: string[] = [];
  if (typeof info.cache_hit === 'boolean') timingParts.push(info.cache_hit ? '快取命中' : '冷啟動計算');
  const qStr = formatMsInline(info.queue_wait_ms);
  if (qStr) timingParts.push(`佇列 ${qStr}`);
  const anaStr = formatMsInline(info.analysis_ms);
  if (anaStr) timingParts.push(`分析 ${anaStr}`);
  const appStr = formatMsInline(info.apply_ms ?? info.retrieval_ms);
  if (appStr) timingParts.push(`比對 ${appStr}`);
  const renStr = formatMsInline(info.render_ms);
  if (renStr) timingParts.push(`出圖 ${renStr}`);
  const srvStr = formatMsInline(info.total_server_ms);
  if (srvStr) timingParts.push(`伺服器 ${srvStr}`);
  const e2eStr = formatMsInline(info.e2e_visible_ms);
  if (e2eStr) timingParts.push(`畫面呈現 ${e2eStr}`);

  return <div style={{ fontSize: 12, color: '#a3a3a3', overflowWrap: 'anywhere' }}>
    <div>IP：{info.client_ip || info.login_ip || '未記錄（舊紀錄或系統工作）'}
      {info.status_code != null && ` · HTTP ${info.status_code}`}
      {info.duration_ms != null && ` · ${info.duration_ms} ms`}
      {info.result && ` · ${info.result === 'SUCCESS' ? '成功' : '失敗'}`}</div>
    {timingParts.length > 0 && <div style={{ color: '#cbd5e1', marginTop: 2 }}>
      效能遙測：{timingParts.join(' · ')}
      {info.model_id ? ` · 模型 ${info.model_id}` : ''}
      {info.part_id ? ` / ${info.part_id}` : ''}
      {info.matched_drawing ? ` · 參考圖 ${info.matched_drawing}` : ''}
    </div>}
    {(info.error_or_abort_reason || info.error_reason) && <div style={{ color: '#fca5a5', marginTop: 2 }}>
      失敗／中斷原因：{info.error_or_abort_reason || info.error_reason}
    </div>}
    {info.method && <div>{info.method} {info.path}</div>}
    {info.user_agent && <div>瀏覽器：{info.user_agent}</div>}
    {info.request_id && <div>請求編號：{info.request_id}</div>}
    <details style={{ marginTop: 6 }}><summary style={{ cursor: 'pointer', color: '#60a5fa' }}>完整紀錄資訊</summary>
      <pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', background: '#111', padding: 10, maxHeight: 260, overflow: 'auto' }}>{JSON.stringify(details || {}, null, 2)}</pre>
    </details>
  </div>;
}
