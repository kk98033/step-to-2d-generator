import { useCallback, useEffect, useState, type CSSProperties, type DragEvent } from 'react';
import axios from 'axios';
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  ExternalLink,
  FileArchive,
  RefreshCw,
  ShieldCheck,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { apiErrorMessage } from './AccountPortal';

const API_BASE = import.meta.env.VITE_API_BASE_URL || '';

export interface KbSubmissionItem {
  submission_id: string;
  title: string;
  notes: string;
  submitted_by_id: string;
  submitted_by_email: string;
  submitted_by_name: string;
  submitted_by_role: string;
  created_at: string;
  status: 'PENDING_REVIEW' | 'INGESTING' | 'APPROVED' | 'REJECTED' | 'FAILED' | string;
  reviewed_by: string | null;
  reviewed_at: string | null;
  review_notes: string;
  batch_id: string | null;
  ingest_result: Record<string, any> | null;
  bom_results: Array<Record<string, any>>;
  saved_file_count: number;
  total_bytes: number;
  ignored_count?: number;
  ignored_files?: string[];
  scan_summary?: {
    new_dxf_count: number;
    new_dwg_count: number;
    already_ingested_count: number;
    paired_step_count: number;
    step_count: number;
    bom_count: number;
    total_cad_files: number;
    oda_available: boolean;
    oda_message?: string;
    files?: Array<{
      relative_path: string;
      filename: string;
      ext: string;
      derived_code: string;
      bytes: number;
      has_step: boolean;
      status: string;
    }>;
  };
}

interface Capabilities {
  oda_available: boolean;
  oda_message: string;
  accepted_extensions: string[];
  max_single_file_mb: number;
  max_files: number;
  is_admin: boolean;
}

const inputStyle: CSSProperties = {
  width: '100%',
  boxSizing: 'border-box',
  background: '#111111',
  border: '1px solid #3f3f46',
  borderRadius: 4,
  color: '#f5f5f5',
  padding: '8px 10px',
  fontSize: 13,
  outline: 'none',
};

function formatSize(bytes: number): string {
  if (!bytes || bytes < 1024) return `${bytes || 0} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatDateTime(iso?: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 19).replace('T', ' ');
  return d.toLocaleString('zh-TW', { hour12: false });
}

function statusBadgeStyle(status: string): { label: string; bg: string; border: string; color: string } {
  switch (status) {
    case 'APPROVED':
      return { label: '已核准入庫', bg: '#0f291a', border: '#166534', color: '#86efac' };
    case 'INGESTING':
      return { label: '解析入庫中', bg: '#172554', border: '#2563eb', color: '#bfdbfe' };
    case 'REJECTED':
      return { label: '已退回', bg: '#2a1215', border: '#991b1b', color: '#fca5a5' };
    case 'FAILED':
      return { label: '匯入失敗', bg: '#2a1215', border: '#991b1b', color: '#fca5a5' };
    default:
      return { label: '待管理員審核', bg: '#262112', border: '#a16207', color: '#fde68a' };
  }
}

export function KbUploadModal({
  isAdmin,
  onClose,
}: {
  isAdmin: boolean;
  onClose: () => void;
}) {
  const [tab, setTab] = useState<'upload' | 'history'>('upload');
  const [caps, setCaps] = useState<Capabilities | null>(null);
  const [selectedFiles, setSelectedFiles] = useState<File[]>([]);
  const [dragging, setDragging] = useState(false);
  const [title, setTitle] = useState('');
  const [notes, setNotes] = useState('');
  const [autoApprove, setAutoApprove] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [uploadPct, setUploadPct] = useState(0);
  const [error, setError] = useState('');
  const [lastResult, setLastResult] = useState<{
    autoApproved: boolean;
    submission: KbSubmissionItem;
  } | null>(null);

  const [myItems, setMyItems] = useState<KbSubmissionItem[]>([]);
  const [loadingMine, setLoadingMine] = useState(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);

  const loadMine = useCallback(async () => {
    setLoadingMine(true);
    try {
      const res = await axios.get(`${API_BASE}/api/kb/submissions/mine`);
      setMyItems(res.data.submissions || []);
    } catch (err) {
      setError(apiErrorMessage(err, '無法載入上傳紀錄'));
    } finally {
      setLoadingMine(false);
    }
  }, []);

  useEffect(() => {
    axios
      .get(`${API_BASE}/api/kb/submissions/capabilities`)
      .then((res) => setCaps(res.data))
      .catch(() => {});
    void loadMine();
  }, [loadMine]);

  const appendFiles = (list: FileList | File[]) => {
    const incoming = Array.from(list);
    setSelectedFiles((prev) => {
      const seen = new Set(prev.map((f) => `${f.name}:${f.size}`));
      const merged = [...prev];
      for (const f of incoming) {
        const k = `${f.name}:${f.size}`;
        if (!seen.has(k)) {
          seen.add(k);
          merged.push(f);
        }
      }
      return merged;
    });
    setError('');
  };

  const handleDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setDragging(false);
    if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
      appendFiles(e.dataTransfer.files);
    }
  };

  const handleSubmit = async () => {
    if (selectedFiles.length === 0) {
      setError('請先選擇或拖曳至少一個檔案（支援 .dxf / .dwg / .stp / .step / .xlsx / .zip）。');
      return;
    }
    setUploading(true);
    setUploadPct(5);
    setError('');
    setLastResult(null);
    try {
      const form = new FormData();
      selectedFiles.forEach((f) => form.append('files', f, f.name));
      form.append('title', title.trim());
      form.append('notes', notes.trim());
      form.append('auto_approve', isAdmin && autoApprove ? 'true' : 'false');

      const res = await axios.post(`${API_BASE}/api/kb/submissions/upload`, form, {
        headers: { 'Content-Type': 'multipart/form-data' },
        onUploadProgress: (evt) => {
          if (evt.total && evt.total > 0) {
            setUploadPct(Math.min(95, Math.round((evt.loaded / evt.total) * 100)));
          }
        },
      });
      setUploadPct(100);
      setLastResult({
        autoApproved: Boolean(res.data.auto_approved),
        submission: res.data.submission,
      });
      setSelectedFiles([]);
      setTitle('');
      setNotes('');
      await loadMine();
    } catch (err) {
      setError(apiErrorMessage(err, '上傳失敗，請確認檔案格式與大小上限'));
    } finally {
      setUploading(false);
    }
  };

  const handleDelete = async (sub: KbSubmissionItem) => {
    const ok = window.confirm(`確定要撤回／刪除「${sub.title}」的待審暫存檔？`);
    if (!ok) return;
    setDeletingId(sub.submission_id);
    setError('');
    try {
      await axios.delete(`${API_BASE}/api/kb/submissions/${encodeURIComponent(sub.submission_id)}`);
      await loadMine();
    } catch (err) {
      setError(apiErrorMessage(err, '刪除投稿紀錄失敗'));
    } finally {
      setDeletingId(null);
    }
  };

  return (
    <div
      style={{
        position: 'fixed',
        inset: 0,
        background: 'rgba(0,0,0,0.78)',
        zIndex: 1200,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: 20,
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="上傳公司參考資料（圖庫投稿）"
        style={{
          width: 720,
          maxWidth: '100%',
          maxHeight: '88vh',
          background: '#171717',
          border: '1px solid #333333',
          borderRadius: 8,
          color: '#f5f5f5',
          display: 'flex',
          flexDirection: 'column',
          overflow: 'hidden',
        }}
      >
        {/* Header */}
        <div
          style={{
            padding: '14px 18px',
            borderBottom: '1px solid #262626',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <div
              style={{
                width: 32,
                height: 32,
                borderRadius: 5,
                background: '#2563eb',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                color: '#fff',
              }}
            >
              <Upload size={17} />
            </div>
            <div>
              <div style={{ fontSize: 15, fontWeight: 700, color: '#ffffff' }}>上傳公司參考資料（圖庫投稿）</div>
              <div style={{ fontSize: 12, color: '#a3a3a3' }}>
                支援 2D 工程圖（.dxf / .dwg）、3D 模型（.stp / .step）、BOM（.xlsx / .xls）或整包 .zip
              </div>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="關閉視窗"
            style={{
              background: '#262626',
              border: '1px solid #404040',
              borderRadius: 4,
              color: '#d4d4d4',
              width: 30,
              height: 30,
              display: 'inline-flex',
              alignItems: 'center',
              justifyContent: 'center',
              cursor: 'pointer',
            }}
          >
            <X size={16} />
          </button>
        </div>

        {/* Tabs */}
        <div style={{ display: 'flex', borderBottom: '1px solid #262626', padding: '0 18px', gap: 6, background: '#141414' }}>
          <button
            type="button"
            onClick={() => setTab('upload')}
            style={{
              padding: '10px 14px',
              background: 'transparent',
              border: 'none',
              borderBottom: tab === 'upload' ? '2px solid #2563eb' : '2px solid transparent',
              color: tab === 'upload' ? '#ffffff' : '#a3a3a3',
              fontSize: 13,
              fontWeight: tab === 'upload' ? 600 : 400,
              cursor: 'pointer',
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
            }}
          >
            <FileArchive size={14} />
            上傳新資料
          </button>
          <button
            type="button"
            onClick={() => {
              setTab('history');
              void loadMine();
            }}
            style={{
              padding: '10px 14px',
              background: 'transparent',
              border: 'none',
              borderBottom: tab === 'history' ? '2px solid #2563eb' : '2px solid transparent',
              color: tab === 'history' ? '#ffffff' : '#a3a3a3',
              fontSize: 13,
              fontWeight: tab === 'history' ? 600 : 400,
              cursor: 'pointer',
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
            }}
          >
            <Clock size={14} />
            我的上傳紀錄（{myItems.length}）
          </button>
        </div>

        {/* Body */}
        <div style={{ padding: 18, overflowY: 'auto', flex: 1, display: 'flex', flexDirection: 'column', gap: 14 }}>
          {error && (
            <div
              role="alert"
              style={{
                padding: '10px 12px',
                borderRadius: 4,
                border: '1px solid #991b1b',
                background: '#2a1215',
                color: '#fca5a5',
                fontSize: 13,
                display: 'flex',
                alignItems: 'center',
                gap: 8,
              }}
            >
              <AlertTriangle size={15} />
              <span>{error}</span>
            </div>
          )}

          {tab === 'upload' ? (
            <>
              {/* ODA Status Banner */}
              {caps && (
                <div
                  style={{
                    padding: '9px 12px',
                    borderRadius: 4,
                    border: `1px solid ${caps.oda_available ? '#166534' : '#92400e'}`,
                    background: caps.oda_available ? '#0f291a' : '#21180d',
                    color: caps.oda_available ? '#86efac' : '#fde68a',
                    fontSize: 12,
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 8,
                    flexWrap: 'wrap',
                  }}
                >
                  <span>
                    {caps.oda_available
                      ? '伺服器已啟用 ODAFileConverter：可直接上傳 .dwg 與 .dxf 自動解析入庫。'
                      : '目前伺服器為 DXF 直讀模式（尚未安裝 ODAFileConverter）：.dxf / .stp / BOM 可立即入庫，.dwg 將保留於待審區待轉檔。'}
                  </span>
                  <span style={{ color: '#a3a3a3' }}>單檔上限 {caps.max_single_file_mb} MB</span>
                </div>
              )}

              {/* Dropzone */}
              <div
                onDragOver={(e) => {
                  e.preventDefault();
                  setDragging(true);
                }}
                onDragLeave={() => setDragging(false)}
                onDrop={handleDrop}
                style={{
                  border: `2px dashed ${dragging ? '#2563eb' : '#404040'}`,
                  background: dragging ? '#172554' : '#111111',
                  borderRadius: 6,
                  padding: '22px 16px',
                  textAlign: 'center',
                }}
              >
                <Upload size={26} color="#60a5fa" style={{ marginBottom: 8 }} />
                <div style={{ fontSize: 13, fontWeight: 600, color: '#f5f5f5', marginBottom: 4 }}>
                  拖曳檔案到此處，或點選下方按鈕一次選取多檔／整包 ZIP
                </div>
                <div style={{ fontSize: 12, color: '#a3a3a3', marginBottom: 12 }}>
                  支援：.dxf、.dwg、.stp、.step、.xlsx、.xls、.zip（最多 {caps?.max_files || 300} 檔）
                </div>
                <label
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    padding: '7px 14px',
                    borderRadius: 4,
                    background: '#262626',
                    border: '1px solid #404040',
                    color: '#ffffff',
                    fontSize: 13,
                    cursor: 'pointer',
                  }}
                >
                  <FileArchive size={14} />
                  選擇檔案
                  <input
                    type="file"
                    multiple
                    accept=".dxf,.dwg,.stp,.step,.xlsx,.xls,.zip"
                    style={{ display: 'none' }}
                    onChange={(e) => {
                      if (e.target.files) appendFiles(e.target.files);
                      e.target.value = '';
                    }}
                  />
                </label>
              </div>

              {/* Selected files list */}
              {selectedFiles.length > 0 && (
                <div style={{ background: '#111111', border: '1px solid #2e2e2e', borderRadius: 6, padding: 10 }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6 }}>
                    <span style={{ fontSize: 12, color: '#d4d4d4', fontWeight: 600 }}>
                      已選取 {selectedFiles.length} 個檔案（{formatSize(selectedFiles.reduce((acc, f) => acc + f.size, 0))}）
                    </span>
                    <button
                      type="button"
                      onClick={() => setSelectedFiles([])}
                      style={{ background: 'transparent', border: 'none', color: '#f87171', fontSize: 12, cursor: 'pointer' }}
                    >
                      清空清單
                    </button>
                  </div>
                  <div style={{ maxHeight: 130, overflowY: 'auto', display: 'flex', flexDirection: 'column', gap: 4 }}>
                    {selectedFiles.map((f, idx) => (
                      <div
                        key={`${f.name}-${idx}`}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 8,
                          padding: '4px 8px',
                          background: '#1a1a1a',
                          borderRadius: 4,
                          fontSize: 12,
                        }}
                      >
                        <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{f.name}</span>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
                          <span style={{ color: '#a3a3a3' }}>{formatSize(f.size)}</span>
                          <button
                            type="button"
                            onClick={() => setSelectedFiles((prev) => prev.filter((_, i) => i !== idx))}
                            style={{ background: 'transparent', border: 'none', color: '#a3a3a3', cursor: 'pointer', padding: 0 }}
                            aria-label={`移除 ${f.name}`}
                          >
                            <X size={13} />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Metadata inputs */}
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10 }}>
                <div>
                  <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 5 }}>
                    批次標題（選填，建議填寫機種或案名）
                  </label>
                  <input
                    type="text"
                    value={title}
                    onChange={(e) => setTitle(e.target.value)}
                    placeholder="例如：AC08 風扇新改版 R03 圖面與 3D"
                    style={inputStyle}
                  />
                </div>
                <div>
                  <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 5 }}>
                    工程說明／備註（選填）
                  </label>
                  <input
                    type="text"
                    value={notes}
                    onChange={(e) => setNotes(e.target.value)}
                    placeholder="例如：客戶料號、適用專案或版次說明"
                    style={inputStyle}
                  />
                </div>
              </div>

              {isAdmin && (
                <label
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 8,
                    padding: '8px 10px',
                    borderRadius: 4,
                    background: '#1c2433',
                    border: '1px solid #2563eb',
                    fontSize: 12,
                    color: '#dbeafe',
                    cursor: 'pointer',
                  }}
                >
                  <input
                    type="checkbox"
                    checked={autoApprove}
                    onChange={(e) => setAutoApprove(e.target.checked)}
                  />
                  <ShieldCheck size={14} color="#60a5fa" />
                  <span>管理員快速入庫：上傳完成後直接核准並啟動背景解析入庫（免再手動審核）</span>
                </label>
              )}

              {uploading && (
                <div style={{ background: '#111111', border: '1px solid #333', borderRadius: 4, padding: 10 }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12, marginBottom: 6 }}>
                    <span>正在上傳與執行預檢掃描…</span>
                    <span>{uploadPct}%</span>
                  </div>
                  <div style={{ height: 6, background: '#262626', borderRadius: 3, overflow: 'hidden' }}>
                    <div style={{ width: `${uploadPct}%`, height: '100%', background: '#2563eb' }} />
                  </div>
                </div>
              )}

              {lastResult && (
                <div
                  style={{
                    padding: 12,
                    borderRadius: 6,
                    border: '1px solid #166534',
                    background: '#0f291a',
                    color: '#dcfce7',
                    fontSize: 13,
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, marginBottom: 6 }}>
                    <CheckCircle2 size={16} color="#4ade80" />
                    <span>
                      {lastResult.autoApproved
                        ? `已上傳並啟動核准入庫（${lastResult.submission.title}）`
                        : `已送入公司圖庫待審區（${lastResult.submission.title}），待管理員核准後自動入庫`}
                    </span>
                  </div>
                  <div style={{ fontSize: 12, color: '#bbf7d0', display: 'flex', gap: 14, flexWrap: 'wrap' }}>
                    <span>新 DXF：{lastResult.submission.scan_summary?.new_dxf_count ?? 0}</span>
                    <span>新 DWG：{lastResult.submission.scan_summary?.new_dwg_count ?? 0}</span>
                    <span>3D STEP：{lastResult.submission.scan_summary?.step_count ?? 0}</span>
                    <span>BOM Excel：{lastResult.submission.scan_summary?.bom_count ?? 0}</span>
                    <span>既有重複：{lastResult.submission.scan_summary?.already_ingested_count ?? 0}</span>
                  </div>
                  {isAdmin && (
                    <div style={{ marginTop: 8 }}>
                      <a
                        href="/admin/knowledge-base"
                        style={{
                          display: 'inline-flex',
                          alignItems: 'center',
                          gap: 5,
                          color: '#93c5fd',
                          fontSize: 12,
                          textDecoration: 'underline',
                        }}
                      >
                        前往系統管理中心查看審核佇列與解析進度 <ExternalLink size={12} />
                      </a>
                    </div>
                  )}
                </div>
              )}

              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10, paddingTop: 4 }}>
                <button
                  type="button"
                  onClick={onClose}
                  style={{
                    padding: '8px 14px',
                    borderRadius: 4,
                    border: '1px solid #404040',
                    background: '#262626',
                    color: '#e5e5e5',
                    fontSize: 13,
                    cursor: 'pointer',
                  }}
                >
                  關閉
                </button>
                <button
                  type="button"
                  onClick={handleSubmit}
                  disabled={uploading || selectedFiles.length === 0}
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    padding: '8px 16px',
                    borderRadius: 4,
                    border: '1px solid #2563eb',
                    background: uploading || selectedFiles.length === 0 ? '#1e3a8a' : '#2563eb',
                    color: '#ffffff',
                    fontSize: 13,
                    fontWeight: 600,
                    cursor: uploading || selectedFiles.length === 0 ? 'not-allowed' : 'pointer',
                    opacity: uploading || selectedFiles.length === 0 ? 0.65 : 1,
                  }}
                >
                  <Upload size={14} />
                  {uploading ? '上傳處理中…' : isAdmin && autoApprove ? '上傳並立即核准入庫' : '送出至待審區'}
                </button>
              </div>
            </>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <span style={{ fontSize: 12, color: '#a3a3a3' }}>顯示您上傳至公司圖庫待審區的歷史投稿與審核狀態</span>
                <button
                  type="button"
                  onClick={() => void loadMine()}
                  disabled={loadingMine}
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 5,
                    padding: '5px 10px',
                    borderRadius: 4,
                    border: '1px solid #404040',
                    background: '#262626',
                    color: '#e5e5e5',
                    fontSize: 12,
                    cursor: 'pointer',
                  }}
                >
                  <RefreshCw size={12} />重新整理
                </button>
              </div>
              {loadingMine ? (
                <div style={{ padding: 24, textAlign: 'center', color: '#a3a3a3', fontSize: 13 }}>正在讀取上傳紀錄…</div>
              ) : myItems.length === 0 ? (
                <div style={{ padding: 28, textAlign: 'center', color: '#737373', fontSize: 13, background: '#111111', borderRadius: 6, border: '1px solid #262626' }}>
                  尚無上傳紀錄。您可以切換回「上傳新資料」上傳 .dxf / .dwg / .stp / BOM 或 .zip。
                </div>
              ) : (
                myItems.map((item) => {
                  const badge = statusBadgeStyle(item.status);
                  const canDelete = item.status === 'PENDING_REVIEW' || item.status === 'REJECTED' || item.status === 'FAILED' || isAdmin;
                  return (
                    <div
                      key={item.submission_id}
                      style={{
                        background: '#111111',
                        border: '1px solid #2e2e2e',
                        borderRadius: 6,
                        padding: 12,
                        display: 'flex',
                        flexDirection: 'column',
                        gap: 6,
                      }}
                    >
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                          <span style={{ fontWeight: 600, fontSize: 13, color: '#ffffff' }}>{item.title}</span>
                          <span
                            style={{
                              fontSize: 11,
                              padding: '2px 7px',
                              borderRadius: 3,
                              background: badge.bg,
                              border: `1px solid ${badge.border}`,
                              color: badge.color,
                              fontWeight: 600,
                            }}
                          >
                            {badge.label}
                          </span>
                        </div>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                          <span style={{ fontSize: 11, color: '#a3a3a3' }}>{formatDateTime(item.created_at)}</span>
                          {canDelete && item.status !== 'INGESTING' && (
                            <button
                              type="button"
                              onClick={() => void handleDelete(item)}
                              disabled={deletingId === item.submission_id}
                              style={{
                                display: 'inline-flex',
                                alignItems: 'center',
                                gap: 4,
                                padding: '3px 8px',
                                borderRadius: 4,
                                border: '1px solid #7f1d1d',
                                background: '#2a1215',
                                color: '#fca5a5',
                                fontSize: 11,
                                cursor: 'pointer',
                              }}
                            >
                              <Trash2 size={11} />撤回
                            </button>
                          )}
                        </div>
                      </div>
                      <div style={{ fontSize: 12, color: '#a3a3a3', display: 'flex', gap: 12, flexWrap: 'wrap' }}>
                        <span>總檔案：{item.saved_file_count}（{formatSize(item.total_bytes)}）</span>
                        <span>新 DXF：{item.scan_summary?.new_dxf_count ?? 0}</span>
                        <span>新 DWG：{item.scan_summary?.new_dwg_count ?? 0}</span>
                        <span>3D STEP：{item.scan_summary?.step_count ?? 0}</span>
                        <span>BOM：{item.scan_summary?.bom_count ?? 0}</span>
                      </div>
                      {item.review_notes && (
                        <div style={{ fontSize: 12, color: item.status === 'REJECTED' ? '#fca5a5' : '#93c5fd' }}>
                          審核備註：{item.review_notes}
                        </div>
                      )}
                    </div>
                  );
                })
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
