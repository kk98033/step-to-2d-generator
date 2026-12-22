import { useCallback, useEffect, useRef, useState } from 'react';
import axios from 'axios';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Database,
  Eye,
  FileArchive,
  FolderOpen,
  FolderSearch,
  Layers,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  ShieldBan,
  ShieldCheck,
  Trash2,
  Upload,
  X,
  ZoomIn,
  ZoomOut,
} from 'lucide-react';
import { apiErrorMessage } from './AccountPortal';
import type { KbSubmissionItem } from './KbUploadModal';

const API_BASE = import.meta.env.VITE_API_BASE_URL || '';

type TabKey = 'submissions' | 'ingest' | 'batches' | 'drawings';

interface OdaStatus {
  available: boolean;
  path: string;
  xvfb_available?: boolean;
  message: string;
}

interface KbConfig {
  inbox_folder: string;
  dxf_archive_folder: string;
  oda_converter_path: string;
  oda_status: OdaStatus;
}

interface CorpusScheme {
  scheme_id: string;
  name: string;
  description: string;
  is_default: boolean;
  created_at: string;
  drawing_count: number;
  core_count: number;
}

interface IngestJobState {
  status: string;
  job_id: string | null;
  batch_id: string | null;
  stage: string;
  current: number;
  total: number;
  message: string;
  logs: string[];
  result: Record<string, any> | null;
}

interface KbStats {
  db_path: string;
  total_drawings: number;
  total_cases: number;
  eligible_cases: number;
  eligible_rate_pct: number;
  drawing_part_families: Record<string, number>;
  drawing_domains: Record<string, number>;
}

interface ScanFileEntry {
  rel_path: string;
  file_name: string;
  ext: string;
  drawing_code: string;
  clean_drawing_file: string;
  has_paired_step: boolean;
  status: string;
}

interface ScanResult {
  folder: string;
  exists: boolean;
  oda_status: OdaStatus;
  new_dxf_count: number;
  new_dwg_count: number;
  already_ingested_count: number;
  paired_step_count: number;
  total_cad_files: number;
  files: ScanFileEntry[];
  message?: string;
}

interface ImportBatch {
  batch_id: string;
  batch_name: string;
  scheme_id: string;
  scheme_name: string;
  source_folder: string;
  imported_by: string;
  imported_at: string;
  status: string;
  total_files: number;
  ingested_drawings: number;
  core_drawings: number;
  quarantined_drawings: number;
  skipped_duplicates: number;
  failed_files: number;
  total_cases: number;
  eligible_cases: number;
  live_drawings: number;
  live_eligible_cases: number;
  notes: string;
}

interface DrawingRow {
  drawing_file: string;
  part_number: string;
  title_raw: string;
  drawing_domain: string;
  drawing_domain_reason: string;
  part_family: string;
  material_raw: string;
  material_process: string;
  drawn_by: string;
  dim_count: number;
  extracted_at: string;
  batch_id: string;
  scheme_id: string;
  scheme_name: string;
  admin_disabled: number;
  total_cases: number;
  eligible_cases: number;
}

const inputStyle: React.CSSProperties = {
  background: '#111111',
  border: '1px solid #3f3f46',
  borderRadius: 4,
  color: '#e5e5e5',
  padding: '8px 10px',
  fontSize: 13,
  width: '100%',
};

const btnPrimary: React.CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: 6,
  padding: '8px 14px',
  borderRadius: 4,
  border: '1px solid #2563eb',
  background: '#2563eb',
  color: '#ffffff',
  fontSize: 13,
  fontWeight: 600,
  cursor: 'pointer',
};

const btnSecondary: React.CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: 6,
  padding: '8px 14px',
  borderRadius: 4,
  border: '1px solid #404040',
  background: '#262626',
  color: '#e5e5e5',
  fontSize: 13,
  cursor: 'pointer',
};

const btnDanger: React.CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: 5,
  padding: '5px 10px',
  borderRadius: 4,
  border: '1px solid #7f1d1d',
  background: '#2a1215',
  color: '#f87171',
  fontSize: 12,
  cursor: 'pointer',
};

const btnSmall: React.CSSProperties = {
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
};

function formatTime(iso: string | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 19).replace('T', ' ');
  return d.toLocaleString('zh-TW', { hour12: false });
}

export default function AdminKnowledgeBasePage() {
  const [tab, setTab] = useState<TabKey>('submissions');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  // Staged Web Upload & Submissions Queue state
  const [submissions, setSubmissions] = useState<KbSubmissionItem[]>([]);
  const [pendingCount, setPendingCount] = useState(0);
  const [stagingRoot, setStagingRoot] = useState('');
  const [subFilter, setSubFilter] = useState<'PENDING_REVIEW' | 'ALL'>('ALL');
  const [loadingSubs, setLoadingSubs] = useState(false);
  const [expandedSubId, setExpandedSubId] = useState<string | null>(null);
  const [actingSubId, setActingSubId] = useState<string | null>(null);

  // Admin direct web upload state
  const [uploadFiles, setUploadFiles] = useState<File[]>([]);
  const [uploadDragging, setUploadDragging] = useState(false);
  const [uploadTitle, setUploadTitle] = useState('');
  const [uploadNotes, setUploadNotes] = useState('');
  const [uploadAutoApprove, setUploadAutoApprove] = useState(true);
  const [uploadingWeb, setUploadingWeb] = useState(false);
  const [uploadWebPct, setUploadWebPct] = useState(0);

  // Overview state
  const [stats, setStats] = useState<KbStats | null>(null);
  const [config, setConfig] = useState<KbConfig | null>(null);
  const [schemes, setSchemes] = useState<CorpusScheme[]>([]);
  const [job, setJob] = useState<IngestJobState | null>(null);

  // Editable config fields
  const [inboxInput, setInboxInput] = useState('');
  const [archiveInput, setArchiveInput] = useState('');
  const [odaInput, setOdaInput] = useState('');
  const [savingConfig, setSavingConfig] = useState(false);

  // Scheme creator
  const [showNewScheme, setShowNewScheme] = useState(false);
  const [newSchemeName, setNewSchemeName] = useState('');
  const [newSchemeDesc, setNewSchemeDesc] = useState('');
  const [creatingScheme, setCreatingScheme] = useState(false);

  // Scanner + ingest form
  const [scanning, setScanning] = useState(false);
  const [scanResult, setScanResult] = useState<ScanResult | null>(null);
  const [targetSchemeId, setTargetSchemeId] = useState('COMPANY_MAIN');
  const [batchName, setBatchName] = useState('');
  const [batchNotes, setBatchNotes] = useState('');
  const [skipDuplicates, setSkipDuplicates] = useState(true);
  const [startingIngest, setStartingIngest] = useState(false);

  // Batches state
  const [batches, setBatches] = useState<ImportBatch[]>([]);
  const [loadingBatches, setLoadingBatches] = useState(false);
  const [rollingBackId, setRollingBackId] = useState<string | null>(null);

  // Drawings explorer state
  const [drawings, setDrawings] = useState<DrawingRow[]>([]);
  const [drawingsTotal, setDrawingsTotal] = useState(0);
  const [loadingDrawings, setLoadingDrawings] = useState(false);
  const [filterBatchId, setFilterBatchId] = useState('');
  const [filterSchemeId, setFilterSchemeId] = useState('');
  const [filterDomain, setFilterDomain] = useState('');
  const [filterFamily, setFilterFamily] = useState('');
  const [filterQuery, setFilterQuery] = useState('');
  const [pageOffset, setPageOffset] = useState(0);
  const pageLimit = 50;

  // SVG Preview modal state
  const [previewDrawing, setPreviewDrawing] = useState<DrawingRow | null>(null);
  const [previewZoom, setPreviewZoom] = useState(1);
  const [previewPan, setPreviewPan] = useState({ x: 0, y: 0 });
  const [previewError, setPreviewError] = useState(false);
  const dragRef = useRef<{ active: boolean; startX: number; startY: number; origX: number; origY: number }>({
    active: false,
    startX: 0,
    startY: 0,
    origX: 0,
    origY: 0,
  });

  const loadOverview = useCallback(async (syncInputs = false) => {
    try {
      const res = await axios.get(`${API_BASE}/api/admin/v3-kb/overview`);
      setStats(res.data.stats || null);
      setConfig(res.data.config || null);
      setSchemes(res.data.schemes || []);
      setJob(res.data.ingest_job || null);
      if (typeof res.data.pending_submissions_count === 'number') {
        setPendingCount(res.data.pending_submissions_count);
      }
      if (res.data.staging_root) {
        setStagingRoot(res.data.staging_root);
      }
      if (syncInputs && res.data.config) {
        setInboxInput(res.data.config.inbox_folder || '');
        setArchiveInput(res.data.config.dxf_archive_folder || '');
        setOdaInput(res.data.config.oda_converter_path || '');
      }
      setError('');
    } catch (err) {
      setError(apiErrorMessage(err, '無法載入公司圖庫總覽'));
    } finally {
      setLoading(false);
    }
  }, []);

  const loadSubmissions = useCallback(async () => {
    setLoadingSubs(true);
    try {
      const params: Record<string, string> = {};
      if (subFilter === 'PENDING_REVIEW') params.status = 'PENDING_REVIEW';
      const res = await axios.get(`${API_BASE}/api/admin/v3-kb/submissions`, { params });
      setSubmissions(res.data.submissions || []);
      setPendingCount(Number(res.data.pending_count || 0));
      if (res.data.staging_root) setStagingRoot(res.data.staging_root);
    } catch (err) {
      setError(apiErrorMessage(err, '無法載入待審投稿佇列'));
    } finally {
      setLoadingSubs(false);
    }
  }, [subFilter]);

  const loadBatches = useCallback(async () => {
    setLoadingBatches(true);
    try {
      const res = await axios.get(`${API_BASE}/api/admin/v3-kb/batches`);
      setBatches(res.data.batches || []);
    } catch (err) {
      setError(apiErrorMessage(err, '無法載入匯入批次清單'));
    } finally {
      setLoadingBatches(false);
    }
  }, []);

  const loadDrawings = useCallback(async () => {
    setLoadingDrawings(true);
    try {
      const params: Record<string, any> = { limit: pageLimit, offset: pageOffset };
      if (filterBatchId) params.batch_id = filterBatchId;
      if (filterSchemeId) params.scheme_id = filterSchemeId;
      if (filterDomain) params.domain = filterDomain;
      if (filterFamily) params.part_family = filterFamily;
      if (filterQuery.trim()) params.q = filterQuery.trim();
      const res = await axios.get(`${API_BASE}/api/admin/v3-kb/drawings`, { params });
      setDrawings(res.data.items || []);
      setDrawingsTotal(Number(res.data.total || 0));
    } catch (err) {
      setError(apiErrorMessage(err, '無法載入公司圖庫明細'));
    } finally {
      setLoadingDrawings(false);
    }
  }, [filterBatchId, filterSchemeId, filterDomain, filterFamily, filterQuery, pageOffset]);

  useEffect(() => {
    void loadOverview(true);
    void loadBatches();
    void loadSubmissions();
  }, [loadOverview, loadBatches, loadSubmissions]);

  useEffect(() => {
    if (tab === 'submissions') void loadSubmissions();
    if (tab === 'batches') void loadBatches();
    if (tab === 'drawings') void loadDrawings();
  }, [tab, loadSubmissions, loadBatches, loadDrawings]);

  // Poll ingest job while running
  const prevJobStatusRef = useRef<string>('idle');
  useEffect(() => {
    if (job?.status !== 'running') {
      if (prevJobStatusRef.current === 'running' && job && job.status !== 'running') {
        void loadOverview(false);
        void loadBatches();
        void loadSubmissions();
        if (tab === 'drawings') void loadDrawings();
      }
      prevJobStatusRef.current = job?.status || 'idle';
      return;
    }
    prevJobStatusRef.current = 'running';
    const timer = window.setInterval(async () => {
      try {
        const res = await axios.get(`${API_BASE}/api/admin/v3-kb/ingest/status`);
        setJob(res.data.job || null);
      } catch {
        // transient network hiccup; keep polling
      }
    }, 1200);
    return () => window.clearInterval(timer);
  }, [job?.status, loadOverview, loadBatches, loadSubmissions, loadDrawings, tab]);

  const handleAdminWebUpload = async () => {
    if (uploadFiles.length === 0) {
      setError('請先選擇或拖曳要上傳的 .dxf / .dwg / .stp / .step / .xlsx / .zip 檔案。');
      return;
    }
    setUploadingWeb(true);
    setUploadWebPct(5);
    setError('');
    setNotice('');
    try {
      const form = new FormData();
      uploadFiles.forEach((f) => form.append('files', f, f.name));
      form.append('title', uploadTitle.trim());
      form.append('notes', uploadNotes.trim());
      form.append('auto_approve', uploadAutoApprove ? 'true' : 'false');
      form.append('scheme_id', targetSchemeId);
      form.append('skip_duplicates', skipDuplicates ? 'true' : 'false');
      const res = await axios.post(`${API_BASE}/api/kb/submissions/upload`, form, {
        headers: { 'Content-Type': 'multipart/form-data' },
        onUploadProgress: (evt) => {
          if (evt.total && evt.total > 0) {
            setUploadWebPct(Math.min(95, Math.round((evt.loaded / evt.total) * 100)));
          }
        },
      });
      setUploadWebPct(100);
      setUploadFiles([]);
      setUploadTitle('');
      setUploadNotes('');
      if (res.data.job) setJob(res.data.job);
      setNotice(
        res.data.auto_approved
          ? `已上傳並啟動解析入庫「${res.data.submission?.title || ''}」。`
          : `已上傳至待審佇列「${res.data.submission?.title || ''}」。`,
      );
      await Promise.all([loadSubmissions(), loadOverview(false), loadBatches()]);
    } catch (err) {
      setError(apiErrorMessage(err, '網頁上傳失敗'));
    } finally {
      setUploadingWeb(false);
    }
  };

  const handleApproveSubmission = async (sub: KbSubmissionItem) => {
    setActingSubId(sub.submission_id);
    setError('');
    setNotice('');
    try {
      const res = await axios.post(
        `${API_BASE}/api/admin/v3-kb/submissions/${encodeURIComponent(sub.submission_id)}/approve`,
        {
          scheme_id: targetSchemeId,
          batch_name: sub.title,
          skip_duplicates: skipDuplicates,
        },
      );
      if (res.data.job) setJob(res.data.job);
      setNotice(`已核准「${sub.title}」並開始背景解析入庫（完成後可於「匯入批次管理」稽核或撤回）。`);
      await Promise.all([loadSubmissions(), loadOverview(false), loadBatches()]);
    } catch (err) {
      setError(apiErrorMessage(err, '核准入庫失敗'));
    } finally {
      setActingSubId(null);
    }
  };

  const handleRejectSubmission = async (sub: KbSubmissionItem) => {
    const reason = window.prompt(`請輸入退回「${sub.title}」的原因（將顯示給投稿人）：`, '圖面缺標註或非正式發行版本');
    if (reason === null) return;
    setActingSubId(sub.submission_id);
    setError('');
    setNotice('');
    try {
      await axios.post(
        `${API_BASE}/api/admin/v3-kb/submissions/${encodeURIComponent(sub.submission_id)}/reject`,
        { review_notes: reason.trim() },
      );
      setNotice(`已退回投稿「${sub.title}」。`);
      await Promise.all([loadSubmissions(), loadOverview(false)]);
    } catch (err) {
      setError(apiErrorMessage(err, '退回投稿失敗'));
    } finally {
      setActingSubId(null);
    }
  };

  const handleRescanSubmission = async (sub: KbSubmissionItem) => {
    setActingSubId(sub.submission_id);
    setError('');
    try {
      await axios.post(`${API_BASE}/api/admin/v3-kb/submissions/${encodeURIComponent(sub.submission_id)}/rescan`);
      setNotice(`已重新掃描「${sub.title}」的檔案狀態。`);
      await loadSubmissions();
    } catch (err) {
      setError(apiErrorMessage(err, '重新掃描失敗'));
    } finally {
      setActingSubId(null);
    }
  };

  const handleDeleteSubmission = async (sub: KbSubmissionItem) => {
    const ok = window.confirm(`確定要刪除暫存投稿「${sub.title}」及其暫存檔案？（不會影響已核准入庫的圖面）`);
    if (!ok) return;
    setActingSubId(sub.submission_id);
    setError('');
    try {
      await axios.delete(`${API_BASE}/api/admin/v3-kb/submissions/${encodeURIComponent(sub.submission_id)}`);
      setNotice(`已刪除暫存投稿「${sub.title}」。`);
      await Promise.all([loadSubmissions(), loadOverview(false)]);
    } catch (err) {
      setError(apiErrorMessage(err, '刪除暫存投稿失敗'));
    } finally {
      setActingSubId(null);
    }
  };

  const handleSaveConfig = async () => {
    setSavingConfig(true);
    setError('');
    setNotice('');
    try {
      const res = await axios.put(`${API_BASE}/api/admin/v3-kb/config`, {
        inbox_folder: inboxInput,
        dxf_archive_folder: archiveInput,
        oda_converter_path: odaInput,
      });
      setConfig(res.data.config);
      setNotice('資料夾與轉檔工具路徑已儲存（若目錄不存在已自動建立）。');
    } catch (err) {
      setError(apiErrorMessage(err, '儲存設定失敗'));
    } finally {
      setSavingConfig(false);
    }
  };

  const handleCreateScheme = async () => {
    if (!newSchemeName.trim()) {
      setError('請輸入方案名稱');
      return;
    }
    setCreatingScheme(true);
    setError('');
    try {
      const res = await axios.post(`${API_BASE}/api/admin/v3-kb/schemes`, {
        name: newSchemeName.trim(),
        description: newSchemeDesc.trim(),
      });
      const created: CorpusScheme = res.data.scheme;
      setNewSchemeName('');
      setNewSchemeDesc('');
      setShowNewScheme(false);
      await loadOverview(false);
      setTargetSchemeId(created.scheme_id);
      setNotice(`已建立新資料庫方案「${created.name}」。`);
    } catch (err) {
      setError(apiErrorMessage(err, '建立方案失敗'));
    } finally {
      setCreatingScheme(false);
    }
  };

  const handleScan = async () => {
    setScanning(true);
    setError('');
    setNotice('');
    try {
      const res = await axios.post(`${API_BASE}/api/admin/v3-kb/scan`, {
        folder_path: inboxInput.trim() || undefined,
      });
      setScanResult(res.data);
      if (!batchName.trim()) {
        const now = new Date();
        const tag = `${now.getFullYear()}${String(now.getMonth() + 1).padStart(2, '0')}${String(now.getDate()).padStart(2, '0')}`;
        setBatchName(`公司圖庫批次匯入_${tag}`);
      }
    } catch (err) {
      setError(apiErrorMessage(err, '掃描資料夾失敗'));
    } finally {
      setScanning(false);
    }
  };

  const handleStartIngest = async () => {
    setStartingIngest(true);
    setError('');
    setNotice('');
    try {
      const res = await axios.post(`${API_BASE}/api/admin/v3-kb/ingest`, {
        folder_path: inboxInput.trim() || undefined,
        batch_name: batchName.trim(),
        scheme_id: targetSchemeId,
        skip_duplicates: skipDuplicates,
        notes: batchNotes.trim(),
      });
      setJob(res.data.job);
      setNotice('背景批次匯入與 V3 特徵解析作業已啟動。');
    } catch (err) {
      setError(apiErrorMessage(err, '啟動批次匯入失敗'));
    } finally {
      setStartingIngest(false);
    }
  };

  const handleRollbackBatch = async (batch: ImportBatch) => {
    const ok = window.confirm(
      `確定要撤回批次「${batch.batch_name}」？\n這將從 V3 公司圖庫移除此批次匯入的 ${batch.live_drawings} 張圖面與 ${batch.live_eligible_cases} 筆可推薦公差。`,
    );
    if (!ok) return;
    setRollingBackId(batch.batch_id);
    setError('');
    setNotice('');
    try {
      const res = await axios.post(`${API_BASE}/api/admin/v3-kb/batches/${encodeURIComponent(batch.batch_id)}/rollback`);
      setNotice(`已撤回批次「${batch.batch_name}」（移除 ${res.data.deleted_drawings} 張圖面、${res.data.deleted_cases} 筆公差案例）。`);
      await Promise.all([loadOverview(false), loadBatches()]);
    } catch (err) {
      setError(apiErrorMessage(err, '撤回批次失敗'));
    } finally {
      setRollingBackId(null);
    }
  };

  const handleToggleDrawing = async (row: DrawingRow) => {
    const nextEnabled = Boolean(row.admin_disabled);
    setError('');
    try {
      await axios.patch(`${API_BASE}/api/admin/v3-kb/drawings/${encodeURIComponent(row.drawing_file)}`, {
        enabled: nextEnabled,
      });
      setNotice(`已${nextEnabled ? '重新啟用' : '隔離停用'}圖面 ${row.drawing_file}。`);
      await Promise.all([loadDrawings(), loadOverview(false)]);
    } catch (err) {
      setError(apiErrorMessage(err, '更新圖面狀態失敗'));
    }
  };

  const handleDeleteDrawing = async (row: DrawingRow) => {
    const ok = window.confirm(`確定要永久刪除公司圖庫中的「${row.drawing_file}」及其 ${row.total_cases} 筆解析紀錄？`);
    if (!ok) return;
    setError('');
    try {
      await axios.delete(`${API_BASE}/api/admin/v3-kb/drawings/${encodeURIComponent(row.drawing_file)}`);
      setNotice(`已刪除圖面 ${row.drawing_file}。`);
      await Promise.all([loadDrawings(), loadOverview(false), loadBatches()]);
    } catch (err) {
      setError(apiErrorMessage(err, '刪除圖面失敗'));
    }
  };

  const openPreview = (row: DrawingRow) => {
    setPreviewDrawing(row);
    setPreviewZoom(1);
    setPreviewPan({ x: 0, y: 0 });
    setPreviewError(false);
  };

  const coreCount = stats?.drawing_domains?.CORE_MECHANICAL ?? 0;
  const quarantinedCount = Math.max(0, (stats?.total_drawings ?? 0) - coreCount);
  const familyOptions = Object.keys(stats?.drawing_part_families || {}).sort();
  const isRunning = job?.status === 'running';
  const progressPct = job && job.total > 0 ? Math.min(100, Math.round((job.current / job.total) * 100)) : 0;

  if (loading) {
    return <div className="admin-page" role="status">正在載入公司圖庫管理中心…</div>;
  }

  return (
    <div className="admin-page">
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: 12 }}>
        <div>
          <h1>公司圖庫與批次匯入管理</h1>
          <p className="admin-description">
            設定伺服器待匯入資料夾，將業主新上傳之 2D 圖面（.dxf / .dwg）與選配 .stp 經 V3 特徵演算法自動解析、分域檢疫並納入公司參考資料庫。
            匯入批次僅供管理員稽核追蹤與一鍵撤回；工程師推薦時系統會跨批次依零件大類自動檢索最佳公差與標註規則。
          </p>
        </div>
        <button type="button" style={btnSecondary} onClick={() => { void loadOverview(false); void loadBatches(); void loadSubmissions(); if (tab === 'drawings') void loadDrawings(); }}>
          <RefreshCw size={14} />重新整理
        </button>
      </div>

      {error && (
        <div style={{ padding: '10px 14px', border: '1px solid #991b1b', background: '#2a1215', color: '#fca5a5', borderRadius: 4, fontSize: 13, display: 'flex', alignItems: 'center', gap: 8 }}>
          <AlertTriangle size={16} />
          <span>{error}</span>
        </div>
      )}
      {notice && (
        <div style={{ padding: '10px 14px', border: '1px solid #166534', background: '#0f291a', color: '#86efac', borderRadius: 4, fontSize: 13, display: 'flex', alignItems: 'center', gap: 8 }}>
          <CheckCircle2 size={16} />
          <span>{notice}</span>
        </div>
      )}

      {/* Top KPI Summary Cards */}
      <div className="admin-metrics">
        <div className="admin-card">
          <span>公司圖庫總圖面數</span>
          <strong>{(stats?.total_drawings ?? 0).toLocaleString()}</strong>
        </div>
        <div className="admin-card">
          <span>核心機械件（參與推薦）</span>
          <strong style={{ color: '#60a5fa' }}>{coreCount.toLocaleString()}</strong>
        </div>
        <div className="admin-card">
          <span>自動檢疫／已隔離</span>
          <strong style={{ color: '#fbbf24' }}>{quarantinedCount.toLocaleString()}</strong>
        </div>
        <div className="admin-card">
          <span>可檢索公差案例數</span>
          <strong style={{ color: '#4ade80' }}>{(stats?.eligible_cases ?? 0).toLocaleString()}</strong>
        </div>
        <div className="admin-card">
          <span>待審網頁投稿</span>
          <strong style={{ color: pendingCount > 0 ? '#fbbf24' : '#a3a3a3' }}>{pendingCount}</strong>
        </div>
        <div className="admin-card">
          <span>資料庫方案 / 匯入批次</span>
          <strong>{schemes.length} / {batches.length}</strong>
        </div>
      </div>

      {/* Sub-tabs */}
      <div style={{ display: 'flex', gap: 6, borderBottom: '1px solid #333', paddingBottom: 0, flexWrap: 'wrap' }}>
        {([
          { key: 'submissions', label: `網頁上傳與待審佇列${pendingCount > 0 ? `（${pendingCount} 待審）` : ''}`, icon: Upload },
          { key: 'ingest', label: '伺服器資料夾掃描', icon: FolderSearch },
          { key: 'batches', label: `匯入批次管理（${batches.length}）`, icon: Layers },
          { key: 'drawings', label: '公司圖庫內容管理', icon: Database },
        ] as const).map(({ key, label, icon: Icon }) => {
          const active = tab === key;
          return (
            <button
              key={key}
              type="button"
              onClick={() => setTab(key)}
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 7,
                padding: '10px 16px',
                background: active ? '#262626' : 'transparent',
                color: active ? '#ffffff' : '#a3a3a3',
                border: 'none',
                borderBottom: active ? '2px solid #2563eb' : '2px solid transparent',
                fontSize: 13,
                fontWeight: active ? 600 : 400,
                cursor: 'pointer',
              }}
            >
              <Icon size={15} />
              {label}
            </button>
          );
        })}
      </div>

      {/* TAB 0: WEB UPLOAD & STAGED REVIEW QUEUE */}
      {tab === 'submissions' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          {/* Direct Admin Web Upload Card */}
          <div className="admin-card">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12, flexWrap: 'wrap', gap: 8 }}>
              <h2 style={{ margin: 0, display: 'flex', alignItems: 'center', gap: 8 }}>
                <Upload size={16} color="#60a5fa" />
                網頁直接上傳新公司圖面／3D 模型／BOM（免 SSH）
              </h2>
              {stagingRoot && (
                <span style={{ fontSize: 11, color: '#a3a3a3', fontFamily: 'monospace' }}>
                  暫存空間：{stagingRoot}
                </span>
              )}
            </div>

            <div
              onDragOver={(e) => { e.preventDefault(); setUploadDragging(true); }}
              onDragLeave={() => setUploadDragging(false)}
              onDrop={(e) => {
                e.preventDefault();
                setUploadDragging(false);
                if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
                  const incoming = Array.from(e.dataTransfer.files);
                  setUploadFiles((prev) => [...prev, ...incoming]);
                }
              }}
              style={{
                border: `2px dashed ${uploadDragging ? '#2563eb' : '#404040'}`,
                background: uploadDragging ? '#172554' : '#111111',
                borderRadius: 6,
                padding: '18px 14px',
                textAlign: 'center',
                marginBottom: 12,
              }}
            >
              <div style={{ fontSize: 13, fontWeight: 600, color: '#f5f5f5', marginBottom: 4 }}>
                拖曳檔案至此處，或點擊選取多檔／ZIP（支援 .dxf、.dwg、.stp、.step、.xlsx、.xls、.zip）
              </div>
              <div style={{ fontSize: 12, color: '#a3a3a3', marginBottom: 10 }}>
                2D DXF 會自動解析入庫與歸檔預覽；3D STEP 會封存至 step_reference；BOM Excel 會自動匯入 BOM 系統。
              </div>
              <label style={{ ...btnSecondary, display: 'inline-flex' }}>
                <FileArchive size={14} />
                選擇檔案
                <input
                  type="file"
                  multiple
                  accept=".dxf,.dwg,.stp,.step,.xlsx,.xls,.zip"
                  style={{ display: 'none' }}
                  onChange={(e) => {
                    if (e.target.files) setUploadFiles((prev) => [...prev, ...Array.from(e.target.files!)]);
                    e.target.value = '';
                  }}
                />
              </label>
            </div>

            {uploadFiles.length > 0 && (
              <div style={{ background: '#111111', border: '1px solid #333', borderRadius: 4, padding: 10, marginBottom: 12 }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12, marginBottom: 6 }}>
                  <span>已選取 {uploadFiles.length} 個檔案</span>
                  <button type="button" onClick={() => setUploadFiles([])} style={{ background: 'transparent', border: 'none', color: '#f87171', cursor: 'pointer', fontSize: 12 }}>
                    清空
                  </button>
                </div>
                <div style={{ maxHeight: 110, overflowY: 'auto', display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                  {uploadFiles.map((f, i) => (
                    <span key={`${f.name}-${i}`} style={{ fontSize: 11, padding: '3px 8px', background: '#1f1f1f', border: '1px solid #333', borderRadius: 4 }}>
                      {f.name}
                    </span>
                  ))}
                </div>
              </div>
            )}

            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(210px, 1fr))', gap: 10, marginBottom: 12 }}>
              <div>
                <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 5 }}>批次標題（選填）</label>
                <input type="text" value={uploadTitle} onChange={(e) => setUploadTitle(e.target.value)} placeholder="例如：202612_新機種風扇與熱管" style={inputStyle} />
              </div>
              <div>
                <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 5 }}>目標資料庫方案</label>
                <select value={targetSchemeId} onChange={(e) => setTargetSchemeId(e.target.value)} style={inputStyle}>
                  {schemes.map((s) => (
                    <option key={s.scheme_id} value={s.scheme_id}>{s.name}</option>
                  ))}
                </select>
              </div>
              <div>
                <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 5 }}>備註（選填）</label>
                <input type="text" value={uploadNotes} onChange={(e) => setUploadNotes(e.target.value)} placeholder="來源部門或版次說明" style={inputStyle} />
              </div>
            </div>

            {uploadingWeb && (
              <div style={{ marginBottom: 12 }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12, marginBottom: 4 }}>
                  <span>上傳與預檢中…</span>
                  <span>{uploadWebPct}%</span>
                </div>
                <div style={{ height: 6, background: '#262626', borderRadius: 3, overflow: 'hidden' }}>
                  <div style={{ width: `${uploadWebPct}%`, height: '100%', background: '#2563eb' }} />
                </div>
              </div>
            )}

            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 10 }}>
              <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 13, color: '#d4d4d4', cursor: 'pointer' }}>
                <input type="checkbox" checked={uploadAutoApprove} onChange={(e) => setUploadAutoApprove(e.target.checked)} />
                上傳後立即核准並啟動背景解析入庫（取消勾選則先留置於下方待審佇列）
              </label>
              <button
                type="button"
                style={{ ...btnPrimary, opacity: uploadingWeb || uploadFiles.length === 0 ? 0.6 : 1 }}
                disabled={uploadingWeb || uploadFiles.length === 0}
                onClick={() => void handleAdminWebUpload()}
              >
                <Upload size={14} />
                {uploadingWeb ? '上傳中…' : uploadAutoApprove ? '上傳並立即解析入庫' : '上傳至待審佇列'}
              </button>
            </div>
          </div>

          {/* Live Ingest Job Progress when running */}
          {job && job.status !== 'idle' && (
            <div className="admin-card">
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
                <h2 style={{ margin: 0, fontSize: 14 }}>
                  背景解析入庫進度：{job.status === 'running' ? '執行中' : job.status === 'completed' ? '已完成' : '發生錯誤'}
                </h2>
                <span style={{ fontSize: 12, color: '#a3a3a3' }}>{job.current} / {job.total}（{progressPct}%）</span>
              </div>
              <div style={{ height: 8, background: '#262626', borderRadius: 4, overflow: 'hidden', marginBottom: 8 }}>
                <div style={{ width: `${job.status === 'completed' ? 100 : progressPct}%`, height: '100%', background: job.status === 'error' ? '#dc2626' : job.status === 'completed' ? '#16a34a' : '#2563eb' }} />
              </div>
              <div style={{ fontSize: 12, color: '#d4d4d4' }}>{job.message}</div>
            </div>
          )}

          {/* Company Staff Pending & Historical Submissions Queue */}
          <div className="admin-card">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 14, flexWrap: 'wrap', gap: 10 }}>
              <h2 style={{ margin: 0, display: 'flex', alignItems: 'center', gap: 8 }}>
                <Clock size={16} color="#fbbf24" />
                公司人員待審投稿佇列
              </h2>
              <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                <button
                  type="button"
                  style={subFilter === 'PENDING_REVIEW' ? btnPrimary : btnSmall}
                  onClick={() => setSubFilter('PENDING_REVIEW')}
                >
                  僅看待審（{pendingCount}）
                </button>
                <button
                  type="button"
                  style={subFilter === 'ALL' ? btnPrimary : btnSmall}
                  onClick={() => setSubFilter('ALL')}
                >
                  全部紀錄
                </button>
                <button type="button" style={btnSmall} onClick={() => void loadSubmissions()} disabled={loadingSubs}>
                  <RefreshCw size={12} />重新整理
                </button>
              </div>
            </div>

            {loadingSubs ? (
              <div style={{ padding: 20, color: '#a3a3a3', fontSize: 13 }}>正在載入投稿佇列…</div>
            ) : submissions.length === 0 ? (
              <div style={{ padding: 28, textAlign: 'center', color: '#737373', fontSize: 13, background: '#111111', borderRadius: 6, border: '1px solid #262626' }}>
                目前沒有{subFilter === 'PENDING_REVIEW' ? '待審核的' : ''}網頁投稿紀錄。公司工程師可從 DrawBridge 首頁「上傳公司參考資料」送件到此處審核。
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {submissions.map((sub) => {
                  const expanded = expandedSubId === sub.submission_id;
                  const busy = actingSubId === sub.submission_id;
                  const s = sub.scan_summary;
                  const statusMeta =
                    sub.status === 'APPROVED'
                      ? { label: '已核准入庫', bg: '#0f291a', border: '#166534', color: '#86efac' }
                      : sub.status === 'INGESTING'
                        ? { label: '解析入庫中', bg: '#172554', border: '#2563eb', color: '#bfdbfe' }
                        : sub.status === 'REJECTED'
                          ? { label: '已退回', bg: '#2a1215', border: '#991b1b', color: '#fca5a5' }
                          : sub.status === 'FAILED'
                            ? { label: '匯入失敗', bg: '#2a1215', border: '#991b1b', color: '#fca5a5' }
                            : { label: '待審核', bg: '#262112', border: '#a16207', color: '#fde68a' };
                  return (
                    <div
                      key={sub.submission_id}
                      style={{
                        background: '#111111',
                        border: '1px solid #333333',
                        borderRadius: 6,
                        padding: 14,
                        display: 'flex',
                        flexDirection: 'column',
                        gap: 10,
                      }}
                    >
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 12, flexWrap: 'wrap' }}>
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                            <strong style={{ fontSize: 14, color: '#ffffff' }}>{sub.title}</strong>
                            <span style={{ fontSize: 11, padding: '2px 8px', borderRadius: 3, background: statusMeta.bg, border: `1px solid ${statusMeta.border}`, color: statusMeta.color, fontWeight: 600 }}>
                              {statusMeta.label}
                            </span>
                            <span style={{ fontSize: 11, color: '#a3a3a3', fontFamily: 'monospace' }}>{sub.submission_id}</span>
                          </div>
                          <div style={{ fontSize: 12, color: '#a3a3a3' }}>
                            投稿人：{sub.submitted_by_name}（{sub.submitted_by_email || sub.submitted_by_role}） · 時間：{formatTime(sub.created_at)}
                            {sub.reviewed_by ? ` · 審核：${sub.reviewed_by}` : ''}
                          </div>
                          {sub.notes && <div style={{ fontSize: 12, color: '#d4d4d4' }}>說明：{sub.notes}</div>}
                          {sub.review_notes && <div style={{ fontSize: 12, color: sub.status === 'REJECTED' ? '#fca5a5' : '#93c5fd' }}>審核意見：{sub.review_notes}</div>}
                        </div>

                        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                          {(sub.status === 'PENDING_REVIEW' || sub.status === 'FAILED' || sub.status === 'REJECTED') && (
                            <button
                              type="button"
                              style={{ ...btnPrimary, padding: '6px 12px', fontSize: 12, opacity: busy || isRunning ? 0.6 : 1 }}
                              disabled={busy || isRunning}
                              onClick={() => void handleApproveSubmission(sub)}
                            >
                              <ShieldCheck size={13} />核准並解析入庫
                            </button>
                          )}
                          <button type="button" style={btnSmall} disabled={busy} onClick={() => void handleRescanSubmission(sub)}>
                            <RefreshCw size={12} />重掃
                          </button>
                          {sub.status === 'PENDING_REVIEW' && (
                            <button type="button" style={btnDanger} disabled={busy} onClick={() => void handleRejectSubmission(sub)}>
                              <ShieldBan size={12} />退回
                            </button>
                          )}
                          {sub.status !== 'INGESTING' && (
                            <button type="button" style={btnDanger} disabled={busy} onClick={() => void handleDeleteSubmission(sub)}>
                              <Trash2 size={12} />刪除暫存
                            </button>
                          )}
                        </div>
                      </div>

                      <div style={{ display: 'flex', gap: 14, flexWrap: 'wrap', fontSize: 12, color: '#d4d4d4', padding: '8px 10px', background: '#171717', borderRadius: 4, border: '1px solid #262626' }}>
                        <span>總檔數：<strong>{sub.saved_file_count}</strong></span>
                        <span style={{ color: '#60a5fa' }}>新 DXF：<strong>{s?.new_dxf_count ?? 0}</strong></span>
                        <span style={{ color: '#fbbf24' }}>新 DWG：<strong>{s?.new_dwg_count ?? 0}</strong></span>
                        <span style={{ color: '#4ade80' }}>3D STEP：<strong>{s?.step_count ?? 0}</strong>（已配對 {s?.paired_step_count ?? 0}）</span>
                        <span style={{ color: '#c084fc' }}>BOM Excel：<strong>{s?.bom_count ?? 0}</strong></span>
                        <span style={{ color: '#a3a3a3' }}>已重複：<strong>{s?.already_ingested_count ?? 0}</strong></span>
                        <button
                          type="button"
                          onClick={() => setExpandedSubId(expanded ? null : sub.submission_id)}
                          style={{ marginLeft: 'auto', background: 'transparent', border: 'none', color: '#93c5fd', cursor: 'pointer', display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 12 }}
                        >
                          {expanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                          {expanded ? '收合檔案明細' : '展開檔案明細'}
                        </button>
                      </div>

                      {expanded && (
                        <div style={{ maxHeight: 220, overflowY: 'auto', border: '1px solid #262626', borderRadius: 4 }}>
                          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
                            <thead>
                              <tr style={{ background: '#1a1a1a', color: '#a3a3a3', textAlign: 'left' }}>
                                <th style={{ padding: '6px 8px' }}>檔案名稱</th>
                                <th style={{ padding: '6px 8px' }}>識別圖號</th>
                                <th style={{ padding: '6px 8px' }}>格式</th>
                                <th style={{ padding: '6px 8px' }}>配對 STEP</th>
                                <th style={{ padding: '6px 8px' }}>預檢狀態</th>
                              </tr>
                            </thead>
                            <tbody>
                              {(s?.files || []).map((f, idx) => (
                                <tr key={`${f.relative_path}-${idx}`} style={{ borderTop: '1px solid #262626' }}>
                                  <td style={{ padding: '6px 8px' }}>{f.filename}</td>
                                  <td style={{ padding: '6px 8px', fontFamily: 'monospace' }}>{f.derived_code}</td>
                                  <td style={{ padding: '6px 8px' }}>{f.ext}</td>
                                  <td style={{ padding: '6px 8px' }}>{f.has_step ? '有' : '—'}</td>
                                  <td style={{ padding: '6px 8px', color: f.status === 'NEW_DXF' || f.status === 'NEW_DWG' ? '#4ade80' : f.status === 'NEEDS_ODA' ? '#fbbf24' : '#a3a3a3' }}>
                                    {f.status}
                                  </td>
                                </tr>
                              ))}
                              {(s?.files || []).length === 0 && (
                                <tr>
                                  <td colSpan={5} style={{ padding: '8px', color: '#a3a3a3' }}>
                                    此批次僅包含 3D STEP（{s?.step_count ?? 0}）或 BOM Excel（{s?.bom_count ?? 0}）。
                                  </td>
                                </tr>
                              )}
                            </tbody>
                          </table>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      )}

      {/* TAB 1: FOLDER SCAN & BATCH INGEST */}
      {tab === 'ingest' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          {/* Folder & ODA Config */}
          <div className="admin-card">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 14, flexWrap: 'wrap', gap: 8 }}>
              <h2 style={{ margin: 0, display: 'flex', alignItems: 'center', gap: 8 }}>
                <FolderOpen size={16} color="#60a5fa" />
                伺服器收件匣與轉檔設定
              </h2>
              {config?.oda_status && (
                <span
                  style={{
                    fontSize: 12,
                    padding: '4px 10px',
                    borderRadius: 4,
                    border: `1px solid ${config.oda_status.available ? '#166534' : '#92400e'}`,
                    background: config.oda_status.available ? '#0f291a' : '#21180d',
                    color: config.oda_status.available ? '#86efac' : '#fbbf24',
                  }}
                >
                  {config.oda_status.available ? 'ODAFileConverter 已就緒（支援 .dwg + .dxf）' : 'DXF 直讀模式（未偵測到 ODAFileConverter）'}
                </span>
              )}
            </div>

            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(280px, 1fr))', gap: 12 }}>
              <div>
                <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 6 }}>
                  業主資料上傳收件匣路徑（Inbox Folder）
                </label>
                <input
                  type="text"
                  value={inboxInput}
                  onChange={e => setInboxInput(e.target.value)}
                  placeholder="/data/drawbridge/inbox"
                  style={inputStyle}
                />
              </div>
              <div>
                <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 6 }}>
                  原圖 DXF 歸檔路徑（供網頁「預覽原圖」溯源）
                </label>
                <input
                  type="text"
                  value={archiveInput}
                  onChange={e => setArchiveInput(e.target.value)}
                  placeholder="/data/drawbridge/v3_historical/dxf_reference"
                  style={inputStyle}
                />
              </div>
              <div>
                <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 6 }}>
                  ODAFileConverter 執行檔路徑（選填，自動偵測空白即可）
                </label>
                <input
                  type="text"
                  value={odaInput}
                  onChange={e => setOdaInput(e.target.value)}
                  placeholder="留空則自動偵測系統或 ~/drawbridge-tools/ODAFileConverter"
                  style={inputStyle}
                />
              </div>
            </div>

            {config?.oda_status?.message && (
              <p style={{ margin: '10px 0 0', fontSize: 12, color: '#a3a3a3' }}>
                {config.oda_status.message}
              </p>
            )}

            <div style={{ marginTop: 14, display: 'flex', gap: 10, flexWrap: 'wrap' }}>
              <button type="button" style={btnSecondary} onClick={handleSaveConfig} disabled={savingConfig}>
                <Save size={14} />{savingConfig ? '儲存中…' : '儲存資料夾設定'}
              </button>
              <button type="button" style={btnPrimary} onClick={handleScan} disabled={scanning}>
                <FolderSearch size={14} />{scanning ? '掃描中…' : '掃描收件匣待匯入檔案'}
              </button>
            </div>
          </div>

          {/* Scan Result + Ingest Execution */}
          <div className="admin-card">
            <h2 style={{ margin: '0 0 14px', display: 'flex', alignItems: 'center', gap: 8 }}>
              <Play size={16} color="#60a5fa" />
              批次匯入與 V3 特徵解析設定
            </h2>

            {scanResult && (
              <div style={{ marginBottom: 16 }}>
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))', gap: 10, marginBottom: 12 }}>
                  <div style={{ background: '#111111', border: '1px solid #333', borderRadius: 4, padding: 12 }}>
                    <div style={{ fontSize: 11, color: '#a3a3a3' }}>待匯入新 .dxf</div>
                    <div style={{ fontSize: 22, fontWeight: 700, color: '#60a5fa', marginTop: 4 }}>{scanResult.new_dxf_count}</div>
                  </div>
                  <div style={{ background: '#111111', border: '1px solid #333', borderRadius: 4, padding: 12 }}>
                    <div style={{ fontSize: 11, color: '#a3a3a3' }}>待匯入新 .dwg</div>
                    <div style={{ fontSize: 22, fontWeight: 700, color: scanResult.oda_status?.available ? '#4ade80' : '#fbbf24', marginTop: 4 }}>{scanResult.new_dwg_count}</div>
                  </div>
                  <div style={{ background: '#111111', border: '1px solid #333', borderRadius: 4, padding: 12 }}>
                    <div style={{ fontSize: 11, color: '#a3a3a3' }}>已存在於圖庫（重複）</div>
                    <div style={{ fontSize: 22, fontWeight: 700, color: '#a3a3a3', marginTop: 4 }}>{scanResult.already_ingested_count}</div>
                  </div>
                  <div style={{ background: '#111111', border: '1px solid #333', borderRadius: 4, padding: 12 }}>
                    <div style={{ fontSize: 11, color: '#a3a3a3' }}>配對 .stp 3D 模型</div>
                    <div style={{ fontSize: 22, fontWeight: 700, color: '#e5e5e5', marginTop: 4 }}>{scanResult.paired_step_count}</div>
                  </div>
                </div>

                {scanResult.message && (
                  <div className="admin-notice" style={{ marginBottom: 12 }}>{scanResult.message}</div>
                )}

                {scanResult.files.length > 0 && (
                  <div style={{ maxHeight: 220, overflowY: 'auto', border: '1px solid #333', borderRadius: 4, background: '#111111' }}>
                    <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
                      <thead>
                        <tr style={{ background: '#1f1f1f', color: '#a3a3a3', textAlign: 'left' }}>
                          <th style={{ padding: '7px 10px' }}>相對路徑</th>
                          <th style={{ padding: '7px 10px' }}>識別圖號</th>
                          <th style={{ padding: '7px 10px' }}>格式</th>
                          <th style={{ padding: '7px 10px' }}>配對 STEP</th>
                          <th style={{ padding: '7px 10px' }}>掃描狀態</th>
                        </tr>
                      </thead>
                      <tbody>
                        {scanResult.files.slice(0, 100).map((f, idx) => (
                          <tr key={`${f.rel_path}-${idx}`} style={{ borderTop: '1px solid #262626' }}>
                            <td style={{ padding: '6px 10px', color: '#d4d4d4' }}>{f.rel_path}</td>
                            <td style={{ padding: '6px 10px', fontFamily: 'monospace', color: '#93c5fd' }}>{f.drawing_code}</td>
                            <td style={{ padding: '6px 10px', textTransform: 'uppercase' }}>{f.ext}</td>
                            <td style={{ padding: '6px 10px', color: f.has_paired_step ? '#4ade80' : '#737373' }}>
                              {f.has_paired_step ? '有 (.stp)' : '無'}
                            </td>
                            <td style={{ padding: '6px 10px' }}>
                              {f.status === 'READY' && <span style={{ color: '#4ade80' }}>可匯入</span>}
                              {f.status === 'ALREADY_IMPORTED' && <span style={{ color: '#a3a3a3' }}>已匯入（略過）</span>}
                              {f.status === 'NEEDS_ODA' && <span style={{ color: '#fbbf24' }}>需安裝 ODA 轉檔</span>}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            )}

            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))', gap: 12 }}>
              <div>
                <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 6 }}>
                  匯入目標資料庫方案（Scheme）
                </label>
                <div style={{ display: 'flex', gap: 6 }}>
                  <select
                    value={targetSchemeId}
                    onChange={e => setTargetSchemeId(e.target.value)}
                    style={inputStyle}
                  >
                    {schemes.map(s => (
                      <option key={s.scheme_id} value={s.scheme_id}>
                        {s.name}（{s.core_count} 核心圖）
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    style={{ ...btnSecondary, whiteSpace: 'nowrap', padding: '0 10px' }}
                    onClick={() => setShowNewScheme(v => !v)}
                    title="新增資料庫方案"
                  >
                    <Plus size={14} />新增方案
                  </button>
                </div>
              </div>

              <div>
                <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 6 }}>
                  本次匯入批次名稱（供日後稽核與撤回）
                </label>
                <input
                  type="text"
                  value={batchName}
                  onChange={e => setBatchName(e.target.value)}
                  placeholder="例如：2026Q4_力致新機種鼓風機圖庫"
                  style={inputStyle}
                />
              </div>

              <div>
                <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 6 }}>
                  備註（選填）
                </label>
                <input
                  type="text"
                  value={batchNotes}
                  onChange={e => setBatchNotes(e.target.value)}
                  placeholder="來源部門、機種系列或說明"
                  style={inputStyle}
                />
              </div>
            </div>

            {showNewScheme && (
              <div style={{ marginTop: 12, padding: 12, border: '1px solid #3f3f46', borderRadius: 4, background: '#111111', display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'flex-end' }}>
                <div style={{ flex: '1 1 200px' }}>
                  <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 4 }}>新方案名稱</label>
                  <input
                    type="text"
                    value={newSchemeName}
                    onChange={e => setNewSchemeName(e.target.value)}
                    placeholder="例如：客戶A專案專用庫"
                    style={inputStyle}
                  />
                </div>
                <div style={{ flex: '2 1 260px' }}>
                  <label style={{ display: 'block', fontSize: 12, color: '#a3a3a3', marginBottom: 4 }}>方案說明（選填）</label>
                  <input
                    type="text"
                    value={newSchemeDesc}
                    onChange={e => setNewSchemeDesc(e.target.value)}
                    placeholder="此方案用途說明"
                    style={inputStyle}
                  />
                </div>
                <button type="button" style={btnPrimary} onClick={handleCreateScheme} disabled={creatingScheme}>
                  {creatingScheme ? '建立中…' : '確認建立'}
                </button>
                <button type="button" style={btnSecondary} onClick={() => setShowNewScheme(false)}>取消</button>
              </div>
            )}

            <div style={{ marginTop: 14, display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 12 }}>
              <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 13, color: '#d4d4d4', cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={skipDuplicates}
                  onChange={e => setSkipDuplicates(e.target.checked)}
                />
                自動略過資料庫中已存在的重複圖號（推薦開啟，避免重複解析）
              </label>

              <button
                type="button"
                style={{ ...btnPrimary, opacity: isRunning || startingIngest ? 0.6 : 1 }}
                onClick={handleStartIngest}
                disabled={isRunning || startingIngest}
              >
                <Play size={14} />
                {isRunning ? '批次匯入執行中…' : startingIngest ? '正在啟動…' : '開始批次匯入並分析'}
              </button>
            </div>
          </div>

          {/* Background Job Status & Live Log */}
          {job && job.status !== 'idle' && (
            <div className="admin-card">
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
                <h2 style={{ margin: 0, fontSize: 14 }}>
                  背景匯入作業進度：{job.status === 'running' ? '執行中' : job.status === 'completed' ? '已完成' : '發生錯誤'}
                </h2>
                <span style={{ fontSize: 12, color: '#a3a3a3' }}>
                  {job.current} / {job.total}（{progressPct}%）
                </span>
              </div>
              <div style={{ height: 8, background: '#262626', borderRadius: 4, overflow: 'hidden', marginBottom: 10 }}>
                <div
                  style={{
                    height: '100%',
                    width: `${job.status === 'completed' ? 100 : progressPct}%`,
                    background: job.status === 'failed' ? '#dc2626' : job.status === 'completed' ? '#16a34a' : '#2563eb',
                    transition: 'width 0.25s ease',
                  }}
                />
              </div>
              <div style={{ fontSize: 13, color: '#e5e5e5', marginBottom: 10 }}>{job.message}</div>
              {job.logs && job.logs.length > 0 && (
                <pre
                  style={{
                    margin: 0,
                    padding: 10,
                    background: '#0a0a0a',
                    border: '1px solid #262626',
                    borderRadius: 4,
                    fontSize: 11,
                    color: '#a3a3a3',
                    maxHeight: 180,
                    overflowY: 'auto',
                    whiteSpace: 'pre-wrap',
                  }}
                >
                  {job.logs.join('\n')}
                </pre>
              )}
            </div>
          )}
        </div>
      )}

      {/* TAB 2: IMPORT BATCHES AUDIT & ROLLBACK */}
      {tab === 'batches' && (
        <div className="admin-card">
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 14 }}>
            <h2 style={{ margin: 0 }}>歷史匯入批次紀錄（管理員稽核與撤回）</h2>
            <button type="button" style={btnSmall} onClick={() => void loadBatches()} disabled={loadingBatches}>
              <RefreshCw size={13} />重新整理
            </button>
          </div>
          <p className="admin-description" style={{ marginBottom: 14 }}>
            每次透過資料夾批次匯入都會建立一筆獨立批次紀錄。若某批匯入的檔案品質有誤或夾雜大量非標準圖面，可點選「檢視此批圖面」核查，或一鍵「撤回整批」完整回滾該批次匯入的圖面與公差案例。
          </p>

          <div style={{ overflowX: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13 }}>
              <thead>
                <tr style={{ background: '#202020', color: '#a3a3a3', textAlign: 'left' }}>
                  <th style={{ padding: '9px 10px' }}>批次名稱 / 編號</th>
                  <th style={{ padding: '9px 10px' }}>匯入時間</th>
                  <th style={{ padding: '9px 10px' }}>目標方案</th>
                  <th style={{ padding: '9px 10px' }}>核心 / 隔離 / 失敗</th>
                  <th style={{ padding: '9px 10px' }}>有效公差數</th>
                  <th style={{ padding: '9px 10px' }}>狀態</th>
                  <th style={{ padding: '9px 10px', textAlign: 'right' }}>管理操作</th>
                </tr>
              </thead>
              <tbody>
                {batches.map(b => {
                  const isInit = b.batch_id === 'INITIAL_CORPUS';
                  const rolledBack = b.status === 'ROLLED_BACK';
                  return (
                    <tr key={b.batch_id} style={{ borderTop: '1px solid #262626' }}>
                      <td style={{ padding: '10px' }}>
                        <div style={{ fontWeight: 600, color: '#e5e5e5' }}>{b.batch_name}</div>
                        <div style={{ fontSize: 11, color: '#737373', fontFamily: 'monospace' }}>{b.batch_id}</div>
                        {b.source_folder && (
                          <div style={{ fontSize: 11, color: '#858585', marginTop: 2 }}>{b.source_folder}</div>
                        )}
                      </td>
                      <td style={{ padding: '10px', fontSize: 12, color: '#a3a3a3', whiteSpace: 'nowrap' }}>
                        {formatTime(b.imported_at)}
                        <div style={{ fontSize: 11, color: '#737373' }}>{b.imported_by || 'SYSTEM'}</div>
                      </td>
                      <td style={{ padding: '10px', fontSize: 12 }}>{b.scheme_name || b.scheme_id}</td>
                      <td style={{ padding: '10px', fontSize: 12, whiteSpace: 'nowrap' }}>
                        <span style={{ color: '#60a5fa' }}>{b.core_drawings}</span>
                        {' / '}
                        <span style={{ color: '#fbbf24' }}>{b.quarantined_drawings}</span>
                        {' / '}
                        <span style={{ color: b.failed_files > 0 ? '#f87171' : '#737373' }}>{b.failed_files}</span>
                        <div style={{ fontSize: 11, color: '#737373' }}>現存 {b.live_drawings} 張</div>
                      </td>
                      <td style={{ padding: '10px', fontWeight: 600, color: '#4ade80' }}>
                        {(b.live_eligible_cases ?? b.eligible_cases ?? 0).toLocaleString()}
                      </td>
                      <td style={{ padding: '10px', fontSize: 12 }}>
                        <span
                          style={{
                            padding: '3px 8px',
                            borderRadius: 4,
                            background: rolledBack ? '#262626' : b.status === 'COMPLETED' ? '#0f291a' : '#21180d',
                            color: rolledBack ? '#a3a3a3' : b.status === 'COMPLETED' ? '#86efac' : '#fbbf24',
                            border: `1px solid ${rolledBack ? '#404040' : b.status === 'COMPLETED' ? '#166534' : '#92400e'}`,
                          }}
                        >
                          {b.status === 'COMPLETED' ? '已完成' : b.status === 'ROLLED_BACK' ? '已撤回' : b.status}
                        </span>
                      </td>
                      <td style={{ padding: '10px', textAlign: 'right', whiteSpace: 'nowrap' }}>
                        <div style={{ display: 'inline-flex', gap: 6 }}>
                          <button
                            type="button"
                            style={btnSmall}
                            onClick={() => {
                              setFilterBatchId(b.batch_id);
                              setPageOffset(0);
                              setTab('drawings');
                            }}
                          >
                            <Eye size={13} />檢視此批圖面
                          </button>
                          <button
                            type="button"
                            style={{ ...btnDanger, opacity: isInit || rolledBack ? 0.4 : 1, cursor: isInit || rolledBack ? 'not-allowed' : 'pointer' }}
                            disabled={isInit || rolledBack || rollingBackId === b.batch_id}
                            title={isInit ? '初始基準圖庫不可整批撤回，請改用單張隔離' : '撤回此批次匯入之所有圖面與公差案例'}
                            onClick={() => void handleRollbackBatch(b)}
                          >
                            <RotateCcw size={13} />{rollingBackId === b.batch_id ? '撤回中…' : '撤回整批'}
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* TAB 3: DRAWINGS EXPLORER */}
      {tab === 'drawings' && (
        <div className="admin-card">
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))', gap: 10, marginBottom: 14 }}>
            <select
              value={filterBatchId}
              onChange={e => { setFilterBatchId(e.target.value); setPageOffset(0); }}
              style={inputStyle}
            >
              <option value="">全部匯入批次</option>
              {batches.map(b => (
                <option key={b.batch_id} value={b.batch_id}>{b.batch_name}</option>
              ))}
            </select>

            <select
              value={filterSchemeId}
              onChange={e => { setFilterSchemeId(e.target.value); setPageOffset(0); }}
              style={inputStyle}
            >
              <option value="">全部資料庫方案</option>
              {schemes.map(s => (
                <option key={s.scheme_id} value={s.scheme_id}>{s.name}</option>
              ))}
            </select>

            <select
              value={filterDomain}
              onChange={e => { setFilterDomain(e.target.value); setPageOffset(0); }}
              style={inputStyle}
            >
              <option value="">全部狀態（含隔離）</option>
              <option value="CORE_MECHANICAL">核心機械件（參與推薦）</option>
              <option value="QUARANTINED">已檢疫 / 管理員停用</option>
            </select>

            <select
              value={filterFamily}
              onChange={e => { setFilterFamily(e.target.value); setPageOffset(0); }}
              style={inputStyle}
            >
              <option value="">全部零件大類</option>
              {familyOptions.map(f => (
                <option key={f} value={f}>{f}</option>
              ))}
            </select>

            <div style={{ position: 'relative', display: 'flex', gap: 6 }}>
              <input
                type="text"
                value={filterQuery}
                onChange={e => { setFilterQuery(e.target.value); setPageOffset(0); }}
                placeholder="搜尋圖號 / 標題 / 材質…"
                style={inputStyle}
              />
              <button type="button" style={btnSmall} onClick={() => void loadDrawings()} title="立即查詢">
                <Search size={14} />
              </button>
            </div>
          </div>

          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10, fontSize: 12, color: '#a3a3a3' }}>
            <span>符合條件共 {drawingsTotal.toLocaleString()} 張圖面（顯示第 {drawingsTotal === 0 ? 0 : pageOffset + 1} – {Math.min(drawingsTotal, pageOffset + pageLimit)} 筆）</span>
            {(filterBatchId || filterSchemeId || filterDomain || filterFamily || filterQuery) && (
              <button
                type="button"
                style={btnSmall}
                onClick={() => {
                  setFilterBatchId('');
                  setFilterSchemeId('');
                  setFilterDomain('');
                  setFilterFamily('');
                  setFilterQuery('');
                  setPageOffset(0);
                }}
              >
                清除篩選
              </button>
            )}
          </div>

          <div style={{ overflowX: 'auto' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
              <thead>
                <tr style={{ background: '#202020', color: '#a3a3a3', textAlign: 'left' }}>
                  <th style={{ padding: '8px 10px' }}>圖面檔名 / 標題</th>
                  <th style={{ padding: '8px 10px' }}>零件大類</th>
                  <th style={{ padding: '8px 10px' }}>材質</th>
                  <th style={{ padding: '8px 10px' }}>狀態</th>
                  <th style={{ padding: '8px 10px' }}>有效 / 總案例</th>
                  <th style={{ padding: '8px 10px' }}>方案 / 批次</th>
                  <th style={{ padding: '8px 10px', textAlign: 'right' }}>操作</th>
                </tr>
              </thead>
              <tbody>
                {loadingDrawings ? (
                  <tr><td colSpan={7} style={{ padding: 24, textAlign: 'center', color: '#a3a3a3' }}>載入中…</td></tr>
                ) : drawings.length === 0 ? (
                  <tr><td colSpan={7} style={{ padding: 24, textAlign: 'center', color: '#737373' }}>找不到符合條件的圖面資料</td></tr>
                ) : drawings.map(row => {
                  const isDisabled = Boolean(row.admin_disabled);
                  const isCore = row.drawing_domain === 'CORE_MECHANICAL' && !isDisabled;
                  return (
                    <tr key={row.drawing_file} style={{ borderTop: '1px solid #262626' }}>
                      <td style={{ padding: '8px 10px' }}>
                        <div style={{ fontWeight: 600, fontFamily: 'monospace', color: '#e5e5e5' }}>{row.drawing_file}</div>
                        {row.title_raw && <div style={{ fontSize: 11, color: '#858585' }}>{row.title_raw}</div>}
                      </td>
                      <td style={{ padding: '8px 10px', color: '#93c5fd' }}>{row.part_family}</td>
                      <td style={{ padding: '8px 10px', color: '#d4d4d4' }}>{row.material_raw || row.material_process || '—'}</td>
                      <td style={{ padding: '8px 10px' }}>
                        {isCore ? (
                          <span style={{ padding: '2px 7px', borderRadius: 3, background: '#0f291a', border: '1px solid #166534', color: '#86efac' }}>
                            參與推薦
                          </span>
                        ) : (
                          <span
                            style={{ padding: '2px 7px', borderRadius: 3, background: '#21180d', border: '1px solid #92400e', color: '#fbbf24' }}
                            title={row.drawing_domain_reason || (isDisabled ? '管理員手動隔離' : row.drawing_domain)}
                          >
                            {isDisabled ? '管理員已隔離' : `自動檢疫 (${row.drawing_domain})`}
                          </span>
                        )}
                      </td>
                      <td style={{ padding: '8px 10px', whiteSpace: 'nowrap' }}>
                        <strong style={{ color: row.eligible_cases > 0 ? '#4ade80' : '#737373' }}>{row.eligible_cases}</strong>
                        <span style={{ color: '#737373' }}> / {row.total_cases}</span>
                      </td>
                      <td style={{ padding: '8px 10px' }}>
                        <div style={{ color: '#d4d4d4' }}>{row.scheme_name}</div>
                        <div style={{ fontSize: 11, color: '#737373', fontFamily: 'monospace' }}>{row.batch_id}</div>
                      </td>
                      <td style={{ padding: '8px 10px', textAlign: 'right', whiteSpace: 'nowrap' }}>
                        <div style={{ display: 'inline-flex', gap: 5 }}>
                          <button type="button" style={btnSmall} onClick={() => openPreview(row)} title="預覽原始 2D 圖面">
                            <Eye size={13} />原圖
                          </button>
                          <button
                            type="button"
                            style={btnSmall}
                            onClick={() => void handleToggleDrawing(row)}
                            title={isDisabled ? '重新啟用此圖面參與推薦' : '隔離此圖面（暫不參與推薦）'}
                          >
                            {isDisabled ? <ShieldCheck size={13} color="#4ade80" /> : <ShieldBan size={13} color="#fbbf24" />}
                            {isDisabled ? '啟用' : '隔離'}
                          </button>
                          <button type="button" style={btnDanger} onClick={() => void handleDeleteDrawing(row)} title="永久刪除此圖面">
                            <Trash2 size={13} />
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {drawingsTotal > pageLimit && (
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 14 }}>
              <button
                type="button"
                style={btnSmall}
                disabled={pageOffset === 0}
                onClick={() => setPageOffset(Math.max(0, pageOffset - pageLimit))}
              >
                上一頁
              </button>
              <button
                type="button"
                style={btnSmall}
                disabled={pageOffset + pageLimit >= drawingsTotal}
                onClick={() => setPageOffset(pageOffset + pageLimit)}
              >
                下一頁
              </button>
            </div>
          )}
        </div>
      )}

      {/* Full-Size Pan/Zoom Original Drawing Modal */}
      {previewDrawing && (
        <div
          style={{
            position: 'fixed',
            inset: 0,
            zIndex: 200,
            background: 'rgba(0, 0, 0, 0.85)',
            display: 'flex',
            flexDirection: 'column',
            padding: 18,
          }}
        >
          <div
            style={{
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
              padding: '10px 14px',
              background: '#171717',
              border: '1px solid #333',
              borderBottom: 'none',
              borderRadius: '6px 6px 0 0',
            }}
          >
            <div>
              <strong style={{ color: '#e5e5e5', fontFamily: 'monospace' }}>{previewDrawing.drawing_file}</strong>
              <span style={{ marginLeft: 12, fontSize: 12, color: '#a3a3a3' }}>
                {previewDrawing.part_family} · {previewDrawing.material_raw || previewDrawing.material_process} · 有效公差 {previewDrawing.eligible_cases} 筆
              </span>
            </div>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
              <button type="button" style={btnSmall} onClick={() => setPreviewZoom(z => Math.min(5, +(z + 0.35).toFixed(2)))}>
                <ZoomIn size={14} />放大
              </button>
              <button type="button" style={btnSmall} onClick={() => setPreviewZoom(z => Math.max(0.4, +(z - 0.35).toFixed(2)))}>
                <ZoomOut size={14} />縮小
              </button>
              <button type="button" style={btnSmall} onClick={() => { setPreviewZoom(1); setPreviewPan({ x: 0, y: 0 }); }}>
                重設視角
              </button>
              <button type="button" style={btnSmall} onClick={() => setPreviewDrawing(null)}>
                <X size={14} />關閉
              </button>
            </div>
          </div>

          <div
            style={{
              flex: 1,
              background: '#111111',
              border: '1px solid #333',
              borderRadius: '0 0 6px 6px',
              overflow: 'hidden',
              position: 'relative',
              cursor: 'grab',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
            }}
            onWheel={e => {
              e.preventDefault();
              const delta = e.deltaY < 0 ? 0.2 : -0.2;
              setPreviewZoom(z => Math.max(0.4, Math.min(6, +(z + delta).toFixed(2))));
            }}
            onMouseDown={e => {
              dragRef.current = { active: true, startX: e.clientX, startY: e.clientY, origX: previewPan.x, origY: previewPan.y };
            }}
            onMouseMove={e => {
              if (!dragRef.current.active) return;
              setPreviewPan({
                x: dragRef.current.origX + (e.clientX - dragRef.current.startX),
                y: dragRef.current.origY + (e.clientY - dragRef.current.startY),
              });
            }}
            onMouseUp={() => { dragRef.current.active = false; }}
            onMouseLeave={() => { dragRef.current.active = false; }}
          >
            {previewError ? (
              <div style={{ textAlign: 'center', color: '#a3a3a3', maxWidth: 460, padding: 24 }}>
                <AlertTriangle size={28} color="#fbbf24" style={{ marginBottom: 10 }} />
                <div style={{ fontSize: 14, color: '#e5e5e5', marginBottom: 6 }}>此伺服器尚未掛載該圖面的原始 DXF 歸檔檔</div>
                <div style={{ fontSize: 12, lineHeight: 1.6 }}>
                  公差與特徵結構資料已完整存在於 V3 SQLite 知識庫中，可正常提供推薦；
                  若需線上「預覽原圖」，請將對應 DXF 歸檔至「原圖 DXF 歸檔路徑」中。
                </div>
              </div>
            ) : (
              <img
                src={`${API_BASE}/api/v3/reference-drawing/${encodeURIComponent(previewDrawing.drawing_file)}?source=company`}
                alt={previewDrawing.drawing_file}
                draggable={false}
                onError={() => setPreviewError(true)}
                style={{
                  width: '100%',
                  height: '100%',
                  objectFit: 'contain',
                  transform: `translate(${previewPan.x}px, ${previewPan.y}px) scale(${previewZoom})`,
                  transformOrigin: 'center center',
                  userSelect: 'none',
                }}
              />
            )}
          </div>
        </div>
      )}
    </div>
  );
}
