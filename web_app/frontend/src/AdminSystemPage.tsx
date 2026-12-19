import { t } from './i18n';
import { useEffect, useState, type CSSProperties } from 'react';
import axios from 'axios';
import { Activity, Cpu, HardDrive, MemoryStick, PauseCircle, PlayCircle, RefreshCw, Server, ShieldAlert } from 'lucide-react';
import { LoginPage, apiErrorMessage, buttonStyle, fieldStyle, type AuthUser } from './AccountPortal';

const API_BASE = import.meta.env.VITE_API_BASE_URL || '';
const panel: CSSProperties = { background: '#171717', border: '1px solid #303030', borderRadius: 6, padding: 16 };
const muted: CSSProperties = { color: '#a3a3a3', fontSize: 12 };

type RuntimePayload = {
  runtime: {
    maintenance_mode: boolean; reason?: string; pid: number; started_at: string; uptime_seconds: number;
    disk_free_bytes: number; process_control: { supervisor_available: boolean; restart_available: boolean; reason: string };
    resources: ResourceSample;
  };
  concurrency: { analysis_max_concurrency: number; annotation_max_concurrency: number; hard_limit: number };
  active_heavy_jobs: { analysis: number; annotation: number };
  queued_jobs: { analysis: number; annotation: number };
  active_slots: { analysis: number; annotation: number; experimental_shadow: number };
  stress_test: { active_run_id?: string | null; exclusive_mode: boolean };
};

type ResourceSample = {
  sampled_at: string;
  os_platform?: string;
  containerized?: boolean;
  cpu_count?: number;
  cpu_scope?: 'host' | 'cgroup';
  cpu_percent?: number | null;
  load_average?: number[];
  memory_percent?: number | null;
  memory_total_bytes?: number | null;
  memory_available_bytes?: number | null;
  memory_scope?: 'host' | 'cgroup';
  process_working_set_bytes?: number | null; process_private_bytes?: number | null;
  disk_total_bytes: number; disk_free_bytes: number; disk_percent?: number | null;
  gpu_status?: string;
  gpu_hint?: string;
  gpus?: {
    vendor?: string;
    name: string;
    utilization_percent: number | null;
    memory_used_bytes: number | null;
    memory_total_bytes: number | null;
    temperature_c?: number | null;
  }[];
};

function formatDuration(seconds: number) {
  const total = Math.max(0, Math.floor(seconds || 0));
  const days = Math.floor(total / 86400); const hours = Math.floor((total % 86400) / 3600); const minutes = Math.floor((total % 3600) / 60);
  return `${days ? `${days} 天 ` : ''}${hours} 小時 ${minutes} 分`;
}

function formatBytes(bytes: number) { return `${(Number(bytes || 0) / 1024 ** 3).toFixed(1)} GB`; }

function ResourceChart({ samples }: { samples: ResourceSample[] }) {
  const visible = samples.slice(-120);
  const points = (field: 'cpu_percent' | 'memory_percent') => visible.map((sample, index) => {
    const x = visible.length <= 1 ? 0 : index * 100 / (visible.length - 1);
    const value = Math.max(0, Math.min(100, Number(sample[field] || 0)));
    return `${x},${100 - value}`;
  }).join(' ');
  return <div style={{ background: '#101010', border: '1px solid #292929', padding: 12 }}>
    <svg viewBox="0 0 100 100" preserveAspectRatio="none" style={{ width: '100%', height: 150, display: 'block' }}>
      {[25, 50, 75].map(y => <line key={y} x1="0" x2="100" y1={y} y2={y} stroke="#292929" strokeWidth="0.5" />)}
      {visible.length > 1 && <polyline points={points('cpu_percent')} fill="none" stroke="#60a5fa" strokeWidth="1.7" vectorEffect="non-scaling-stroke" />}
      {visible.length > 1 && <polyline points={points('memory_percent')} fill="none" stroke="#34d399" strokeWidth="1.7" vectorEffect="non-scaling-stroke" />}
    </svg>
    <div style={{ ...muted, display: 'flex', gap: 16, marginTop: 8 }}><span style={{ color: '#60a5fa' }}>CPU</span><span style={{ color: '#34d399' }}>{t("記憶體")}</span><span>{t("每 2 秒取樣，顯示最近 4 分鐘")}</span></div>
  </div>;
}

export default function AdminSystemPage({ mode = 'monitor' }: { mode?: 'monitor' | 'control' }) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [checking, setChecking] = useState(true);
  const [data, setData] = useState<RuntimePayload | null>(null);
  const [reason, setReason] = useState('管理員暫停新的 CAD 重型工作');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [resourceSamples, setResourceSamples] = useState<ResourceSample[]>([]);

  const load = async () => {
    const response = await axios.get(`${API_BASE}/api/admin/runtime`);
    const payload: RuntimePayload = response.data;
    setData(payload);
    const sample = payload.runtime.resources;
    if (sample?.sampled_at) {
      setResourceSamples(previous => {
        if (previous.at(-1)?.sampled_at === sample.sampled_at) return previous;
        return [...previous, sample].slice(-120);
      });
    }
  };

  useEffect(() => {
    axios.get(`${API_BASE}/api/auth/me`).then(response => setUser(response.data.user)).catch(() => setUser(null)).finally(() => setChecking(false));
  }, []);
  useEffect(() => {
    if (user?.role !== 'ADMIN') return;
    load().catch(reasonValue => setError(apiErrorMessage(reasonValue, '系統狀態載入失敗')));
    const timer = window.setInterval(() => load().catch(() => undefined), 2000);
    return () => window.clearInterval(timer);
  }, [user?.role]);

  const setMaintenance = async (enabled: boolean) => {
    const action = enabled ? '停止接受新的分析與標註工作' : '恢復接受 CAD 工作';
    if (!window.confirm(`確定要${action}嗎？`)) return;
    setBusy(true); setError('');
    try {
      await axios.post(`${API_BASE}/api/admin/runtime/maintenance`, { enabled, reason });
      await load();
    } catch (reasonValue) { setError(apiErrorMessage(reasonValue, '系統控制操作失敗')); }
    finally { setBusy(false); }
  };

  const restartBackend = async () => {
    if (!window.confirm('確定重新啟動後端？管理頁會短暫斷線並自動重新連線。')) return;
    setBusy(true); setError('');
    try {
      await axios.post(`${API_BASE}/api/admin/runtime/restart`, { force: false });
      window.setTimeout(() => window.location.reload(), 4000);
    } catch (reasonValue: any) {
      const detail = reasonValue?.response?.data?.detail;
      if (reasonValue?.response?.status === 409 && detail?.code === 'SYSTEM_BUSY') {
        const active = detail?.active_heavy_jobs || {};
        const confirmed = window.confirm(
          `目前仍有分析 ${active.analysis || 0} 筆、標註 ${active.annotation || 0} 筆。\n\n` +
          '強制重新啟動會中斷這些工作，但不會刪除原模型與暫存輸出。確定繼續？',
        );
        if (confirmed) {
          try {
            await axios.post(`${API_BASE}/api/admin/runtime/restart`, { force: true });
            window.setTimeout(() => window.location.reload(), 4000);
            return;
          } catch (forceReason) {
            setError(apiErrorMessage(forceReason, '強制重新啟動後端失敗'));
            setBusy(false);
            return;
          }
        }
        setBusy(false);
        return;
      }
      setError(apiErrorMessage(reasonValue, '後端重新啟動失敗'));
      setBusy(false);
    }
  };

  if (checking) return <div style={centerStyle}>{t("正在確認管理員身分…")}</div>;
  if (!user) return <LoginPage onLogin={setUser} />;
  if (user.role !== 'ADMIN') return <div style={centerStyle}><div><ShieldAlert size={34} /><h2>{t("需要管理員權限")}</h2><a href="/">{t("返回主系統")}</a></div></div>;

  const maintenance = Boolean(data?.runtime.maintenance_mode);
  return <div style={{ minHeight: '100%', background: '#101010', color: '#e5e5e5' }}>
    <header style={{ height: 46, borderBottom: '1px solid #333', background: '#171717', display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '0 16px' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 9 }}><Server size={19} color="#60a5fa" /><strong>{mode === 'control' ? t("服務控制") : t("資源與工作池監控")}</strong></div>
      <div style={{ display: 'flex', gap: 8 }}>
        <button onClick={() => load()} style={{ ...buttonStyle, background: '#262626' }}><RefreshCw size={15} />{t("重新整理")}</button>
      </div>
    </header>
    <main style={{ padding: 18, display: 'flex', flexDirection: 'column', gap: 14 }}>
      {error && <div style={{ ...panel, borderColor: '#7f1d1d', color: '#fecaca' }}>{t(error)}</div>}
      <section style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(190px, 1fr))', gap: 12 }}>
        <Metric label={t("接單狀態")} value={maintenance ? '維護模式' : '正常服務'} color={maintenance ? '#fbbf24' : '#34d399'} />
        <Metric label={t("後端 PID")} value={String(data?.runtime.pid || '—')} />
        <Metric label={t("運行時間")} value={data ? formatDuration(data.runtime.uptime_seconds) : '—'} />
        <Metric label={t("分析 / 標註設定")} value={data ? `${data.concurrency.analysis_max_concurrency} / ${data.concurrency.annotation_max_concurrency}` : '—'} />
        <Metric label={t("活動分析 / 標註")} value={data ? `${data.active_heavy_jobs.analysis} / ${data.active_heavy_jobs.annotation}` : '—'} />
        <Metric label={t("磁碟可用")} value={data ? formatBytes(data.runtime.disk_free_bytes) : '—'} />
      </section>

      <section style={panel}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8, marginBottom: 12 }}>
          <h3 style={{ margin: 0, display: 'flex', gap: 8, alignItems: 'center' }}><Activity size={17} />{t("伺服器資源即時監測")}</h3>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', fontSize: 11, color: '#cbd5e1' }}>
            {data?.runtime.resources?.os_platform && (
              <span style={{ padding: '2px 8px', borderRadius: 4, background: '#262626', border: '1px solid #404040' }}>
                {t("環境：")}{data.runtime.resources.os_platform}
              </span>
            )}
            {data?.runtime.resources?.cpu_count != null && (
              <span style={{ padding: '2px 8px', borderRadius: 4, background: '#262626', border: '1px solid #404040' }}>
                {t("可用核心：")}{data.runtime.resources.cpu_count} vCPU{data.runtime.resources.cpu_scope === 'cgroup' ? t("（容器限額）") : ''}
              </span>
            )}
            {Array.isArray(data?.runtime.resources?.load_average) && data.runtime.resources.load_average.length === 3 && (
              <span style={{ padding: '2px 8px', borderRadius: 4, background: '#262626', border: '1px solid #404040' }}>
                Load Avg：{data.runtime.resources.load_average.map(v => v.toFixed(2)).join(' / ')}
              </span>
            )}
          </div>
        </div>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(170px, 1fr))', gap: 10, marginBottom: 12 }}>
          <Metric label={t("CPU 使用率")} value={data?.runtime.resources?.cpu_percent == null ? '取樣中…' : `${Number(data.runtime.resources.cpu_percent).toFixed(1)}%`} color="#60a5fa" />
          {data?.runtime.resources?.gpus?.map((gpu, index) => <div key={index} style={panel}>
            <div style={muted}>{gpu.vendor ? `${gpu.vendor} ` : ''}GPU {index + 1} {t("使用率")}</div>
            <div style={{ color: '#60a5fa', fontSize: 22, fontWeight: 700, marginTop: 8 }}>
              {gpu.utilization_percent == null ? t("無法取得") : `${gpu.utilization_percent.toFixed(1)}%`}
            </div>
            <div style={{ ...muted, marginTop: 5 }}>{gpu.name}{gpu.temperature_c != null ? ` · ${gpu.temperature_c}°C` : ''}</div>
            <div style={muted}>VRAM：{gpu.memory_used_bytes == null || gpu.memory_total_bytes == null ? t("無法取得") : `${formatBytes(gpu.memory_used_bytes)} / ${formatBytes(gpu.memory_total_bytes)}`}</div>
          </div>)}
          {data?.runtime.resources?.gpu_status === 'unavailable' && (
            <div style={panel}>
              <div style={muted}>{t("GPU 狀態")}</div>
              <div style={{ color: '#d4d4d4', fontSize: 15, fontWeight: 600, marginTop: 8 }}>{t("純 CPU 模式（未掛載 GPU）")}</div>
              <div style={{ ...muted, marginTop: 6, lineHeight: 1.45 }}>
                {t(data.runtime.resources.gpu_hint) || t("CAD 2D/3D 運算不依賴 GPU；Linux 主機若有 NVIDIA GPU 請改用 docker-compose.gpu.yml。")}
              </div>
            </div>
          )}
          <Metric label={t("記憶體使用率{0}", [data?.runtime.resources?.memory_scope === 'cgroup' ? '（容器）' : ''])} value={data?.runtime.resources?.memory_percent == null ? '—' : `${Number(data.runtime.resources.memory_percent).toFixed(1)}%`} color="#34d399" />
          <Metric label={t("記憶體可用 / 總量")} value={data?.runtime.resources ? `${formatBytes(Number(data.runtime.resources.memory_available_bytes || 0))} / ${formatBytes(Number(data.runtime.resources.memory_total_bytes || 0))}` : '—'} />
          <Metric label={t("後端程序記憶體 (RSS)")} value={data?.runtime.resources ? formatBytes(Number(data.runtime.resources.process_working_set_bytes || 0)) : '—'} />
          <Metric label={t("磁碟使用率")} value={data?.runtime.resources?.disk_percent == null ? '—' : `${Number(data.runtime.resources.disk_percent).toFixed(1)}%`} color={Number(data?.runtime.resources?.disk_percent || 0) >= 90 ? '#fbbf24' : '#f5f5f5'} />
        </div>
        <ResourceChart samples={resourceSamples} />
        <div style={{ ...muted, marginTop: 9, display: 'flex', gap: 14, flexWrap: 'wrap' }}>
          <span><Cpu size={13} style={{ verticalAlign: -2 }} /> {t("Linux 支援 `/proc` 與 Docker cgroup v2/v1 限額監測")}</span>
          <span><MemoryStick size={13} style={{ verticalAlign: -2 }} /> {t("記憶體自動優先顯示容器 cgroup 上限，避免超用 OOM")}</span>
          <span><HardDrive size={13} style={{ verticalAlign: -2 }} /> {t("支援 NVIDIA (`nvidia-smi`) 與 Linux DRM (AMD/Intel) GPU")}</span>
        </div>
      </section>

      {mode === 'control' && <section style={{ ...panel, borderColor: '#92400e', display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: 18 }}>
        <div>
          <h3 style={{ marginTop: 0 }}>{t("CAD 重型服務接單控制")}</h3>
          <p style={muted}>{t("停止接單後，登入、監控、報告與既有結果仍可使用；新的上傳分析、比較與智慧標註會回覆維護中。")}</p>
          <input value={reason} onChange={event => setReason(event.target.value)} placeholder={t("維護原因")} style={{ ...fieldStyle, width: '100%', margin: '8px 0 12px' }} />
          {maintenance
            ? <button disabled={busy} onClick={() => setMaintenance(false)} style={{ ...buttonStyle, background: '#166534', borderColor: '#15803d' }}><PlayCircle size={16} />{t("恢復接單")}</button>
            : <button disabled={busy} onClick={() => setMaintenance(true)} style={{ ...buttonStyle, background: '#991b1b', borderColor: '#b91c1c' }}><PauseCircle size={16} />{t("停止接單")}</button>}
          {data?.runtime.reason && <div style={{ ...muted, marginTop: 10 }}>{t("目前原因：")}{t(data.runtime.reason)}</div>}
        </div>
        <div>
          <h3 style={{ marginTop: 0 }}>{t("實體程序控制")}</h3>
          <p style={muted}>{t(data?.runtime.process_control.reason) || t("正在檢查 supervisor…")}</p>
          <button disabled={busy || !data?.runtime.process_control.restart_available} onClick={restartBackend} style={{ ...buttonStyle, background: data?.runtime.process_control.restart_available ? '#2563eb' : '#262626', opacity: data?.runtime.process_control.restart_available ? 1 : 0.55 }}><RefreshCw size={15} />{t("重新啟動後端")}</button>
          <div style={{ ...muted, marginTop: 10 }}>Supervisor：{data?.runtime.process_control.supervisor_available ? t("已連線，後端受管理") : t("後端未受管理（需由 supervisor 啟動）")}</div>
        </div>
      </section>}

      {mode === 'monitor' && <section style={panel}>
        <h3 style={{ marginTop: 0, display: 'flex', gap: 8, alignItems: 'center' }}><Activity size={17} />{t("工作池即時狀態")}</h3>
        <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}><thead><tr>{['工作池', '目前活動', '佇列', 'Limiter 使用量', '設定上限'].map(value => <th key={value} style={th}>{value}</th>)}</tr></thead><tbody>
          <tr><td style={td}>{t("模型分析")}</td><td style={td}>{data?.active_heavy_jobs.analysis ?? '—'}</td><td style={td}>{data?.queued_jobs.analysis ?? '—'}</td><td style={td}>{data?.active_slots.analysis ?? '—'}</td><td style={td}>{data?.concurrency.analysis_max_concurrency ?? '—'}</td></tr>
          <tr><td style={td}>{t("智慧標註")}</td><td style={td}>{data?.active_heavy_jobs.annotation ?? '—'}</td><td style={td}>{data?.queued_jobs.annotation ?? '—'}</td><td style={td}>{data?.active_slots.annotation ?? '—'}</td><td style={td}>{data?.concurrency.annotation_max_concurrency ?? '—'}</td></tr>
        </tbody></table>
      </section>}
    </main>
  </div>;
}

function Metric({ label, value, color = '#f5f5f5' }: { label: string; value: string; color?: string }) {
  return <div style={panel}><div style={muted}>{t(label)}</div><div style={{ color, fontSize: 22, fontWeight: 700, marginTop: 8 }}>{value}</div></div>;
}

const centerStyle: CSSProperties = { minHeight: '100vh', display: 'grid', placeItems: 'center', background: '#171717', color: '#eee', textAlign: 'center' };
const th: CSSProperties = { textAlign: 'left', color: '#a3a3a3', padding: 9, borderBottom: '1px solid #333' };
const td: CSSProperties = { padding: 10, borderBottom: '1px solid #262626', color: '#d4d4d4' };
