import { useEffect, useRef, useState } from 'react';
import axios from 'axios';
import { RefreshCw } from 'lucide-react';
import './systemTheme.css';
import { V3_JOB_ACTIVITY_EVENT } from './v3AagApi';

type Status = {
  connected: boolean;
  maintenance: boolean;
  online: number | null;
  idle: number | null;
  executing: number | null;
  queued: number | null;
  runningJobs?: number | null;
  queuedJobs?: number | null;
  v3ActiveJobs?: number | null;
  frontendBuildId?: string | null;
};

const initial: Status = {
  connected: false,
  maintenance: false,
  online: null,
  idle: null,
  executing: null,
  queued: null,
  runningJobs: null,
  queuedJobs: null,
  v3ActiveJobs: null,
  frontendBuildId: null,
};

const API_BASE = import.meta.env.VITE_API_BASE_URL || '';

export default function SystemStatus({
  snapshot,
  onFrontendBuildOutdated,
}: {
  snapshot?: Status;
  onFrontendBuildOutdated?: (newBuildId: string) => void;
}) {
  const [current, setCurrent] = useState<Status>(initial);
  const [outdatedBuildId, setOutdatedBuildId] = useState<string | null>(null);
  const initialBuildIdRef = useRef<string | null>(null);
  const onOutdatedRef = useRef(onFrontendBuildOutdated);
  onOutdatedRef.current = onFrontendBuildOutdated;

  useEffect(() => {
    if (snapshot !== undefined) return;
    let disposed = false;
    let pending = false;
    let queuedRefresh = false;
    let consecutiveFailures = 0;
    let activityTimer: number | null = null;
    const controller = new AbortController();
    const load = async () => {
      if (document.hidden || disposed) return;
      if (pending) {
        queuedRefresh = true;
        return;
      }
      pending = true;
      try {
        const { data } = await axios.get(`${API_BASE}/api/system/status`, { timeout: 15000, signal: controller.signal });
        if (!disposed) {
          consecutiveFailures = 0;
          const buildId =
            typeof data.frontend_build_id === 'string' && data.frontend_build_id.trim()
              ? data.frontend_build_id.trim()
              : null;
          if (buildId) {
            if (!initialBuildIdRef.current) {
              initialBuildIdRef.current = buildId;
            } else if (buildId !== initialBuildIdRef.current) {
              setOutdatedBuildId(buildId);
              onOutdatedRef.current?.(buildId);
            }
          }
          setCurrent({
            connected: true,
            maintenance: Boolean(data.maintenance_mode),
            online: typeof data.online === 'number' ? data.online : null,
            idle: typeof data.idle === 'number' ? data.idle : null,
            executing: typeof data.executing_users === 'number' ? data.executing_users : null,
            queued: typeof data.queued_users === 'number' ? data.queued_users : null,
            runningJobs: typeof data.running_jobs_count === 'number' ? data.running_jobs_count : null,
            queuedJobs: typeof data.queued_jobs_count === 'number' ? data.queued_jobs_count : null,
            v3ActiveJobs: typeof data.v3_active_jobs_count === 'number' ? data.v3_active_jobs_count : null,
            frontendBuildId: buildId,
          });
        }
      } catch (err) {
        if (!disposed && !axios.isCancel(err)) {
          consecutiveFailures += 1;
          if (consecutiveFailures >= 2) {
            setCurrent(value => ({ ...value, connected: false }));
          }
        }
      } finally {
        pending = false;
        if (queuedRefresh && !disposed) {
          queuedRefresh = false;
          void load();
        }
      }
    };
    const onActivity = () => {
      if (disposed || document.hidden) return;
      if (activityTimer !== null) window.clearTimeout(activityTimer);
      activityTimer = window.setTimeout(() => {
        activityTimer = null;
        void load();
      }, 150);
    };
    void load();
    const timer = window.setInterval(load, 10000);
    document.addEventListener('visibilitychange', load);
    window.addEventListener(V3_JOB_ACTIVITY_EVENT, onActivity);
    return () => {
      disposed = true;
      if (activityTimer !== null) window.clearTimeout(activityTimer);
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', load);
      window.removeEventListener(V3_JOB_ACTIVITY_EVENT, onActivity);
    };
  }, [snapshot]);

  const status = snapshot ?? current;
  const executingCount =
    status.executing === null && status.runningJobs == null && status.v3ActiveJobs == null
      ? null
      : Math.max(
          status.executing ?? 0,
          status.runningJobs ?? 0,
          status.runningJobs == null ? (status.v3ActiveJobs ?? 0) : 0,
        );
  const queuedCount =
    status.queued === null && status.queuedJobs == null
      ? null
      : Math.max(status.queued ?? 0, status.queuedJobs ?? 0);

  return (
    <div className="system-status" role="status" title="在線、閒置與即時 CAD / V3 / V4 執行與排隊任務數；離線時保留最後一次數值。">
      <span className="system-status-service" style={{ color: !status.connected || status.maintenance ? '#fbbf24' : '#34d399' }}>
        {!status.connected ? '重新連線中' : status.maintenance ? '維護模式' : '服務正常'}
      </span>
      <span>在線 {status.online ?? '—'} · 閒置 {status.idle ?? '—'}</span>
      <span>執行 {executingCount ?? '—'} · 排隊 {queuedCount ?? '—'}</span>
      {outdatedBuildId && (
        <button
          type="button"
          onClick={() => window.location.reload()}
          title={`偵測到前端新版本 (${outdatedBuildId})，點此重新載入`}
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 4,
            padding: '2px 8px',
            borderRadius: 4,
            border: '1px solid #2563eb',
            background: '#2563eb',
            color: '#ffffff',
            fontSize: 11,
            fontWeight: 600,
            cursor: 'pointer',
            whiteSpace: 'nowrap',
          }}
        >
          <RefreshCw size={12} />
          <span>重新載入</span>
        </button>
      )}
    </div>
  );
}
