import { useEffect, useState, type CSSProperties, type FormEvent } from 'react';
import axios from 'axios';
import CaseLibraryPanel from './CaseLibraryPanel';
import { ForceconMark } from './BrandLogo';
import {
  Archive, ArchiveRestore, BookmarkCheck, BookmarkPlus, Building2, Database, Download,
  FileText, History, KeyRound, LockKeyhole, LogIn, LogOut, Plus, RefreshCw, RotateCcw,
  Save, Settings, ShieldCheck, Trash2, UserRound, Users, X,
} from 'lucide-react';
import {
  batchDeleteV3RenderHistory,
  createV3Customer,
  deleteV3Customer,
  deleteV3ReferenceSnapshot,
  deleteV3RenderHistory,
  getV3Customers,
  getV3EngineerProfile,
  listV3ReferenceSnapshots,
  listV3RenderHistory,
  resetV3PersonalHabits,
  saveV3ToReferenceDb,
  updateV3EngineerProfile,
  type V3CustomerItem,
  type V3EngineerProfile,
  type V3ReferenceSnapshot,
  type V3ReferenceSourceMode,
  type V3RenderHistoryItem,
  type V3TargetDb,
} from './v3AagApi';

const API_BASE = import.meta.env.VITE_API_BASE_URL || '';

export type AuthUser = {
  id: string;
  username: string;
  display_name: string;
  email?: string | null;
  role: 'ADMIN' | 'ENGINEER';
  is_active: boolean;
  must_change_password: boolean;
};

export const fieldStyle: CSSProperties = {
  width: '100%', boxSizing: 'border-box', background: '#171717', color: '#f5f5f5',
  border: '1px solid #3a3a3a', borderRadius: 4, padding: '10px 12px', outline: 'none',
};

export const buttonStyle: CSSProperties = {
  display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 7,
  border: '1px solid #2563eb', borderRadius: 4, padding: '9px 14px',
  background: '#2563eb', color: '#fff', fontWeight: 600, cursor: 'pointer',
};

export function apiErrorMessage(reason: any, fallback: string): string {
  const detail = reason?.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message;
  if (Array.isArray(detail)) return detail.map(item => item?.msg || String(item)).join('；');
  return fallback;
}

function cookieValue(name: string): string {
  const prefix = `${name}=`;
  const item = document.cookie.split(';').map(value => value.trim()).find(value => value.startsWith(prefix));
  return item ? decodeURIComponent(item.slice(prefix.length)) : '';
}

export function LoginPage({ onLogin }: { onLogin: (user: AuthUser) => void }) {
  const [emailLocal, setEmailLocal] = useState('admin');
  const [domains, setDomains] = useState<string[]>([]);
  const [domain, setDomain] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    axios.get(`${API_BASE}/api/auth/config`).then(response => {
      const options = response.data.company_email_domains || [];
      setDomains(options);
      const remembered = cookieValue('cad_email_domain');
      setDomain(options.includes(remembered) ? remembered : (options[0] || ''));
    }).catch(() => setError('無法讀取公司登入設定'));
  }, []);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setLoading(true);
    setError('');
    try {
      const response = await axios.post(`${API_BASE}/api/auth/login`, {
        email_local: emailLocal.trim(), email_domain: domain, password,
      }, { withCredentials: true });
      document.cookie = `cad_email_domain=${encodeURIComponent(domain)}; Max-Age=31536000; Path=/; SameSite=Strict`;
      const currentUrl = new URL(window.location.href);
      if (currentUrl.searchParams.has('session')) {
        window.history.replaceState({}, '', currentUrl.pathname);
      }
      window.sessionStorage.removeItem('cad-session-expired');
      onLogin(response.data.user);
    } catch (reason: any) {
      setError(apiErrorMessage(reason, '登入失敗，請確認公司 Email 與密碼'));
    } finally {
      setLoading(false);
    }
  };

  return <div style={{ minHeight: '100vh', background: '#0a0a0a', color: '#fff', display: 'grid', placeItems: 'center', padding: 24 }}>
    <form onSubmit={submit} style={{ width: 430, maxWidth: '100%', background: '#171717', border: '1px solid #303030', borderRadius: 8, padding: 28 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 20 }}>
        <ForceconMark size="md" />
        <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
          <span style={{ fontSize: 20, fontWeight: 700, color: '#fff', letterSpacing: 0.5, lineHeight: 1.1 }}>DrawBridge</span>
          <span style={{ fontSize: 11, color: '#a3a3a3', letterSpacing: 0.3 }}>FORCECON 智慧工程圖平台</span>
        </div>
      </div>
      <h1 style={{ fontSize: 19, margin: '0 0 6px', display: 'flex', alignItems: 'center', gap: 8 }}><LockKeyhole size={17} color="#60a5fa" />工程師帳號登入</h1>
      <p style={{ color: '#999', fontSize: 13, lineHeight: 1.6, margin: '0 0 22px' }}>輸入公司 Email 的帳號部分，再選擇所屬公司域名。</p>
      <label style={{ display: 'block', fontSize: 12, color: '#aaa', marginBottom: 7 }}>公司 Email</label>
      <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto', gap: 8 }}>
        <input required value={emailLocal} onChange={event => setEmailLocal(event.target.value.replace(/@.*$/, ''))} style={fieldStyle} autoComplete="username" aria-label="Email 帳號部分" />
        <select required value={domain} onChange={event => setDomain(event.target.value)} style={{ ...fieldStyle, width: 'auto', minWidth: 170 }} aria-label="公司 Email 域名">
          {domains.map(item => <option key={item} value={item}>@{item}</option>)}
        </select>
      </div>
      <label style={{ display: 'block', fontSize: 12, color: '#aaa', margin: '16px 0 7px' }}>密碼</label>
      <input required value={password} onChange={event => setPassword(event.target.value)} style={fieldStyle} type="password" autoComplete="current-password" />
      <p style={{ color: '#737373', fontSize: 12, lineHeight: 1.6 }}>忘記密碼時請聯絡系統管理員重設；系統不提供自行重設入口。</p>
      {error && <div role="alert" style={{ marginTop: 14, padding: 10, background: '#2a1717', border: '1px solid #7f1d1d', color: '#fca5a5', fontSize: 13 }}>{error}</div>}
      <button disabled={loading || !domain} style={{ ...buttonStyle, width: '100%', marginTop: 12, opacity: loading ? .6 : 1 }}><LogIn size={16} />{loading ? '登入中' : '登入'}</button>
    </form>
  </div>;
}

type LegacyPreferences = {
  recommendation_mode: 'BALANCED' | 'PERSONAL_FIRST' | 'COMPANY_ONLY';
  personal_case_weight: number;
  personal_case_min_similarity: number;
  default_tolerance: Record<string, any>;
  dimension_placement: Record<string, any>;
  annotation_style: Record<string, any>;
  ui_settings: Record<string, any>;
};

const REF_MODE_LABELS: Record<V3ReferenceSourceMode, { title: string; desc: string }> = {
  COMPANY_ONLY: {
    title: '僅參考公司歷史圖庫（預設推薦）',
    desc: '自動檢索與公差推薦僅使用公司正式圖庫（含管理員核准之公司精選圖），完全不受個人過往草稿干擾。',
  },
  PERSONAL_ONLY: {
    title: '僅參考個人／客戶案例庫',
    desc: '僅參考您手動點選「儲存納入參考庫」的個人與客戶最新圖面快照。',
  },
  BOTH: {
    title: '公司歷史圖庫 ＋ 個人案例並用',
    desc: '同時參考公司標準圖庫與您主動儲存的個人／客戶案例（個人已存案例優先排序）。',
  },
};

export function AccountDialog({ user, onClose, onLogout }: { user: AuthUser; onClose: () => void; onLogout: () => void }) {
  const isAdmin = user.role === 'ADMIN';
  const requiresPasswordChange = !isAdmin && user.must_change_password;
  type TabId = 'v5_settings' | 'render_history' | 'ref_library' | 'trash' | 'security' | 'legacy_archive';
  const [tab, setTab] = useState<TabId>(requiresPasswordChange ? 'security' : 'v5_settings');

  // V5.5 State
  const [v3Profile, setV3Profile] = useState<V3EngineerProfile | null>(null);
  const [renderHistory, setRenderHistory] = useState<V3RenderHistoryItem[]>([]);
  const [selectedHistoryIds, setSelectedHistoryIds] = useState<Set<string>>(new Set());
  const [historyFilter, setHistoryFilter] = useState('');
  const [refSnapshots, setRefSnapshots] = useState<V3ReferenceSnapshot[]>([]);
  const [refScopeFilter, setRefScopeFilter] = useState<'all' | 'personal' | 'customer' | 'company'>('all');
  const [refCustomerFilter, setRefCustomerFilter] = useState<string>('ALL');
  const [customers, setCustomers] = useState<V3CustomerItem[]>([]);
  const [newCustomerName, setNewCustomerName] = useState('');
  const [newCustomerNotes, setNewCustomerNotes] = useState('');
  const [creatingCustomer, setCreatingCustomer] = useState(false);
  const [promoteModalItem, setPromoteModalItem] = useState<V3RenderHistoryItem | null>(null);
  const [promoteTargetDb, setPromoteTargetDb] = useState<V3TargetDb>('personal');
  const [promoteCustomerId, setPromoteCustomerId] = useState('');
  const [promoteNewCustomer, setPromoteNewCustomer] = useState('');
  const [saving, setSaving] = useState(false);

  // Legacy Admin-Archive & Trash State
  const [legacyPrefs, setLegacyPrefs] = useState<LegacyPreferences | null>(null);
  const [legacyArtifacts, setLegacyArtifacts] = useState<any[]>([]);
  const [legacyCases, setLegacyCases] = useState<any[]>([]);
  const [trash, setTrash] = useState<any[]>([]);
  const [retentionDays, setRetentionDays] = useState(30);
  const [message, setMessage] = useState('');
  const [errorMsg, setErrorMsg] = useState('');
  const [passwords, setPasswords] = useState({ current_password: '', new_password: '', confirm_password: '' });

  const loadAll = async () => {
    setErrorMsg('');
    const tasks: Promise<any>[] = [
      getV3EngineerProfile(),
      listV3RenderHistory({ limit: 150 }),
      listV3ReferenceSnapshots({ include_company: isAdmin }),
      getV3Customers(),
      axios.get(`${API_BASE}/api/engineer/trash`),
    ];
    if (isAdmin) {
      tasks.push(
        axios.get(`${API_BASE}/api/engineer/preferences`),
        axios.get(`${API_BASE}/api/engineer/artifacts`),
        axios.get(`${API_BASE}/api/engineer/tolerance-cases`),
      );
    }
    const results = await Promise.all(tasks);
    setV3Profile(results[0]);
    setRenderHistory(results[1]?.items || []);
    setRefSnapshots(results[2]?.snapshots || []);
    setCustomers(results[3] || []);
    setTrash(results[4]?.data?.records || []);
    setRetentionDays(results[4]?.data?.retention_days || 30);
    if (isAdmin) {
      setLegacyPrefs(results[5]?.data?.preferences || null);
      setLegacyArtifacts(results[6]?.data?.artifacts || []);
      setLegacyCases(results[7]?.data?.cases || []);
    }
  };

  useEffect(() => {
    if (!requiresPasswordChange) {
      loadAll().catch(reason => setErrorMsg(apiErrorMessage(reason, '資料載入失敗')));
    }
  }, []);

  const showNotice = (msg: string) => {
    setErrorMsg('');
    setMessage(msg);
  };

  const handleSaveV3Profile = async () => {
    if (!v3Profile) return;
    setSaving(true);
    try {
      const updated = await updateV3EngineerProfile({
        reference_source_mode: v3Profile.reference_source_mode,
        default_render_theme: v3Profile.default_render_theme,
        tolerance_display_format: v3Profile.tolerance_display_format,
        auto_load_render_history: v3Profile.auto_load_render_history,
      });
      setV3Profile(updated);
      window.dispatchEvent(new CustomEvent('v3-profile-updated', { detail: updated }));
      showNotice('V5.8 出圖與參考設定已儲存並立即生效');
    } catch (reason) {
      setErrorMsg(apiErrorMessage(reason, '儲存設定失敗'));
    } finally {
      setSaving(false);
    }
  };

  const handleCreateCustomerInSettings = async () => {
    const clean = newCustomerName.trim();
    if (!clean) {
      setErrorMsg('請輸入客戶名稱');
      return;
    }
    setCreatingCustomer(true);
    try {
      const created = await createV3Customer(clean, newCustomerNotes.trim());
      setCustomers((prev) => (prev.some((c) => c.customer_id === created.customer_id) ? prev : [...prev, created]));
      setNewCustomerName('');
      setNewCustomerNotes('');
      window.dispatchEvent(new CustomEvent('v3-customers-updated'));
      showNotice(`已建立客戶分組「${created.name}」`);
    } catch (reason) {
      setErrorMsg(apiErrorMessage(reason, '建立客戶分組失敗'));
    } finally {
      setCreatingCustomer(false);
    }
  };

  const handleDeleteCustomerInSettings = async (cust: V3CustomerItem) => {
    const linkedCount = refSnapshots.filter((s) => s.target_db === 'customer' && s.customer_id === cust.customer_id).length;
    const msg =
      linkedCount > 0
        ? `確定要刪除客戶分組「${cust.name}」？\n\n此客戶下目前有 ${linkedCount} 筆參考圖面，刪除分組後這些圖面會自動安全轉回「我的個人參考庫」保留。`
        : `確定要刪除客戶分組「${cust.name}」？`;
    if (!window.confirm(msg)) return;
    try {
      await deleteV3Customer(cust.customer_id, false);
      if (refCustomerFilter === cust.customer_id) setRefCustomerFilter('ALL');
      await loadAll();
      window.dispatchEvent(new CustomEvent('v3-customers-updated'));
      showNotice(`已移除客戶分組「${cust.name}」`);
    } catch (reason) {
      setErrorMsg(apiErrorMessage(reason, '刪除客戶分組失敗'));
    }
  };

  const handleResetV3Profile = async () => {
    if (!window.confirm('重設為系統預設值（僅參考公司圖庫、深色 CAD 主題、自動載入歷史快取）？')) return;
    setSaving(true);
    try {
      const updated = await updateV3EngineerProfile({
        reference_source_mode: 'COMPANY_ONLY',
        default_render_theme: 'dark',
        tolerance_display_format: 'LIMITS',
        auto_load_render_history: true,
      });
      setV3Profile(updated);
      window.dispatchEvent(new CustomEvent('v3-profile-updated', { detail: updated }));
      showNotice('已恢復為預設設定（僅參考公司歷史圖庫）');
    } catch (reason) {
      setErrorMsg(apiErrorMessage(reason, '重設設定失敗'));
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteHistory = async (historyId: string) => {
    if (!window.confirm('確定刪除此筆歷史出圖檔案？（若已納入參考庫，不影響參考規則，但會釋放磁碟空間）')) return;
    try {
      await deleteV3RenderHistory(historyId);
      setSelectedHistoryIds(prev => {
        const next = new Set(prev);
        next.delete(historyId);
        return next;
      });
      await loadAll();
      showNotice('已刪除歷史出圖紀錄');
    } catch (reason) {
      setErrorMsg(apiErrorMessage(reason, '刪除歷史出圖失敗'));
    }
  };

  const handleBatchDeleteHistory = async () => {
    const ids = Array.from(selectedHistoryIds);
    if (ids.length === 0) return;
    if (!window.confirm(`確定批次刪除所選 ${ids.length} 筆歷史出圖並釋放磁碟空間？`)) return;
    try {
      const res = await batchDeleteV3RenderHistory(ids);
      setSelectedHistoryIds(new Set());
      await loadAll();
      showNotice(`已刪除 ${res.deleted_count} 筆歷史出圖紀錄`);
    } catch (reason) {
      setErrorMsg(apiErrorMessage(reason, '批次刪除失敗'));
    }
  };

  const handleConfirmPromote = async () => {
    if (!promoteModalItem) return;
    setSaving(true);
    try {
      const res = await saveV3ToReferenceDb({
        model_id: promoteModalItem.model_id,
        part_id: promoteModalItem.part_id,
        part_name: promoteModalItem.part_name,
        target_db: promoteTargetDb,
        customer_id: promoteTargetDb === 'customer' ? (promoteCustomerId || null) : null,
        customer_name: promoteTargetDb === 'customer' && !promoteCustomerId ? promoteNewCustomer.trim() : undefined,
        render_id: promoteModalItem.render_id,
        history_id: promoteModalItem.history_id,
      });
      setPromoteModalItem(null);
      setPromoteNewCustomer('');
      await loadAll();
      const dbName = promoteTargetDb === 'company' ? '公司參考資料庫' : promoteTargetDb === 'customer' ? '客戶專屬資料庫' : '個人參考資料庫';
      const replacedNote = res.superseded_snapshots > 0 ? `（已覆蓋舊版 ${res.superseded_snapshots} 筆，僅留最新一版參考）` : '';
      showNotice(`已納入${dbName}${replacedNote}`);
    } catch (reason) {
      setErrorMsg(apiErrorMessage(reason, '納入參考資料庫失敗'));
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteSnapshot = async (snap: V3ReferenceSnapshot) => {
    if (!window.confirm(`確定自「${snap.customer_name}」移除零件 ${snap.part_name} 的參考快照？移除後不再參與自動推薦。`)) return;
    try {
      await deleteV3ReferenceSnapshot(snap.snapshot_id);
      await loadAll();
      showNotice(`已移除參考快照：${snap.part_name}`);
    } catch (reason) {
      setErrorMsg(apiErrorMessage(reason, '移除參考快照失敗'));
    }
  };

  const handleResetHabits = async () => {
    if (!window.confirm('確定清空您的個人選取習慣統計？（已儲存的參考快照會保留）')) return;
    try {
      await resetV3PersonalHabits();
      showNotice('已清空個人選取習慣統計');
    } catch (reason) {
      setErrorMsg(apiErrorMessage(reason, '清空習慣失敗'));
    }
  };

  const saveLegacyPreferences = async () => {
    if (!legacyPrefs) return;
    const response = await axios.put(`${API_BASE}/api/engineer/preferences`, legacyPrefs);
    setLegacyPrefs(response.data.preferences);
    showNotice('舊版偏好已儲存');
  };
  const deleteLegacyCase = async (id: string) => {
    if (!window.confirm('移至回收桶？保留期限內仍可復原。')) return;
    await axios.delete(`${API_BASE}/api/engineer/tolerance-cases/${id}`);
    await loadAll();
  };
  const deleteLegacyArtifact = async (id: string) => {
    if (!window.confirm('將舊版成品移至回收桶？')) return;
    await axios.delete(`${API_BASE}/api/engineer/artifacts/${id}`);
    await loadAll();
  };
  const restore = async (id: string) => {
    await axios.post(`${API_BASE}/api/engineer/trash/${id}/restore`);
    await loadAll();
    showNotice('資料已復原');
  };
  const changePassword = async () => {
    if (passwords.new_password !== passwords.confirm_password) {
      setErrorMsg('兩次輸入的新密碼不一致');
      return;
    }
    try {
      await axios.put(`${API_BASE}/api/auth/password`, passwords);
      onLogout();
    } catch (reason) {
      setErrorMsg(apiErrorMessage(reason, '密碼修改失敗'));
    }
  };

  const filteredHistory = renderHistory.filter(item => {
    const q = historyFilter.trim().toLowerCase();
    if (!q) return true;
    return (
      item.part_name.toLowerCase().includes(q) ||
      item.model_id.toLowerCase().includes(q) ||
      item.part_id.toLowerCase().includes(q)
    );
  });

  const tabs: Array<{ id: TabId; label: string; icon: any }> = [
    { id: 'v5_settings', label: '出圖與參考設定', icon: Settings },
    { id: 'render_history', label: `歷史出圖管理 (${renderHistory.length})`, icon: History },
    { id: 'ref_library', label: `個人／客戶參考庫 (${refSnapshots.length})`, icon: Database },
    { id: 'trash', label: '回收桶', icon: ArchiveRestore },
    ...(isAdmin || requiresPasswordChange
      ? [{ id: 'security' as TabId, label: '登入安全', icon: ShieldCheck }]
      : []),
    ...(isAdmin
      ? [{ id: 'legacy_archive' as TabId, label: '舊版設定 [Archive]', icon: Archive }]
      : []),
  ];

  return <div style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,.72)', zIndex: 5000, display: 'grid', placeItems: 'center', padding: 20 }}>
    <div style={{ position: 'relative', width: 1080, maxWidth: '100%', height: 740, maxHeight: '92vh', background: '#171717', border: '1px solid #333', borderRadius: 8, display: 'flex', overflow: 'hidden' }}>
      <aside style={{ width: 250, flexShrink: 0, background: '#111', borderRight: '1px solid #2b2b2b', padding: 18, boxSizing: 'border-box', overflowY: 'auto' }}>
        <div style={{ display: 'flex', gap: 10, alignItems: 'center', marginBottom: 22 }}>
          <div style={{ width: 36, height: 36, borderRadius: 4, background: '#2563eb', display: 'grid', placeItems: 'center' }}><UserRound size={19} /></div>
          <div style={{ minWidth: 0 }}>
            <div style={{ fontWeight: 650, color: '#f5f5f5' }}>{user.display_name}</div>
            <div style={{ color: '#777', fontSize: 11, overflow: 'hidden', textOverflow: 'ellipsis' }}>{user.email}</div>
          </div>
        </div>
        {tabs.map(item => (
          <button key={item.id} onClick={() => setTab(item.id)} style={{ width: '100%', ...buttonStyle, justifyContent: 'flex-start', marginBottom: 7, background: tab === item.id ? '#2563eb' : '#202020', borderColor: tab === item.id ? '#2563eb' : '#333', fontWeight: 500, fontSize: 13 }}>
            <item.icon size={15} />{item.label}
          </button>
        ))}
        {isAdmin && (
          <a href="/admin" style={{ width: '100%', ...buttonStyle, justifyContent: 'flex-start', marginTop: 12, boxSizing: 'border-box', textDecoration: 'none', background: '#262626', borderColor: '#444', fontSize: 13 }}>
            <ShieldCheck size={15} />系統管理中心
          </a>
        )}
        <button onClick={onLogout} style={{ width: '100%', ...buttonStyle, justifyContent: 'flex-start', marginTop: 8, background: '#262626', borderColor: '#444', fontSize: 13 }}>
          <LogOut size={15} />登出
        </button>
      </aside>

      <main style={{ flex: 1, minWidth: 0, padding: 26, overflowY: 'auto', color: '#e5e5e5' }}>
        {!requiresPasswordChange && (
          <button onClick={onClose} title="關閉" aria-label="關閉帳號設定" style={{ position: 'absolute', right: 18, top: 18, display: 'inline-flex', alignItems: 'center', justifyContent: 'center', padding: 0, boxSizing: 'border-box', background: '#262626', border: '1px solid #444', color: '#ddd', width: 34, height: 34, borderRadius: 4, cursor: 'pointer', zIndex: 1 }}>
            <X size={17} style={{ display: 'block', flexShrink: 0 }} />
          </button>
        )}
        {message && <div style={{ padding: 10, border: '1px solid #1d4ed8', color: '#bfdbfe', background: '#172554', marginBottom: 16, fontSize: 13, borderRadius: 4 }}>{message}</div>}
        {errorMsg && <div role="alert" style={{ padding: 10, border: '1px solid #7f1d1d', color: '#fca5a5', background: '#2a1717', marginBottom: 16, fontSize: 13, borderRadius: 4 }}>{errorMsg}</div>}

        {/* TAB 1: V5.8 出圖與參考設定 */}
        {tab === 'v5_settings' && v3Profile && (
          <section>
            <h2 style={{ marginTop: 0, marginBottom: 6 }}>V5.8 出圖與參考來源設定</h2>
            <p style={{ color: '#999', fontSize: 13, marginTop: 0, marginBottom: 20 }}>
              控制自動分析、相似圖推薦與公差建議的資料來源。預設為「僅參考公司歷史圖庫」，避免個人草稿影響公司標準出圖。
            </p>

            <div style={{ marginBottom: 22 }}>
              <label style={{ display: 'block', marginBottom: 10, color: '#cbd5e1', fontSize: 13, fontWeight: 600 }}>自動參考來源模式</label>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {(['COMPANY_ONLY', 'PERSONAL_ONLY', 'BOTH'] as V3ReferenceSourceMode[]).map(mode => {
                  const active = v3Profile.reference_source_mode === mode;
                  return (
                    <label key={mode} style={{ display: 'flex', gap: 12, alignItems: 'flex-start', padding: '12px 14px', borderRadius: 6, border: active ? '1px solid #2563eb' : '1px solid #333', background: active ? '#172554' : '#1e1e1e', cursor: 'pointer' }}>
                      <input
                        type="radio"
                        name="reference_source_mode"
                        checked={active}
                        onChange={() => setV3Profile({ ...v3Profile, reference_source_mode: mode })}
                        style={{ marginTop: 3, accentColor: '#2563eb' }}
                      />
                      <div>
                        <div style={{ fontWeight: 600, fontSize: 13, color: '#f5f5f5' }}>{REF_MODE_LABELS[mode].title}</div>
                        <div style={{ fontSize: 12, color: '#a3a3a3', marginTop: 3 }}>{REF_MODE_LABELS[mode].desc}</div>
                      </div>
                    </label>
                  );
                })}
              </div>
            </div>

            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 16, marginBottom: 20 }}>
              <div>
                <label style={{ display: 'block', marginBottom: 6, color: '#aaa', fontSize: 12 }}>預設 2D 出圖顯示主題</label>
                <select
                  style={fieldStyle}
                  value={v3Profile.default_render_theme}
                  onChange={e => setV3Profile({ ...v3Profile, default_render_theme: e.target.value as 'dark' | 'light' })}
                >
                  <option value="dark">深色 CAD 檢視（預設）</option>
                  <option value="light">淺色列印檢視</option>
                </select>
              </div>
              <div>
                <label style={{ display: 'block', marginBottom: 6, color: '#aaa', fontSize: 12 }}>預設公差顯示格式</label>
                <select
                  style={fieldStyle}
                  value={v3Profile.tolerance_display_format}
                  onChange={e => setV3Profile({ ...v3Profile, tolerance_display_format: e.target.value as 'LIMITS' | 'ISO_CLASS' })}
                >
                  <option value="LIMITS">數值上下偏差（例如 ±0.05 / +0.02/-0.00）</option>
                  <option value="ISO_CLASS">ISO 配合代號（例如 H7 / g6）</option>
                </select>
              </div>
            </div>

            <label style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '12px 14px', borderRadius: 6, border: '1px solid #303030', background: '#1e1e1e', cursor: 'pointer', marginBottom: 22 }}>
              <input
                type="checkbox"
                checked={v3Profile.auto_load_render_history}
                onChange={e => setV3Profile({ ...v3Profile, auto_load_render_history: e.target.checked })}
                style={{ accentColor: '#2563eb' }}
              />
              <div>
                <div style={{ fontWeight: 600, fontSize: 13 }}>開啟零件時自動載入上次已完成之歷史出圖（節省伺服器算力）</div>
                <div style={{ fontSize: 12, color: '#999', marginTop: 2 }}>重開已畫過的零件直接秒載上次成果，無須排隊重算；您隨時可在工作台切換其他歷史版本或重新出圖。</div>
              </div>
            </label>

            <div style={{ display: 'flex', gap: 10 }}>
              <button disabled={saving} onClick={handleSaveV3Profile} style={buttonStyle}><Save size={15} />儲存設定</button>
              <button disabled={saving} onClick={handleResetV3Profile} style={{ ...buttonStyle, background: '#262626', borderColor: '#444' }}><RotateCcw size={15} />恢復預設值</button>
            </div>
          </section>
        )}

        {/* TAB 2: 歷史出圖管理 */}
        {tab === 'render_history' && (
          <section>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, marginBottom: 12 }}>
              <div>
                <h2 style={{ margin: 0 }}>歷史出圖紀錄管理</h2>
                <p style={{ color: '#999', fontSize: 12, margin: '4px 0 0' }}>
                  每次出圖皆自動保存於此（<strong>不參與推薦計算</strong>）。可隨時下載、手動「納入參考庫」或刪除以釋放磁碟空間。
                </p>
              </div>
              <div style={{ display: 'flex', gap: 8 }}>
                {selectedHistoryIds.size > 0 && (
                  <button onClick={handleBatchDeleteHistory} style={{ ...buttonStyle, background: '#7f1d1d', borderColor: '#991b1b', fontSize: 12, padding: '7px 12px' }}>
                    <Trash2 size={14} />刪除所選 ({selectedHistoryIds.size})
                  </button>
                )}
                <button onClick={() => loadAll()} style={{ ...buttonStyle, background: '#262626', borderColor: '#444', fontSize: 12, padding: '7px 11px' }}>
                  <RefreshCw size={14} />重新整理
                </button>
              </div>
            </div>

            <input
              type="search"
              placeholder="搜尋模型 ID 或零件名稱..."
              value={historyFilter}
              onChange={e => setHistoryFilter(e.target.value)}
              style={{ ...fieldStyle, marginBottom: 14, padding: '8px 12px', fontSize: 13 }}
            />

            {filteredHistory.length === 0 ? (
              <Empty text="尚無 V5.8 歷史出圖紀錄" />
            ) : (
              filteredHistory.map(item => {
                const checked = selectedHistoryIds.has(item.history_id);
                const savedLabel = item.saved_to_ref_db === 'company' ? '已存公司庫' : item.saved_to_ref_db === 'customer' ? '已存客戶庫' : item.saved_to_ref_db === 'personal' ? '已存個人庫' : '';
                return (
                  <div key={item.history_id} style={rowStyle}>
                    <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10, minWidth: 0, flex: 1 }}>
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={e => setSelectedHistoryIds(prev => {
                          const next = new Set(prev);
                          if (e.target.checked) next.add(item.history_id); else next.delete(item.history_id);
                          return next;
                        })}
                        style={{ marginTop: 4, accentColor: '#2563eb' }}
                      />
                      <div style={{ minWidth: 0 }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                          <strong style={{ fontSize: 13 }}>{item.part_name}</strong>
                          <span style={{ fontSize: 11, padding: '2px 6px', borderRadius: 3, background: '#262626', border: '1px solid #404040', color: '#d4d4d4' }}>
                            比例 {item.paper_scale_label || '-'} · {item.dimension_count} 標註
                          </span>
                          {savedLabel && (
                            <span style={{ fontSize: 11, padding: '2px 6px', borderRadius: 3, background: '#14291f', border: '1px solid #15803d', color: '#86efac', display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                              <BookmarkCheck size={11} />{savedLabel}
                            </span>
                          )}
                        </div>
                        <div style={{ color: '#888', fontSize: 12, marginTop: 5 }}>
                          模型：{item.model_id} · 時間：{new Date(item.created_at).toLocaleString()}
                        </div>
                        <div style={{ display: 'flex', gap: 12, marginTop: 7, fontSize: 12 }}>
                          {item.files?.dxf && <a href={item.files.dxf} download style={{ color: '#60a5fa', display: 'inline-flex', alignItems: 'center', gap: 4 }}><Download size={12} />DXF</a>}
                          {item.files?.pdf && <a href={item.files.pdf} target="_blank" rel="noreferrer" style={{ color: '#60a5fa', display: 'inline-flex', alignItems: 'center', gap: 4 }}><FileText size={12} />PDF</a>}
                        </div>
                      </div>
                    </div>
                    <div style={{ display: 'flex', gap: 8, flexShrink: 0 }}>
                      <button
                        onClick={() => { setPromoteModalItem(item); setPromoteTargetDb('personal'); }}
                        style={{ ...buttonStyle, padding: '7px 10px', fontSize: 12, background: '#1e3a8a', borderColor: '#2563eb' }}
                      >
                        <BookmarkPlus size={14} />納入參考庫
                      </button>
                      <button
                        title="刪除此筆歷史出圖"
                        onClick={() => handleDeleteHistory(item.history_id)}
                        style={{ background: '#3f1d1d', color: '#fca5a5', border: '1px solid #7f1d1d', borderRadius: 4, padding: '7px 9px', cursor: 'pointer' }}
                      >
                        <Trash2 size={15} />
                      </button>
                    </div>
                  </div>
                );
              })
            )}
          </section>
        )}

        {/* TAB 3: 個人／客戶參考庫（Latest-Only） */}
        {tab === 'ref_library' && (() => {
          const personalSnaps = refSnapshots.filter((s) => s.target_db === 'personal');
          const customerSnaps = refSnapshots.filter((s) => s.target_db === 'customer');
          const companySnaps = refSnapshots.filter((s) => s.target_db === 'company');
          const filteredCustomerSnaps =
            refCustomerFilter === 'ALL'
              ? customerSnaps
              : customerSnaps.filter((s) => s.customer_id === refCustomerFilter);

          const renderSnapRow = (snap: V3ReferenceSnapshot) => (
            <div key={snap.snapshot_id} style={rowStyle}>
              <div style={{ minWidth: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <strong style={{ fontSize: 13 }}>{snap.part_name}</strong>
                  <span style={{
                    fontSize: 11, padding: '2px 7px', borderRadius: 3, fontWeight: 600,
                    background: snap.target_db === 'company' ? '#172554' : snap.target_db === 'customer' ? '#1e3a8a' : '#262626',
                    border: snap.target_db === 'company' ? '1px solid #2563eb' : snap.target_db === 'customer' ? '1px solid #3b82f6' : '1px solid #404040',
                    color: '#e5e5e5',
                  }}>
                    {snap.target_db === 'customer' ? `客戶：${snap.customer_name}` : snap.target_db === 'company' ? '公司共用參考庫' : '個人參考庫'}
                  </span>
                  <span style={{ fontSize: 11, color: '#a3a3a3' }}>{snap.part_family} · {snap.dimension_count} 標註</span>
                </div>
                <div style={{ color: '#888', fontSize: 12, marginTop: 5 }}>
                  材質：{snap.material_process} · 唯一鍵：{snap.canonical_part_key} · 更新：{new Date(snap.created_at).toLocaleString()}
                </div>
              </div>
              {(snap.target_db !== 'company' || isAdmin) && (
                <button
                  title="移除此參考快照"
                  onClick={() => handleDeleteSnapshot(snap)}
                  style={{ background: '#3f1d1d', color: '#fca5a5', border: '1px solid #7f1d1d', borderRadius: 4, padding: '7px 9px', cursor: 'pointer', flexShrink: 0 }}
                >
                  <Trash2 size={15} />
                </button>
              )}
            </div>
          );

          return (
            <section>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, marginBottom: 14, flexWrap: 'wrap' }}>
                <div>
                  <h2 style={{ margin: 0 }}>個人／客戶參考資料庫（Latest-Only）</h2>
                  <p style={{ color: '#999', fontSize: 12, margin: '4px 0 0' }}>
                    清楚區分「我的個人參考庫」與各「客戶案例分組」，每個零件於同目標庫僅保留最新儲存的一份。
                  </p>
                </div>
                <button onClick={handleResetHabits} style={{ ...buttonStyle, background: '#262626', borderColor: '#444', fontSize: 12, padding: '7px 11px' }}>
                  <RotateCcw size={14} />清空個人選取習慣
                </button>
              </div>

              {/* Customer Group Manager (Create / List / Delete Individual Customers) */}
              <div style={{ border: '1px solid #303030', background: '#1b1b1b', borderRadius: 6, padding: 14, marginBottom: 16 }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 10 }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 7, fontSize: 13, fontWeight: 600, color: '#f5f5f5' }}>
                    <Users size={15} color="#60a5fa" />
                    <span>客戶案例分組管理（{customers.length} 個客戶）</span>
                  </div>
                </div>
                <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr auto', gap: 8, marginBottom: 10 }}>
                  <input
                    type="text"
                    value={newCustomerName}
                    onChange={(e) => setNewCustomerName(e.target.value)}
                    onKeyDown={(e) => { if (e.key === 'Enter') void handleCreateCustomerInSettings(); }}
                    placeholder="輸入新客戶名稱（例如：DELL / HP / Lenovo）"
                    style={{ ...fieldStyle, padding: '7px 10px', fontSize: 12 }}
                  />
                  <input
                    type="text"
                    value={newCustomerNotes}
                    onChange={(e) => setNewCustomerNotes(e.target.value)}
                    onKeyDown={(e) => { if (e.key === 'Enter') void handleCreateCustomerInSettings(); }}
                    placeholder="客戶公差規範備註（選填）"
                    style={{ ...fieldStyle, padding: '7px 10px', fontSize: 12 }}
                  />
                  <button
                    type="button"
                    disabled={creatingCustomer || !newCustomerName.trim()}
                    onClick={() => void handleCreateCustomerInSettings()}
                    style={{
                      ...buttonStyle,
                      padding: '7px 12px',
                      fontSize: 12,
                      opacity: creatingCustomer || !newCustomerName.trim() ? 0.55 : 1,
                    }}
                  >
                    <Plus size={14} />新增客戶
                  </button>
                </div>

                {customers.length === 0 ? (
                  <div style={{ fontSize: 12, color: '#737373' }}>
                    尚未建立個別客戶。建立後即可於「上傳參考資料」、「出圖儲存」與「工作台篩選」中套用個別客戶規範。
                  </div>
                ) : (
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                    {customers.map((c) => {
                      const cnt = customerSnaps.filter((s) => s.customer_id === c.customer_id).length;
                      const isSelected = refScopeFilter === 'customer' && refCustomerFilter === c.customer_id;
                      return (
                        <div
                          key={c.customer_id}
                          style={{
                            display: 'inline-flex',
                            alignItems: 'center',
                            gap: 6,
                            padding: '5px 8px',
                            borderRadius: 4,
                            background: isSelected ? '#172554' : '#262626',
                            border: `1px solid ${isSelected ? '#2563eb' : '#3a3a3a'}`,
                            fontSize: 12,
                          }}
                        >
                          <button
                            type="button"
                            onClick={() => {
                              setRefScopeFilter('customer');
                              setRefCustomerFilter(c.customer_id);
                            }}
                            style={{ background: 'none', border: 'none', color: '#f5f5f5', cursor: 'pointer', padding: 0, fontSize: 12, fontWeight: 600 }}
                          >
                            {c.name} <span style={{ color: '#a3a3a3', fontWeight: 400 }}>({cnt})</span>
                          </button>
                          <button
                            type="button"
                            title={`刪除客戶「${c.name}」`}
                            onClick={() => void handleDeleteCustomerInSettings(c)}
                            style={{ background: 'none', border: 'none', color: '#f87171', cursor: 'pointer', padding: 0, display: 'flex', alignItems: 'center' }}
                          >
                            <X size={12} />
                          </button>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>

              {/* Split Scope Tabs: All / Personal / Customer / (Admin) Company */}
              <div style={{ display: 'flex', gap: 8, marginBottom: 14, flexWrap: 'wrap' }}>
                {([
                  { id: 'all' as const, label: `全部 (${refSnapshots.length})`, icon: Database },
                  { id: 'personal' as const, label: `我的個人參考庫 (${personalSnaps.length})`, icon: UserRound },
                  { id: 'customer' as const, label: `客戶案例參考庫 (${customerSnaps.length})`, icon: Users },
                  ...(isAdmin ? [{ id: 'company' as const, label: `公司共用參考庫 (${companySnaps.length})`, icon: Building2 }] : []),
                ] as Array<{ id: 'all' | 'personal' | 'customer' | 'company'; label: string; icon: typeof Database }>).map(({ id, label, icon: Icon }) => {
                  const active = refScopeFilter === id;
                  return (
                    <button
                      key={id}
                      type="button"
                      onClick={() => {
                        setRefScopeFilter(id);
                        if (id !== 'customer') setRefCustomerFilter('ALL');
                      }}
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 6,
                        padding: '7px 12px',
                        borderRadius: 4,
                        fontSize: 12,
                        fontWeight: active ? 600 : 500,
                        cursor: 'pointer',
                        background: active ? '#2563eb' : '#262626',
                        border: `1px solid ${active ? '#2563eb' : '#3a3a3a'}`,
                        color: active ? '#ffffff' : '#d4d4d4',
                      }}
                    >
                      <Icon size={13} />
                      <span>{label}</span>
                    </button>
                  );
                })}
              </div>

              {/* Per-Customer Sub-Filter when viewing Customer Library */}
              {refScopeFilter === 'customer' && customers.length > 0 && (
                <div style={{ display: 'flex', gap: 6, marginBottom: 12, flexWrap: 'wrap', alignItems: 'center' }}>
                  <span style={{ fontSize: 11, color: '#a3a3a3' }}>依客戶篩選：</span>
                  <button
                    type="button"
                    onClick={() => setRefCustomerFilter('ALL')}
                    style={{
                      padding: '4px 9px', borderRadius: 4, fontSize: 11, cursor: 'pointer',
                      background: refCustomerFilter === 'ALL' ? '#1e3a8a' : '#202020',
                      border: `1px solid ${refCustomerFilter === 'ALL' ? '#2563eb' : '#3a3a3a'}`,
                      color: '#f5f5f5',
                    }}
                  >
                    全部客戶 ({customerSnaps.length})
                  </button>
                  {customers.map((c) => {
                    const cnt = customerSnaps.filter((s) => s.customer_id === c.customer_id).length;
                    const active = refCustomerFilter === c.customer_id;
                    return (
                      <button
                        key={c.customer_id}
                        type="button"
                        onClick={() => setRefCustomerFilter(c.customer_id)}
                        style={{
                          padding: '4px 9px', borderRadius: 4, fontSize: 11, cursor: 'pointer',
                          background: active ? '#1e3a8a' : '#202020',
                          border: `1px solid ${active ? '#2563eb' : '#3a3a3a'}`,
                          color: '#f5f5f5',
                        }}
                      >
                        {c.name} ({cnt})
                      </button>
                    );
                  })}
                </div>
              )}

              {/* Content split clearly by Personal vs Customer vs Company */}
              {refScopeFilter === 'all' ? (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
                  <div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, fontWeight: 700, color: '#f5f5f5', marginBottom: 8 }}>
                      <UserRound size={14} color="#60a5fa" />
                      <span>我的個人參考庫（{personalSnaps.length}）</span>
                    </div>
                    {personalSnaps.length === 0 ? (
                      <Empty text="個人參考庫目前為空。可於出圖頁面點「儲存納入參考庫」或從首頁「上傳參考資料」勾選個人資料庫。" />
                    ) : (
                      personalSnaps.map(renderSnapRow)
                    )}
                  </div>

                  <div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, fontWeight: 700, color: '#f5f5f5', marginBottom: 8 }}>
                      <Users size={14} color="#60a5fa" />
                      <span>客戶案例參考庫（{customerSnaps.length}）</span>
                    </div>
                    {customerSnaps.length === 0 ? (
                      <Empty text="尚無客戶案例參考圖面。請先於上方建立客戶分組，並於出圖儲存或上傳參考資料時勾選「客戶案例庫」。" />
                    ) : (
                      customerSnaps.map(renderSnapRow)
                    )}
                  </div>

                  {isAdmin && (
                    <div>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, fontWeight: 700, color: '#f5f5f5', marginBottom: 8 }}>
                        <Building2 size={14} color="#60a5fa" />
                        <span>公司共用參考庫（{companySnaps.length}）</span>
                      </div>
                      {companySnaps.length === 0 ? (
                        <Empty text="尚無從出圖頁手動核准納入公司共用參考庫的快照。" />
                      ) : (
                        companySnaps.map(renderSnapRow)
                      )}
                    </div>
                  )}
                </div>
              ) : refScopeFilter === 'personal' ? (
                personalSnaps.length === 0 ? (
                  <Empty text="我的個人參考庫目前為空。" />
                ) : (
                  personalSnaps.map(renderSnapRow)
                )
              ) : refScopeFilter === 'customer' ? (
                filteredCustomerSnaps.length === 0 ? (
                  <Empty text="此客戶篩選條件下尚無參考圖面。" />
                ) : (
                  filteredCustomerSnaps.map(renderSnapRow)
                )
              ) : (
                companySnaps.length === 0 ? (
                  <Empty text="尚無公司共用參考庫快照。" />
                ) : (
                  companySnaps.map(renderSnapRow)
                )
              )}
            </section>
          );
        })()}

        {/* TAB 4: 回收桶 */}
        {tab === 'trash' && (
          <section>
            <h2 style={{ marginTop: 0 }}>回收桶</h2>
            <p style={{ color: '#999', fontSize: 13 }}>刪除資料保留 {retentionDays} 天。期限內可自行復原，永久刪除由管理員處理。</p>
            {trash.length === 0 && <Empty text="回收桶目前是空的" />}
            {trash.map(item => (
              <div key={item.id} style={rowStyle}>
                <div>
                  <strong>{item.record_type === 'ANNOTATION_ARTIFACT' ? '標註成品' : '公差案例'}</strong>
                  <div style={{ color: '#888', fontSize: 12, marginTop: 6 }}>
                    刪除：{new Date(item.deleted_at).toLocaleString()} · 清除：{new Date(item.purge_after).toLocaleString()}
                  </div>
                </div>
                <button onClick={() => restore(item.id)} style={buttonStyle}><ArchiveRestore size={15} />復原</button>
              </div>
            ))}
          </section>
        )}

        {/* TAB 5: 登入安全 */}
        {tab === 'security' && (
          <section>
            <h2 style={{ marginTop: 0 }}>登入安全</h2>
            {requiresPasswordChange && <div style={{ padding: 12, background: '#422006', color: '#fde68a', border: '1px solid #92400e', marginBottom: 18 }}>此帳號使用初始或重設密碼，必須先修改密碼。</div>}
            <p style={{ color: '#999' }}>{isAdmin ? '管理員可在此修改自己的密碼。' : '完成首次改密碼後，後續密碼變更需由管理員重設。'}</p>
            <label style={{ display: 'block', margin: '12px 0 7px', color: '#aaa' }}>目前密碼</label>
            <input type="password" autoComplete="current-password" style={fieldStyle} value={passwords.current_password} onChange={event => setPasswords({ ...passwords, current_password: event.target.value })} />
            <label style={{ display: 'block', margin: '16px 0 7px', color: '#aaa' }}>新密碼（至少 10 字元）</label>
            <input type="password" autoComplete="new-password" style={fieldStyle} value={passwords.new_password} onChange={event => setPasswords({ ...passwords, new_password: event.target.value })} />
            <label style={{ display: 'block', margin: '16px 0 7px', color: '#aaa' }}>再次輸入新密碼</label>
            <input type="password" autoComplete="new-password" style={fieldStyle} value={passwords.confirm_password} onChange={event => setPasswords({ ...passwords, confirm_password: event.target.value })} />
            <button onClick={changePassword} disabled={!passwords.current_password || passwords.new_password.length < 10 || passwords.new_password !== passwords.confirm_password} style={{ ...buttonStyle, marginTop: 18, opacity: (!passwords.current_password || passwords.new_password.length < 10 || passwords.new_password !== passwords.confirm_password) ? .5 : 1 }}>
              <KeyRound size={16} />修改密碼並重新登入
            </button>
          </section>
        )}

        {/* TAB 6: ADMIN ONLY 舊版系統設定 [Archive] */}
        {tab === 'legacy_archive' && isAdmin && (
          <section>
            <h2 style={{ marginTop: 0 }}>舊版 V1/V2 設定與案例管理 [Archive]</h2>
            <p style={{ color: '#f59e0b', fontSize: 12, padding: '8px 12px', background: '#262112', border: '1px solid #a16207', borderRadius: 4 }}>
              此區域僅供系統管理員維護舊版 V1/V2 Archive 引擎資料，一般工程師帳號已完全隱藏。
            </p>
            {legacyPrefs && (
              <div style={{ border: '1px solid #303030', background: '#1e1e1e', padding: 16, borderRadius: 6, marginBottom: 18 }}>
                <h3 style={{ marginTop: 0, fontSize: 14 }}>舊版 V1/V2 推薦偏好</h3>
                <select style={fieldStyle} value={legacyPrefs.recommendation_mode} onChange={event => setLegacyPrefs({ ...legacyPrefs, recommendation_mode: event.target.value as any })}>
                  <option value="COMPANY_ONLY">僅使用公司資料庫</option>
                  <option value="BALANCED">平衡：顯示公司與個人證據</option>
                  <option value="PERSONAL_FIRST">個人優先</option>
                </select>
                <button onClick={saveLegacyPreferences} style={{ ...buttonStyle, marginTop: 12, fontSize: 12, padding: '7px 12px' }}>
                  <Save size={14} />儲存舊版偏好
                </button>
              </div>
            )}
            <div style={{ border: '1px solid #303030', background: '#1e1e1e', padding: 16, borderRadius: 6, marginBottom: 18 }}>
              <h3 style={{ marginTop: 0, fontSize: 14 }}>舊版案例庫 [Archive]</h3>
              <CaseLibraryPanel embedded isAdmin onChanged={() => window.dispatchEvent(new Event('cad-case-library-changed'))} />
            </div>
            <h3 style={{ fontSize: 14 }}>舊版標註成品 ({legacyArtifacts.length})</h3>
            {legacyArtifacts.slice(0, 20).map(item => (
              <RecordRow key={item.id} title={item.title} detail={`${item.model_id} / ${item.part_id}`} links={item.output_files} onDelete={() => deleteLegacyArtifact(item.id)} />
            ))}
            <h3 style={{ fontSize: 14, marginTop: 18 }}>舊版公差案例 ({legacyCases.length})</h3>
            {legacyCases.slice(0, 20).map(item => (
              <RecordRow key={item.id} title={item.inferred_role || item.feature_type} detail={`${item.model_id} / ${item.part_id} / ${item.rule_id}`} onDelete={() => deleteLegacyCase(item.id)} />
            ))}
          </section>
        )}
      </main>
    </div>

    {/* Promote History Render -> Reference DB Modal */}
    {promoteModalItem && (
      <div onClick={() => setPromoteModalItem(null)} style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,.65)', zIndex: 5100, display: 'grid', placeItems: 'center', padding: 20 }}>
        <div onClick={e => e.stopPropagation()} style={{ width: 460, maxWidth: '100%', background: '#171717', border: '1px solid #3a3a3a', borderRadius: 8, padding: 22, color: '#f5f5f5' }}>
          <h3 style={{ margin: '0 0 8px', fontSize: 16, display: 'flex', alignItems: 'center', gap: 8 }}>
            <BookmarkPlus size={18} color="#60a5fa" />儲存納入參考資料庫
          </h3>
          <p style={{ margin: '0 0 14px', fontSize: 12, color: '#a3a3a3', lineHeight: 1.5 }}>
            零件：<strong>{promoteModalItem.part_name}</strong>（{promoteModalItem.dimension_count} 標註）。同零件在目標資料庫中<strong>僅保留最新一版</strong>參與推薦，絕不無限疊加。
          </p>
          <label style={{ display: 'block', fontSize: 12, color: '#ccc', marginBottom: 6 }}>選擇目標資料庫</label>
          <select style={{ ...fieldStyle, marginBottom: 12 }} value={promoteTargetDb} onChange={e => setPromoteTargetDb(e.target.value as V3TargetDb)}>
            <option value="personal">個人參考資料庫（僅自己參考）</option>
            <option value="customer">客戶專屬資料庫（按客戶專案分群）</option>
            {isAdmin && <option value="company">公司參考資料庫（管理員專用 · 全公司共享）</option>}
          </select>
          {promoteTargetDb === 'customer' && (
            <div style={{ marginBottom: 12 }}>
              <label style={{ display: 'block', fontSize: 12, color: '#ccc', marginBottom: 6 }}>選擇既有客戶或輸入新客戶名稱</label>
              <select style={{ ...fieldStyle, marginBottom: 8 }} value={promoteCustomerId} onChange={e => setPromoteCustomerId(e.target.value)}>
                <option value="">-- 建立新客戶 --</option>
                {customers.map(c => <option key={c.customer_id} value={c.customer_id}>{c.name}</option>)}
              </select>
              {!promoteCustomerId && (
                <input
                  placeholder="輸入新客戶名稱（例如 HP / DELL / ASUS）"
                  value={promoteNewCustomer}
                  onChange={e => setPromoteNewCustomer(e.target.value)}
                  style={fieldStyle}
                />
              )}
            </div>
          )}
          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10, marginTop: 18 }}>
            <button onClick={() => setPromoteModalItem(null)} style={{ ...buttonStyle, background: '#262626', borderColor: '#444' }}>取消</button>
            <button
              disabled={saving || (promoteTargetDb === 'customer' && !promoteCustomerId && !promoteNewCustomer.trim())}
              onClick={handleConfirmPromote}
              style={buttonStyle}
            >
              <Save size={15} />{saving ? '儲存中...' : '確認納入參考庫'}
            </button>
          </div>
        </div>
      </div>
    )}
  </div>;
}

const rowStyle: CSSProperties = { border: '1px solid #303030', background: '#1e1e1e', padding: 14, marginBottom: 10, borderRadius: 4, display: 'flex', justifyContent: 'space-between', gap: 16, alignItems: 'center' };
function Empty({ text }: { text: string }) { return <div style={{ padding: 30, border: '1px dashed #444', color: '#777', textAlign: 'center', borderRadius: 4 }}>{text}</div>; }
function RecordRow({ title, detail, links, onDelete }: { title: string; detail: string; links?: any; onDelete: () => void }) {
  return <div style={rowStyle}><div style={{ minWidth: 0 }}><strong>{title}</strong><div style={{ color: '#888', fontSize: 12, marginTop: 6 }}>{detail}</div><div style={{ display: 'flex', gap: 9, marginTop: 7 }}>{links?.pdf_url && <a href={links.pdf_url} target="_blank" rel="noreferrer" style={{ color: '#60a5fa' }}>PDF</a>}{links?.dxf_url && <a href={links.dxf_url} style={{ color: '#60a5fa' }}>DXF</a>}</div></div><button title="移至回收桶" onClick={onDelete} style={{ background: '#3f1d1d', color: '#fca5a5', border: '1px solid #7f1d1d', borderRadius: 4, padding: 8, cursor: 'pointer' }}><Trash2 size={16} /></button></div>;
}
