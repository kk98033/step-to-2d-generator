import { useCallback, useEffect, useMemo, useState, type CSSProperties, type MouseEvent } from 'react';
import axios from 'axios';
import { AuditRequestDetails, auditActionLabels, requestInfo } from './AuditRequestDetails';
import {
  Activity, AlertTriangle, BarChart3, CheckCircle2, Clock3, Cpu, Download,
  FileText, Gauge, Layers, RefreshCw, Search, TrendingUp, Trophy, Users,
} from 'lucide-react';
import { apiErrorMessage, buttonStyle, fieldStyle } from './AccountPortal';

const API_BASE = import.meta.env.VITE_API_BASE_URL || '';
const panel: CSSProperties = { background: '#171717', border: '1px solid #303030', borderRadius: 6, padding: 16 };
const subPanel: CSSProperties = { background: '#101010', border: '1px solid #292929', borderRadius: 4, padding: 12 };
const muted: CSSProperties = { color: '#a3a3a3', fontSize: 12 };
const th: CSSProperties = { textAlign: 'left', color: '#a3a3a3', padding: 9, borderBottom: '1px solid #333', whiteSpace: 'nowrap' };
const td: CSSProperties = { padding: 9, borderBottom: '1px solid #262626', color: '#d4d4d4', verticalAlign: 'top' };

type MonitoringRange = '24h' | '7d' | '30d';

interface MonitoringSeriesPoint {
  at: string;
  online_max: number;
  online_avg: number;
  idle_avg: number;
  active_cad_max: number;
  queued_cad_max: number;
  running_jobs_max: number;
  queued_jobs_max: number;
  cpu_avg: number | null;
  cpu_max: number | null;
  memory_avg: number | null;
  memory_max: number | null;
}

interface MonitoringPeaks {
  peak_online_users: number;
  peak_online_at: string | null;
  peak_active_cad_users: number;
  peak_active_cad_at: string | null;
  peak_queued_cad_users: number;
  peak_queued_cad_at: string | null;
  peak_running_jobs: number;
  peak_running_jobs_at: string | null;
  peak_cpu_percent: number | null;
  peak_cpu_at: string | null;
  peak_memory_percent: number | null;
  peak_memory_at: string | null;
  sample_count: number;
  oldest_sample_at: string | null;
  newest_sample_at: string | null;
}

interface MonitoringHourlyPoint {
  hour: number;
  label: string;
  online_max: number;
  online_avg: number;
  active_cad_max: number;
  cad_ops: number;
}

interface MonitoringUsageSummary {
  unique_active_users: number;
  total_v3_renders: number;
  total_v3_analyses: number;
  total_uploads: number;
  total_errors: number;
  watchdog_releases: number;
  success_rate_pct: number | null;
}

interface MonitoringDailyUsage {
  date: string;
  renders: number;
  analyses: number;
  uploads: number;
  errors: number;
  unique_users: number;
}

interface MonitoringTopUser {
  user_id: string;
  display_name: string;
  email: string;
  cad_ops: number;
  renders: number;
  errors: number;
}

interface MonitoringHistoryResponse {
  range: MonitoringRange;
  sampler_interval_seconds: number;
  series: MonitoringSeriesPoint[];
  peaks: MonitoringPeaks;
  hourly_profile: MonitoringHourlyPoint[];
  busiest_hour: string | null;
  usage_summary: MonitoringUsageSummary;
  daily_usage: MonitoringDailyUsage[];
  top_users: MonitoringTopUser[];
}

function localTime(value?: string | null) {
  if (!value) return '—';
  const dt = new Date(value);
  if (Number.isNaN(dt.getTime())) return '—';
  return dt.toLocaleString('zh-TW', { timeZone: 'Asia/Taipei', hour12: false });
}

function shortTaipeiTime(value?: string | null) {
  if (!value) return '尚無紀錄';
  const dt = new Date(value);
  if (Number.isNaN(dt.getTime())) return '尚無紀錄';
  return dt.toLocaleString('zh-TW', {
    timeZone: 'Asia/Taipei',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

function axisTaipeiTime(value: string, range: MonitoringRange) {
  const dt = new Date(value);
  if (Number.isNaN(dt.getTime())) return '';
  if (range === '24h') {
    return dt.toLocaleTimeString('zh-TW', {
      timeZone: 'Asia/Taipei',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    });
  }
  return dt.toLocaleString('zh-TW', {
    timeZone: 'Asia/Taipei',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

function fmtPct(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
  return `${value.toFixed(1)}%`;
}

function fmtDec(value: number | null | undefined, digits = 1): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
  return value.toFixed(digits);
}

function duration(seconds?: number) {
  const value = Math.max(0, Number(seconds || 0));
  if (value < 60) return `${value.toFixed(0)} 秒`;
  return `${Math.floor(value / 60)} 分 ${Math.round(value % 60)} 秒`;
}

function pageLabel(page?: string) {
  const labels: Record<string, string> = {
    '/': '主系統', '/admin': '管理總覽', '/admin/accounts': '帳號管理', '/admin/system': '資源監控',
    '/admin/accounts/import': '批次匯入', '/admin/accounts/passwords': '密碼管理',
    '/admin/presence': '使用者即時狀態', '/admin/service-control': '服務控制',
    '/admin/tags': '推薦標籤', '/admin/trash': '全域回收桶', '/admin/logs': '系統紀錄', '/admin/settings': '系統設定',
    '/admin/stress-test': '容量壓測', '/admin/api-graph': 'API Graph',
  };
  if (page?.startsWith('/admin/operations/')) return '工作重現';
  return labels[page || ''] || page || '未知頁面';
}

function csvCell(value: unknown) {
  return `"${String(value ?? '').replaceAll('"', '""')}"`;
}

function downloadCsv(filename: string, rows: unknown[][]) {
  const csv = `\ufeff${rows.map(row => row.map(csvCell).join(',')).join('\r\n')}`;
  const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }));
  const anchor = document.createElement('a');
  anchor.href = url; anchor.download = filename; anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function LegendSwatch({ color, label }: { color: string; label: string }) {
  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5, fontSize: 11, color: '#a3a3a3', whiteSpace: 'nowrap' }}>
      <span style={{ width: 9, height: 9, borderRadius: 2, background: color, display: 'inline-block', flexShrink: 0 }} />
      <span>{label}</span>
    </span>
  );
}

function TrendChart({ trend }: { trend: any[] }) {
  const values = trend.map(item => Number(item.seen_users || 0));
  const active = trend.map(item => Number(item.active_users || 0));
  const maximum = Math.max(1, ...values);
  const line = (items: number[]) => items.map((value, index) => {
    const x = items.length <= 1 ? 0 : index * 100 / (items.length - 1);
    return `${x},${96 - value / maximum * 88}`;
  }).join(' ');
  return <div style={{ background: '#101010', border: '1px solid #292929', padding: 12 }}>
    <svg viewBox="0 0 100 100" preserveAspectRatio="none" style={{ width: '100%', height: 145, display: 'block' }}>
      {[25, 50, 75].map(y => <line key={y} x1="0" x2="100" y1={y} y2={y} stroke="#292929" strokeWidth="0.5" />)}
      {values.length > 1 && <polyline points={line(values)} fill="none" stroke="#60a5fa" strokeWidth="1.8" vectorEffect="non-scaling-stroke" />}
      {active.length > 1 && <polyline points={line(active)} fill="none" stroke="#34d399" strokeWidth="1.8" vectorEffect="non-scaling-stroke" />}
    </svg>
    <div style={{ ...muted, display: 'flex', justifyContent: 'space-between', gap: 12, marginTop: 6, flexWrap: 'wrap' }}>
      <span style={{ display: 'inline-flex', gap: 12, alignItems: 'center' }}>
        <LegendSwatch color="#60a5fa" label="曾出現人數" />
        <LegendSwatch color="#34d399" label="活動人數" />
      </span>
      <span>最近 60 分鐘，峰值 {maximum} 人</span>
    </div>
  </div>;
}

function buildNumericSegments(values: Array<number | null | undefined>): Array<Array<{ idx: number; val: number }>> {
  const segments: Array<Array<{ idx: number; val: number }>> = [];
  let current: Array<{ idx: number; val: number }> = [];
  values.forEach((raw, idx) => {
    if (typeof raw === 'number' && Number.isFinite(raw)) {
      current.push({ idx, val: raw });
    } else if (current.length > 0) {
      segments.push(current);
      current = [];
    }
  });
  if (current.length > 0) segments.push(current);
  return segments;
}

function ConcurrencyHistoryChart({ series, range }: { series: MonitoringSeriesPoint[]; range: MonitoringRange }) {
  const [hoveredIdx, setHoveredIdx] = useState<number | null>(null);
  const width = 640;
  const height = 195;
  const pad = { left: 36, right: 14, top: 14, bottom: 26 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;

  const maxVal = useMemo(() => {
    let peak = 1;
    for (const pt of series) {
      peak = Math.max(peak, Number(pt.online_max || 0), Number(pt.active_cad_max || 0), Number(pt.queued_cad_max || 0));
    }
    return peak;
  }, [series]);

  const yTicks = useMemo(() => {
    if (maxVal <= 1) return [0, 1];
    if (maxVal === 2) return [0, 1, 2];
    const mid = Math.round(maxVal / 2);
    return Array.from(new Set([0, mid, maxVal]));
  }, [maxVal]);

  const xAt = (idx: number) =>
    series.length <= 1 ? pad.left + plotW / 2 : pad.left + (idx / (series.length - 1)) * plotW;
  const yAt = (val: number) => pad.top + plotH - (Math.max(0, val) / maxVal) * plotH;

  const toPolyline = (getter: (pt: MonitoringSeriesPoint) => number) =>
    series.map((pt, idx) => `${xAt(idx).toFixed(1)},${yAt(getter(pt)).toFixed(1)}`).join(' ');

  const handleMouseMove = (event: MouseEvent<SVGSVGElement>) => {
    if (!series.length) return;
    const rect = event.currentTarget.getBoundingClientRect();
    if (!rect.width) return;
    const svgX = ((event.clientX - rect.left) / rect.width) * width;
    if (series.length === 1) {
      setHoveredIdx(0);
      return;
    }
    const ratio = Math.max(0, Math.min(1, (svgX - pad.left) / plotW));
    setHoveredIdx(Math.round(ratio * (series.length - 1)));
  };

  const activePoint = hoveredIdx !== null && hoveredIdx < series.length ? series[hoveredIdx] : null;
  const axisIndices = series.length >= 3
    ? [0, Math.floor((series.length - 1) / 2), series.length - 1]
    : series.length === 2
      ? [0, 1]
      : series.length === 1
        ? [0]
        : [];

  return (
    <div style={subPanel}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap', marginBottom: 8 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 7, fontSize: 13, fontWeight: 600, color: '#e5e5e5' }}>
          <TrendingUp size={15} color="#60a5fa" />
          <span>歷史在線與 CAD 併發趨勢圖</span>
        </div>
        <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
          <LegendSwatch color="#60a5fa" label="最高在線" />
          <LegendSwatch color="#34d399" label="最高 CAD 執行" />
          <LegendSwatch color="#f97316" label="最高排隊" />
        </div>
      </div>

      {series.length === 0 ? (
        <div style={{ height: 180, display: 'grid', placeItems: 'center', color: '#737373', fontSize: 12, border: '1px dashed #292929' }}>
          此時間區間尚無背景採樣紀錄（後端每分鐘自動寫入）
        </div>
      ) : (
        <>
          <svg
            viewBox={`0 0 ${width} ${height}`}
            style={{ width: '100%', height: 195, display: 'block', cursor: 'crosshair' }}
            onMouseMove={handleMouseMove}
            onMouseLeave={() => setHoveredIdx(null)}
          >
            {yTicks.map(tick => {
              const y = yAt(tick);
              return (
                <g key={tick}>
                  <line x1={pad.left} x2={width - pad.right} y1={y} y2={y} stroke="#262626" strokeWidth="1" />
                  <text x={pad.left - 6} y={y + 3.5} textAnchor="end" fill="#737373" fontSize="10">{tick}</text>
                </g>
              );
            })}

            {series.length > 1 ? (
              <>
                <polyline points={toPolyline(pt => Number(pt.online_max || 0))} fill="none" stroke="#60a5fa" strokeWidth="2" />
                <polyline points={toPolyline(pt => Number(pt.active_cad_max || 0))} fill="none" stroke="#34d399" strokeWidth="2" />
                <polyline points={toPolyline(pt => Number(pt.queued_cad_max || 0))} fill="none" stroke="#f97316" strokeWidth="2" />
              </>
            ) : (
              <>
                <circle cx={xAt(0)} cy={yAt(Number(series[0].online_max || 0))} r={4} fill="#60a5fa" />
                <circle cx={xAt(0)} cy={yAt(Number(series[0].active_cad_max || 0))} r={4} fill="#34d399" />
                <circle cx={xAt(0)} cy={yAt(Number(series[0].queued_cad_max || 0))} r={4} fill="#f97316" />
              </>
            )}

            {hoveredIdx !== null && activePoint && (
              <g>
                <line
                  x1={xAt(hoveredIdx)}
                  x2={xAt(hoveredIdx)}
                  y1={pad.top}
                  y2={pad.top + plotH}
                  stroke="#525252"
                  strokeWidth="1"
                  strokeDasharray="3 3"
                />
                <circle cx={xAt(hoveredIdx)} cy={yAt(Number(activePoint.online_max || 0))} r={3.5} fill="#60a5fa" stroke="#101010" strokeWidth="1.2" />
                <circle cx={xAt(hoveredIdx)} cy={yAt(Number(activePoint.active_cad_max || 0))} r={3.5} fill="#34d399" stroke="#101010" strokeWidth="1.2" />
                <circle cx={xAt(hoveredIdx)} cy={yAt(Number(activePoint.queued_cad_max || 0))} r={3.5} fill="#f97316" stroke="#101010" strokeWidth="1.2" />
              </g>
            )}

            {axisIndices.map((idx, pos) => (
              <text
                key={`${idx}-${pos}`}
                x={xAt(idx)}
                y={height - 7}
                textAnchor={pos === 0 && axisIndices.length > 1 ? 'start' : pos === axisIndices.length - 1 && axisIndices.length > 1 ? 'end' : 'middle'}
                fill="#737373"
                fontSize="10"
              >
                {axisTaipeiTime(series[idx].at, range)}
              </text>
            ))}
          </svg>

          <div
            style={{
              marginTop: 6,
              padding: '6px 10px',
              background: '#171717',
              border: '1px solid #262626',
              fontSize: 11,
              color: '#a3a3a3',
              display: 'flex',
              justifyContent: 'space-between',
              gap: 10,
              flexWrap: 'wrap',
              minHeight: 28,
              alignItems: 'center',
            }}
          >
            {activePoint ? (
              <>
                <strong style={{ color: '#e5e5e5' }}>{localTime(activePoint.at)}</strong>
                <span>
                  最高在線 <strong style={{ color: '#60a5fa' }}>{activePoint.online_max}</strong>（平均 {fmtDec(activePoint.online_avg)} · 閒置均 {fmtDec(activePoint.idle_avg)}）
                  {' · '}CAD 執行 <strong style={{ color: '#34d399' }}>{activePoint.active_cad_max}</strong>（任務 {activePoint.running_jobs_max}）
                  {' · '}排隊 <strong style={{ color: '#f97316' }}>{activePoint.queued_cad_max}</strong>（佇列 {activePoint.queued_jobs_max}）
                </span>
              </>
            ) : (
              <>
                <span>移動滑鼠至圖表檢視各時間點詳細併發數值</span>
                <span>共 {series.length} 個時間切片 · 峰值 {maxVal} 人</span>
              </>
            )}
          </div>
        </>
      )}
    </div>
  );
}

function ResourceHistoryChart({ series, range }: { series: MonitoringSeriesPoint[]; range: MonitoringRange }) {
  const [hoveredIdx, setHoveredIdx] = useState<number | null>(null);
  const width = 640;
  const height = 195;
  const pad = { left: 38, right: 14, top: 14, bottom: 26 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;

  const cpuSegments = useMemo(() => buildNumericSegments(series.map(pt => pt.cpu_max)), [series]);
  const memSegments = useMemo(() => buildNumericSegments(series.map(pt => pt.memory_max)), [series]);
  const hasResourceData = cpuSegments.length > 0 || memSegments.length > 0;

  const xAt = (idx: number) =>
    series.length <= 1 ? pad.left + plotW / 2 : pad.left + (idx / (series.length - 1)) * plotW;
  const yAt = (pct: number) => pad.top + plotH - (Math.max(0, Math.min(100, pct)) / 100) * plotH;

  const handleMouseMove = (event: MouseEvent<SVGSVGElement>) => {
    if (!series.length) return;
    const rect = event.currentTarget.getBoundingClientRect();
    if (!rect.width) return;
    const svgX = ((event.clientX - rect.left) / rect.width) * width;
    if (series.length === 1) {
      setHoveredIdx(0);
      return;
    }
    const ratio = Math.max(0, Math.min(1, (svgX - pad.left) / plotW));
    setHoveredIdx(Math.round(ratio * (series.length - 1)));
  };

  const activePoint = hoveredIdx !== null && hoveredIdx < series.length ? series[hoveredIdx] : null;
  const axisIndices = series.length >= 3
    ? [0, Math.floor((series.length - 1) / 2), series.length - 1]
    : series.length === 2
      ? [0, 1]
      : series.length === 1
        ? [0]
        : [];

  return (
    <div style={subPanel}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap', marginBottom: 8 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 7, fontSize: 13, fontWeight: 600, color: '#e5e5e5' }}>
          <Gauge size={15} color="#22d3ee" />
          <span>歷史 CPU / 記憶體使用率趨勢圖</span>
        </div>
        <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
          <LegendSwatch color="#22d3ee" label="CPU 最大值 (%)" />
          <LegendSwatch color="#c084fc" label="RAM 最大值 (%)" />
        </div>
      </div>

      {!hasResourceData ? (
        <div style={{ height: 180, display: 'grid', placeItems: 'center', color: '#737373', fontSize: 12, border: '1px dashed #292929' }}>
          此時間區間尚無 CPU / 記憶體採樣數值
        </div>
      ) : (
        <>
          <svg
            viewBox={`0 0 ${width} ${height}`}
            style={{ width: '100%', height: 195, display: 'block', cursor: 'crosshair' }}
            onMouseMove={handleMouseMove}
            onMouseLeave={() => setHoveredIdx(null)}
          >
            {[0, 25, 50, 75, 100].map(tick => {
              const y = yAt(tick);
              return (
                <g key={tick}>
                  <line x1={pad.left} x2={width - pad.right} y1={y} y2={y} stroke="#262626" strokeWidth="1" />
                  <text x={pad.left - 6} y={y + 3.5} textAnchor="end" fill="#737373" fontSize="10">{tick}%</text>
                </g>
              );
            })}

            {cpuSegments.map((seg, sIdx) =>
              seg.length > 1 ? (
                <polyline
                  key={`cpu-${sIdx}`}
                  points={seg.map(pt => `${xAt(pt.idx).toFixed(1)},${yAt(pt.val).toFixed(1)}`).join(' ')}
                  fill="none"
                  stroke="#22d3ee"
                  strokeWidth="2"
                />
              ) : (
                <circle key={`cpu-pt-${sIdx}`} cx={xAt(seg[0].idx)} cy={yAt(seg[0].val)} r={3.5} fill="#22d3ee" />
              ),
            )}

            {memSegments.map((seg, sIdx) =>
              seg.length > 1 ? (
                <polyline
                  key={`mem-${sIdx}`}
                  points={seg.map(pt => `${xAt(pt.idx).toFixed(1)},${yAt(pt.val).toFixed(1)}`).join(' ')}
                  fill="none"
                  stroke="#c084fc"
                  strokeWidth="2"
                />
              ) : (
                <circle key={`mem-pt-${sIdx}`} cx={xAt(seg[0].idx)} cy={yAt(seg[0].val)} r={3.5} fill="#c084fc" />
              ),
            )}

            {hoveredIdx !== null && activePoint && (
              <g>
                <line
                  x1={xAt(hoveredIdx)}
                  x2={xAt(hoveredIdx)}
                  y1={pad.top}
                  y2={pad.top + plotH}
                  stroke="#525252"
                  strokeWidth="1"
                  strokeDasharray="3 3"
                />
                {typeof activePoint.cpu_max === 'number' && Number.isFinite(activePoint.cpu_max) && (
                  <circle cx={xAt(hoveredIdx)} cy={yAt(activePoint.cpu_max)} r={3.5} fill="#22d3ee" stroke="#101010" strokeWidth="1.2" />
                )}
                {typeof activePoint.memory_max === 'number' && Number.isFinite(activePoint.memory_max) && (
                  <circle cx={xAt(hoveredIdx)} cy={yAt(activePoint.memory_max)} r={3.5} fill="#c084fc" stroke="#101010" strokeWidth="1.2" />
                )}
              </g>
            )}

            {axisIndices.map((idx, pos) => (
              <text
                key={`${idx}-${pos}`}
                x={xAt(idx)}
                y={height - 7}
                textAnchor={pos === 0 && axisIndices.length > 1 ? 'start' : pos === axisIndices.length - 1 && axisIndices.length > 1 ? 'end' : 'middle'}
                fill="#737373"
                fontSize="10"
              >
                {axisTaipeiTime(series[idx].at, range)}
              </text>
            ))}
          </svg>

          <div
            style={{
              marginTop: 6,
              padding: '6px 10px',
              background: '#171717',
              border: '1px solid #262626',
              fontSize: 11,
              color: '#a3a3a3',
              display: 'flex',
              justifyContent: 'space-between',
              gap: 10,
              flexWrap: 'wrap',
              minHeight: 28,
              alignItems: 'center',
            }}
          >
            {activePoint ? (
              <>
                <strong style={{ color: '#e5e5e5' }}>{localTime(activePoint.at)}</strong>
                <span>
                  CPU 最大 <strong style={{ color: '#22d3ee' }}>{fmtPct(activePoint.cpu_max)}</strong>（平均 {fmtPct(activePoint.cpu_avg)}）
                  {' · '}RAM 最大 <strong style={{ color: '#c084fc' }}>{fmtPct(activePoint.memory_max)}</strong>（平均 {fmtPct(activePoint.memory_avg)}）
                </span>
              </>
            ) : (
              <>
                <span>移動滑鼠至圖表檢視各時間點 CPU / 記憶體峰值與平均值</span>
                <span>0% – 100% 系統使用率</span>
              </>
            )}
          </div>
        </>
      )}
    </div>
  );
}

function HourlyPeakBarChart({ hourly, busiestHour }: { hourly: MonitoringHourlyPoint[]; busiestHour: string | null }) {
  const [hoveredHour, setHoveredHour] = useState<number | null>(null);
  const buckets = useMemo(() => {
    const byHour = new Map<number, MonitoringHourlyPoint>();
    for (const item of hourly) {
      byHour.set(item.hour, item);
    }
    return Array.from({ length: 24 }, (_, h) => byHour.get(h) || {
      hour: h,
      label: `${String(h).padStart(2, '0')}:00`,
      online_max: 0,
      online_avg: 0,
      active_cad_max: 0,
      cad_ops: 0,
    });
  }, [hourly]);

  const maxVal = useMemo(
    () => Math.max(1, ...buckets.map(b => Math.max(b.online_max || 0, b.active_cad_max || 0))),
    [buckets],
  );
  const width = 560;
  const height = 190;
  const pad = { left: 32, right: 10, top: 14, bottom: 24 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;
  const slotW = plotW / 24;
  const yAt = (v: number) => pad.top + plotH - (Math.max(0, v) / maxVal) * plotH;
  const activeBucket = hoveredHour !== null ? buckets[hoveredHour] : null;

  return (
    <div style={subPanel}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap', marginBottom: 8 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 7, fontSize: 13, fontWeight: 600, color: '#e5e5e5' }}>
          <Clock3 size={15} color="#fbbf24" />
          <span>24 小時尖峰時段分佈（台北時間）</span>
        </div>
        <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
          <LegendSwatch color="#3b82f6" label="最高在線" />
          <LegendSwatch color="#34d399" label="最高 CAD 執行" />
          {busiestHour && (
            <span style={{ fontSize: 11, color: '#fbbf24', background: '#2a1d0b', border: '1px solid #92400e', padding: '1px 6px', borderRadius: 3 }}>
              尖峰 {busiestHour}
            </span>
          )}
        </div>
      </div>

      <svg viewBox={`0 0 ${width} ${height}`} style={{ width: '100%', height: 190, display: 'block' }}>
        {[0, Math.round(maxVal / 2), maxVal].filter((v, i, arr) => arr.indexOf(v) === i).map(tick => {
          const y = yAt(tick);
          return (
            <g key={tick}>
              <line x1={pad.left} x2={width - pad.right} y1={y} y2={y} stroke="#262626" strokeWidth="1" />
              <text x={pad.left - 5} y={y + 3.5} textAnchor="end" fill="#737373" fontSize="10">{tick}</text>
            </g>
          );
        })}

        {buckets.map((bucket, idx) => {
          const x0 = pad.left + idx * slotW;
          const isBusiest = busiestHour === bucket.label;
          const isHovered = hoveredHour === bucket.hour;
          const onlineH = (Math.max(0, bucket.online_max) / maxVal) * plotH;
          const cadH = (Math.max(0, bucket.active_cad_max) / maxVal) * plotH;
          const barW = Math.max(4, (slotW - 6) / 2);
          return (
            <g
              key={bucket.hour}
              onMouseEnter={() => setHoveredHour(bucket.hour)}
              onMouseLeave={() => setHoveredHour(null)}
              style={{ cursor: 'pointer' }}
            >
              <rect
                x={x0 + 0.5}
                y={pad.top}
                width={slotW - 1}
                height={plotH}
                fill={isHovered ? '#262626' : isBusiest ? '#172554' : 'transparent'}
              />
              {onlineH > 0 && (
                <rect
                  x={x0 + 2}
                  y={pad.top + plotH - onlineH}
                  width={barW}
                  height={onlineH}
                  fill={isBusiest ? '#60a5fa' : '#3b82f6'}
                />
              )}
              {cadH > 0 && (
                <rect
                  x={x0 + 3 + barW}
                  y={pad.top + plotH - cadH}
                  width={barW}
                  height={cadH}
                  fill="#34d399"
                />
              )}
              {(bucket.hour % 3 === 0 || bucket.hour === 23) && (
                <text x={x0 + slotW / 2} y={height - 7} textAnchor="middle" fill={isBusiest ? '#fbbf24' : '#737373'} fontSize="9.5">
                  {String(bucket.hour).padStart(2, '0')}
                </text>
              )}
            </g>
          );
        })}
      </svg>

      <div
        style={{
          marginTop: 6,
          padding: '6px 10px',
          background: '#171717',
          border: '1px solid #262626',
          fontSize: 11,
          color: '#a3a3a3',
          display: 'flex',
          justifyContent: 'space-between',
          gap: 8,
          flexWrap: 'wrap',
          minHeight: 28,
          alignItems: 'center',
        }}
      >
        {activeBucket ? (
          <>
            <strong style={{ color: '#e5e5e5' }}>{activeBucket.label} 時段</strong>
            <span>
              最高在線 <strong style={{ color: '#60a5fa' }}>{activeBucket.online_max}</strong>（均 {fmtDec(activeBucket.online_avg)}）
              {' · '}CAD 執行 <strong style={{ color: '#34d399' }}>{activeBucket.active_cad_max}</strong>
              {' · '}CAD 作業 <strong style={{ color: '#fbbf24' }}>{activeBucket.cad_ops}</strong> 筆
            </span>
          </>
        ) : (
          <span>滑鼠移至各小時柱狀檢視該時段在線高峰與 CAD 作業量</span>
        )}
      </div>
    </div>
  );
}

function DailyUsagePanel({ daily }: { daily: MonitoringDailyUsage[] }) {
  const [hoveredDate, setHoveredDate] = useState<string | null>(null);
  const chronological = useMemo(() => [...daily].sort((a, b) => a.date.localeCompare(b.date)), [daily]);
  const newestFirst = useMemo(() => [...chronological].reverse(), [chronological]);

  const maxTotal = useMemo(
    () => Math.max(1, ...chronological.map(d => (d.renders || 0) + (d.analyses || 0) + (d.uploads || 0) + (d.errors || 0))),
    [chronological],
  );

  const width = 560;
  const height = 148;
  const pad = { left: 32, right: 10, top: 12, bottom: 22 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;
  const slotW = chronological.length > 0 ? plotW / chronological.length : plotW;
  const activeDay = hoveredDate ? chronological.find(d => d.date === hoveredDate) || null : null;

  return (
    <div style={subPanel}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap', marginBottom: 8 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 7, fontSize: 13, fontWeight: 600, color: '#e5e5e5' }}>
          <BarChart3 size={15} color="#34d399" />
          <span>每日 CAD 作業量統計</span>
        </div>
        <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
          <LegendSwatch color="#3b82f6" label="出圖" />
          <LegendSwatch color="#34d399" label="分析" />
          <LegendSwatch color="#f59e0b" label="上傳" />
          <LegendSwatch color="#ef4444" label="錯誤" />
        </div>
      </div>

      {chronological.length === 0 ? (
        <div style={{ height: 180, display: 'grid', placeItems: 'center', color: '#737373', fontSize: 12, border: '1px dashed #292929' }}>
          此時間區間尚無每日 CAD 作業紀錄
        </div>
      ) : (
        <>
          <svg viewBox={`0 0 ${width} ${height}`} style={{ width: '100%', height: 148, display: 'block' }}>
            {[0, Math.round(maxTotal / 2), maxTotal].filter((v, i, arr) => arr.indexOf(v) === i).map(tick => {
              const y = pad.top + plotH - (tick / maxTotal) * plotH;
              return (
                <g key={tick}>
                  <line x1={pad.left} x2={width - pad.right} y1={y} y2={y} stroke="#262626" strokeWidth="1" />
                  <text x={pad.left - 5} y={y + 3.5} textAnchor="end" fill="#737373" fontSize="10">{tick}</text>
                </g>
              );
            })}

            {chronological.map((day, idx) => {
              const x0 = pad.left + idx * slotW;
              const barW = Math.min(28, Math.max(5, slotW - 6));
              const bx = x0 + (slotW - barW) / 2;
              const segs = [
                { key: 'renders', val: day.renders || 0, color: '#3b82f6' },
                { key: 'analyses', val: day.analyses || 0, color: '#34d399' },
                { key: 'uploads', val: day.uploads || 0, color: '#f59e0b' },
                { key: 'errors', val: day.errors || 0, color: '#ef4444' },
              ];
              let cursorY = pad.top + plotH;
              const labelStep = Math.max(1, Math.ceil(chronological.length / 7));
              const showLabel = idx % labelStep === 0 || idx === chronological.length - 1;
              return (
                <g
                  key={day.date}
                  onMouseEnter={() => setHoveredDate(day.date)}
                  onMouseLeave={() => setHoveredDate(null)}
                  style={{ cursor: 'pointer' }}
                >
                  <rect
                    x={x0}
                    y={pad.top}
                    width={slotW}
                    height={plotH}
                    fill={hoveredDate === day.date ? '#262626' : 'transparent'}
                  />
                  {segs.map(seg => {
                    if (seg.val <= 0) return null;
                    const h = (seg.val / maxTotal) * plotH;
                    cursorY -= h;
                    return <rect key={seg.key} x={bx} y={cursorY} width={barW} height={h} fill={seg.color} />;
                  })}
                  {showLabel && (
                    <text x={x0 + slotW / 2} y={height - 6} textAnchor="middle" fill="#737373" fontSize="9.5">
                      {day.date.slice(5)}
                    </text>
                  )}
                </g>
              );
            })}
          </svg>

          <div
            style={{
              marginTop: 4,
              marginBottom: 8,
              padding: '5px 10px',
              background: '#171717',
              border: '1px solid #262626',
              fontSize: 11,
              color: '#a3a3a3',
              display: 'flex',
              justifyContent: 'space-between',
              gap: 8,
              flexWrap: 'wrap',
              minHeight: 26,
              alignItems: 'center',
            }}
          >
            {activeDay ? (
              <>
                <strong style={{ color: '#e5e5e5' }}>{activeDay.date}</strong>
                <span>
                  出圖 <strong style={{ color: '#60a5fa' }}>{activeDay.renders}</strong>
                  {' · '}分析 <strong style={{ color: '#34d399' }}>{activeDay.analyses}</strong>
                  {' · '}上傳 <strong style={{ color: '#fbbf24' }}>{activeDay.uploads}</strong>
                  {' · '}錯誤 <strong style={{ color: '#f87171' }}>{activeDay.errors}</strong>
                  {' · '}活躍 <strong style={{ color: '#e5e5e5' }}>{activeDay.unique_users}</strong> 人
                </span>
              </>
            ) : (
              <span>最近 {chronological.length} 日作業分佈（滑鼠移至柱狀檢視當日明細）</span>
            )}
          </div>

          <div style={{ overflowX: 'auto', maxHeight: 165, overflowY: 'auto', border: '1px solid #262626' }}>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 11 }}>
              <thead>
                <tr style={{ background: '#171717' }}>
                  {['日期', '出圖', '分析', '上傳', '錯誤', '活躍人數'].map(label => (
                    <th key={label} style={{ ...th, padding: '6px 8px', fontSize: 11 }}>{label}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {newestFirst.map(day => (
                  <tr
                    key={day.date}
                    onMouseEnter={() => setHoveredDate(day.date)}
                    onMouseLeave={() => setHoveredDate(null)}
                    style={{ background: hoveredDate === day.date ? '#1f1f1f' : 'transparent' }}
                  >
                    <td style={{ ...td, padding: '6px 8px', fontWeight: 600 }}>{day.date}</td>
                    <td style={{ ...td, padding: '6px 8px', color: '#60a5fa' }}>{day.renders}</td>
                    <td style={{ ...td, padding: '6px 8px', color: '#34d399' }}>{day.analyses}</td>
                    <td style={{ ...td, padding: '6px 8px', color: '#fbbf24' }}>{day.uploads}</td>
                    <td style={{ ...td, padding: '6px 8px', color: day.errors > 0 ? '#f87171' : '#737373' }}>{day.errors}</td>
                    <td style={{ ...td, padding: '6px 8px' }}>{day.unique_users}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  );
}

function TopUsersTable({ topUsers }: { topUsers: MonitoringTopUser[] }) {
  const rows = topUsers.slice(0, 8);
  const maxOps = Math.max(1, ...rows.map(u => Number(u.cad_ops || 0)));

  return (
    <div style={{ ...subPanel, marginTop: 12 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, marginBottom: 8 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 7, fontSize: 13, fontWeight: 600, color: '#e5e5e5' }}>
          <Trophy size={15} color="#fbbf24" />
          <span>期間最活躍工程師排行（Top 8）</span>
        </div>
        <span style={muted}>依期間 CAD 作業總數排序</span>
      </div>
      <div style={{ overflowX: 'auto' }}>
        <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}>
          <thead>
            <tr>
              {['#', '工程師', 'CAD 作業數', '2D 出圖', '錯誤數', '作業佔比'].map(label => (
                <th key={label} style={{ ...th, padding: '7px 9px' }}>{label}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((u, idx) => {
              const ops = Number(u.cad_ops || 0);
              const barPct = Math.max(4, Math.round((ops / maxOps) * 100));
              return (
                <tr key={u.user_id || `${u.email}-${idx}`}>
                  <td style={{ ...td, padding: '7px 9px', color: idx < 3 ? '#fbbf24' : '#737373', fontWeight: 700, width: 34 }}>{idx + 1}</td>
                  <td style={{ ...td, padding: '7px 9px' }}>
                    <a
                      href={`/admin/logs?user=${encodeURIComponent(u.email || u.display_name)}`}
                      style={{ color: '#93c5fd', fontWeight: 600, textDecoration: 'none' }}
                    >
                      {u.display_name || u.email || u.user_id}
                    </a>
                    {u.email && <div style={muted}>{u.email}</div>}
                  </td>
                  <td style={{ ...td, padding: '7px 9px', fontWeight: 700, color: '#e5e5e5' }}>{ops}</td>
                  <td style={{ ...td, padding: '7px 9px', color: '#60a5fa' }}>{u.renders}</td>
                  <td style={{ ...td, padding: '7px 9px', color: u.errors > 0 ? '#f87171' : '#737373' }}>{u.errors}</td>
                  <td style={{ ...td, padding: '7px 9px', minWidth: 150 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <div style={{ flex: 1, height: 7, background: '#262626', borderRadius: 2, overflow: 'hidden' }}>
                        <div style={{ width: `${barPct}%`, height: '100%', background: '#2563eb' }} />
                      </div>
                      <span style={{ fontSize: 11, color: '#a3a3a3', width: 34, textAlign: 'right' }}>{barPct}%</span>
                    </div>
                  </td>
                </tr>
              );
            })}
            {rows.length === 0 && (
              <tr>
                <td style={td} colSpan={6}>此時間區間尚無工程師 CAD 作業統計紀錄。</td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default function AdminWorkforceDashboard({ view = 'all' }: { view?: 'all' | 'presence' }) {
  const [workforce, setWorkforce] = useState<any>(null);
  const [operationLogs, setOperationLogs] = useState<any[]>([]);
  const [auditEvents, setAuditEvents] = useState<any[]>([]);
  const [search, setSearch] = useState('');
  const [presenceFilter, setPresenceFilter] = useState('ALL');
  const [logFilter, setLogFilter] = useState('ALL');
  const [error, setError] = useState('');
  const [selectedUserId, setSelectedUserId] = useState<string | null>(null);

  const [historyRange, setHistoryRange] = useState<MonitoringRange>('24h');
  const [monitoringHistory, setMonitoringHistory] = useState<MonitoringHistoryResponse | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState('');

  const loadWorkforce = async () => {
    const response = await axios.get(`${API_BASE}/api/admin/workforce`);
    setWorkforce(response.data);
  };
  const loadLogs = async () => {
    const [operations, audit] = await Promise.all([
      axios.get(`${API_BASE}/api/admin/operation-logs?limit=300`),
      axios.get(`${API_BASE}/api/admin/audit-events?limit=300`),
    ]);
    setOperationLogs(operations.data.logs || []);
    setAuditEvents(audit.data.events || []);
  };
  const loadMonitoringHistory = useCallback(async (range: MonitoringRange) => {
    setHistoryLoading(true);
    setHistoryError('');
    try {
      const response = await axios.get<MonitoringHistoryResponse>(
        `${API_BASE}/api/admin/monitoring/history`,
        { params: { range } },
      );
      setMonitoringHistory(response.data);
    } catch (reason) {
      setHistoryError(apiErrorMessage(reason, '長期背景監控歷史載入失敗'));
    } finally {
      setHistoryLoading(false);
    }
  }, []);

  useEffect(() => {
    const refreshWorkforce = () => loadWorkforce().catch(reason => setError(apiErrorMessage(reason, '人流資料載入失敗')));
    const refreshLogs = () => loadLogs().catch(reason => setError(apiErrorMessage(reason, '操作紀錄載入失敗')));
    refreshWorkforce();
    if (view === 'all') refreshLogs();
    const workforceTimer = window.setInterval(refreshWorkforce, 5000);
    const logTimer = view === 'all' ? window.setInterval(refreshLogs, 15000) : undefined;
    return () => { window.clearInterval(workforceTimer); if (logTimer) window.clearInterval(logTimer); };
  }, [view]);

  useEffect(() => {
    void loadMonitoringHistory(historyRange);
    const historyTimer = window.setInterval(() => {
      void loadMonitoringHistory(historyRange);
    }, 60000);
    return () => window.clearInterval(historyTimer);
  }, [historyRange, loadMonitoringHistory]);

  const exportHistoryCsv = () => {
    const series = monitoringHistory?.series || [];
    downloadCsv(`monitoring-history-${historyRange}.csv`, [
      [
        '時間 (Asia/Taipei)',
        '原始時間 (ISO)',
        '最高在線人數',
        '平均在線人數',
        '平均閒置人數',
        '最高 CAD 執行人數',
        '最高 CAD 排隊人數',
        '最高同時執行任務',
        '最高排隊任務',
        'CPU 平均 (%)',
        'CPU 最大 (%)',
        '記憶體平均 (%)',
        '記憶體最大 (%)',
      ],
      ...series.map(pt => [
        localTime(pt.at),
        pt.at,
        pt.online_max,
        pt.online_avg,
        pt.idle_avg,
        pt.active_cad_max,
        pt.queued_cad_max,
        pt.running_jobs_max,
        pt.queued_jobs_max,
        pt.cpu_avg ?? '',
        pt.cpu_max ?? '',
        pt.memory_avg ?? '',
        pt.memory_max ?? '',
      ]),
    ]);
  };

  const users = useMemo(() => (workforce?.users || []).filter((user: any) => {
    if (presenceFilter !== 'ALL' && user.status !== presenceFilter) return false;
    const query = search.trim().toLowerCase();
    return !query || [user.display_name, user.email, user.username, user.page, user.client_ip, user.user_agent, ...(user.jobs || []).map((job: any) => `${job.model_id} ${job.part_id} ${job.job_id}`)]
      .some(value => String(value || '').toLowerCase().includes(query));
  }), [workforce, presenceFilter, search]);

  const activities = useMemo(() => {
    const operations = operationLogs.map(item => ({
      kind: 'CAD', at: item.created_at, user: item.engineer?.display_name || item.engineer?.email || '未知工程師',
      action: `${item.model_id || '未知模型'} / ${item.part_id || '未知零件'}`,
      status: item.status, detail: item.error || item.message || item.operation_id,
      info: item.request_metadata || {},
      operation_id: item.operation_id,
    }));
    const audits = auditEvents.map(item => ({
      kind: item.target_type === 'REQUEST' || item.action === 'SESSION_EXPIRED' ? 'AUTH_API' : 'ADMIN', at: item.created_at,
      user: requestInfo(item.details).actor_display_name || item.actor_display_name || requestInfo(item.details).actor_email || item.actor_email || item.details?.attempted_identifier || '系統',
      action: auditActionLabels[item.action] || item.action,
      status: String(item.details?.status_code || 'AUDIT'), detail: `${item.target_type || 'SYSTEM'} ${item.target_id || ''}`,
      info: item.details || {},
      operation_id: undefined,
    }));
    const live = (workforce?.live_activities || []).map((item: any) => ({
      kind: 'LIVE', at: item.at, user: item.display_name || item.email || '未知使用者',
      action: item.action, status: String(item.status_code), detail: `${item.method} ${item.path}`,
      info: item.request || {},
      operation_id: undefined,
    }));
    const query = search.trim().toLowerCase();
    return [...operations, ...audits, ...live]
      .filter(item => logFilter === 'ALL' || item.kind === logFilter)
      .filter(item => !query || [item.user, item.action, item.status, item.detail, JSON.stringify(item.info)].some(value => String(value || '').toLowerCase().includes(query)))
      .sort((left, right) => Date.parse(right.at || '') - Date.parse(left.at || ''))
      .slice(0, 300);
  }, [operationLogs, auditEvents, workforce, logFilter, search]);

  const summary = workforce?.summary || {};
  const selectedUser = (workforce?.users || []).find((user: any) => user.user_id === selectedUserId);
  const peaks = monitoringHistory?.peaks;
  const usage = monitoringHistory?.usage_summary;

  return <>
    <section style={panel}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 12, flexWrap: 'wrap' }}>
        <div><h3 style={{ margin: 0, display: 'flex', gap: 8, alignItems: 'center' }}><Users size={17} />系統即時人流與容量</h3><div style={{ ...muted, marginTop: 6 }}>在線以 90 秒內 heartbeat 為準；閒置為 5 分鐘內沒有瀏覽器互動。</div></div>
        <button onClick={() => downloadCsv('workforce-presence.csv', [['姓名', 'Email', '狀態', '頁面', '最後活動', '工作', 'IP', '瀏覽器'], ...users.map((user: any) => [user.display_name, user.email, user.status, pageLabel(user.page), user.last_seen_at, (user.jobs || []).map((job: any) => `${job.workload}:${job.status}:${job.job_id}`).join(' | '), user.client_ip, user.user_agent])])} style={{ ...buttonStyle, background: '#262626' }}><Download size={14} />匯出人流 CSV</button>
      </div>
      {error && <div style={{ marginTop: 10, color: '#fca5a5' }}>{error}</div>}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(145px, 1fr))', gap: 9, marginTop: 14 }}>
        {[
          ['在線', summary.online, '#34d399'], ['閒置', summary.idle, '#fbbf24'], ['剛離線', summary.recently_offline, '#a3a3a3'],
          ['CAD 執行中', summary.active_cad_users, '#60a5fa'], ['CAD 排隊中', summary.queued_cad_users, '#f97316'],
          ['建議同時重型容量', workforce?.capacity?.recommended_simultaneous_heavy_users ?? '—', '#e5e5e5'],
        ].map(([label, value, color]) => <div key={String(label)} style={{ background: '#101010', border: '1px solid #292929', padding: 11 }}><div style={muted}>{label}</div><strong style={{ display: 'block', marginTop: 6, fontSize: 22, color: String(color) }}>{String(value ?? 0)}</strong></div>)}
      </div>
      {(workforce?.alerts || []).length > 0 && <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginTop: 12 }}>{workforce.alerts.map((alert: any) => <div key={alert.code} style={{ border: '1px solid #92400e', background: '#21180d', color: '#fbbf24', padding: '8px 10px', fontSize: 12, display: 'flex', gap: 7 }}><AlertTriangle size={14} />{alert.message}</div>)}</div>}
      <div style={{ marginTop: 14 }}><TrendChart trend={workforce?.trend || []} /></div>
    </section>

    <section style={panel}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 12, flexWrap: 'wrap' }}>
        <div style={{ minWidth: 0 }}>
          <h3 style={{ margin: 0, display: 'flex', gap: 8, alignItems: 'center' }}>
            <BarChart3 size={17} color="#60a5fa" />
            <span>長期背景監控與歷史高峰統計</span>
          </h3>
          <div style={{ ...muted, marginTop: 6 }}>
            後端每分鐘自動背景採樣並持久保存 30 天（不需停留在管理頁、重啟不遺失），同步整合歷史稽核紀錄統計尖峰與使用量。
          </div>
          {peaks && (
            <div style={{ ...muted, marginTop: 4, fontSize: 11, color: '#737373' }}>
              採樣筆數 {peaks.sample_count} 筆 · 週期每 {monitoringHistory?.sampler_interval_seconds ?? 60} 秒
              {peaks.oldest_sample_at ? ` · 資料區間 ${shortTaipeiTime(peaks.oldest_sample_at)} ～ ${shortTaipeiTime(peaks.newest_sample_at)}` : ''}
            </div>
          )}
        </div>
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
          {([
            ['24h', '24 小時'],
            ['7d', '7 天'],
            ['30d', '30 天'],
          ] as const).map(([value, label]) => (
            <button
              key={value}
              type="button"
              aria-pressed={historyRange === value}
              onClick={() => setHistoryRange(value)}
              style={{
                ...buttonStyle,
                background: historyRange === value ? '#2563eb' : '#262626',
                borderColor: historyRange === value ? '#2563eb' : '#404040',
                padding: '6px 11px',
                fontSize: 12,
              }}
            >
              {label}
            </button>
          ))}
          <button
            type="button"
            onClick={() => void loadMonitoringHistory(historyRange)}
            disabled={historyLoading}
            style={{ ...buttonStyle, background: '#262626', borderColor: '#404040', padding: '6px 11px', fontSize: 12 }}
          >
            <RefreshCw size={13} className={historyLoading ? 'animate-spin' : undefined} />
            <span>{historyLoading ? '更新中' : '重新整理'}</span>
          </button>
          <button
            type="button"
            onClick={exportHistoryCsv}
            disabled={!monitoringHistory?.series?.length}
            style={{
              ...buttonStyle,
              background: '#262626',
              borderColor: '#404040',
              padding: '6px 11px',
              fontSize: 12,
              opacity: monitoringHistory?.series?.length ? 1 : 0.5,
            }}
          >
            <Download size={13} />
            <span>匯出歷史監控 CSV</span>
          </button>
        </div>
      </div>

      {historyError && (
        <div style={{ marginTop: 10, padding: '8px 10px', background: '#2a1717', border: '1px solid #7f1d1d', color: '#fca5a5', fontSize: 12 }}>
          {historyError}
        </div>
      )}

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(195px, 1fr))', gap: 9, marginTop: 14 }}>
        <div style={subPanel}>
          <div style={{ ...muted, display: 'flex', alignItems: 'center', gap: 6 }}>
            <Users size={13} color="#60a5fa" />
            <span>歷史最高同時在線</span>
          </div>
          <strong style={{ display: 'block', marginTop: 6, fontSize: 22, color: '#60a5fa' }}>
            {peaks ? `${peaks.peak_online_users} 人` : '—'}
          </strong>
          <div style={{ ...muted, marginTop: 4, fontSize: 11 }}>
            峰值時間：{shortTaipeiTime(peaks?.peak_online_at)}
          </div>
        </div>

        <div style={subPanel}>
          <div style={{ ...muted, display: 'flex', alignItems: 'center', gap: 6 }}>
            <Cpu size={13} color="#34d399" />
            <span>歷史最高同時 CAD 執行</span>
          </div>
          <strong style={{ display: 'block', marginTop: 6, fontSize: 22, color: '#34d399' }}>
            {peaks ? `${peaks.peak_active_cad_users} 人` : '—'}
          </strong>
          <div style={{ ...muted, marginTop: 4, fontSize: 11 }}>
            最高任務 {peaks?.peak_running_jobs ?? 0} · {shortTaipeiTime(peaks?.peak_active_cad_at)}
          </div>
        </div>

        <div style={subPanel}>
          <div style={{ ...muted, display: 'flex', alignItems: 'center', gap: 6 }}>
            <Layers size={13} color="#f97316" />
            <span>歷史最高排隊人數</span>
          </div>
          <strong style={{ display: 'block', marginTop: 6, fontSize: 22, color: '#f97316' }}>
            {peaks ? `${peaks.peak_queued_cad_users} 人` : '—'}
          </strong>
          <div style={{ ...muted, marginTop: 4, fontSize: 11 }}>
            峰值時間：{shortTaipeiTime(peaks?.peak_queued_cad_at)}
          </div>
        </div>

        <div style={subPanel}>
          <div style={{ ...muted, display: 'flex', alignItems: 'center', gap: 6 }}>
            <Clock3 size={13} color="#fbbf24" />
            <span>最尖峰時段</span>
          </div>
          <strong style={{ display: 'block', marginTop: 6, fontSize: 22, color: '#fbbf24' }}>
            {monitoringHistory?.busiest_hour || '—'}
          </strong>
          <div style={{ ...muted, marginTop: 4, fontSize: 11 }}>
            台北時間 24 小時綜合尖峰
          </div>
        </div>

        <div style={subPanel}>
          <div style={{ ...muted, display: 'flex', alignItems: 'center', gap: 6 }}>
            <CheckCircle2 size={13} color="#34d399" />
            <span>期間活躍／出圖／成功率</span>
          </div>
          <strong style={{ display: 'block', marginTop: 6, fontSize: 18, color: '#e5e5e5' }}>
            {usage ? `${usage.unique_active_users} 人 · ${usage.total_v3_renders} 張 · ${fmtPct(usage.success_rate_pct)}` : '—'}
          </strong>
          <div style={{ ...muted, marginTop: 4, fontSize: 11 }}>
            {usage
              ? `分析 ${usage.total_v3_analyses} · 上傳 ${usage.total_uploads} · 錯誤 ${usage.total_errors}${usage.watchdog_releases > 0 ? ` · 釋放 ${usage.watchdog_releases}` : ''}`
              : '載入統計中'}
          </div>
        </div>

        <div style={subPanel}>
          <div style={{ ...muted, display: 'flex', alignItems: 'center', gap: 6 }}>
            <Gauge size={13} color="#22d3ee" />
            <span>CPU／記憶體歷史峰值</span>
          </div>
          <strong style={{ display: 'block', marginTop: 6, fontSize: 18, color: '#e5e5e5' }}>
            <span style={{ color: '#22d3ee' }}>{fmtPct(peaks?.peak_cpu_percent)}</span>
            <span style={{ color: '#525252' }}> / </span>
            <span style={{ color: '#c084fc' }}>{fmtPct(peaks?.peak_memory_percent)}</span>
          </strong>
          <div style={{ ...muted, marginTop: 4, fontSize: 11 }}>
            CPU {shortTaipeiTime(peaks?.peak_cpu_at)} · RAM {shortTaipeiTime(peaks?.peak_memory_at)}
          </div>
        </div>
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 460px), 1fr))', gap: 12, marginTop: 12 }}>
        <ConcurrencyHistoryChart series={monitoringHistory?.series || []} range={historyRange} />
        <ResourceHistoryChart series={monitoringHistory?.series || []} range={historyRange} />
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 420px), 1fr))', gap: 12, marginTop: 12 }}>
        <HourlyPeakBarChart
          hourly={monitoringHistory?.hourly_profile || []}
          busiestHour={monitoringHistory?.busiest_hour || null}
        />
        <DailyUsagePanel daily={monitoringHistory?.daily_usage || []} />
      </div>

      <TopUsersTable topUsers={monitoringHistory?.top_users || []} />
    </section>

    <section style={panel}>
      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap', marginBottom: 12 }}>
        <h3 style={{ margin: 0 }}>使用者即時狀態</h3>
        <div style={{ display: 'flex', gap: 8 }}><select value={presenceFilter} onChange={event => setPresenceFilter(event.target.value)} style={fieldStyle}><option value="ALL">全部</option><option value="ONLINE">在線</option><option value="IDLE">閒置</option><option value="OFFLINE">剛離線</option></select><label style={{ position: 'relative' }}><Search size={14} style={{ position: 'absolute', left: 9, top: 9, color: '#777' }} /><input value={search} onChange={event => setSearch(event.target.value)} placeholder="搜尋人員、模型、Job" style={{ ...fieldStyle, paddingLeft: 29, width: 240 }} /></label></div>
      </div>
      <div style={{ overflowX: 'auto', maxHeight: 440, overflowY: 'auto' }}><table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}><thead><tr>{['使用者', '狀態', 'IP', '目前頁面', 'CAD 工作', '排隊 / 預估', '詳細'].map(label => <th key={label} style={th}>{label}</th>)}</tr></thead><tbody>
        {users.map((user: any) => <tr key={user.user_id}>
          <td style={td}><strong>{user.display_name}</strong><div style={muted}>{user.email || user.username}</div></td>
          <td style={{ ...td, color: user.status === 'ONLINE' ? '#34d399' : user.status === 'IDLE' ? '#fbbf24' : '#737373' }}>{user.status === 'ONLINE' ? '在線' : user.status === 'IDLE' ? '閒置' : '剛離線'}<div style={muted}>{localTime(user.last_seen_at)}</div></td>
          <td style={{ ...td, overflowWrap: 'anywhere' }}>{user.client_ip || '未記錄'}</td><td style={td}>{pageLabel(user.page)}</td>
          <td style={td}>{(user.jobs || []).length ? user.jobs.map((job: any) => <div key={job.job_id}><strong>{job.workload === 'analysis' ? '分析' : '標註'} · {job.status}</strong><div style={muted}>{job.filename || job.model_id || job.part_id || job.job_id}</div></div>) : '無重型工作'}</td>
          <td style={td}>{(user.jobs || []).map((job: any) => <div key={job.job_id}>{job.queue_position ? `第 ${job.queue_position} 位 · 約 ${duration(job.estimated_wait_seconds)}` : '執行中'}</div>)}</td>
          <td style={td}><button aria-expanded={selectedUserId === user.user_id} onClick={() => setSelectedUserId(selectedUserId === user.user_id ? null : user.user_id)} style={{ ...buttonStyle, background: '#262626', whiteSpace: 'nowrap' }}>查看詳情</button></td>
        </tr>)}
        {!users.length && <tr><td style={td} colSpan={7}>目前沒有符合條件的使用者。</td></tr>}
      </tbody></table></div>
      {selectedUser && <div style={{ ...panel, marginTop: 14, borderColor: '#2563eb' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}><h3 style={{ margin: 0 }}>{selectedUser.display_name} · 連線詳情</h3><button onClick={() => setSelectedUserId(null)} style={{ ...buttonStyle, background: '#262626' }}>關閉</button></div>
        <p style={muted}>{selectedUser.email} · {selectedUser.role} · 工作階段 {selectedUser.session_count || 1} 個</p>
        {(selectedUser.connections || [selectedUser]).map((connection: any) => <div key={connection.session_id} style={{ borderTop: '1px solid #333', padding: '12px 0', fontSize: 12, overflowWrap: 'anywhere', lineHeight: 1.8 }}>
          <strong>IP：{connection.client_ip || '未記錄'}</strong><div>瀏覽器：{connection.user_agent || '未記錄'}</div><div>頁面：{pageLabel(connection.page)} · 狀態：{connection.status}</div><div>首次上線：{localTime(connection.first_seen_at)} · 最後回報：{localTime(connection.last_seen_at)}</div><div style={muted}>工作階段識別：{connection.session_id}</div>
        </div>)}
        <a href={`/admin/logs?user=${encodeURIComponent(selectedUser.email || selectedUser.username)}`} style={{ color: '#60a5fa', fontSize: 13 }}>查看此使用者的歷史操作</a>
      </div>}
    </section>

    {view === 'all' && <section style={panel}>
      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap', marginBottom: 12 }}><div><h3 style={{ margin: 0, display: 'flex', gap: 8, alignItems: 'center' }}><Activity size={16} />登入與系統操作 Log</h3><div style={{ ...muted, marginTop: 5 }}>保存登入／登出、到期、拒絕存取與系統操作，包含來源 IP、瀏覽器、HTTP 結果、耗時及請求編號。關閉分頁或斷線以在線逾時呈現。</div></div><div style={{ display: 'flex', gap: 8 }}><select value={logFilter} onChange={event => setLogFilter(event.target.value)} style={fieldStyle}><option value="ALL">全部紀錄</option><option value="AUTH_API">登入與 API</option><option value="LIVE">即時操作</option><option value="CAD">CAD 工作</option><option value="ADMIN">管理操作</option></select><button onClick={() => downloadCsv('workforce-activity.csv', [['時間', '類型', '使用者', '操作', '狀態', 'IP', '詳細', '請求資訊'], ...activities.map(item => [item.at, item.kind, item.user, item.action, item.status, requestInfo(item.info).client_ip, item.detail, JSON.stringify(item.info)])])} style={{ ...buttonStyle, background: '#262626' }}><Download size={14} />匯出 Log CSV</button></div></div>
      <div style={{ overflowX: 'auto', maxHeight: 460, overflowY: 'auto' }}><table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12 }}><thead><tr>{['時間', '類型', '使用者', '操作', '狀態', 'IP', '詳細'].map(label => <th key={label} style={th}>{label}</th>)}</tr></thead><tbody>{activities.map((item, index) => <tr key={`${item.kind}-${item.at}-${index}`}><td style={td}><Clock3 size={13} style={{ verticalAlign: -2, marginRight: 5 }} />{localTime(item.at)}</td><td style={td}>{item.kind}</td><td style={td}>{item.user}</td><td style={td}><div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>{item.operation_id ? <a href={`/admin/operations/${encodeURIComponent(item.operation_id)}`} style={{ color: '#60a5fa' }}>{item.action}</a> : <span>{item.action}</span>}{item.kind === 'CAD' && item.operation_id && <a href={`/admin/operations/${encodeURIComponent(item.operation_id)}`} style={{ display: 'inline-flex', alignItems: 'center', gap: 4, padding: '2px 7px', borderRadius: 4, background: '#172554', border: '1px solid #2563eb', color: '#93c5fd', fontSize: 11, fontWeight: 600, textDecoration: 'none', whiteSpace: 'nowrap' }}><FileText size={11} /><span>重現檢視</span></a>}</div></td><td style={td}>{item.status}</td><td style={td}>{requestInfo(item.info).client_ip || '未記錄'}</td><td style={{ ...td, maxWidth: 430, overflowWrap: 'anywhere' }}>{item.detail}<AuditRequestDetails details={item.info} /></td></tr>)}</tbody></table></div>
    </section>}
  </>;
}
