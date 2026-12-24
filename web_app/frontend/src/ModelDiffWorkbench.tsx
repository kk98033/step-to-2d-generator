import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ComponentRef,
  type CSSProperties,
  type MutableRefObject,
} from 'react';
import { Canvas, useFrame, useThree } from '@react-three/fiber';
import { Html, OrbitControls } from '@react-three/drei';
import * as THREE from 'three';
import { STLLoader } from 'three/examples/jsm/loaders/STLLoader.js';
import { ForceconMark } from './BrandLogo';
import {
  AlertTriangle,
  Box,
  CheckCircle,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Clock,
  Columns2,
  Compass,
  Crosshair,
  Download,
  Eye,
  EyeOff,
  FileSpreadsheet,
  FileText,
  Focus,
  Folder,
  FolderOpen,
  GitCompare,
  Home,
  Info,
  Layers,
  Link2,
  Loader2,
  MapPin,
  RotateCcw,
  Ruler,
  Server,
  ShieldCheck,
  SlidersHorizontal,
  X,
} from 'lucide-react';

// ---------------------------------------------------------------------------
// Public Component Contract (aligned with App.tsx & model_diff_v2.py)
// ---------------------------------------------------------------------------

export type PrecisionMode = 'precision' | 'standard';
export type DecimalPlaces = 3 | 4;

export interface ComparisonBasis {
  precision_mode: PrecisionMode;
  precision_label: string;
  decimal_places: number;
  coordinate_frame: 'WORLD_ORIGIN' | 'CENTROID_ALIGNED' | string;
  coordinate_frame_label?: string;
  align_centroids?: boolean;
  alignment_translation_mm: [number, number, number];
  thresholds_mm: {
    face_centroid_mm: number;
    cylinder_radius_mm: number;
    plane_offset_mm: number;
    part_displacement_mm: number;
    bbox_span_mm?: number;
    bbox_bound_mm?: number;
  };
  criteria_summary_zh: string;
}

export interface DiffRegion {
  id: string;
  index: number;
  kind: 'ADDED' | 'REMOVED' | 'MODIFIED';
  title: string;
  description: string;
  center: [number, number, number];
  bbox: [number, number, number, number, number, number];
  size: [number, number, number];
  added_face_count: number;
  removed_face_count: number;
  added_area_mm2: number;
  removed_area_mm2: number;
  severity: 'HIGH' | 'MEDIUM' | 'LOW';
  feature_type?: string;
  delta_mm?: number | null;
  raw_metrics?: Record<string, unknown>;
}

export interface PartDiffItem {
  part_name?: string;
  name?: string;
  canonical_key?: string;
  canonical_name?: string;
  status: 'ADDED' | 'REMOVED' | 'MODIFIED' | 'MOVED' | 'UNCHANGED';
  old_volume?: number;
  new_volume?: number;
  delta_volume?: number;
  delta_volume_pct?: number;
  old_area?: number;
  new_area?: number;
  delta_area?: number;
  dx?: number;
  dy?: number;
  dz?: number;
  shift_mm?: number;
  shift_vec?: [number, number, number];
  face_count?: number;
  summary: string;
}

export interface ModelDiffStats {
  old: { volume: number; area: number; bbox: [number, number, number] };
  new: { volume: number; area: number; bbox: [number, number, number] };
  diff: { volume: number; area: number; bbox: [number, number, number] };
  face_stats?: {
    total_old_faces: number;
    total_new_faces: number;
    unchanged_face_count: number;
    added_face_count: number;
    removed_face_count: number;
    unchanged_area_pct: number;
    unchanged_area_mm2?: number;
    added_area_mm2?: number;
    removed_area_mm2?: number;
    has_added_faces?: boolean;
    has_removed_faces?: boolean;
  };
  model_center?: [number, number, number];
  model_radius?: number;
  comparison_basis?: ComparisonBasis;
}

export interface ModelDiffWorkbenchProps {
  apiBase: string;
  filename?: string;
  diffId?: string;
  diffUrls: {
    unchanged?: string;
    added?: string;
    removed?: string;
    old_full?: string;
    new_full?: string;
  };
  stats?: ModelDiffStats | null;
  comparisonBasis?: ComparisonBasis | null;
  durationMs?: number | null;
  partsDiff?: PartDiffItem[];
  diffRegions?: DiffRegion[];
  reports?: {
    xlsx?: string;
    csv?: string;
    json?: string;
  } | null;
  treeOld?: unknown;
  treeNew?: unknown;
  onBackHome: () => void;
}

// ---------------------------------------------------------------------------
// Internal Types & CAD Theme Constants
// ---------------------------------------------------------------------------

type DisplayMode = 'smart' | 'split' | 'wiper' | 'diff_only';
type WiperAxis = 'x' | 'y' | 'z';
type RightTab = 'regions' | 'parts' | 'tree';
type RegionFilter = 'ALL' | 'ADDED' | 'REMOVED' | 'MODIFIED';
type PartFilter = 'ALL' | 'CHANGED';
type TreePaneMode = 'both' | 'old' | 'new';
type ViewPreset = 'iso' | 'front' | 'top' | 'right';
type StlLayerKey = 'unchanged' | 'added' | 'removed' | 'old_full' | 'new_full';
type SceneVariant = 'smart' | 'diff_only' | 'wiper' | 'split_old' | 'split_new';

interface CameraPose {
  position: [number, number, number];
  target: [number, number, number];
  up: [number, number, number];
}

interface CameraFocusCommand {
  seq: number;
  target: [number, number, number];
  radiusHint?: number;
  preset?: ViewPreset;
  immediate?: boolean;
}

interface CameraSyncBus {
  listeners: Map<string, (pose: CameraPose) => void>;
  activeSource: string | null;
}

interface AnnotatedTreeNode {
  name: string;
  file_prefix?: string;
  diffStatus: 'added' | 'removed' | 'unchanged';
  children?: AnnotatedTreeNode[];
}

interface PendingRecomputeTarget {
  mode: PrecisionMode;
  align: boolean;
  dp: DecimalPlaces;
}

interface RecomputeJobState {
  jobId: string;
  status: 'submitting' | 'queued' | 'processing' | 'completed' | 'error';
  queuePosition: number;
  activeAnalysis: number;
  analysisCapacity: number;
  progressPct: number;
  message: string;
  startedAtMs: number;
}

const COLORS = {
  bgCanvas: '#0a0a0a',
  bgPanel: '#111111',
  bgHeader: '#171717',
  bgCard: '#171717',
  bgElevated: '#1f1f1f',
  border: '#262626',
  borderStrong: '#383838',
  primary: '#2563eb',
  primaryHover: '#1d4ed8',
  added: '#22c55e',
  addedBg: 'rgba(34, 197, 94, 0.14)',
  addedBorder: 'rgba(34, 197, 94, 0.45)',
  removed: '#ef4444',
  removedBg: 'rgba(239, 68, 68, 0.14)',
  removedBorder: 'rgba(239, 68, 68, 0.45)',
  modified: '#f59e0b',
  modifiedBg: 'rgba(245, 158, 11, 0.14)',
  modifiedBorder: 'rgba(245, 158, 11, 0.45)',
  moved: '#38bdf8',
  movedBg: 'rgba(56, 189, 248, 0.14)',
  movedBorder: 'rgba(56, 189, 248, 0.45)',
  neutralMesh: '#94a3b8',
  neutralMeshAlt: '#cbd5e1',
  textPrimary: '#f5f5f5',
  textSecondary: '#a3a3a3',
  textMuted: '#737373',
} as const;

const EMPTY_PLANES: THREE.Plane[] = [];

const ISO_DIR = new THREE.Vector3(0.72, -0.72, 0.62).normalize();

const DISPLAY_MODES: ReadonlyArray<{
  id: DisplayMode;
  label: string;
  hint: string;
}> = [
  {
    id: 'smart',
    label: '智慧疊加',
    hint: '未變動本體以半透明灰底顯示，綠色為新增/修改曲面，紅色為移除曲面。',
  },
  {
    id: 'split',
    label: '雙視窗聯動',
    hint: '左側顯示舊版模型(紅標移除)，右側顯示新版模型(綠標新增)，雙向同步視角。',
  },
  {
    id: 'wiper',
    label: '剖切滑桿',
    hint: '沿 X/Y/Z 軸線即時剖切對照，負側呈現舊版模型，正側呈現新版模型。',
  },
  {
    id: 'diff_only',
    label: '僅差異',
    hint: '隱藏未變動本體，純粹隔離所有新增(綠)與移除(紅)之幾何差異面。',
  },
];

// ---------------------------------------------------------------------------
// Pure Helpers
// ---------------------------------------------------------------------------

function resolveAssetUrl(apiBase: string, rawUrl?: string | null): string | undefined {
  if (!rawUrl || typeof rawUrl !== 'string') return undefined;
  const trimmed = rawUrl.trim();
  if (!trimmed) return undefined;
  if (/^(https?:\/\/|blob:|data:)/i.test(trimmed)) {
    return trimmed;
  }
  const cleanBase = (apiBase || '').replace(/\/+$/, '');
  const cleanPath = trimmed.startsWith('/') ? trimmed : `/${trimmed}`;
  return `${cleanBase}${cleanPath}`;
}

function isFiniteVec3(v: unknown): v is [number, number, number] {
  return (
    Array.isArray(v) &&
    v.length === 3 &&
    Number.isFinite(v[0]) &&
    Number.isFinite(v[1]) &&
    Number.isFinite(v[2])
  );
}

function isFiniteBbox6(v: unknown): v is [number, number, number, number, number, number] {
  return (
    Array.isArray(v) &&
    v.length === 6 &&
    v.every((n) => typeof n === 'number' && Number.isFinite(n))
  );
}

function formatNumber(val: number | undefined | null, digits = 3): string {
  if (typeof val !== 'number' || !Number.isFinite(val)) return '--';
  const eps = 0.5 * Math.pow(10, -digits);
  const cleaned = Math.abs(val) < eps ? 0 : val;
  return cleaned.toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function formatPlain(val: number | undefined | null, digits = 3, signed = false): string {
  if (typeof val !== 'number' || !Number.isFinite(val)) return '--';
  const eps = 0.5 * Math.pow(10, -digits);
  const cleaned = Math.abs(val) < eps ? 0 : val;
  const sign = signed && cleaned >= 0 ? '+' : '';
  return `${sign}${cleaned.toFixed(digits)}`;
}

function formatSigned(val: number | undefined | null, digits = 3, unit = ''): string {
  if (typeof val !== 'number' || !Number.isFinite(val)) return '--';
  const eps = 0.5 * Math.pow(10, -digits);
  const cleaned = Math.abs(val) < eps ? 0 : val;
  const sign = cleaned > 0 ? '+' : '';
  const suffix = unit ? ` ${unit}` : '';
  return `${sign}${formatNumber(cleaned, digits)}${suffix}`;
}

function getDeltaColor(val: number | undefined | null): string {
  if (typeof val !== 'number' || !Number.isFinite(val) || Math.abs(val) < 1e-5) {
    return COLORS.textSecondary;
  }
  return val > 0 ? COLORS.added : COLORS.removed;
}

function extractDiffIdFromUrls(
  explicitId?: string,
  diffUrls?: ModelDiffWorkbenchProps['diffUrls'],
  reports?: ModelDiffWorkbenchProps['reports'],
): string | null {
  if (explicitId && explicitId.trim()) return explicitId.trim();
  const candidates = [
    diffUrls?.old_full,
    diffUrls?.new_full,
    diffUrls?.unchanged,
    diffUrls?.added,
    diffUrls?.removed,
    reports?.json,
    reports?.xlsx,
    reports?.csv,
  ];
  for (const url of candidates) {
    if (!url || typeof url !== 'string') continue;
    const match = url.match(/\/api\/files\/(diff_[^/?#]+)\//i);
    if (match && match[1]) return match[1];
  }
  return null;
}

function getPartDisplayName(part: PartDiffItem): string {
  return part.part_name || part.name || 'Unnamed';
}

function getPartCanonicalKey(part: PartDiffItem): string | undefined {
  return part.canonical_key || part.canonical_name;
}

function getPartShiftVec(part: PartDiffItem): [number, number, number] | null {
  if (isFiniteVec3(part.shift_vec)) return part.shift_vec;
  if (
    typeof part.dx === 'number' &&
    Number.isFinite(part.dx) &&
    typeof part.dy === 'number' &&
    Number.isFinite(part.dy) &&
    typeof part.dz === 'number' &&
    Number.isFinite(part.dz)
  ) {
    return [part.dx, part.dy, part.dz];
  }
  return null;
}

function formatRegionTextForDecimals(
  region: DiffRegion,
  dp: DecimalPlaces,
): { title: string; description: string } {
  const m = region.raw_metrics;
  const ft = region.feature_type;
  if (!m || typeof m !== 'object' || !ft) {
    return { title: region.title, description: region.description };
  }
  const num = (k: string): number | null => {
    const v = m[k];
    return typeof v === 'number' && Number.isFinite(v) ? v : null;
  };
  if (ft === 'HOLE_DIAMETER_CHANGE') {
    const dOld = num('old_diameter_mm');
    const dNew = num('new_diameter_mm');
    const deltaD = num('delta_diameter_mm');
    if (dOld !== null && dNew !== null && deltaD !== null) {
      const pairCount = typeof m.pair_count === 'number' ? m.pair_count : 1;
      const extraPairs = Array.isArray(m.extra_diam_pairs)
        ? (m.extra_diam_pairs as Array<[number, number]>)
        : [];
      const title = `孔徑／圓柱變更：Ø${formatPlain(dOld, dp)} → Ø${formatPlain(dNew, dp)} mm`;
      let description = `孔徑／圓柱變更：Ø${formatPlain(dOld, dp)} → Ø${formatPlain(dNew, dp)} mm (${formatPlain(deltaD, dp, true)} mm)`;
      if (pairCount > 1 && extraPairs.length > 0) {
        const extra = extraPairs
          .slice(0, 2)
          .map(([a, b]) => `Ø${formatPlain(a, dp)}→Ø${formatPlain(b, dp)}`)
          .join('、');
        description += `（另含 ${extra} 等共 ${pairCount} 處）`;
      }
      return { title, description };
    }
  }
  if (ft === 'PLANAR_SHIFT') {
    const offset = num('plane_offset_mm');
    const areaRef = num('affected_area_mm2');
    const axisLabel = typeof m.axis_label === 'string' ? m.axis_label : '沿法線方向';
    if (offset !== null) {
      return {
        title: `平面位置偏移：${formatPlain(offset, dp, true)} mm（${axisLabel}）`,
        description: `平面位置偏移：${formatPlain(offset, dp, true)} mm（${axisLabel}），受影響面積 ${formatPlain(areaRef ?? 0, dp)} mm²`,
      };
    }
  }
  if (ft === 'CYLINDER_MOVED') {
    const diam = num('diameter_mm');
    const shift = num('shift_mm');
    if (diam !== null && shift !== null) {
      return {
        title: `圓孔／圓柱位置偏移：Ø${formatPlain(diam, dp)} mm`,
        description: `圓孔／圓柱位置偏移：Ø${formatPlain(diam, dp)} mm，軸心位移 ${formatPlain(shift, dp)} mm`,
      };
    }
  }
  if (ft === 'ADDED_CYLINDER') {
    const diam = num('diameter_mm');
    const addA = num('added_area_mm2');
    if (diam !== null) {
      return {
        title: `新增圓柱／圓孔特徵（Ø${formatPlain(diam, dp)} mm）`,
        description: `新增圓柱／圓孔特徵（Ø${formatPlain(diam, dp)} mm，共 ${region.added_face_count} 面，面積 ${formatPlain(addA ?? region.added_area_mm2, dp)} mm²）`,
      };
    }
  }
  if (ft === 'REMOVED_CYLINDER') {
    const diam = num('diameter_mm');
    const remA = num('removed_area_mm2');
    if (diam !== null) {
      return {
        title: `移除圓柱／圓孔特徵（Ø${formatPlain(diam, dp)} mm）`,
        description: `移除圓柱／圓孔特徵（Ø${formatPlain(diam, dp)} mm，共 ${region.removed_face_count} 面，面積 ${formatPlain(remA ?? region.removed_area_mm2, dp)} mm²）`,
      };
    }
  }
  if (ft === 'ADDED_GEOMETRY') {
    return {
      title: `新增幾何特徵（${region.added_face_count} 個曲面）`,
      description: `新增幾何特徵（${region.added_face_count} 個曲面，面積 ${formatPlain(region.added_area_mm2, dp)} mm²）`,
    };
  }
  if (ft === 'REMOVED_GEOMETRY') {
    return {
      title: `移除幾何特徵（${region.removed_face_count} 個曲面）`,
      description: `移除幾何特徵（${region.removed_face_count} 個曲面，面積 ${formatPlain(region.removed_area_mm2, dp)} mm²）`,
    };
  }
  if (ft === 'COPLANAR_BOUNDARY_UPDATE') {
    const netA = num('net_area_mm2') ?? (region.added_area_mm2 - region.removed_area_mm2);
    return {
      title: `相鄰共面邊界修剪（+${region.added_face_count} / -${region.removed_face_count} 面）`,
      description: `局部幾何修改：相鄰共面邊界修剪／延伸（新增 ${region.added_face_count} 面 / 移除 ${region.removed_face_count} 面，淨面積變化 ${formatPlain(netA, dp, true)} mm²）`,
    };
  }
  if (ft === 'LOCAL_MODIFICATION') {
    const totA = num('total_area_mm2') ?? (region.added_area_mm2 + region.removed_area_mm2);
    return {
      title: `局部幾何修改（+${region.added_face_count} / -${region.removed_face_count} 面）`,
      description: `局部幾何修改（新增 ${region.added_face_count} 面 / 移除 ${region.removed_face_count} 面，變動面積 ${formatPlain(totA, dp)} mm²）`,
    };
  }
  return { title: region.title, description: region.description };
}

function formatPartSummaryForDecimals(
  part: PartDiffItem,
  dp: DecimalPlaces,
): string {
  const shiftVec = getPartShiftVec(part);
  if (part.status === 'MOVED' && typeof part.shift_mm === 'number' && shiftVec) {
    return `零件平移位移 ${formatPlain(part.shift_mm, dp)} mm（ΔX=${formatPlain(shiftVec[0], dp, true)}, ΔY=${formatPlain(shiftVec[1], dp, true)}, ΔZ=${formatPlain(shiftVec[2], dp, true)} mm）`;
  }
  if (part.status === 'ADDED' && typeof part.new_volume === 'number') {
    const fc = typeof part.face_count === 'number' ? `，${part.face_count} 個面` : '';
    return `新增零件（體積 ${formatPlain(part.new_volume, dp)} mm³${fc}）`;
  }
  if (part.status === 'REMOVED' && typeof part.old_volume === 'number') {
    const fc = typeof part.face_count === 'number' ? `，${part.face_count} 個面` : '';
    return `移除零件（體積 ${formatPlain(part.old_volume, dp)} mm³${fc}）`;
  }
  if (part.status === 'UNCHANGED') {
    return '無幾何與位置變更';
  }
  if (part.status === 'MODIFIED' && typeof part.delta_volume === 'number') {
    const partsMsg: string[] = [];
    if (Math.abs(part.delta_volume) >= 0.0005) {
      const pctStr =
        typeof part.delta_volume_pct === 'number'
          ? ` (${part.delta_volume_pct >= 0 ? '+' : ''}${part.delta_volume_pct.toFixed(2)}%)`
          : '';
      partsMsg.push(`體積 ${formatPlain(part.delta_volume, dp, true)} mm³${pctStr}`);
    }
    if (typeof part.delta_area === 'number' && Math.abs(part.delta_area) >= 0.0005) {
      partsMsg.push(`表面積 ${formatPlain(part.delta_area, dp, true)} mm²`);
    }
    if (typeof part.shift_mm === 'number' && part.shift_mm >= 0.005) {
      partsMsg.push(`質心偏移 ${formatPlain(part.shift_mm, dp)} mm`);
    }
    if (partsMsg.length > 0) {
      return `幾何修改：${partsMsg.join('、')}`;
    }
  }
  return part.summary;
}

function buildFallbackBasis(
  mode: PrecisionMode,
  dp: DecimalPlaces,
  alignCentroids: boolean,
): ComparisonBasis {
  const isPrecision = mode === 'precision';
  const th = isPrecision
    ? {
        face_centroid_mm: 0.005,
        cylinder_radius_mm: 0.005,
        plane_offset_mm: 0.005,
        part_displacement_mm: 0.005,
      }
    : {
        face_centroid_mm: 0.12,
        cylinder_radius_mm: 0.05,
        plane_offset_mm: 0.05,
        part_displacement_mm: 0.05,
      };
  const precisionLabel = isPrecision ? '精密模式 (0.005 mm)' : '標準模式 (0.050 mm)';
  const coordLabel = alignCentroids
    ? '自動質心對齊（忽略整體平移）'
    : '世界座標原點基準 (World Origin)';
  return {
    precision_mode: mode,
    precision_label: precisionLabel,
    decimal_places: dp,
    coordinate_frame: alignCentroids ? 'CENTROID_ALIGNED' : 'WORLD_ORIGIN',
    coordinate_frame_label: coordLabel,
    align_centroids: alignCentroids,
    alignment_translation_mm: [0, 0, 0],
    thresholds_mm: th,
    criteria_summary_zh: `本比對採【${precisionLabel}｜小數 ${dp} 位】與【${coordLabel}】，依零件位移／幾何修改／新增移除、B-Rep 曲面拓撲孔徑與平面精準差異，以及現行座標系容差門檻判定。`,
  };
}

function getRegionMeta(kind: DiffRegion['kind']): {
  label: string;
  color: string;
  bg: string;
  border: string;
} {
  switch (kind) {
    case 'ADDED':
      return {
        label: '新增',
        color: COLORS.added,
        bg: COLORS.addedBg,
        border: COLORS.addedBorder,
      };
    case 'REMOVED':
      return {
        label: '移除',
        color: COLORS.removed,
        bg: COLORS.removedBg,
        border: COLORS.removedBorder,
      };
    case 'MODIFIED':
      return {
        label: '修改',
        color: COLORS.modified,
        bg: COLORS.modifiedBg,
        border: COLORS.modifiedBorder,
      };
  }
}

function getSeverityMeta(severity: DiffRegion['severity']): {
  label: string;
  color: string;
  bg: string;
  border: string;
} {
  switch (severity) {
    case 'HIGH':
      return {
        label: '高',
        color: COLORS.removed,
        bg: COLORS.removedBg,
        border: COLORS.removedBorder,
      };
    case 'MEDIUM':
      return {
        label: '中',
        color: COLORS.modified,
        bg: COLORS.modifiedBg,
        border: COLORS.modifiedBorder,
      };
    case 'LOW':
      return {
        label: '低',
        color: COLORS.textSecondary,
        bg: '#1f1f1f',
        border: COLORS.borderStrong,
      };
  }
}

function getPartStatusMeta(status: PartDiffItem['status']): {
  label: string;
  color: string;
  bg: string;
  border: string;
} {
  switch (status) {
    case 'ADDED':
      return {
        label: '新增',
        color: COLORS.added,
        bg: COLORS.addedBg,
        border: COLORS.addedBorder,
      };
    case 'REMOVED':
      return {
        label: '移除',
        color: COLORS.removed,
        bg: COLORS.removedBg,
        border: COLORS.removedBorder,
      };
    case 'MODIFIED':
      return {
        label: '修改',
        color: COLORS.modified,
        bg: COLORS.modifiedBg,
        border: COLORS.modifiedBorder,
      };
    case 'MOVED':
      return {
        label: '位移',
        color: COLORS.moved,
        bg: COLORS.movedBg,
        border: COLORS.movedBorder,
      };
    case 'UNCHANGED':
      return {
        label: '未變動',
        color: COLORS.textMuted,
        bg: '#1a1a1a',
        border: COLORS.border,
      };
  }
}

function computePresetPose(
  preset: ViewPreset,
  center: [number, number, number],
  radius: number,
): CameraPose {
  const dist = Math.max(radius * 2.65, 16);
  const [cx, cy, cz] = center;
  if (preset === 'front') {
    return {
      position: [cx, cy - dist, cz],
      target: [cx, cy, cz],
      up: [0, 0, 1],
    };
  }
  if (preset === 'top') {
    return {
      position: [cx, cy, cz + dist],
      target: [cx, cy, cz],
      up: [0, 1, 0],
    };
  }
  if (preset === 'right') {
    return {
      position: [cx + dist, cy, cz],
      target: [cx, cy, cz],
      up: [0, 0, 1],
    };
  }
  return {
    position: [
      cx + ISO_DIR.x * dist,
      cy + ISO_DIR.y * dist,
      cz + ISO_DIR.z * dist,
    ],
    target: [cx, cy, cz],
    up: [0, 0, 1],
  };
}

interface RawTreeNode {
  name?: unknown;
  file_prefix?: unknown;
  diffStatus?: unknown;
  children?: unknown;
}

function asRawTreeNode(value: unknown): RawTreeNode | null {
  if (!value || typeof value !== 'object') return null;
  return value as RawTreeNode;
}

function annotateTreePair(
  rawOld: unknown,
  rawNew: unknown,
): { oldTree: AnnotatedTreeNode | null; newTree: AnnotatedTreeNode | null } {
  const collectCounts = (
    node: unknown,
    prefix: string,
    map: Map<string, number>,
  ) => {
    const raw = asRawTreeNode(node);
    if (!raw) return;
    const name = String(raw.name ?? 'Unnamed');
    const path = `${prefix}/${name}`;
    map.set(path, (map.get(path) || 0) + 1);
    if (Array.isArray(raw.children)) {
      for (const child of raw.children) {
        collectCounts(child, path, map);
      }
    }
  };

  const markNode = (
    node: unknown,
    prefix: string,
    otherCounts: Map<string, number> | null,
    isOld: boolean,
    tracker: Map<string, number>,
  ): AnnotatedTreeNode => {
    const raw = asRawTreeNode(node);
    const name = String(raw?.name ?? 'Unnamed');
    const path = `${prefix}/${name}`;
    const seenIndex = (tracker.get(path) || 0) + 1;
    tracker.set(path, seenIndex);

    let diffStatus: 'added' | 'removed' | 'unchanged' = 'unchanged';
    if (
      raw?.diffStatus === 'added' ||
      raw?.diffStatus === 'removed' ||
      raw?.diffStatus === 'unchanged'
    ) {
      diffStatus = raw.diffStatus;
    } else if (otherCounts) {
      const otherTotal = otherCounts.get(path) || 0;
      if (seenIndex > otherTotal) {
        diffStatus = isOld ? 'removed' : 'added';
      }
    }

    const children = Array.isArray(raw?.children)
      ? raw.children.map((child) =>
          markNode(child, path, otherCounts, isOld, tracker),
        )
      : undefined;

    return {
      name,
      file_prefix:
        typeof raw?.file_prefix === 'string' ? raw.file_prefix : undefined,
      diffStatus,
      children,
    };
  };

  const oldNode = asRawTreeNode(rawOld);
  const newNode = asRawTreeNode(rawNew);
  const oldCounts = oldNode ? new Map<string, number>() : null;
  const newCounts = newNode ? new Map<string, number>() : null;
  if (oldNode && oldCounts) collectCounts(oldNode, '', oldCounts);
  if (newNode && newCounts) collectCounts(newNode, '', newCounts);

  return {
    oldTree: oldNode ? markNode(oldNode, '', newCounts, true, new Map()) : null,
    newTree: newNode ? markNode(newNode, '', oldCounts, false, new Map()) : null,
  };
}

function countTreeStats(node: AnnotatedTreeNode | null): {
  total: number;
  changed: number;
} {
  if (!node) return { total: 0, changed: 0 };
  let total = 1;
  let changed = node.diffStatus !== 'unchanged' ? 1 : 0;
  if (node.children) {
    for (const child of node.children) {
      const sub = countTreeStats(child);
      total += sub.total;
      changed += sub.changed;
    }
  }
  return { total, changed };
}

// ---------------------------------------------------------------------------
// Graceful STL Loader Hook (World Coordinates Preserved, Zero Suspense Crash)
// ---------------------------------------------------------------------------

interface StlLoadState {
  geometries: Partial<Record<StlLayerKey, THREE.BufferGeometry>>;
  worldBox: THREE.Box3 | null;
  loading: boolean;
  loadedCount: number;
  totalCount: number;
  failedKeys: StlLayerKey[];
}

function useDiffStlGeometries(
  resolvedUrls: Partial<Record<StlLayerKey, string>>,
): StlLoadState {
  const [state, setState] = useState<StlLoadState>({
    geometries: {},
    worldBox: null,
    loading: false,
    loadedCount: 0,
    totalCount: 0,
    failedKeys: [],
  });

  const urlKeySignature = [
    resolvedUrls.unchanged ?? '',
    resolvedUrls.added ?? '',
    resolvedUrls.removed ?? '',
    resolvedUrls.old_full ?? '',
    resolvedUrls.new_full ?? '',
  ].join('|');

  useEffect(() => {
    const entries: Array<[StlLayerKey, string]> = [];
    const orderedKeys: StlLayerKey[] = [
      'unchanged',
      'added',
      'removed',
      'old_full',
      'new_full',
    ];
    for (const key of orderedKeys) {
      const url = resolvedUrls[key];
      if (url) entries.push([key, url]);
    }

    let cancelled = false;
    const controller = new AbortController();
    const loader = new STLLoader();
    const createdUniqueGeoms = new Set<THREE.BufferGeometry>();

    if (entries.length === 0) {
      Promise.resolve().then(() => {
        if (!cancelled) {
          setState({
            geometries: {},
            worldBox: null,
            loading: false,
            loadedCount: 0,
            totalCount: 0,
            failedKeys: [],
          });
        }
      });
      return () => {
        cancelled = true;
      };
    }

    // Deduplicate identical URLs so shared fallback URLs are fetched & parsed only once
    const urlToKeys = new Map<string, StlLayerKey[]>();
    for (const [key, url] of entries) {
      const list = urlToKeys.get(url);
      if (list) {
        list.push(key);
      } else {
        urlToKeys.set(url, [key]);
      }
    }

    const totalUnique = urlToKeys.size;
    const loadedMap: Partial<Record<StlLayerKey, THREE.BufferGeometry>> = {};
    const failedKeys: StlLayerKey[] = [];
    const unionBox = new THREE.Box3();
    let completedUnique = 0;

    const loadAll = async () => {
      await Promise.resolve();
      if (cancelled) return;
      setState({
        geometries: {},
        worldBox: null,
        loading: true,
        loadedCount: 0,
        totalCount: totalUnique,
        failedKeys: [],
      });
      await Promise.all(
        Array.from(urlToKeys.entries()).map(async ([url, keys]) => {
          try {
            const response = await fetch(url, {
              signal: controller.signal,
              credentials: 'same-origin',
            });
            if (!response.ok) {
              throw new Error(`HTTP ${response.status}`);
            }
            const buffer = await response.arrayBuffer();
            if (cancelled) return;
            if (buffer.byteLength < 15) {
              throw new Error('Empty STL payload');
            }
            const geom = loader.parse(buffer);
            const posAttr = geom.getAttribute('position');
            if (!posAttr || posAttr.count === 0) {
              geom.dispose();
              throw new Error('Zero-vertex STL geometry');
            }
            // Preserve exact shared STEP world coordinates (do NOT translate!)
            geom.computeVertexNormals();
            geom.computeBoundingBox();
            geom.computeBoundingSphere();

            createdUniqueGeoms.add(geom);
            if (geom.boundingBox && !geom.boundingBox.isEmpty()) {
              unionBox.union(geom.boundingBox);
            }
            for (const key of keys) {
              loadedMap[key] = geom;
            }
          } catch (err) {
            if (cancelled) return;
            const isAbort =
              err instanceof DOMException && err.name === 'AbortError';
            if (!isAbort) {
              for (const key of keys) {
                failedKeys.push(key);
              }
            }
          } finally {
            completedUnique += 1;
            if (!cancelled) {
              setState({
                geometries: { ...loadedMap },
                worldBox: unionBox.isEmpty() ? null : unionBox.clone(),
                loading: completedUnique < totalUnique,
                loadedCount: completedUnique,
                totalCount: totalUnique,
                failedKeys: [...failedKeys],
              });
            }
          }
        }),
      );
    };

    void loadAll();

    return () => {
      cancelled = true;
      controller.abort();
      for (const geom of createdUniqueGeoms) {
        geom.dispose();
      }
      createdUniqueGeoms.clear();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [urlKeySignature]);

  return state;
}

// ---------------------------------------------------------------------------
// 3D Scene Subcomponents
// ---------------------------------------------------------------------------

interface CameraRigProps {
  viewportId: string;
  modelCenter: [number, number, number];
  modelRadius: number;
  focusCommand: CameraFocusCommand | null;
  syncBusRef: MutableRefObject<CameraSyncBus>;
  sharedPoseRef: MutableRefObject<CameraPose | null>;
  enableSync: boolean;
}

function CameraRig({
  viewportId,
  modelCenter,
  modelRadius,
  focusCommand,
  syncBusRef,
  sharedPoseRef,
  enableSync,
}: CameraRigProps) {
  const camera = useThree((state) => state.camera);
  const getThree = useThree((state) => state.get);
  const controlsRef = useRef<ComponentRef<typeof OrbitControls> | null>(null);
  const initializedRef = useRef(false);
  const lastHandledSeqRef = useRef<number>(-1);
  const isApplyingExternalRef = useRef(false);

  const animRef = useRef<{
    active: boolean;
    goalPos: THREE.Vector3;
    goalTarget: THREE.Vector3;
    goalUp: THREE.Vector3;
  }>({
    active: false,
    goalPos: new THREE.Vector3(),
    goalTarget: new THREE.Vector3(),
    goalUp: new THREE.Vector3(0, 0, 1),
  });

  // Keep camera near/far clip planes scaled cleanly for both small & large CAD parts
  useEffect(() => {
    const liveCamera = getThree().camera;
    if (liveCamera instanceof THREE.PerspectiveCamera) {
      liveCamera.near = Math.max(0.05, modelRadius * 0.002);
      liveCamera.far = Math.max(2000, modelRadius * 80);
      liveCamera.updateProjectionMatrix();
    }
  }, [getThree, modelRadius]);

  // Initial framing on mount or when valid geometry bounds first arrive
  useEffect(() => {
    const controls = controlsRef.current;
    if (!controls) return;
    if (initializedRef.current) return;

    const initialPose =
      sharedPoseRef.current ??
      computePresetPose('iso', modelCenter, modelRadius);

    isApplyingExternalRef.current = true;
    camera.up.set(initialPose.up[0], initialPose.up[1], initialPose.up[2]);
    camera.position.set(
      initialPose.position[0],
      initialPose.position[1],
      initialPose.position[2],
    );
    controls.target.set(
      initialPose.target[0],
      initialPose.target[1],
      initialPose.target[2],
    );
    controls.update();
    isApplyingExternalRef.current = false;

    sharedPoseRef.current = initialPose;
    initializedRef.current = true;
  }, [camera, modelCenter, modelRadius, sharedPoseRef]);

  // Register bidirectional sync listener when in split mode
  useEffect(() => {
    if (!enableSync) return;
    const bus = syncBusRef.current;
    const applyPose = (pose: CameraPose) => {
      const controls = controlsRef.current;
      if (!controls) return;
      animRef.current.active = false;
      isApplyingExternalRef.current = true;
      camera.up.set(pose.up[0], pose.up[1], pose.up[2]);
      camera.position.set(pose.position[0], pose.position[1], pose.position[2]);
      controls.target.set(pose.target[0], pose.target[1], pose.target[2]);
      controls.update();
      isApplyingExternalRef.current = false;
    };

    bus.listeners.set(viewportId, applyPose);
    return () => {
      bus.listeners.delete(viewportId);
      if (bus.activeSource === viewportId) {
        bus.activeSource = null;
      }
    };
  }, [camera, enableSync, syncBusRef, viewportId]);

  // Trigger smooth focus animation on command change
  useEffect(() => {
    if (!focusCommand || focusCommand.seq === lastHandledSeqRef.current) return;
    const controls = controlsRef.current;
    if (!controls) return;
    lastHandledSeqRef.current = focusCommand.seq;

    let goalTarget: THREE.Vector3;
    let goalPos: THREE.Vector3;
    let goalUp: THREE.Vector3;

    if (focusCommand.preset) {
      const presetPose = computePresetPose(
        focusCommand.preset,
        focusCommand.target,
        modelRadius,
      );
      goalTarget = new THREE.Vector3(...presetPose.target);
      goalPos = new THREE.Vector3(...presetPose.position);
      goalUp = new THREE.Vector3(...presetPose.up);
    } else {
      goalTarget = new THREE.Vector3(...focusCommand.target);
      goalUp = new THREE.Vector3(0, 0, 1);

      const currentViewDir = camera.position.clone().sub(controls.target);
      if (currentViewDir.lengthSq() < 1e-6) {
        currentViewDir.copy(ISO_DIR);
      } else {
        currentViewDir.normalize();
      }

      const modelCenterVec = new THREE.Vector3(...modelCenter);
      const outward = goalTarget.clone().sub(modelCenterVec);
      const approachDir = new THREE.Vector3();
      if (outward.length() > modelRadius * 0.08) {
        outward.normalize();
        approachDir
          .copy(currentViewDir)
          .multiplyScalar(0.45)
          .addScaledVector(outward, 0.55);
        approachDir.z += 0.25;
        if (approachDir.lengthSq() < 1e-5) {
          approachDir.copy(ISO_DIR);
        } else {
          approachDir.normalize();
        }
      } else {
        approachDir.copy(currentViewDir);
      }

      const radiusHint = focusCommand.radiusHint ?? modelRadius * 0.25;
      const dist = Math.min(
        Math.max(radiusHint * 2.5, modelRadius * 0.34, 10),
        Math.max(modelRadius * 2.6, 20),
      );
      goalPos = goalTarget.clone().addScaledVector(approachDir, dist);
    }

    if (focusCommand.immediate) {
      animRef.current.active = false;
      isApplyingExternalRef.current = true;
      camera.up.copy(goalUp);
      camera.position.copy(goalPos);
      controls.target.copy(goalTarget);
      controls.update();
      isApplyingExternalRef.current = false;
      sharedPoseRef.current = {
        position: [goalPos.x, goalPos.y, goalPos.z],
        target: [goalTarget.x, goalTarget.y, goalTarget.z],
        up: [goalUp.x, goalUp.y, goalUp.z],
      };
      return;
    }

    animRef.current = {
      active: true,
      goalPos,
      goalTarget,
      goalUp,
    };
  }, [camera, focusCommand, modelCenter, modelRadius, sharedPoseRef]);

  // Smooth exponential camera transition inside useFrame
  useFrame((_, delta) => {
    const anim = animRef.current;
    const controls = controlsRef.current;
    if (!anim.active || !controls) return;

    const alpha = 1 - Math.exp(-Math.min(delta, 0.1) * 8.5);
    camera.position.lerp(anim.goalPos, alpha);
    controls.target.lerp(anim.goalTarget, alpha);
    camera.up.lerp(anim.goalUp, alpha).normalize();

    const posErr = camera.position.distanceTo(anim.goalPos);
    const tgtErr = controls.target.distanceTo(anim.goalTarget);
    const eps = Math.max(0.05, modelRadius * 0.002);

    if (posErr < eps && tgtErr < eps) {
      camera.position.copy(anim.goalPos);
      controls.target.copy(anim.goalTarget);
      camera.up.copy(anim.goalUp);
      anim.active = false;
    }

    isApplyingExternalRef.current = true;
    controls.update();
    isApplyingExternalRef.current = false;

    sharedPoseRef.current = {
      position: [camera.position.x, camera.position.y, camera.position.z],
      target: [controls.target.x, controls.target.y, controls.target.z],
      up: [camera.up.x, camera.up.y, camera.up.z],
    };
  });

  const handleStart = useCallback(() => {
    animRef.current.active = false;
    if (enableSync) {
      syncBusRef.current.activeSource = viewportId;
    }
  }, [enableSync, syncBusRef, viewportId]);

  const handleChange = useCallback(() => {
    const controls = controlsRef.current;
    if (!controls || isApplyingExternalRef.current || animRef.current.active) {
      return;
    }

    const pose: CameraPose = {
      position: [camera.position.x, camera.position.y, camera.position.z],
      target: [controls.target.x, controls.target.y, controls.target.z],
      up: [camera.up.x, camera.up.y, camera.up.z],
    };
    sharedPoseRef.current = pose;

    if (!enableSync) return;
    const bus = syncBusRef.current;
    if (bus.activeSource !== null && bus.activeSource !== viewportId) {
      return;
    }
    bus.listeners.forEach((listener, id) => {
      if (id !== viewportId) {
        listener(pose);
      }
    });
  }, [camera, enableSync, sharedPoseRef, syncBusRef, viewportId]);

  return (
    <OrbitControls
      ref={controlsRef}
      makeDefault
      enableDamping
      dampingFactor={0.08}
      minDistance={Math.max(0.5, modelRadius * 0.08)}
      maxDistance={Math.max(500, modelRadius * 14)}
      onStart={handleStart}
      onChange={handleChange}
    />
  );
}

interface SelectedRegionHighlightProps {
  region: DiffRegion | null;
  modelRadius: number;
}

function SelectedRegionHighlight({
  region,
  modelRadius,
}: SelectedRegionHighlightProps) {
  const boxData = useMemo(() => {
    if (!region || !isFiniteBbox6(region.bbox)) return null;
    const [xmin, ymin, zmin, xmax, ymax, zmax] = region.bbox;
    const minPad = Math.max(0.4, modelRadius * 0.015);
    const dx = Math.max(Math.abs(xmax - xmin), minPad) + minPad * 0.4;
    const dy = Math.max(Math.abs(ymax - ymin), minPad) + minPad * 0.4;
    const dz = Math.max(Math.abs(zmax - zmin), minPad) + minPad * 0.4;
    const cx = (xmin + xmax) * 0.5;
    const cy = (ymin + ymax) * 0.5;
    const cz = (zmin + zmax) * 0.5;

    const rawBox = new THREE.BoxGeometry(dx, dy, dz);
    const edges = new THREE.EdgesGeometry(rawBox);
    rawBox.dispose();

    return {
      edges,
      center: [cx, cy, cz] as [number, number, number],
      size: [dx, dy, dz] as [number, number, number],
      color: getRegionMeta(region.kind).color,
    };
  }, [region, modelRadius]);

  useEffect(() => {
    return () => {
      boxData?.edges.dispose();
    };
  }, [boxData]);

  if (!boxData) return null;

  return (
    <group position={boxData.center}>
      <lineSegments geometry={boxData.edges} renderOrder={12}>
        <lineBasicMaterial
          color={boxData.color}
          transparent
          opacity={0.96}
          depthTest={false}
        />
      </lineSegments>
      <mesh renderOrder={11}>
        <boxGeometry args={boxData.size} />
        <meshBasicMaterial
          color={boxData.color}
          transparent
          opacity={0.09}
          depthWrite={false}
          side={THREE.DoubleSide}
        />
      </mesh>
    </group>
  );
}

interface WiperPlaneGuideProps {
  axis: WiperAxis;
  clipCoord: number;
  worldBox: THREE.Box3;
}

function WiperPlaneGuide({ axis, clipCoord, worldBox }: WiperPlaneGuideProps) {
  const guide = useMemo(() => {
    const size = new THREE.Vector3();
    const center = new THREE.Vector3();
    worldBox.getSize(size);
    worldBox.getCenter(center);

    const pad = Math.max(size.length() * 0.08, 2);
    let w: number;
    let h: number;
    let position: [number, number, number];
    let rotation: [number, number, number];

    if (axis === 'x') {
      w = Math.max(size.z + pad * 2, 4);
      h = Math.max(size.y + pad * 2, 4);
      position = [clipCoord, center.y, center.z];
      rotation = [0, Math.PI / 2, 0];
    } else if (axis === 'y') {
      w = Math.max(size.x + pad * 2, 4);
      h = Math.max(size.z + pad * 2, 4);
      position = [center.x, clipCoord, center.z];
      rotation = [Math.PI / 2, 0, 0];
    } else {
      w = Math.max(size.x + pad * 2, 4);
      h = Math.max(size.y + pad * 2, 4);
      position = [center.x, center.y, clipCoord];
      rotation = [0, 0, 0];
    }

    const planeGeom = new THREE.PlaneGeometry(w, h);
    const edgesGeom = new THREE.EdgesGeometry(planeGeom);
    planeGeom.dispose();

    return { w, h, position, rotation, edgesGeom };
  }, [axis, clipCoord, worldBox]);

  useEffect(() => {
    return () => {
      guide.edgesGeom.dispose();
    };
  }, [guide]);

  return (
    <group position={guide.position} rotation={guide.rotation}>
      <mesh renderOrder={8}>
        <planeGeometry args={[guide.w, guide.h]} />
        <meshBasicMaterial
          color={COLORS.moved}
          transparent
          opacity={0.07}
          side={THREE.DoubleSide}
          depthWrite={false}
        />
      </mesh>
      <lineSegments geometry={guide.edgesGeom} renderOrder={9}>
        <lineBasicMaterial color={COLORS.moved} transparent opacity={0.8} />
      </lineSegments>
    </group>
  );
}

interface RegionCalloutPinsProps {
  regions: DiffRegion[];
  selectedRegionId: string | null;
  decimalPlaces: DecimalPlaces;
  onSelectRegion: (region: DiffRegion) => void;
}

function RegionCalloutPins({
  regions,
  selectedRegionId,
  decimalPlaces,
  onSelectRegion,
}: RegionCalloutPinsProps) {
  return (
    <group>
      {regions.map((region) => {
        if (!isFiniteVec3(region.center)) return null;
        const meta = getRegionMeta(region.kind);
        const isSelected = region.id === selectedRegionId;
        const displayTitle = formatRegionTextForDecimals(region, decimalPlaces).title;
        return (
          <Html
            key={region.id}
            position={region.center}
            center
            zIndexRange={[20, 0]}
          >
            <div
              style={{
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                pointerEvents: 'auto',
                userSelect: 'none',
              }}
            >
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  onSelectRegion(region);
                }}
                title={`#${region.index} ${displayTitle}`}
                style={{
                  minWidth: isSelected ? 30 : 24,
                  height: isSelected ? 30 : 24,
                  padding: '0 6px',
                  borderRadius: 999,
                  border: isSelected
                    ? '2px solid #ffffff'
                    : `2px solid ${meta.color}`,
                  background: isSelected ? meta.color : '#111111',
                  color: isSelected ? '#0a0a0a' : '#f5f5f5',
                  fontSize: isSelected ? 12 : 11,
                  fontWeight: 700,
                  fontVariantNumeric: 'tabular-nums',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  cursor: 'pointer',
                  boxShadow: isSelected
                    ? `0 0 0 3px ${meta.border}`
                    : '0 2px 6px rgba(0, 0, 0, 0.7)',
                  lineHeight: 1,
                }}
              >
                #{region.index}
              </button>
              {isSelected && (
                <div
                  style={{
                    marginTop: 4,
                    padding: '2px 7px',
                    borderRadius: 4,
                    background: '#171717',
                    border: `1px solid ${meta.color}`,
                    color: '#f5f5f5',
                    fontSize: 11,
                    fontWeight: 600,
                    whiteSpace: 'nowrap',
                    maxWidth: 230,
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    pointerEvents: 'none',
                  }}
                >
                  {displayTitle}
                </div>
              )}
            </div>
          </Html>
        );
      })}
    </group>
  );
}

interface DiffSceneContentProps {
  variant: SceneVariant;
  viewportId: string;
  geometries: Partial<Record<StlLayerKey, THREE.BufferGeometry>>;
  hasAddedDiff: boolean;
  hasRemovedDiff: boolean;
  showUnchanged: boolean;
  showAdded: boolean;
  showRemoved: boolean;
  showPins: boolean;
  unchangedOpacity: number;
  wiperAxis: WiperAxis;
  wiperPct: number;
  worldBox: THREE.Box3;
  modelCenter: [number, number, number];
  modelRadius: number;
  diffRegions: DiffRegion[];
  selectedRegion: DiffRegion | null;
  decimalPlaces: DecimalPlaces;
  onSelectRegion: (region: DiffRegion) => void;
  focusCommand: CameraFocusCommand | null;
  syncBusRef: MutableRefObject<CameraSyncBus>;
  sharedPoseRef: MutableRefObject<CameraPose | null>;
}

function DiffSceneContent({
  variant,
  viewportId,
  geometries,
  hasAddedDiff,
  hasRemovedDiff,
  showUnchanged,
  showAdded,
  showRemoved,
  showPins,
  unchangedOpacity,
  wiperAxis,
  wiperPct,
  worldBox,
  modelCenter,
  modelRadius,
  diffRegions,
  selectedRegion,
  decimalPlaces,
  onSelectRegion,
  focusCommand,
  syncBusRef,
  sharedPoseRef,
}: DiffSceneContentProps) {
  const clipCoord = useMemo(() => {
    const minVal = worldBox.min[wiperAxis];
    const maxVal = worldBox.max[wiperAxis];
    const span = Math.max(maxVal - minVal, 1e-3);
    const pad = span * 0.015;
    return minVal - pad + ((span + pad * 2) * wiperPct) / 100;
  }, [worldBox, wiperAxis, wiperPct]);

  // Immutable clipping plane arrays (length stays 1 so Three.js reuses compiled shaders at 60fps)
  const { clipOldPlanes, clipNewPlanes } = useMemo(() => {
    const normalOld =
      wiperAxis === 'x'
        ? new THREE.Vector3(-1, 0, 0)
        : wiperAxis === 'y'
          ? new THREE.Vector3(0, -1, 0)
          : new THREE.Vector3(0, 0, -1);
    const normalNew =
      wiperAxis === 'x'
        ? new THREE.Vector3(1, 0, 0)
        : wiperAxis === 'y'
          ? new THREE.Vector3(0, 1, 0)
          : new THREE.Vector3(0, 0, 1);
    return {
      clipOldPlanes: [new THREE.Plane(normalOld, clipCoord)],
      clipNewPlanes: [new THREE.Plane(normalNew, -clipCoord)],
    };
  }, [wiperAxis, clipCoord]);

  const [cx, cy, cz] = modelCenter;
  const lightDist = Math.max(modelRadius * 3.2, 50);

  const unchangedGeom = geometries.unchanged;
  const addedGeom = hasAddedDiff ? geometries.added : undefined;
  const removedGeom = hasRemovedDiff ? geometries.removed : undefined;
  const oldBaseGeom = geometries.old_full ?? geometries.unchanged;
  const newBaseGeom = geometries.new_full ?? geometries.unchanged;
  const hasFullPair = Boolean(geometries.old_full && geometries.new_full);

  const isSplit = variant === 'split_old' || variant === 'split_new';
  const showNeutralBase =
    variant === 'smart'
      ? showUnchanged && Boolean(unchangedGeom)
      : variant === 'split_old' || variant === 'split_new'
        ? showUnchanged
        : false;

  const visiblePins = useMemo(() => {
    if (!showPins) return [];
    if (variant === 'split_old') {
      return diffRegions.filter((r) => r.kind !== 'ADDED');
    }
    if (variant === 'split_new') {
      return diffRegions.filter((r) => r.kind !== 'REMOVED');
    }
    return diffRegions;
  }, [diffRegions, showPins, variant]);

  return (
    <>
      <color attach="background" args={[COLORS.bgCanvas]} />

      {/* Three-point CAD studio lighting scaled to model center & radius */}
      <ambientLight intensity={0.62} />
      <hemisphereLight args={['#e2e8f0', '#1e293b', 0.45]} />
      <directionalLight
        position={[cx + lightDist, cy - lightDist * 0.8, cz + lightDist * 1.1]}
        intensity={1.15}
      />
      <directionalLight
        position={[cx - lightDist, cy + lightDist, cz + lightDist * 0.5]}
        intensity={0.65}
      />
      <directionalLight
        position={[cx, cy + lightDist * 0.5, cz - lightDist]}
        intensity={0.35}
      />

      {/* Smart Overlay & Diff-Only Modes */}
      {(variant === 'smart' || variant === 'diff_only') && (
        <group>
          {variant === 'smart' && showNeutralBase && unchangedGeom && (
            <mesh geometry={unchangedGeom} dispose={null} renderOrder={1}>
              <meshStandardMaterial
                color={COLORS.neutralMesh}
                transparent={unchangedOpacity < 0.99}
                opacity={unchangedOpacity}
                depthWrite={unchangedOpacity >= 0.85}
                roughness={0.55}
                metalness={0.18}
                side={THREE.DoubleSide}
                clippingPlanes={EMPTY_PLANES}
              />
            </mesh>
          )}
          {showAdded && addedGeom && (
            <mesh geometry={addedGeom} dispose={null} renderOrder={3}>
              <meshStandardMaterial
                color={COLORS.added}
                emissive="#14532d"
                emissiveIntensity={0.28}
                roughness={0.35}
                metalness={0.12}
                side={THREE.DoubleSide}
                polygonOffset
                polygonOffsetFactor={-1.5}
                polygonOffsetUnits={-2}
                clippingPlanes={EMPTY_PLANES}
              />
            </mesh>
          )}
          {showRemoved && removedGeom && (
            <mesh geometry={removedGeom} dispose={null} renderOrder={4}>
              <meshStandardMaterial
                color={COLORS.removed}
                emissive="#7f1d1d"
                emissiveIntensity={0.28}
                roughness={0.35}
                metalness={0.12}
                side={THREE.DoubleSide}
                polygonOffset
                polygonOffsetFactor={-2.0}
                polygonOffsetUnits={-2.5}
                clippingPlanes={EMPTY_PLANES}
              />
            </mesh>
          )}
        </group>
      )}

      {/* Split Old Viewport (Old Full Gray + Removed Red Highlight) */}
      {variant === 'split_old' && (
        <group>
          {showNeutralBase && oldBaseGeom && (
            <mesh geometry={oldBaseGeom} dispose={null} renderOrder={1}>
              <meshStandardMaterial
                color={COLORS.neutralMesh}
                roughness={0.52}
                metalness={0.18}
                side={THREE.DoubleSide}
                clippingPlanes={EMPTY_PLANES}
              />
            </mesh>
          )}
          {showRemoved && removedGeom && (
            <mesh geometry={removedGeom} dispose={null} renderOrder={3}>
              <meshStandardMaterial
                color={COLORS.removed}
                emissive="#7f1d1d"
                emissiveIntensity={0.3}
                roughness={0.34}
                metalness={0.12}
                side={THREE.DoubleSide}
                polygonOffset
                polygonOffsetFactor={-1.8}
                polygonOffsetUnits={-2.5}
                clippingPlanes={EMPTY_PLANES}
              />
            </mesh>
          )}
        </group>
      )}

      {/* Split New Viewport (New Full Gray + Added Green Highlight) */}
      {variant === 'split_new' && (
        <group>
          {showNeutralBase && newBaseGeom && (
            <mesh geometry={newBaseGeom} dispose={null} renderOrder={1}>
              <meshStandardMaterial
                color={COLORS.neutralMesh}
                roughness={0.52}
                metalness={0.18}
                side={THREE.DoubleSide}
                clippingPlanes={EMPTY_PLANES}
              />
            </mesh>
          )}
          {showAdded && addedGeom && (
            <mesh geometry={addedGeom} dispose={null} renderOrder={3}>
              <meshStandardMaterial
                color={COLORS.added}
                emissive="#14532d"
                emissiveIntensity={0.3}
                roughness={0.34}
                metalness={0.12}
                side={THREE.DoubleSide}
                polygonOffset
                polygonOffsetFactor={-1.8}
                polygonOffsetUnits={-2.5}
                clippingPlanes={EMPTY_PLANES}
              />
            </mesh>
          )}
        </group>
      )}

      {/* Wiper Section Clipping Mode */}
      {variant === 'wiper' && (
        <group>
          {hasFullPair ? (
            <>
              {showUnchanged && geometries.old_full && (
                <mesh
                  geometry={geometries.old_full}
                  dispose={null}
                  renderOrder={1}
                >
                  <meshStandardMaterial
                    color={COLORS.neutralMesh}
                    roughness={0.56}
                    metalness={0.18}
                    side={THREE.DoubleSide}
                    clippingPlanes={clipOldPlanes}
                  />
                </mesh>
              )}
              {showUnchanged && geometries.new_full && (
                <mesh
                  geometry={geometries.new_full}
                  dispose={null}
                  renderOrder={1}
                >
                  <meshStandardMaterial
                    color={COLORS.neutralMeshAlt}
                    roughness={0.48}
                    metalness={0.16}
                    side={THREE.DoubleSide}
                    clippingPlanes={clipNewPlanes}
                  />
                </mesh>
              )}
            </>
          ) : (
            showUnchanged &&
            unchangedGeom && (
              <mesh geometry={unchangedGeom} dispose={null} renderOrder={1}>
                <meshStandardMaterial
                  color={COLORS.neutralMesh}
                  transparent={unchangedOpacity < 0.99}
                  opacity={unchangedOpacity}
                  depthWrite={unchangedOpacity >= 0.85}
                  roughness={0.55}
                  metalness={0.18}
                  side={THREE.DoubleSide}
                  clippingPlanes={EMPTY_PLANES}
                />
              </mesh>
            )
          )}

          {showRemoved && removedGeom && (
            <mesh geometry={removedGeom} dispose={null} renderOrder={3}>
              <meshStandardMaterial
                color={COLORS.removed}
                emissive="#7f1d1d"
                emissiveIntensity={0.28}
                roughness={0.35}
                metalness={0.12}
                side={THREE.DoubleSide}
                polygonOffset
                polygonOffsetFactor={-1.8}
                polygonOffsetUnits={-2.5}
                clippingPlanes={clipOldPlanes}
              />
            </mesh>
          )}
          {showAdded && addedGeom && (
            <mesh geometry={addedGeom} dispose={null} renderOrder={3}>
              <meshStandardMaterial
                color={COLORS.added}
                emissive="#14532d"
                emissiveIntensity={0.28}
                roughness={0.35}
                metalness={0.12}
                side={THREE.DoubleSide}
                polygonOffset
                polygonOffsetFactor={-1.8}
                polygonOffsetUnits={-2.5}
                clippingPlanes={clipNewPlanes}
              />
            </mesh>
          )}
          <WiperPlaneGuide
            axis={wiperAxis}
            clipCoord={clipCoord}
            worldBox={worldBox}
          />
        </group>
      )}

      {/* Selected DiffRegion 3D Wireframe Highlight Box */}
      <SelectedRegionHighlight
        region={selectedRegion}
        modelRadius={modelRadius}
      />

      {/* Interactive 3D Callout Pins */}
      {visiblePins.length > 0 && (
        <RegionCalloutPins
          regions={visiblePins}
          selectedRegionId={selectedRegion?.id ?? null}
          decimalPlaces={decimalPlaces}
          onSelectRegion={onSelectRegion}
        />
      )}

      {/* Camera Controller with Smooth Focus & Bidirectional Split Sync */}
      <CameraRig
        viewportId={viewportId}
        modelCenter={modelCenter}
        modelRadius={modelRadius}
        focusCommand={focusCommand}
        syncBusRef={syncBusRef}
        sharedPoseRef={sharedPoseRef}
        enableSync={isSplit}
      />
    </>
  );
}

// ---------------------------------------------------------------------------
// Recursive Assembly Tree Node Renderer
// ---------------------------------------------------------------------------

function DiffTreeNodeView({
  node,
  depth = 0,
}: {
  node: AnnotatedTreeNode;
  depth?: number;
}) {
  const [expanded, setExpanded] = useState(depth < 3);
  const hasChildren = Boolean(node.children && node.children.length > 0);

  let textColor: string = COLORS.textSecondary;
  let rowBg = 'transparent';
  let rowBorder = 'transparent';
  let badgeLabel: string | null = null;
  let badgeColor: string = COLORS.textMuted;

  if (node.diffStatus === 'added') {
    textColor = COLORS.added;
    rowBg = COLORS.addedBg;
    rowBorder = COLORS.addedBorder;
    badgeLabel = '新增';
    badgeColor = COLORS.added;
  } else if (node.diffStatus === 'removed') {
    textColor = COLORS.removed;
    rowBg = COLORS.removedBg;
    rowBorder = COLORS.removedBorder;
    badgeLabel = '移除';
    badgeColor = COLORS.removed;
  }

  return (
    <div>
      <div
        onClick={() => {
          if (hasChildren) setExpanded((prev) => !prev);
        }}
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 6,
          padding: '4px 6px',
          paddingLeft: 6 + depth * 14,
          marginBottom: 2,
          borderRadius: 4,
          background: rowBg,
          border: `1px solid ${rowBorder}`,
          color: textColor,
          fontSize: 12,
          cursor: hasChildren ? 'pointer' : 'default',
          minWidth: 0,
        }}
      >
        <span
          style={{
            width: 14,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            flexShrink: 0,
            color: COLORS.textMuted,
          }}
        >
          {hasChildren ? (
            expanded ? (
              <ChevronDown size={13} />
            ) : (
              <ChevronRight size={13} />
            )
          ) : null}
        </span>

        {hasChildren ? (
          expanded ? (
            <FolderOpen
              size={14}
              color={node.diffStatus === 'unchanged' ? '#eab308' : badgeColor}
              style={{ flexShrink: 0 }}
            />
          ) : (
            <Folder
              size={14}
              color={node.diffStatus === 'unchanged' ? '#eab308' : badgeColor}
              style={{ flexShrink: 0 }}
            />
          )
        ) : (
          <Box
            size={13}
            color={node.diffStatus === 'unchanged' ? '#60a5fa' : badgeColor}
            style={{ flexShrink: 0 }}
          />
        )}

        <span
          title={node.name}
          style={{
            flex: 1,
            minWidth: 0,
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            whiteSpace: 'nowrap',
          }}
        >
          {node.name}
        </span>

        {badgeLabel && (
          <span
            style={{
              fontSize: 10,
              fontWeight: 700,
              padding: '1px 5px',
              borderRadius: 3,
              background: '#111111',
              border: `1px solid ${rowBorder}`,
              color: badgeColor,
              flexShrink: 0,
            }}
          >
            {badgeLabel}
          </span>
        )}
      </div>

      {hasChildren && expanded && (
        <div>
          {node.children!.map((child, idx) => (
            <DiffTreeNodeView
              key={`${depth}-${idx}-${child.name}`}
              node={child}
              depth={depth + 1}
            />
          ))}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Main Component: ModelDiffWorkbench
// ---------------------------------------------------------------------------

export function ModelDiffWorkbench({
  apiBase,
  filename,
  diffId,
  diffUrls,
  stats,
  comparisonBasis,
  durationMs,
  partsDiff,
  diffRegions,
  reports,
  treeOld,
  treeNew,
  onBackHome,
}: ModelDiffWorkbenchProps) {
  const initialBasis = comparisonBasis ?? stats?.comparison_basis ?? null;

  // Live diff dataset state (updated in-place when user toggles precision_mode or align_centroids)
  const [activeDiffUrls, setActiveDiffUrls] = useState(diffUrls);
  const [activeStats, setActiveStats] = useState<ModelDiffStats | null>(stats ?? null);
  const [activePartsDiff, setActivePartsDiff] = useState<PartDiffItem[]>(
    Array.isArray(partsDiff) ? partsDiff : [],
  );
  const [activeDiffRegions, setActiveDiffRegions] = useState<DiffRegion[]>(
    Array.isArray(diffRegions) ? diffRegions : [],
  );
  const [activeReports, setActiveReports] = useState(reports ?? null);
  const [activeTreeOld, setActiveTreeOld] = useState<unknown>(treeOld);
  const [activeTreeNew, setActiveTreeNew] = useState<unknown>(treeNew);
  const [activeBasis, setActiveBasis] = useState<ComparisonBasis | null>(initialBasis);
  const [activeDurationMs, setActiveDurationMs] = useState<number | null>(
    typeof durationMs === 'number' && Number.isFinite(durationMs) ? durationMs : null,
  );

  // Precision, decimal places, and coordinate alignment controls
  const [precisionMode, setPrecisionMode] = useState<PrecisionMode>(
    initialBasis?.precision_mode === 'standard' ? 'standard' : 'precision',
  );
  const [decimalPlaces, setDecimalPlaces] = useState<DecimalPlaces>(
    initialBasis?.decimal_places === 4 ? 4 : 3,
  );
  const [alignCentroids, setAlignCentroids] = useState<boolean>(
    Boolean(initialBasis?.align_centroids),
  );
  const [recomputing, setRecomputing] = useState(false);
  const [recomputeError, setRecomputeError] = useState<string | null>(null);
  const [pendingTarget, setPendingTarget] = useState<PendingRecomputeTarget | null>(null);
  const [recomputeJob, setRecomputeJob] = useState<RecomputeJobState | null>(null);
  const [recomputeElapsedSec, setRecomputeElapsedSec] = useState(0);
  const [showBasisBar, setShowBasisBar] = useState(true);
  const recomputeAbortRef = useRef<AbortController | null>(null);

  // Sync local state whenever parent delivers a new comparison job
  useEffect(() => {
    recomputeAbortRef.current?.abort();
    recomputeAbortRef.current = null;
    const nextBasis = comparisonBasis ?? stats?.comparison_basis ?? null;
    setActiveDiffUrls(diffUrls);
    setActiveStats(stats ?? null);
    setActivePartsDiff(Array.isArray(partsDiff) ? partsDiff : []);
    setActiveDiffRegions(Array.isArray(diffRegions) ? diffRegions : []);
    setActiveReports(reports ?? null);
    setActiveTreeOld(treeOld);
    setActiveTreeNew(treeNew);
    setActiveBasis(nextBasis);
    setActiveDurationMs(
      typeof durationMs === 'number' && Number.isFinite(durationMs) ? durationMs : null,
    );
    if (nextBasis) {
      setPrecisionMode(nextBasis.precision_mode === 'standard' ? 'standard' : 'precision');
      setDecimalPlaces(nextBasis.decimal_places === 4 ? 4 : 3);
      setAlignCentroids(Boolean(nextBasis.align_centroids));
    }
    setRecomputing(false);
    setPendingTarget(null);
    setRecomputeJob(null);
    setRecomputeElapsedSec(0);
    setRecomputeError(null);
  }, [diffUrls, stats, comparisonBasis, durationMs, partsDiff, diffRegions, reports, treeOld, treeNew]);

  // Abort in-flight recompute polling on unmount
  useEffect(() => {
    return () => {
      recomputeAbortRef.current?.abort();
      recomputeAbortRef.current = null;
    };
  }, []);

  // Live elapsed timer during async server recompute
  useEffect(() => {
    if (!recomputing || !recomputeJob?.startedAtMs) {
      setRecomputeElapsedSec(0);
      return;
    }
    const startedAt = recomputeJob.startedAtMs;
    setRecomputeElapsedSec(Math.max(0, (Date.now() - startedAt) / 1000));
    const timer = window.setInterval(() => {
      setRecomputeElapsedSec(Math.max(0, (Date.now() - startedAt) / 1000));
    }, 100);
    return () => window.clearInterval(timer);
  }, [recomputing, recomputeJob?.startedAtMs]);

  const effectiveDiffId = useMemo(
    () => extractDiffIdFromUrls(diffId, activeDiffUrls, activeReports),
    [diffId, activeDiffUrls, activeReports],
  );

  const effectiveBasis = useMemo<ComparisonBasis>(() => {
    const base = activeBasis ?? buildFallbackBasis(precisionMode, decimalPlaces, alignCentroids);
    if (base.decimal_places === decimalPlaces) return base;
    const th = base.thresholds_mm;
    const coordLabel =
      base.coordinate_frame_label ||
      (base.coordinate_frame === 'CENTROID_ALIGNED'
        ? '自動質心對齊（忽略整體平移）'
        : '世界座標原點基準 (World Origin)');
    const vec = base.alignment_translation_mm || [0, 0, 0];
    const alignClause =
      base.coordinate_frame === 'CENTROID_ALIGNED'
        ? `已套用質心對齊平移（ΔX=${formatPlain(vec[0], decimalPlaces, true)}, ΔY=${formatPlain(vec[1], decimalPlaces, true)}, ΔZ=${formatPlain(vec[2], decimalPlaces, true)} mm）以忽略整體剛體平移`
        : '採用原始 STEP 世界座標原點直接疊合比對（保留真實裝配位置偏移）';
    return {
      ...base,
      decimal_places: decimalPlaces,
      criteria_summary_zh: `本比對採【${base.precision_label}｜小數 ${decimalPlaces} 位】與【${coordLabel}】，依三大準則判定：(1) 零件層級依體積／表面積／外包絡與位移門檻（${formatPlain(th.part_displacement_mm, decimalPlaces)} mm）區分位移（MOVED）、幾何尺寸變更（MODIFIED）與新增／移除（ADDED/REMOVED）；(2) B-Rep 曲面拓撲依質心（${formatPlain(th.face_centroid_mm, decimalPlaces)} mm）、孔徑半徑（${formatPlain(th.cylinder_radius_mm, decimalPlaces)} mm）與平面偏移（${formatPlain(th.plane_offset_mm, decimalPlaces)} mm）進行精準配對；(3) ${alignClause}。`,
    };
  }, [activeBasis, precisionMode, decimalPlaces, alignCentroids]);

  const safeRegions = useMemo<DiffRegion[]>(
    () => (Array.isArray(activeDiffRegions) ? activeDiffRegions : []),
    [activeDiffRegions],
  );
  const safeParts = useMemo<PartDiffItem[]>(
    () => (Array.isArray(activePartsDiff) ? activePartsDiff : []),
    [activePartsDiff],
  );

  // Display & layer state
  const [displayMode, setDisplayMode] = useState<DisplayMode>('smart');
  const [showUnchanged, setShowUnchanged] = useState(true);
  const [unchangedOpacity, setUnchangedOpacity] = useState(0.38);
  const [showAdded, setShowAdded] = useState(true);
  const [showRemoved, setShowRemoved] = useState(true);
  const [showPins, setShowPins] = useState(true);

  // Wiper clipping state
  const [wiperAxis, setWiperAxis] = useState<WiperAxis>('x');
  const [wiperPct, setWiperPct] = useState(50);

  // Right sidebar state
  const [rightTab, setRightTab] = useState<RightTab>('regions');
  const [regionFilter, setRegionFilter] = useState<RegionFilter>('ALL');
  const [partFilter, setPartFilter] = useState<PartFilter>('ALL');
  const [treePaneMode, setTreePaneMode] = useState<TreePaneMode>('both');

  // Selected region & 3D camera focus command
  const [selectedRegionId, setSelectedRegionId] = useState<string | null>(null);
  const [focusCommand, setFocusCommand] = useState<CameraFocusCommand | null>(
    null,
  );
  const focusSeqRef = useRef(0);
  const syncBusRef = useRef<CameraSyncBus>({
    listeners: new Map(),
    activeSource: null,
  });
  const sharedPoseRef = useRef<CameraPose | null>(null);
  const regionCardRefs = useRef<Map<string, HTMLButtonElement | null>>(
    new Map(),
  );

  const applyRecomputePayload = useCallback(
    (
      data: Record<string, any>,
      nextMode: PrecisionMode,
      nextAlign: boolean,
      nextDp: DecimalPlaces,
    ) => {
      setPrecisionMode(nextMode);
      setAlignCentroids(nextAlign);
      setDecimalPlaces(nextDp);
      if (data.diff_result) setActiveDiffUrls(data.diff_result);
      if (data.stats) setActiveStats(data.stats);
      if (Array.isArray(data.parts_diff)) setActivePartsDiff(data.parts_diff);
      if (Array.isArray(data.diff_regions)) {
        setActiveDiffRegions(data.diff_regions);
        setSelectedRegionId((prev) =>
          prev && data.diff_regions.some((r: DiffRegion) => r.id === prev)
            ? prev
            : null,
        );
      }
      if (data.reports) setActiveReports(data.reports);
      if (data.tree_old !== undefined) setActiveTreeOld(data.tree_old);
      if (data.tree_new !== undefined) setActiveTreeNew(data.tree_new);
      if (data.comparison_basis) {
        setActiveBasis(data.comparison_basis);
      } else if (data.stats?.comparison_basis) {
        setActiveBasis(data.stats.comparison_basis);
      }
      if (typeof data.duration_ms === 'number' && Number.isFinite(data.duration_ms)) {
        setActiveDurationMs(data.duration_ms);
      }
    },
    [],
  );

  const handleRecompute = useCallback(
    async (
      nextMode: PrecisionMode,
      nextAlign: boolean,
      nextDp: DecimalPlaces,
    ) => {
      if (!effectiveDiffId) {
        setPrecisionMode(nextMode);
        setAlignCentroids(nextAlign);
        setDecimalPlaces(nextDp);
        return;
      }
      if (recomputing) return;

      recomputeAbortRef.current?.abort();
      const controller = new AbortController();
      recomputeAbortRef.current = controller;

      const startedAtMs = Date.now();
      setRecomputing(true);
      setRecomputeError(null);
      setPendingTarget({ mode: nextMode, align: nextAlign, dp: nextDp });
      setRecomputeElapsedSec(0);
      setRecomputeJob({
        jobId: '',
        status: 'submitting',
        queuePosition: 0,
        activeAnalysis: 0,
        analysisCapacity: 1,
        progressPct: 8,
        message: '正在送出伺服器重新比對請求...',
        startedAtMs,
      });

      const waitAbortable = (ms: number) =>
        new Promise<void>((resolve) => {
          if (controller.signal.aborted) {
            resolve();
            return;
          }
          const id = window.setTimeout(() => {
            controller.signal.removeEventListener('abort', onAbort);
            resolve();
          }, ms);
          const onAbort = () => {
            window.clearTimeout(id);
            resolve();
          };
          controller.signal.addEventListener('abort', onAbort, { once: true });
        });

      const extractErrorDetail = async (resp: Response): Promise<string> => {
        let detail = `HTTP ${resp.status}`;
        try {
          const errJson = await resp.json();
          if (typeof errJson?.detail === 'string') {
            detail = errJson.detail;
          } else if (typeof errJson?.detail?.message === 'string') {
            detail = errJson.detail.message;
          }
        } catch {
          // keep HTTP status fallback
        }
        return detail;
      };

      try {
        const endpoint = resolveAssetUrl(
          apiBase,
          `/api/model-diff/${encodeURIComponent(effectiveDiffId)}/recompute`,
        );
        if (!endpoint) throw new Error('無效的 API 位址');
        const response = await fetch(endpoint, {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          signal: controller.signal,
          body: JSON.stringify({
            precision_mode: nextMode,
            decimal_places: nextDp,
            align_centroids: nextAlign,
            async_mode: true,
          }),
        });
        if (!response.ok) {
          throw new Error(await extractErrorDetail(response));
        }
        const data = await response.json();

        if (data?.async_job && data?.job_id) {
          const jobId = String(data.job_id);
          const pollUrl = resolveAssetUrl(
            apiBase,
            `/api/jobs/${encodeURIComponent(jobId)}`,
          );
          if (!pollUrl) throw new Error('無效的佇列輪詢位址');

          setRecomputeJob({
            jobId,
            status: data.status === 'processing' ? 'processing' : 'queued',
            queuePosition:
              typeof data.queue_position === 'number' ? data.queue_position : 0,
            activeAnalysis:
              typeof data.active_analysis === 'number' ? data.active_analysis : 0,
            analysisCapacity:
              typeof data.analysis_capacity === 'number' && data.analysis_capacity > 0
                ? data.analysis_capacity
                : 1,
            progressPct: 10,
            message:
              typeof data.message === 'string' && data.message
                ? data.message
                : '已排入伺服器 CAD 佇列，正在等待計算資源...',
            startedAtMs,
          });

          while (!controller.signal.aborted) {
            await waitAbortable(550);
            if (controller.signal.aborted) return;

            const pollResp = await fetch(pollUrl, {
              method: 'GET',
              credentials: 'same-origin',
              signal: controller.signal,
            });
            if (!pollResp.ok) {
              throw new Error(await extractErrorDetail(pollResp));
            }
            const jobData = await pollResp.json();
            const rawStatus = String(jobData?.status || 'processing');

            let computedPct = 15;
            if (typeof jobData?.progress_pct === 'number' && Number.isFinite(jobData.progress_pct)) {
              computedPct = Math.round(jobData.progress_pct);
            } else if (typeof jobData?.progress === 'number' && Number.isFinite(jobData.progress)) {
              computedPct = Math.round(jobData.progress * 100);
            } else if (
              jobData?.progress &&
              typeof jobData.progress.total === 'number' &&
              jobData.progress.total > 0
            ) {
              computedPct = Math.round(
                (Number(jobData.progress.current || 0) / jobData.progress.total) * 100,
              );
            }
            computedPct =
              rawStatus === 'completed'
                ? 100
                : Math.max(8, Math.min(99, computedPct));

            const qPos =
              typeof jobData?.queue_position === 'number' ? jobData.queue_position : 0;
            const activeSlots = Number(
              jobData?.active_analysis ?? jobData?.active_workers ?? 0,
            );
            const capSlots = Math.max(
              1,
              Number(jobData?.analysis_capacity ?? jobData?.worker_limit ?? 1),
            );
            const stageMsg =
              typeof jobData?.message === 'string' && jobData.message
                ? jobData.message
                : rawStatus === 'queued'
                  ? '已排入伺服器 CAD 佇列，正在等待計算資源...'
                  : '正在伺服器執行 B-Rep 精密差異比對與網格建置...';

            setRecomputeJob({
              jobId,
              status:
                rawStatus === 'completed'
                  ? 'completed'
                  : rawStatus === 'error'
                    ? 'error'
                    : rawStatus === 'queued'
                      ? 'queued'
                      : 'processing',
              queuePosition: qPos,
              activeAnalysis: Number.isFinite(activeSlots) ? activeSlots : 0,
              analysisCapacity: Number.isFinite(capSlots) ? capSlots : 1,
              progressPct: computedPct,
              message: stageMsg,
              startedAtMs,
            });

            if (rawStatus === 'completed') {
              const resultPayload = jobData.recompute_result || jobData;
              applyRecomputePayload(resultPayload, nextMode, nextAlign, nextDp);
              return;
            }
            if (rawStatus === 'error') {
              throw new Error(
                String(jobData?.error || jobData?.message || '伺服器重新比對發生錯誤'),
              );
            }
          }
          return;
        }

        // Inline synchronous fallback payload
        applyRecomputePayload(data, nextMode, nextAlign, nextDp);
      } catch (err) {
        if (controller.signal.aborted) return;
        const msg = err instanceof Error ? err.message : String(err);
        setRecomputeError(`重新比對失敗：${msg}`);
      } finally {
        if (recomputeAbortRef.current === controller) {
          recomputeAbortRef.current = null;
          setRecomputing(false);
          setPendingTarget(null);
          setRecomputeJob(null);
        }
      }
    },
    [apiBase, effectiveDiffId, recomputing, applyRecomputePayload],
  );

  // Resolve STL & Report URLs safely (works for both relative & absolute URLs)
  const resolvedDiffUrls = useMemo<Partial<Record<StlLayerKey, string>>>(
    () => ({
      unchanged: resolveAssetUrl(apiBase, activeDiffUrls?.unchanged),
      added: resolveAssetUrl(apiBase, activeDiffUrls?.added),
      removed: resolveAssetUrl(apiBase, activeDiffUrls?.removed),
      old_full: resolveAssetUrl(apiBase, activeDiffUrls?.old_full),
      new_full: resolveAssetUrl(apiBase, activeDiffUrls?.new_full),
    }),
    [apiBase, activeDiffUrls],
  );

  const reportLinks = useMemo(() => {
    const query = `precision_mode=${encodeURIComponent(precisionMode)}&decimal_places=${decimalPlaces}&align_centroids=${alignCentroids ? 'true' : 'false'}`;
    if (effectiveDiffId) {
      const basePath = `/api/model-diff/${encodeURIComponent(effectiveDiffId)}/export`;
      return {
        xlsx: resolveAssetUrl(apiBase, `${basePath}/xlsx?${query}`),
        csv: resolveAssetUrl(apiBase, `${basePath}/csv?${query}`),
        json: resolveAssetUrl(apiBase, `${basePath}/json?${query}`),
      };
    }
    return {
      xlsx: resolveAssetUrl(apiBase, activeReports?.xlsx),
      csv: resolveAssetUrl(apiBase, activeReports?.csv),
      json: resolveAssetUrl(apiBase, activeReports?.json),
    };
  }, [apiBase, effectiveDiffId, activeReports, precisionMode, decimalPlaces, alignCentroids]);

  // Guard against model_diff_v2 legacy fallback where added/removed point to full mesh when count === 0
  const faceStats = activeStats?.face_stats;
  const hasAddedDiff = useMemo(() => {
    if (!resolvedDiffUrls.added) return false;
    if (faceStats) {
      if (faceStats.has_added_faces === false) return false;
      if (faceStats.added_face_count <= 0) return false;
    }
    return true;
  }, [resolvedDiffUrls.added, faceStats]);

  const hasRemovedDiff = useMemo(() => {
    if (!resolvedDiffUrls.removed) return false;
    if (faceStats) {
      if (faceStats.has_removed_faces === false) return false;
      if (faceStats.removed_face_count <= 0) return false;
    }
    return true;
  }, [resolvedDiffUrls.removed, faceStats]);

  // Load STL geometries into shared world-coordinate cache
  const stlState = useDiffStlGeometries(resolvedDiffUrls);

  // Compute authoritative world bounding box, center, and radius (never hardcoded!)
  const backendCenter = activeStats?.model_center;
  const backendRadius = activeStats?.model_radius;
  const { worldBox, modelCenter, modelRadius } = useMemo(() => {
    const box = new THREE.Box3();
    if (stlState.worldBox && !stlState.worldBox.isEmpty()) {
      box.union(stlState.worldBox);
    }
    for (const region of safeRegions) {
      if (isFiniteBbox6(region.bbox)) {
        box.expandByPoint(
          new THREE.Vector3(region.bbox[0], region.bbox[1], region.bbox[2]),
        );
        box.expandByPoint(
          new THREE.Vector3(region.bbox[3], region.bbox[4], region.bbox[5]),
        );
      }
    }

    let center: [number, number, number] = [0, 0, 0];
    let radius = 50;

    if (!box.isEmpty()) {
      const boxCenter = new THREE.Vector3();
      const sphere = new THREE.Sphere();
      box.getCenter(boxCenter);
      box.getBoundingSphere(sphere);
      center = [boxCenter.x, boxCenter.y, boxCenter.z];
      radius = Math.max(sphere.radius, 1);
    }

    if (isFiniteVec3(backendCenter)) {
      center = backendCenter;
    }
    if (
      typeof backendRadius === 'number' &&
      Number.isFinite(backendRadius) &&
      backendRadius > 1e-3
    ) {
      radius = backendRadius;
    }

    if (box.isEmpty()) {
      const half = Math.max(radius * 0.6, 10);
      box.set(
        new THREE.Vector3(center[0] - half, center[1] - half, center[2] - half),
        new THREE.Vector3(center[0] + half, center[1] + half, center[2] + half),
      );
    }

    return { worldBox: box, modelCenter: center, modelRadius: radius };
  }, [stlState.worldBox, safeRegions, backendCenter, backendRadius]);

  // Auto-fit once when real STL geometry finishes loading if backend bounds were not provided
  const hasBackendBounds =
    isFiniteVec3(backendCenter) &&
    typeof backendRadius === 'number' &&
    Number.isFinite(backendRadius) &&
    backendRadius > 1e-3;
  const autoFittedOnLoadRef = useRef(false);
  useEffect(() => {
    if (stlState.worldBox && !autoFittedOnLoadRef.current && !hasBackendBounds) {
      autoFittedOnLoadRef.current = true;
      focusSeqRef.current += 1;
      setFocusCommand({
        seq: focusSeqRef.current,
        target: modelCenter,
        preset: 'iso',
        immediate: true,
      });
    }
  }, [stlState.worldBox, modelCenter, hasBackendBounds]);

  const selectedRegion = useMemo(
    () => safeRegions.find((r) => r.id === selectedRegionId) ?? null,
    [safeRegions, selectedRegionId],
  );

  const handleSelectRegion = useCallback(
    (region: DiffRegion) => {
      setSelectedRegionId(region.id);
      setRightTab('regions');
      if (regionFilter !== 'ALL' && regionFilter !== region.kind) {
        setRegionFilter('ALL');
      }
      const diag = isFiniteVec3(region.size)
        ? Math.hypot(region.size[0], region.size[1], region.size[2])
        : modelRadius * 0.2;
      focusSeqRef.current += 1;
      setFocusCommand({
        seq: focusSeqRef.current,
        target: region.center,
        radiusHint: Math.max(diag * 0.65, modelRadius * 0.14),
      });
    },
    [modelRadius, regionFilter],
  );

  // Scroll selected region card into view in the right panel
  useEffect(() => {
    if (!selectedRegionId || rightTab !== 'regions') return;
    const el = regionCardRefs.current.get(selectedRegionId);
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  }, [selectedRegionId, rightTab]);

  const handleResetView = useCallback(
    (preset: ViewPreset = 'iso') => {
      focusSeqRef.current += 1;
      setFocusCommand({
        seq: focusSeqRef.current,
        target: modelCenter,
        preset,
      });
    },
    [modelCenter],
  );

  // Computed KPI metrics
  const similarityPct =
    typeof faceStats?.unchanged_area_pct === 'number' &&
    Number.isFinite(faceStats.unchanged_area_pct)
      ? faceStats.unchanged_area_pct
      : null;

  const similarityColor =
    similarityPct === null
      ? COLORS.textSecondary
      : similarityPct >= 98
        ? COLORS.added
        : similarityPct >= 85
          ? COLORS.moved
          : COLORS.modified;

  const changedPartsCount = useMemo(
    () => safeParts.filter((p) => p.status !== 'UNCHANGED').length,
    [safeParts],
  );

  const regionCounts = useMemo(() => {
    let added = 0;
    let removed = 0;
    let modified = 0;
    for (const r of safeRegions) {
      if (r.kind === 'ADDED') added += 1;
      else if (r.kind === 'REMOVED') removed += 1;
      else if (r.kind === 'MODIFIED') modified += 1;
    }
    return { all: safeRegions.length, added, removed, modified };
  }, [safeRegions]);

  const filteredRegions = useMemo(() => {
    if (regionFilter === 'ALL') return safeRegions;
    return safeRegions.filter((r) => r.kind === regionFilter);
  }, [safeRegions, regionFilter]);

  const filteredParts = useMemo(() => {
    if (partFilter === 'CHANGED') {
      return safeParts.filter((p) => p.status !== 'UNCHANGED');
    }
    return safeParts;
  }, [safeParts, partFilter]);

  // Annotated Old vs New trees
  const { oldTree, newTree } = useMemo(
    () => annotateTreePair(activeTreeOld, activeTreeNew),
    [activeTreeOld, activeTreeNew],
  );
  const oldTreeCounts = useMemo(() => countTreeStats(oldTree), [oldTree]);
  const newTreeCounts = useMemo(() => countTreeStats(newTree), [newTree]);

  // Exact wiper world coordinate readout in mm
  const wiperCoordMm = useMemo(() => {
    const minVal = worldBox.min[wiperAxis];
    const maxVal = worldBox.max[wiperAxis];
    const span = Math.max(maxVal - minVal, 1e-3);
    const pad = span * 0.015;
    return minVal - pad + ((span + pad * 2) * wiperPct) / 100;
  }, [worldBox, wiperAxis, wiperPct]);

  const activeModeInfo =
    DISPLAY_MODES.find((m) => m.id === displayMode) ?? DISPLAY_MODES[0];

  const isDiffOnlyEmpty =
    displayMode === 'diff_only' &&
    !stlState.loading &&
    (!showAdded || !hasAddedDiff || !stlState.geometries.added) &&
    (!showRemoved || !hasRemovedDiff || !stlState.geometries.removed);

  const commonSceneProps = {
    geometries: stlState.geometries,
    hasAddedDiff,
    hasRemovedDiff,
    showUnchanged,
    showAdded,
    showRemoved,
    showPins,
    unchangedOpacity,
    wiperAxis,
    wiperPct,
    worldBox,
    modelCenter,
    modelRadius,
    diffRegions: safeRegions,
    selectedRegion,
    decimalPlaces,
    onSelectRegion: handleSelectRegion,
    focusCommand,
    syncBusRef,
    sharedPoseRef,
  };

  // Shared button style helpers (solid CAD styling, zero gradients)
  const exportBtnStyle = (
    primary: boolean,
    disabled: boolean,
  ): CSSProperties => ({
    display: 'inline-flex',
    alignItems: 'center',
    gap: 5,
    height: 30,
    padding: '0 10px',
    borderRadius: 4,
    border: primary
      ? `1px solid ${disabled ? COLORS.border : COLORS.primary}`
      : `1px solid ${COLORS.borderStrong}`,
    background: disabled
      ? '#1a1a1a'
      : primary
        ? COLORS.primary
        : COLORS.border,
    color: disabled ? COLORS.textMuted : '#ffffff',
    fontSize: 12,
    fontWeight: 600,
    textDecoration: 'none',
    cursor: disabled ? 'not-allowed' : 'pointer',
    opacity: disabled ? 0.55 : 1,
    whiteSpace: 'nowrap',
  });

  return (
    <div
      style={{
        display: 'flex',
        flexDirection: 'column',
        width: '100%',
        height: '100%',
        background: COLORS.bgCanvas,
        color: COLORS.textPrimary,
        overflow: 'hidden',
        fontFamily:
          '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif',
      }}
    >
      {/* =================================================================== */}
      {/* TOP HEADER                                                          */}
      {/* =================================================================== */}
      <header
        style={{
          height: 54,
          flexShrink: 0,
          background: COLORS.bgHeader,
          borderBottom: `1px solid ${COLORS.border}`,
          padding: '0 14px',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 12,
          minWidth: 0,
        }}
      >
        {/* Left: Forcecon FC Logo + Workbench Title + Filename Badge */}
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 10,
            minWidth: 0,
          }}
        >
          <button
            type="button"
            onClick={onBackHome}
            title="返回 DrawBridge 首頁"
            style={{
              padding: 0,
              border: 'none',
              background: 'transparent',
              display: 'inline-flex',
              alignItems: 'center',
              cursor: 'pointer',
              flexShrink: 0,
            }}
          >
            <ForceconMark size="sm" />
          </button>

          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              minWidth: 0,
            }}
          >
            <span
              style={{
                fontSize: 15,
                fontWeight: 600,
                color: COLORS.textPrimary,
                whiteSpace: 'nowrap',
              }}
            >
              新舊版本 3D 智慧比對工作台
            </span>

            {filename && (
              <span
                title={filename}
                style={{
                  maxWidth: 260,
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                  padding: '3px 8px',
                  borderRadius: 4,
                  background: COLORS.bgPanel,
                  border: `1px solid ${COLORS.border}`,
                  color: COLORS.textSecondary,
                  fontSize: 12,
                  fontFamily:
                    'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
                }}
              >
                {filename}
              </span>
            )}
          </div>
        </div>

        {/* Center: Quick KPI Chips */}
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 8,
            flexShrink: 0,
          }}
        >
          <div
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
              padding: '4px 9px',
              borderRadius: 4,
              background: COLORS.bgPanel,
              border: `1px solid ${COLORS.border}`,
              fontSize: 12,
              fontVariantNumeric: 'tabular-nums',
            }}
          >
            <CheckCircle size={13} color={similarityColor} />
            <span style={{ color: COLORS.textSecondary }}>面相似度</span>
            <strong style={{ color: similarityColor }}>
              {similarityPct !== null ? `${similarityPct.toFixed(2)}%` : '--'}
            </strong>
          </div>

          <div
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
              padding: '4px 9px',
              borderRadius: 4,
              background: COLORS.bgPanel,
              border: `1px solid ${COLORS.border}`,
              fontSize: 12,
              fontVariantNumeric: 'tabular-nums',
            }}
          >
            <MapPin
              size={13}
              color={safeRegions.length > 0 ? COLORS.modified : COLORS.added}
            />
            <span style={{ color: COLORS.textSecondary }}>差異熱區</span>
            <strong
              style={{
                color:
                  safeRegions.length > 0 ? COLORS.modified : COLORS.added,
              }}
            >
              {safeRegions.length} 處
            </strong>
          </div>

          <div
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
              padding: '4px 9px',
              borderRadius: 4,
              background: COLORS.bgPanel,
              border: `1px solid ${COLORS.border}`,
              fontSize: 12,
              fontVariantNumeric: 'tabular-nums',
            }}
          >
            <Box
              size={13}
              color={changedPartsCount > 0 ? COLORS.moved : COLORS.added}
            />
            <span style={{ color: COLORS.textSecondary }}>零件變更</span>
            <strong
              style={{
                color: changedPartsCount > 0 ? COLORS.moved : COLORS.added,
              }}
            >
              {changedPartsCount} 項
            </strong>
          </div>
        </div>

        {/* Right: Report Exports + Back Home */}
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 6,
            flexShrink: 0,
          }}
        >
          {reportLinks.xlsx ? (
            <a
              href={reportLinks.xlsx}
              download
              style={exportBtnStyle(true, false)}
              title="下載 Excel 工程變更比對報表 (.xlsx)"
            >
              <FileSpreadsheet size={14} />
              <span>匯出 Excel 報表 (.xlsx)</span>
            </a>
          ) : (
            <button
              type="button"
              disabled
              style={exportBtnStyle(true, true)}
              title="尚無可下載之 Excel 報表"
            >
              <FileSpreadsheet size={14} />
              <span>匯出 Excel 報表 (.xlsx)</span>
            </button>
          )}

          {reportLinks.csv ? (
            <a
              href={reportLinks.csv}
              download
              style={exportBtnStyle(false, false)}
              title="下載 CSV 報表"
            >
              <Download size={13} />
              <span>CSV</span>
            </a>
          ) : (
            <button
              type="button"
              disabled
              style={exportBtnStyle(false, true)}
              title="尚無可下載之 CSV 報表"
            >
              <Download size={13} />
              <span>CSV</span>
            </button>
          )}

          {reportLinks.json ? (
            <a
              href={reportLinks.json}
              download
              style={exportBtnStyle(false, false)}
              title="下載結構化 JSON 報表"
            >
              <FileText size={13} />
              <span>JSON</span>
            </a>
          ) : (
            <button
              type="button"
              disabled
              style={exportBtnStyle(false, true)}
              title="尚無可下載之 JSON 報表"
            >
              <FileText size={13} />
              <span>JSON</span>
            </button>
          )}

          <div
            style={{
              width: 1,
              height: 20,
              background: COLORS.border,
              margin: '0 2px',
            }}
          />

          <button
            type="button"
            onClick={onBackHome}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 5,
              height: 30,
              padding: '0 10px',
              borderRadius: 4,
              border: `1px solid ${COLORS.borderStrong}`,
              background: COLORS.border,
              color: COLORS.textPrimary,
              fontSize: 12,
              fontWeight: 600,
              cursor: 'pointer',
              whiteSpace: 'nowrap',
            }}
          >
            <Home size={13} />
            <span>返回首頁</span>
          </button>
        </div>
      </header>

      {/* =================================================================== */}
      {/* PRECISION / DECIMAL / ALIGNMENT TOOLBAR + COMPARISON BASIS BANNER   */}
      {/* =================================================================== */}
      <div
        style={{
          flexShrink: 0,
          background: COLORS.bgPanel,
          borderBottom: `1px solid ${COLORS.border}`,
          padding: '8px 14px',
          display: 'flex',
          flexDirection: 'column',
          gap: 7,
        }}
      >
        {/* Controls Row */}
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            flexWrap: 'wrap',
            gap: 10,
          }}
        >
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              flexWrap: 'wrap',
              gap: 12,
            }}
          >
            {/* Precision Mode Segmented Control */}
            <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <span
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 4,
                  fontSize: 11,
                  fontWeight: 700,
                  color: COLORS.textSecondary,
                  whiteSpace: 'nowrap',
                }}
              >
                <Ruler size={12} color={COLORS.primary} />
                <span>比對精度模式</span>
              </span>
              <div
                style={{
                  display: 'inline-flex',
                  padding: 2,
                  borderRadius: 4,
                  background: COLORS.bgCanvas,
                  border: `1px solid ${COLORS.border}`,
                  gap: 2,
                }}
              >
                {(
                  [
                    ['precision', '精密 0.005 mm'],
                    ['standard', '標準 0.05 mm'],
                  ] as const
                ).map(([modeId, label]) => {
                  const isPending =
                    pendingTarget !== null &&
                    pendingTarget.mode === modeId &&
                    modeId !== precisionMode;
                  const active = pendingTarget
                    ? pendingTarget.mode === modeId
                    : precisionMode === modeId;
                  return (
                    <button
                      key={modeId}
                      type="button"
                      disabled={recomputing}
                      title="切換比對精度門檻（需由伺服器重新計算 B-Rep 差異與網格）"
                      onClick={() => {
                        if (modeId !== precisionMode) {
                          void handleRecompute(modeId, alignCentroids, decimalPlaces);
                        }
                      }}
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 5,
                        height: 24,
                        padding: '0 9px',
                        borderRadius: 3,
                        border: 'none',
                        background: active ? COLORS.primary : 'transparent',
                        color: active ? '#ffffff' : COLORS.textSecondary,
                        fontSize: 11,
                        fontWeight: 600,
                        fontVariantNumeric: 'tabular-nums',
                        cursor: recomputing ? 'wait' : 'pointer',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {isPending && <Loader2 size={11} color="#ffffff" className="animate-spin" />}
                      <span>{label}</span>
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Decimal Places Segmented Control */}
            <div
              style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}
              title="即時切換顯示小數位（前端即時更新，不需重算）"
            >
              <span
                style={{
                  fontSize: 11,
                  fontWeight: 700,
                  color: COLORS.textSecondary,
                  whiteSpace: 'nowrap',
                }}
              >
                小數位數
              </span>
              <div
                style={{
                  display: 'inline-flex',
                  padding: 2,
                  borderRadius: 4,
                  background: COLORS.bgCanvas,
                  border: `1px solid ${COLORS.border}`,
                  gap: 2,
                }}
              >
                {(
                  [
                    [3, '3 位 (0.001 mm)'],
                    [4, '4 位 (0.0001 mm)'],
                  ] as const
                ).map(([dpVal, label]) => {
                  const active = decimalPlaces === dpVal;
                  return (
                    <button
                      key={dpVal}
                      type="button"
                      title="即時切換顯示小數位（前端即時更新，不需重算）"
                      onClick={() => setDecimalPlaces(dpVal)}
                      style={{
                        height: 24,
                        padding: '0 9px',
                        borderRadius: 3,
                        border: 'none',
                        background: active ? COLORS.primary : 'transparent',
                        color: active ? '#ffffff' : COLORS.textSecondary,
                        fontSize: 11,
                        fontWeight: 600,
                        fontVariantNumeric: 'tabular-nums',
                        cursor: 'pointer',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {label}
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Coordinate Alignment Segmented Control */}
            <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <span
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 4,
                  fontSize: 11,
                  fontWeight: 700,
                  color: COLORS.textSecondary,
                  whiteSpace: 'nowrap',
                }}
              >
                <Compass size={12} color={COLORS.moved} />
                <span>座標對齊</span>
              </span>
              <div
                style={{
                  display: 'inline-flex',
                  padding: 2,
                  borderRadius: 4,
                  background: COLORS.bgCanvas,
                  border: `1px solid ${COLORS.border}`,
                  gap: 2,
                }}
              >
                {(
                  [
                    [false, '世界座標基準'],
                    [true, '忽略整體平移（自動對齊質心）'],
                  ] as const
                ).map(([alignVal, label]) => {
                  const isPending =
                    pendingTarget !== null &&
                    pendingTarget.align === alignVal &&
                    alignVal !== alignCentroids;
                  const active = pendingTarget
                    ? pendingTarget.align === alignVal
                    : alignCentroids === alignVal;
                  return (
                    <button
                      key={String(alignVal)}
                      type="button"
                      disabled={recomputing}
                      title="切換座標對齊基準（需由伺服器重新計算 B-Rep 差異與網格）"
                      onClick={() => {
                        if (alignVal !== alignCentroids) {
                          void handleRecompute(precisionMode, alignVal, decimalPlaces);
                        }
                      }}
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 5,
                        height: 24,
                        padding: '0 9px',
                        borderRadius: 3,
                        border: 'none',
                        background: active ? COLORS.primary : 'transparent',
                        color: active ? '#ffffff' : COLORS.textSecondary,
                        fontSize: 11,
                        fontWeight: 600,
                        cursor: recomputing ? 'wait' : 'pointer',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {isPending && <Loader2 size={11} color="#ffffff" className="animate-spin" />}
                      <span>{label}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          </div>

          {/* Right Status / Toggle Basis Disclosure */}
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
            {recomputing && (
              <span
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 5,
                  padding: '3px 8px',
                  borderRadius: 4,
                  background: COLORS.bgHeader,
                  border: `1px solid ${COLORS.primary}`,
                  color: '#93c5fd',
                  fontSize: 11,
                  fontWeight: 600,
                  fontVariantNumeric: 'tabular-nums',
                }}
              >
                <Loader2 size={12} color={COLORS.primary} className="animate-spin" />
                <span>
                  {recomputeJob?.status === 'queued' && recomputeJob.queuePosition > 0
                    ? `佇列排隊第 ${recomputeJob.queuePosition} 位`
                    : `伺服器重算中 ${recomputeJob?.progressPct ?? 8}%`}
                </span>
              </span>
            )}

            {recomputeError && (
              <span
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 5,
                  padding: '3px 8px',
                  borderRadius: 4,
                  background: COLORS.removedBg,
                  border: `1px solid ${COLORS.removedBorder}`,
                  color: '#fca5a5',
                  fontSize: 11,
                }}
              >
                <AlertTriangle size={12} color={COLORS.removed} />
                <span>{recomputeError}</span>
              </span>
            )}

            {activeDurationMs !== null && (
              <span
                style={{
                  fontSize: 11,
                  color: COLORS.textMuted,
                  fontVariantNumeric: 'tabular-nums',
                  whiteSpace: 'nowrap',
                }}
              >
                比對耗時 {(activeDurationMs / 1000).toFixed(2)} s
              </span>
            )}

            <button
              type="button"
              onClick={() => setShowBasisBar((v) => !v)}
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 5,
                height: 26,
                padding: '0 8px',
                borderRadius: 4,
                border: `1px solid ${COLORS.borderStrong}`,
                background: COLORS.bgHeader,
                color: COLORS.textSecondary,
                fontSize: 11,
                fontWeight: 600,
                cursor: 'pointer',
                whiteSpace: 'nowrap',
              }}
            >
              <ShieldCheck size={12} color={COLORS.added} />
              <span>比對依據與精度基準</span>
              {showBasisBar ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
            </button>
          </div>
        </div>

        {/* Comparison Basis Disclosure Bar */}
        {showBasisBar && (
          <div
            style={{
              padding: '7px 10px',
              borderRadius: 4,
              background: COLORS.bgHeader,
              border: `1px solid ${COLORS.border}`,
              display: 'flex',
              flexDirection: 'column',
              gap: 5,
            }}
          >
            <div
              style={{
                display: 'flex',
                alignItems: 'center',
                flexWrap: 'wrap',
                gap: 8,
                fontSize: 11,
                fontVariantNumeric: 'tabular-nums',
              }}
            >
              <span
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 4,
                  padding: '2px 7px',
                  borderRadius: 3,
                  background: '#1e293b',
                  border: `1px solid ${COLORS.primary}`,
                  color: '#93c5fd',
                  fontWeight: 700,
                }}
              >
                <ShieldCheck size={11} />
                <span>{effectiveBasis.precision_label}</span>
              </span>

              <span
                style={{
                  padding: '2px 7px',
                  borderRadius: 3,
                  background: COLORS.bgPanel,
                  border: `1px solid ${COLORS.border}`,
                  color: COLORS.textPrimary,
                  fontFamily:
                    'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
                }}
              >
                質心 {formatPlain(effectiveBasis.thresholds_mm.face_centroid_mm, decimalPlaces)} mm
                {' | '}孔徑半徑 {formatPlain(effectiveBasis.thresholds_mm.cylinder_radius_mm, decimalPlaces)} mm
                {' | '}平面偏移 {formatPlain(effectiveBasis.thresholds_mm.plane_offset_mm, decimalPlaces)} mm
                {' | '}零件位移 {formatPlain(effectiveBasis.thresholds_mm.part_displacement_mm, decimalPlaces)} mm
              </span>

              <span
                style={{
                  padding: '2px 7px',
                  borderRadius: 3,
                  background: COLORS.bgPanel,
                  border: `1px solid ${effectiveBasis.coordinate_frame === 'CENTROID_ALIGNED' ? COLORS.movedBorder : COLORS.border}`,
                  color:
                    effectiveBasis.coordinate_frame === 'CENTROID_ALIGNED'
                      ? COLORS.moved
                      : COLORS.textSecondary,
                  fontWeight: 600,
                }}
              >
                座標基準：
                {effectiveBasis.coordinate_frame === 'CENTROID_ALIGNED'
                  ? `自動質心對齊 Δ=(${formatPlain(effectiveBasis.alignment_translation_mm[0], decimalPlaces, true)}, ${formatPlain(effectiveBasis.alignment_translation_mm[1], decimalPlaces, true)}, ${formatPlain(effectiveBasis.alignment_translation_mm[2], decimalPlaces, true)}) mm`
                  : '世界座標原點基準 (WORLD_ORIGIN)'}
              </span>
            </div>

            <div
              style={{
                display: 'flex',
                alignItems: 'flex-start',
                gap: 6,
                fontSize: 11,
                color: COLORS.textSecondary,
                lineHeight: 1.45,
              }}
            >
              <Info size={12} color={COLORS.textMuted} style={{ marginTop: 2, flexShrink: 0 }} />
              <span>{effectiveBasis.criteria_summary_zh}</span>
            </div>
          </div>
        )}
      </div>

      {/* =================================================================== */}
      {/* MAIN 3-COLUMN ENGINEERING WORKSPACE                                 */}
      {/* =================================================================== */}
      <div
        style={{
          flex: 1,
          display: 'flex',
          minHeight: 0,
          overflow: 'hidden',
        }}
      >
        {/* ----------------------------------------------------------------- */}
        {/* LEFT CONTROL PANEL (260px)                                        */}
        {/* ----------------------------------------------------------------- */}
        <aside
          style={{
            width: 260,
            flexShrink: 0,
            background: COLORS.bgPanel,
            borderRight: `1px solid ${COLORS.border}`,
            display: 'flex',
            flexDirection: 'column',
            overflowY: 'auto',
            padding: 12,
            gap: 14,
          }}
        >
          {/* Display Mode Selector */}
          <section>
            <div
              style={{
                fontSize: 11,
                fontWeight: 700,
                color: COLORS.textMuted,
                letterSpacing: 0.8,
                textTransform: 'uppercase',
                marginBottom: 8,
              }}
            >
              顯示模式 (Display Mode)
            </div>

            <div
              style={{
                display: 'grid',
                gridTemplateColumns: '1fr 1fr',
                gap: 6,
              }}
            >
              {DISPLAY_MODES.map((mode) => {
                const active = displayMode === mode.id;
                const IconComp =
                  mode.id === 'smart'
                    ? Layers
                    : mode.id === 'split'
                      ? Columns2
                      : mode.id === 'wiper'
                        ? SlidersHorizontal
                        : GitCompare;
                return (
                  <button
                    key={mode.id}
                    type="button"
                    onClick={() => setDisplayMode(mode.id)}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      gap: 5,
                      height: 34,
                      padding: '0 8px',
                      borderRadius: 4,
                      border: `1px solid ${active ? COLORS.primary : COLORS.border}`,
                      background: active ? COLORS.primary : COLORS.bgCard,
                      color: active ? '#ffffff' : COLORS.textSecondary,
                      fontSize: 12,
                      fontWeight: 600,
                      cursor: 'pointer',
                    }}
                  >
                    <IconComp size={13} />
                    <span>{mode.label}</span>
                  </button>
                );
              })}
            </div>

            <div
              style={{
                marginTop: 8,
                padding: '7px 9px',
                borderRadius: 4,
                background: COLORS.bgCard,
                border: `1px solid ${COLORS.border}`,
                fontSize: 11,
                color: COLORS.textSecondary,
                lineHeight: 1.45,
              }}
            >
              {activeModeInfo.hint}
            </div>
          </section>

          {/* Wiper Axis & Position Controls (only in wiper mode) */}
          {displayMode === 'wiper' && (
            <section
              style={{
                padding: 10,
                borderRadius: 6,
                background: COLORS.bgCard,
                border: `1px solid ${COLORS.border}`,
              }}
            >
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  marginBottom: 8,
                }}
              >
                <span
                  style={{
                    fontSize: 11,
                    fontWeight: 700,
                    color: COLORS.moved,
                    letterSpacing: 0.5,
                  }}
                >
                  剖切平面設定
                </span>
                <span
                  style={{
                    fontSize: 11,
                    color: COLORS.textSecondary,
                    fontVariantNumeric: 'tabular-nums',
                  }}
                >
                  {wiperAxis.toUpperCase()} = {formatNumber(wiperCoordMm, decimalPlaces)} mm
                </span>
              </div>

              <div style={{ display: 'flex', gap: 5, marginBottom: 10 }}>
                {(['x', 'y', 'z'] as const).map((axis) => {
                  const active = wiperAxis === axis;
                  return (
                    <button
                      key={axis}
                      type="button"
                      onClick={() => setWiperAxis(axis)}
                      style={{
                        flex: 1,
                        height: 26,
                        borderRadius: 4,
                        border: `1px solid ${active ? COLORS.primary : COLORS.borderStrong}`,
                        background: active ? COLORS.primary : COLORS.bgPanel,
                        color: active ? '#ffffff' : COLORS.textSecondary,
                        fontSize: 12,
                        fontWeight: 700,
                        cursor: 'pointer',
                      }}
                    >
                      {axis.toUpperCase()} 軸
                    </button>
                  );
                })}
              </div>

              <input
                type="range"
                min={0}
                max={100}
                step={0.5}
                value={wiperPct}
                onChange={(e) => setWiperPct(Number(e.target.value))}
                style={{
                  width: '100%',
                  accentColor: COLORS.primary,
                  cursor: 'pointer',
                }}
              />
              <div
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  fontSize: 11,
                  color: COLORS.textMuted,
                  marginTop: 3,
                }}
              >
                <span>0% (全顯示新版)</span>
                <span style={{ color: COLORS.textPrimary, fontWeight: 600 }}>
                  {wiperPct.toFixed(0)}%
                </span>
                <span>100% (全顯示舊版)</span>
              </div>
            </section>
          )}

          {/* Layer Visibility & Opacity Controls */}
          <section>
            <div
              style={{
                fontSize: 11,
                fontWeight: 700,
                color: COLORS.textMuted,
                letterSpacing: 0.8,
                textTransform: 'uppercase',
                marginBottom: 8,
              }}
            >
              圖層控制 (Layers)
            </div>

            <div
              style={{
                display: 'flex',
                flexDirection: 'column',
                gap: 6,
              }}
            >
              {/* Unchanged neutral base + opacity slider */}
              <div
                style={{
                  padding: '8px 9px',
                  borderRadius: 4,
                  background: COLORS.bgCard,
                  border: `1px solid ${COLORS.border}`,
                  opacity: displayMode === 'diff_only' ? 0.55 : 1,
                }}
              >
                <button
                  type="button"
                  disabled={displayMode === 'diff_only'}
                  onClick={() => setShowUnchanged((v) => !v)}
                  style={{
                    width: '100%',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    background: 'transparent',
                    border: 'none',
                    padding: 0,
                    color: COLORS.textPrimary,
                    cursor:
                      displayMode === 'diff_only' ? 'not-allowed' : 'pointer',
                    fontSize: 12,
                  }}
                >
                  <span style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                    <span
                      style={{
                        width: 10,
                        height: 10,
                        borderRadius: 2,
                        background: COLORS.neutralMesh,
                        display: 'inline-block',
                      }}
                    />
                    <span>未變動本體</span>
                  </span>
                  <span
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      gap: 5,
                      color: COLORS.textSecondary,
                      fontSize: 11,
                    }}
                  >
                    {displayMode === 'diff_only' ? (
                      <span>已隱藏</span>
                    ) : showUnchanged ? (
                      <Eye size={14} color={COLORS.textPrimary} />
                    ) : (
                      <EyeOff size={14} color={COLORS.textMuted} />
                    )}
                  </span>
                </button>

                {displayMode === 'smart' && showUnchanged && (
                  <div style={{ marginTop: 8 }}>
                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        fontSize: 11,
                        color: COLORS.textMuted,
                        marginBottom: 3,
                      }}
                    >
                      <span>灰底透明度</span>
                      <span
                        style={{
                          color: COLORS.textSecondary,
                          fontVariantNumeric: 'tabular-nums',
                        }}
                      >
                        {Math.round(unchangedOpacity * 100)}%
                      </span>
                    </div>
                    <input
                      type="range"
                      min={0.15}
                      max={1}
                      step={0.01}
                      value={unchangedOpacity}
                      onChange={(e) =>
                        setUnchangedOpacity(Number(e.target.value))
                      }
                      style={{
                        width: '100%',
                        accentColor: COLORS.primary,
                        cursor: 'pointer',
                      }}
                    />
                  </div>
                )}
              </div>

              {/* Added / Modified green layer */}
              <button
                type="button"
                onClick={() => setShowAdded((v) => !v)}
                style={{
                  width: '100%',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  padding: '8px 9px',
                  borderRadius: 4,
                  background: COLORS.bgCard,
                  border: `1px solid ${showAdded && hasAddedDiff ? COLORS.addedBorder : COLORS.border}`,
                  color: COLORS.textPrimary,
                  cursor: 'pointer',
                  fontSize: 12,
                }}
              >
                <span style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                  <span
                    style={{
                      width: 10,
                      height: 10,
                      borderRadius: 2,
                      background: COLORS.added,
                      display: 'inline-block',
                    }}
                  />
                  <span>新增／修改特徵 (綠)</span>
                </span>
                <span
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                  }}
                >
                  {faceStats && (
                    <span
                      style={{
                        fontSize: 11,
                        color: COLORS.added,
                        fontVariantNumeric: 'tabular-nums',
                      }}
                    >
                      {faceStats.added_face_count}
                    </span>
                  )}
                  {showAdded ? (
                    <Eye size={14} color={COLORS.added} />
                  ) : (
                    <EyeOff size={14} color={COLORS.textMuted} />
                  )}
                </span>
              </button>

              {/* Removed red layer */}
              <button
                type="button"
                onClick={() => setShowRemoved((v) => !v)}
                style={{
                  width: '100%',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  padding: '8px 9px',
                  borderRadius: 4,
                  background: COLORS.bgCard,
                  border: `1px solid ${showRemoved && hasRemovedDiff ? COLORS.removedBorder : COLORS.border}`,
                  color: COLORS.textPrimary,
                  cursor: 'pointer',
                  fontSize: 12,
                }}
              >
                <span style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                  <span
                    style={{
                      width: 10,
                      height: 10,
                      borderRadius: 2,
                      background: COLORS.removed,
                      display: 'inline-block',
                    }}
                  />
                  <span>移除特徵 (紅)</span>
                </span>
                <span
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                  }}
                >
                  {faceStats && (
                    <span
                      style={{
                        fontSize: 11,
                        color: COLORS.removed,
                        fontVariantNumeric: 'tabular-nums',
                      }}
                    >
                      {faceStats.removed_face_count}
                    </span>
                  )}
                  {showRemoved ? (
                    <Eye size={14} color={COLORS.removed} />
                  ) : (
                    <EyeOff size={14} color={COLORS.textMuted} />
                  )}
                </span>
              </button>

              {/* 3D Callout Pins Toggle */}
              <label
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  padding: '8px 9px',
                  borderRadius: 4,
                  background: COLORS.bgCard,
                  border: `1px solid ${COLORS.border}`,
                  cursor: 'pointer',
                  fontSize: 12,
                  color: COLORS.textPrimary,
                }}
              >
                <span style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                  <input
                    type="checkbox"
                    checked={showPins}
                    onChange={(e) => setShowPins(e.target.checked)}
                    style={{
                      accentColor: COLORS.primary,
                      cursor: 'pointer',
                      margin: 0,
                    }}
                  />
                  <MapPin size={13} color={COLORS.modified} />
                  <span>顯示 3D 標記點</span>
                </span>
                <span
                  style={{
                    fontSize: 11,
                    color: COLORS.textSecondary,
                    fontVariantNumeric: 'tabular-nums',
                  }}
                >
                  {safeRegions.length}
                </span>
              </label>
            </div>
          </section>

          {/* Quantitative Delta Card */}
          <section>
            <div
              style={{
                fontSize: 11,
                fontWeight: 700,
                color: COLORS.textMuted,
                letterSpacing: 0.8,
                textTransform: 'uppercase',
                marginBottom: 8,
              }}
            >
              量化差異指標 (Delta)
            </div>

            <div
              style={{
                display: 'flex',
                flexDirection: 'column',
                gap: 8,
                padding: 10,
                borderRadius: 6,
                background: COLORS.bgCard,
                border: `1px solid ${COLORS.border}`,
              }}
            >
              {/* Face Similarity Bar */}
              <div>
                <div
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'baseline',
                    fontSize: 11,
                    marginBottom: 5,
                  }}
                >
                  <span style={{ color: COLORS.textSecondary }}>
                    面幾何一致率
                  </span>
                  <strong
                    style={{
                      color: similarityColor,
                      fontSize: 13,
                      fontVariantNumeric: 'tabular-nums',
                    }}
                  >
                    {similarityPct !== null
                      ? `${similarityPct.toFixed(2)}%`
                      : '--'}
                  </strong>
                </div>
                <div
                  style={{
                    width: '100%',
                    height: 5,
                    borderRadius: 2,
                    background: COLORS.border,
                    overflow: 'hidden',
                  }}
                >
                  <div
                    style={{
                      width: `${Math.max(0, Math.min(100, similarityPct ?? 0))}%`,
                      height: '100%',
                      background: similarityColor,
                    }}
                  />
                </div>
                {faceStats && (
                  <div
                    style={{
                      marginTop: 4,
                      fontSize: 10,
                      color: COLORS.textMuted,
                      fontVariantNumeric: 'tabular-nums',
                    }}
                  >
                    未變動 {faceStats.unchanged_face_count} 面 / 舊{' '}
                    {faceStats.total_old_faces} / 新 {faceStats.total_new_faces}
                  </div>
                )}
              </div>

              <div style={{ height: 1, background: COLORS.border }} />

              {/* Volume Delta */}
              <div>
                <div
                  style={{
                    fontSize: 11,
                    color: COLORS.textMuted,
                    marginBottom: 2,
                  }}
                >
                  體積變化 ΔV
                </div>
                <div
                  style={{
                    fontSize: 14,
                    fontWeight: 700,
                    color: getDeltaColor(activeStats?.diff?.volume),
                    fontVariantNumeric: 'tabular-nums',
                  }}
                >
                  {formatSigned(activeStats?.diff?.volume, decimalPlaces, 'mm³')}
                </div>
                {activeStats?.old && activeStats?.new && (
                  <div
                    style={{
                      fontSize: 10,
                      color: COLORS.textMuted,
                      marginTop: 2,
                      fontVariantNumeric: 'tabular-nums',
                    }}
                  >
                    舊 {formatNumber(activeStats.old.volume, decimalPlaces)} → 新{' '}
                    {formatNumber(activeStats.new.volume, decimalPlaces)}
                  </div>
                )}
              </div>

              <div style={{ height: 1, background: COLORS.border }} />

              {/* Area Delta */}
              <div>
                <div
                  style={{
                    fontSize: 11,
                    color: COLORS.textMuted,
                    marginBottom: 2,
                  }}
                >
                  表面積變化 ΔA
                </div>
                <div
                  style={{
                    fontSize: 14,
                    fontWeight: 700,
                    color: getDeltaColor(activeStats?.diff?.area),
                    fontVariantNumeric: 'tabular-nums',
                  }}
                >
                  {formatSigned(activeStats?.diff?.area, decimalPlaces, 'mm²')}
                </div>
                {activeStats?.old && activeStats?.new && (
                  <div
                    style={{
                      fontSize: 10,
                      color: COLORS.textMuted,
                      marginTop: 2,
                      fontVariantNumeric: 'tabular-nums',
                    }}
                  >
                    舊 {formatNumber(activeStats.old.area, decimalPlaces)} → 新{' '}
                    {formatNumber(activeStats.new.area, decimalPlaces)}
                  </div>
                )}
              </div>

              <div style={{ height: 1, background: COLORS.border }} />

              {/* Bounding Box Delta */}
              <div>
                <div
                  style={{
                    fontSize: 11,
                    color: COLORS.textMuted,
                    marginBottom: 6,
                  }}
                >
                  外包絡尺寸 ΔX / ΔY / ΔZ (mm)
                </div>
                <div
                  style={{
                    display: 'grid',
                    gridTemplateColumns: '22px 1fr auto',
                    rowGap: 4,
                    columnGap: 6,
                    fontSize: 11,
                    fontVariantNumeric: 'tabular-nums',
                  }}
                >
                  {(['X', 'Y', 'Z'] as const).map((axisLabel, idx) => {
                    const newVal = activeStats?.new?.bbox?.[idx];
                    const deltaVal = activeStats?.diff?.bbox?.[idx];
                    return (
                      <div key={axisLabel} style={{ display: 'contents' }}>
                        <span
                          style={{
                            color: COLORS.textMuted,
                            fontWeight: 700,
                          }}
                        >
                          {axisLabel}
                        </span>
                        <span style={{ color: COLORS.textPrimary }}>
                          {formatNumber(newVal, decimalPlaces)}
                        </span>
                        <span
                          style={{
                            color: getDeltaColor(deltaVal),
                            fontWeight: 600,
                          }}
                        >
                          ({formatSigned(deltaVal, decimalPlaces)})
                        </span>
                      </div>
                    );
                  })}
                </div>
              </div>
            </div>
          </section>
        </aside>

        {/* ----------------------------------------------------------------- */}
        {/* CENTER 3D VIEWPORT AREA                                           */}
        {/* ----------------------------------------------------------------- */}
        <main
          style={{
            flex: 1,
            position: 'relative',
            minWidth: 0,
            background: COLORS.bgCanvas,
            display: 'flex',
            overflow: 'hidden',
          }}
        >
          {/* Floating Top-Left View Camera Toolbar */}
          <div
            style={{
              position: 'absolute',
              top: 12,
              left: 12,
              zIndex: 30,
              display: 'flex',
              alignItems: 'center',
              gap: 6,
              flexWrap: 'wrap',
              pointerEvents: 'none',
            }}
          >
            <div
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 4,
                padding: 4,
                borderRadius: 6,
                background: COLORS.bgHeader,
                border: `1px solid ${COLORS.border}`,
                pointerEvents: 'auto',
              }}
            >
              <button
                type="button"
                onClick={() => handleResetView('iso')}
                title="重設為自動縮放等角視圖"
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 5,
                  height: 26,
                  padding: '0 8px',
                  borderRadius: 4,
                  border: `1px solid ${COLORS.borderStrong}`,
                  background: COLORS.border,
                  color: COLORS.textPrimary,
                  fontSize: 11,
                  fontWeight: 600,
                  cursor: 'pointer',
                }}
              >
                <RotateCcw size={12} />
                <span>重設視角</span>
              </button>

              {(
                [
                  ['iso', '等角'],
                  ['front', '前視'],
                  ['top', '俯視'],
                  ['right', '右視'],
                ] as const
              ).map(([preset, label]) => (
                <button
                  key={preset}
                  type="button"
                  onClick={() => handleResetView(preset)}
                  style={{
                    height: 26,
                    padding: '0 7px',
                    borderRadius: 4,
                    border: '1px solid transparent',
                    background: COLORS.bgPanel,
                    color: COLORS.textSecondary,
                    fontSize: 11,
                    fontWeight: 600,
                    cursor: 'pointer',
                  }}
                >
                  {label}
                </button>
              ))}
            </div>

            {selectedRegion && (
              <div
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 6,
                  height: 34,
                  padding: '0 9px',
                  borderRadius: 6,
                  background: COLORS.bgHeader,
                  border: `1px solid ${getRegionMeta(selectedRegion.kind).color}`,
                  fontSize: 12,
                  pointerEvents: 'auto',
                }}
              >
                <Crosshair
                  size={13}
                  color={getRegionMeta(selectedRegion.kind).color}
                />
                <span
                  style={{
                    fontWeight: 700,
                    color: getRegionMeta(selectedRegion.kind).color,
                  }}
                >
                  #{selectedRegion.index}
                </span>
                <span
                  style={{
                    maxWidth: 230,
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                    color: COLORS.textPrimary,
                  }}
                >
                  {formatRegionTextForDecimals(selectedRegion, decimalPlaces).title}
                </span>
                <button
                  type="button"
                  onClick={() => handleSelectRegion(selectedRegion)}
                  title="重新聚焦至此熱區"
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    width: 22,
                    height: 22,
                    borderRadius: 4,
                    border: `1px solid ${COLORS.borderStrong}`,
                    background: COLORS.bgPanel,
                    color: COLORS.textSecondary,
                    cursor: 'pointer',
                  }}
                >
                  <Focus size={12} />
                </button>
                <button
                  type="button"
                  onClick={() => setSelectedRegionId(null)}
                  title="取消選取"
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    width: 22,
                    height: 22,
                    borderRadius: 4,
                    border: 'none',
                    background: 'transparent',
                    color: COLORS.textMuted,
                    cursor: 'pointer',
                  }}
                >
                  <X size={13} />
                </button>
              </div>
            )}
          </div>

          {/* Floating Top-Right Status / Legend Pill */}
          <div
            style={{
              position: 'absolute',
              top: 12,
              right: 12,
              zIndex: 30,
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              pointerEvents: 'none',
            }}
          >
            {displayMode === 'split' && (
              <div
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 5,
                  height: 30,
                  padding: '0 9px',
                  borderRadius: 6,
                  background: COLORS.bgHeader,
                  border: `1px solid ${COLORS.primary}`,
                  color: '#93c5fd',
                  fontSize: 11,
                  fontWeight: 600,
                }}
              >
                <Link2 size={12} />
                <span>雙視窗視角聯動中</span>
              </div>
            )}

            {stlState.loading ? (
              <div
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 6,
                  height: 30,
                  padding: '0 10px',
                  borderRadius: 6,
                  background: COLORS.bgHeader,
                  border: `1px solid ${COLORS.border}`,
                  color: COLORS.textSecondary,
                  fontSize: 11,
                }}
              >
                <Loader2
                  size={13}
                  color={COLORS.primary}
                  className="animate-spin"
                />
                <span>
                  載入 3D 幾何 ({stlState.loadedCount}/{stlState.totalCount})
                </span>
              </div>
            ) : (
              <div
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 10,
                  height: 30,
                  padding: '0 10px',
                  borderRadius: 6,
                  background: COLORS.bgHeader,
                  border: `1px solid ${COLORS.border}`,
                  fontSize: 11,
                  color: COLORS.textSecondary,
                }}
              >
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                  <span
                    style={{
                      width: 8,
                      height: 8,
                      borderRadius: 2,
                      background: COLORS.neutralMesh,
                    }}
                  />
                  未變動
                </span>
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                  <span
                    style={{
                      width: 8,
                      height: 8,
                      borderRadius: 2,
                      background: COLORS.added,
                    }}
                  />
                  新增
                </span>
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                  <span
                    style={{
                      width: 8,
                      height: 8,
                      borderRadius: 2,
                      background: COLORS.removed,
                    }}
                  />
                  移除
                </span>
              </div>
            )}
          </div>

          {/* Prominent 3D Viewport Center Progress & Queue Overlay during Async Recompute */}
          {recomputing && (
            <div
              role="status"
              aria-live="polite"
              style={{
                position: 'absolute',
                inset: 0,
                zIndex: 45,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                background: 'rgba(10, 10, 10, 0.56)',
                backdropFilter: 'blur(2px)',
                padding: 16,
              }}
            >
              <div
                style={{
                  width: 430,
                  maxWidth: '100%',
                  background: 'rgba(17,17,17,0.88)',
                  border: '1px solid #2563eb',
                  borderRadius: 6,
                  padding: '18px 20px',
                  boxShadow: '0 18px 42px rgba(0, 0, 0, 0.65)',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 12,
                }}
              >
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 10,
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 9 }}>
                    <Loader2 size={18} color="#2563eb" className="animate-spin" />
                    <span
                      style={{
                        fontSize: 15,
                        fontWeight: 700,
                        color: COLORS.textPrimary,
                        letterSpacing: '0.01em',
                      }}
                    >
                      伺服器 CAD 佇列重新計算中
                    </span>
                  </div>
                  <span
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      gap: 5,
                      padding: '2px 8px',
                      borderRadius: 4,
                      background: '#262626',
                      border: `1px solid ${COLORS.borderStrong}`,
                      color: COLORS.textSecondary,
                      fontSize: 11,
                      fontWeight: 600,
                      fontVariantNumeric: 'tabular-nums',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    <Clock size={12} color={COLORS.textSecondary} />
                    <span>已耗時 {recomputeElapsedSec.toFixed(1)} s</span>
                  </span>
                </div>

                <div
                  style={{
                    fontSize: 12,
                    color: '#bfdbfe',
                    background: '#171717',
                    border: `1px solid ${COLORS.border}`,
                    borderRadius: 4,
                    padding: '6px 10px',
                    fontWeight: 600,
                  }}
                >
                  套用：
                  {(pendingTarget?.mode ?? precisionMode) === 'precision'
                    ? '精密 0.005 mm'
                    : '標準 0.05 mm'}
                  {' · '}
                  {(pendingTarget?.align ?? alignCentroids)
                    ? '忽略整體平移（自動對齊質心）'
                    : '世界座標基準'}
                </div>

                <div
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 7,
                    padding: '6px 10px',
                    borderRadius: 4,
                    fontSize: 12,
                    fontWeight: 700,
                    fontVariantNumeric: 'tabular-nums',
                    background:
                      recomputeJob?.status === 'queued' && recomputeJob.queuePosition > 0
                        ? '#262626'
                        : recomputeJob?.status === 'processing'
                          ? '#172554'
                          : '#262626',
                    border:
                      recomputeJob?.status === 'queued' && recomputeJob.queuePosition > 0
                        ? '1px solid #f59e0b'
                        : recomputeJob?.status === 'processing'
                          ? '1px solid #2563eb'
                          : `1px solid ${COLORS.borderStrong}`,
                    color:
                      recomputeJob?.status === 'queued' && recomputeJob.queuePosition > 0
                        ? '#fde68a'
                        : recomputeJob?.status === 'processing'
                          ? '#bfdbfe'
                          : COLORS.textPrimary,
                  }}
                >
                  <Server
                    size={14}
                    color={
                      recomputeJob?.status === 'queued' && recomputeJob.queuePosition > 0
                        ? '#f59e0b'
                        : '#60a5fa'
                    }
                  />
                  <span>
                    {recomputeJob?.status === 'queued' && recomputeJob.queuePosition > 0
                      ? `目前排隊順位：第 ${recomputeJob.queuePosition} 位`
                      : recomputeJob?.status === 'processing'
                        ? '伺服器正在運算（已取得運算通道）'
                        : '正在排入伺服器運算佇列...'}
                  </span>
                  {recomputeJob && recomputeJob.analysisCapacity > 0 && (
                    <span
                      style={{
                        marginLeft: 'auto',
                        fontSize: 11,
                        fontWeight: 600,
                        color: COLORS.textSecondary,
                      }}
                    >
                      通道 {Math.min(recomputeJob.analysisCapacity, Math.max(recomputeJob.status === 'processing' ? 1 : 0, recomputeJob.activeAnalysis))}/{recomputeJob.analysisCapacity}
                    </span>
                  )}
                </div>

                <div
                  style={{
                    display: 'flex',
                    flexDirection: 'column',
                    gap: 6,
                  }}
                >
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 8,
                      fontSize: 12,
                      color: COLORS.textSecondary,
                    }}
                  >
                    <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {recomputeJob?.message || '正在伺服器執行 B-Rep 精密差異比對與網格建置...'}
                    </span>
                    <span
                      style={{
                        color: '#93c5fd',
                        fontWeight: 700,
                        fontVariantNumeric: 'tabular-nums',
                        flexShrink: 0,
                      }}
                    >
                      {recomputeJob?.progressPct ?? 8}%
                    </span>
                  </div>
                  <div
                    role="progressbar"
                    aria-label="3D 差異重新計算進度"
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={recomputeJob?.progressPct ?? 8}
                    style={{
                      width: '100%',
                      height: 6,
                      borderRadius: 3,
                      background: '#262626',
                      overflow: 'hidden',
                    }}
                  >
                    <div
                      style={{
                        width: `${Math.max(5, Math.min(100, recomputeJob?.progressPct ?? 8))}%`,
                        height: '100%',
                        background: '#2563eb',
                        transition: 'width 260ms ease',
                      }}
                    />
                  </div>
                </div>
              </div>
            </div>
          )}

          {/* 3D Viewports: Single Canvas vs Split Dual-Synced Canvases */}
          {displayMode === 'split' ? (
            <div style={{ flex: 1, display: 'flex', minWidth: 0, height: '100%' }}>
              {/* Left Viewport: Old Model */}
              <div
                style={{
                  flex: 1,
                  position: 'relative',
                  minWidth: 0,
                  borderRight: `1px solid ${COLORS.border}`,
                }}
              >
                <div
                  style={{
                    position: 'absolute',
                    bottom: 12,
                    left: 12,
                    zIndex: 25,
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    padding: '4px 10px',
                    borderRadius: 4,
                    background: COLORS.bgHeader,
                    border: `1px solid ${COLORS.removedBorder}`,
                    fontSize: 12,
                    fontWeight: 600,
                    color: COLORS.textPrimary,
                    pointerEvents: 'none',
                  }}
                >
                  <span
                    style={{
                      width: 8,
                      height: 8,
                      borderRadius: 999,
                      background: COLORS.removed,
                    }}
                  />
                  <span>舊版模型 (Old) — 紅色標示移除曲面</span>
                </div>
                <Canvas
                  camera={{ fov: 42 }}
                  gl={{ antialias: true, localClippingEnabled: true }}
                  onCreated={({ gl }) => {
                    gl.localClippingEnabled = true;
                  }}
                  dpr={[1, 2]}
                >
                  <DiffSceneContent
                    {...commonSceneProps}
                    variant="split_old"
                    viewportId="split-old"
                  />
                </Canvas>
              </div>

              {/* Right Viewport: New Model */}
              <div
                style={{
                  flex: 1,
                  position: 'relative',
                  minWidth: 0,
                }}
              >
                <div
                  style={{
                    position: 'absolute',
                    bottom: 12,
                    left: 12,
                    zIndex: 25,
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    padding: '4px 10px',
                    borderRadius: 4,
                    background: COLORS.bgHeader,
                    border: `1px solid ${COLORS.addedBorder}`,
                    fontSize: 12,
                    fontWeight: 600,
                    color: COLORS.textPrimary,
                    pointerEvents: 'none',
                  }}
                >
                  <span
                    style={{
                      width: 8,
                      height: 8,
                      borderRadius: 999,
                      background: COLORS.added,
                    }}
                  />
                  <span>新版模型 (New) — 綠色標示新增曲面</span>
                </div>
                <Canvas
                  camera={{ fov: 42 }}
                  gl={{ antialias: true, localClippingEnabled: true }}
                  onCreated={({ gl }) => {
                    gl.localClippingEnabled = true;
                  }}
                  dpr={[1, 2]}
                >
                  <DiffSceneContent
                    {...commonSceneProps}
                    variant="split_new"
                    viewportId="split-new"
                  />
                </Canvas>
              </div>
            </div>
          ) : (
            <div style={{ flex: 1, position: 'relative', minWidth: 0 }}>
              <Canvas
                camera={{ fov: 42 }}
                gl={{ antialias: true, localClippingEnabled: true }}
                onCreated={({ gl }) => {
                  gl.localClippingEnabled = true;
                }}
                dpr={[1, 2]}
              >
                <DiffSceneContent
                  {...commonSceneProps}
                  variant={displayMode}
                  viewportId="main-viewport"
                />
              </Canvas>

              {/* Empty notice in diff_only mode when models are identical */}
              {isDiffOnlyEmpty && (
                <div
                  style={{
                    position: 'absolute',
                    inset: 0,
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    pointerEvents: 'none',
                    zIndex: 25,
                  }}
                >
                  <div
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      gap: 8,
                      padding: '10px 16px',
                      borderRadius: 6,
                      background: COLORS.bgHeader,
                      border: `1px solid ${COLORS.addedBorder}`,
                      color: COLORS.textPrimary,
                      fontSize: 13,
                    }}
                  >
                    <CheckCircle size={16} color={COLORS.added} />
                    <span>新舊版本幾何完全一致，目前沒有差異曲面可顯示</span>
                  </div>
                </div>
              )}

              {/* Bottom Wiper Floating HUD Bar */}
              {displayMode === 'wiper' && (
                <div
                  style={{
                    position: 'absolute',
                    bottom: 16,
                    left: '50%',
                    transform: 'translateX(-50%)',
                    zIndex: 30,
                    width: 'min(540px, calc(100% - 32px))',
                    padding: '10px 14px',
                    borderRadius: 6,
                    background: COLORS.bgHeader,
                    border: `1px solid ${COLORS.borderStrong}`,
                    display: 'flex',
                    flexDirection: 'column',
                    gap: 8,
                  }}
                >
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 10,
                    }}
                  >
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      <SlidersHorizontal size={13} color={COLORS.moved} />
                      <span style={{ fontSize: 12, fontWeight: 600 }}>
                        剖切滑桿對比
                      </span>
                      <div style={{ display: 'flex', gap: 4, marginLeft: 4 }}>
                        {(['x', 'y', 'z'] as const).map((axis) => (
                          <button
                            key={axis}
                            type="button"
                            onClick={() => setWiperAxis(axis)}
                            style={{
                              width: 26,
                              height: 22,
                              borderRadius: 3,
                              border: `1px solid ${wiperAxis === axis ? COLORS.primary : COLORS.borderStrong}`,
                              background:
                                wiperAxis === axis
                                  ? COLORS.primary
                                  : COLORS.bgPanel,
                              color:
                                wiperAxis === axis
                                  ? '#ffffff'
                                  : COLORS.textSecondary,
                              fontSize: 11,
                              fontWeight: 700,
                              cursor: 'pointer',
                            }}
                          >
                            {axis.toUpperCase()}
                          </button>
                        ))}
                      </div>
                    </div>

                    <div
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 8,
                        fontSize: 11,
                        fontVariantNumeric: 'tabular-nums',
                      }}
                    >
                      <span
                        style={{
                          display: 'inline-flex',
                          alignItems: 'center',
                          gap: 2,
                          color: COLORS.removed,
                          fontWeight: 600,
                        }}
                      >
                        <ChevronLeft size={12} />
                        舊版
                      </span>
                      <span style={{ color: COLORS.textSecondary }}>
                        {wiperAxis.toUpperCase()} ={' '}
                        {formatNumber(wiperCoordMm, decimalPlaces)} mm ({wiperPct.toFixed(0)}
                        %)
                      </span>
                      <span
                        style={{
                          display: 'inline-flex',
                          alignItems: 'center',
                          gap: 2,
                          color: COLORS.added,
                          fontWeight: 600,
                        }}
                      >
                        新版
                        <ChevronRight size={12} />
                      </span>
                    </div>
                  </div>

                  <input
                    type="range"
                    min={0}
                    max={100}
                    step={0.5}
                    value={wiperPct}
                    onChange={(e) => setWiperPct(Number(e.target.value))}
                    style={{
                      width: '100%',
                      accentColor: COLORS.primary,
                      cursor: 'pointer',
                    }}
                  />
                </div>
              )}
            </div>
          )}

          {/* Non-blocking STL Warning Toast if all STL fetches failed */}
          {!stlState.loading &&
            Object.keys(stlState.geometries).length === 0 &&
            stlState.failedKeys.length > 0 && (
              <div
                style={{
                  position: 'absolute',
                  bottom: 16,
                  left: 16,
                  zIndex: 30,
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 8,
                  padding: '8px 12px',
                  borderRadius: 6,
                  background: COLORS.bgHeader,
                  border: `1px solid ${COLORS.removedBorder}`,
                  color: '#fca5a5',
                  fontSize: 12,
                }}
              >
                <AlertTriangle size={14} color={COLORS.removed} />
                <span>部分 3D STL 幾何無法載入，請確認後端檔案服務狀態。</span>
              </div>
            )}
        </main>

        {/* ----------------------------------------------------------------- */}
        {/* RIGHT STRUCTURED DIFF PANEL (340px)                               */}
        {/* ----------------------------------------------------------------- */}
        <aside
          style={{
            width: 340,
            flexShrink: 0,
            background: COLORS.bgPanel,
            borderLeft: `1px solid ${COLORS.border}`,
            display: 'flex',
            flexDirection: 'column',
            minHeight: 0,
          }}
        >
          {/* 3-Tab Header */}
          <div
            style={{
              display: 'flex',
              background: COLORS.bgCanvas,
              borderBottom: `1px solid ${COLORS.border}`,
              flexShrink: 0,
            }}
          >
            {(
              [
                {
                  id: 'regions' as const,
                  label: `差異熱區 (${safeRegions.length})`,
                },
                {
                  id: 'parts' as const,
                  label: `零件變更 (${changedPartsCount})`,
                },
                {
                  id: 'tree' as const,
                  label: '模型樹對照',
                },
              ] as const
            ).map((tab) => {
              const active = rightTab === tab.id;
              return (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => setRightTab(tab.id)}
                  style={{
                    flex: 1,
                    height: 40,
                    background: 'transparent',
                    border: 'none',
                    borderBottom: active
                      ? `2px solid ${COLORS.primary}`
                      : '2px solid transparent',
                    color: active ? COLORS.textPrimary : COLORS.textMuted,
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: 'pointer',
                    whiteSpace: 'nowrap',
                    padding: '0 6px',
                  }}
                >
                  {tab.label}
                </button>
              );
            })}
          </div>

          {/* TAB 1: Diff Regions List (Default) */}
          {rightTab === 'regions' && (
            <div
              style={{
                flex: 1,
                display: 'flex',
                flexDirection: 'column',
                minHeight: 0,
              }}
            >
              {/* Filter Chips */}
              <div
                style={{
                  padding: '10px 12px',
                  borderBottom: `1px solid ${COLORS.border}`,
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  flexWrap: 'wrap',
                  flexShrink: 0,
                }}
              >
                {(
                  [
                    {
                      id: 'ALL' as const,
                      label: `全部 (${regionCounts.all})`,
                      accent: COLORS.primary,
                    },
                    {
                      id: 'ADDED' as const,
                      label: `新增 (${regionCounts.added})`,
                      accent: COLORS.added,
                    },
                    {
                      id: 'REMOVED' as const,
                      label: `移除 (${regionCounts.removed})`,
                      accent: COLORS.removed,
                    },
                    {
                      id: 'MODIFIED' as const,
                      label: `修改 (${regionCounts.modified})`,
                      accent: COLORS.modified,
                    },
                  ] as const
                ).map((chip) => {
                  const active = regionFilter === chip.id;
                  return (
                    <button
                      key={chip.id}
                      type="button"
                      onClick={() => setRegionFilter(chip.id)}
                      style={{
                        height: 24,
                        padding: '0 8px',
                        borderRadius: 4,
                        border: `1px solid ${active ? chip.accent : COLORS.border}`,
                        background: active ? chip.accent : COLORS.bgCard,
                        color: active
                          ? chip.id === 'ALL'
                            ? '#ffffff'
                            : '#0a0a0a'
                          : COLORS.textSecondary,
                        fontSize: 11,
                        fontWeight: 700,
                        cursor: 'pointer',
                      }}
                    >
                      {chip.label}
                    </button>
                  );
                })}
              </div>

              {/* Scrollable Region Cards */}
              <div
                style={{
                  flex: 1,
                  overflowY: 'auto',
                  padding: 10,
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 8,
                }}
              >
                {filteredRegions.length === 0 ? (
                  <div
                    style={{
                      padding: 20,
                      borderRadius: 6,
                      background: COLORS.bgCard,
                      border: `1px solid ${COLORS.border}`,
                      textAlign: 'center',
                      color: COLORS.textSecondary,
                      fontSize: 12,
                      lineHeight: 1.6,
                    }}
                  >
                    <CheckCircle
                      size={20}
                      color={COLORS.added}
                      style={{ margin: '0 auto 8px', display: 'block' }}
                    />
                    {safeRegions.length === 0
                      ? '未偵測到幾何差異熱區，新舊版本曲面高度一致。'
                      : '此篩選條件下無對應之差異熱區。'}
                  </div>
                ) : (
                  filteredRegions.map((region) => {
                    const meta = getRegionMeta(region.kind);
                    const sev = getSeverityMeta(region.severity);
                    const isSelected = region.id === selectedRegionId;
                    const formattedText = formatRegionTextForDecimals(
                      region,
                      decimalPlaces,
                    );
                    return (
                      <button
                        key={region.id}
                        ref={(el) => {
                          regionCardRefs.current.set(region.id, el);
                        }}
                        type="button"
                        onClick={() => handleSelectRegion(region)}
                        style={{
                          width: '100%',
                          textAlign: 'left',
                          padding: 10,
                          borderRadius: 6,
                          border: `1px solid ${isSelected ? meta.color : COLORS.border}`,
                          background: isSelected
                            ? COLORS.bgElevated
                            : COLORS.bgCard,
                          cursor: 'pointer',
                          display: 'flex',
                          flexDirection: 'column',
                          gap: 6,
                          boxShadow: isSelected
                            ? `inset 3px 0 0 ${meta.color}`
                            : 'none',
                        }}
                      >
                        {/* Top row: #index + kind + severity + Focus icon */}
                        <div
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                            gap: 6,
                          }}
                        >
                          <div
                            style={{
                              display: 'flex',
                              alignItems: 'center',
                              gap: 6,
                            }}
                          >
                            <span
                              style={{
                                minWidth: 26,
                                height: 20,
                                padding: '0 6px',
                                borderRadius: 4,
                                background: meta.color,
                                color: '#0a0a0a',
                                fontSize: 11,
                                fontWeight: 800,
                                fontVariantNumeric: 'tabular-nums',
                                display: 'inline-flex',
                                alignItems: 'center',
                                justifyContent: 'center',
                              }}
                            >
                              #{region.index}
                            </span>

                            <span
                              style={{
                                fontSize: 11,
                                fontWeight: 700,
                                padding: '1px 6px',
                                borderRadius: 3,
                                background: meta.bg,
                                border: `1px solid ${meta.border}`,
                                color: meta.color,
                              }}
                            >
                              {meta.label}
                            </span>

                            <span
                              style={{
                                fontSize: 10,
                                fontWeight: 700,
                                padding: '1px 5px',
                                borderRadius: 3,
                                background: sev.bg,
                                border: `1px solid ${sev.border}`,
                                color: sev.color,
                              }}
                            >
                              優先度:{sev.label}
                            </span>
                          </div>

                          <Focus
                            size={14}
                            color={isSelected ? meta.color : COLORS.textMuted}
                          />
                        </div>

                        {/* Title */}
                        <div
                          style={{
                            fontSize: 13,
                            fontWeight: 600,
                            color: COLORS.textPrimary,
                            lineHeight: 1.35,
                          }}
                        >
                          {formattedText.title}
                        </div>

                        {/* Description */}
                        <div
                          style={{
                            fontSize: 12,
                            color: COLORS.textSecondary,
                            lineHeight: 1.45,
                          }}
                        >
                          {formattedText.description}
                        </div>

                        {/* Coordinates & Area Delta Metadata */}
                        <div
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                            gap: 8,
                            paddingTop: 6,
                            borderTop: `1px solid ${COLORS.border}`,
                            fontSize: 11,
                            color: COLORS.textMuted,
                            fontVariantNumeric: 'tabular-nums',
                          }}
                        >
                          <span
                            style={{
                              fontFamily:
                                'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
                            }}
                          >
                            ({formatNumber(region.center[0], decimalPlaces)},{' '}
                            {formatNumber(region.center[1], decimalPlaces)},{' '}
                            {formatNumber(region.center[2], decimalPlaces)})
                          </span>

                          <span
                            style={{
                              display: 'inline-flex',
                              alignItems: 'center',
                              gap: 6,
                              flexShrink: 0,
                            }}
                          >
                            {region.added_area_mm2 > 0.0005 && (
                              <span
                                style={{ color: COLORS.added, fontWeight: 600 }}
                              >
                                +{formatNumber(region.added_area_mm2, decimalPlaces)} mm²
                              </span>
                            )}
                            {region.removed_area_mm2 > 0.0005 && (
                              <span
                                style={{
                                  color: COLORS.removed,
                                  fontWeight: 600,
                                }}
                              >
                                -{formatNumber(region.removed_area_mm2, decimalPlaces)} mm²
                              </span>
                            )}
                          </span>
                        </div>
                      </button>
                    );
                  })
                )}
              </div>
            </div>
          )}

          {/* TAB 2: Parts Diff List */}
          {rightTab === 'parts' && (
            <div
              style={{
                flex: 1,
                display: 'flex',
                flexDirection: 'column',
                minHeight: 0,
              }}
            >
              {/* Filter Bar */}
              <div
                style={{
                  padding: '10px 12px',
                  borderBottom: `1px solid ${COLORS.border}`,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 6,
                  flexShrink: 0,
                }}
              >
                <div style={{ display: 'flex', gap: 6 }}>
                  <button
                    type="button"
                    onClick={() => setPartFilter('ALL')}
                    style={{
                      height: 24,
                      padding: '0 8px',
                      borderRadius: 4,
                      border: `1px solid ${partFilter === 'ALL' ? COLORS.primary : COLORS.border}`,
                      background:
                        partFilter === 'ALL' ? COLORS.primary : COLORS.bgCard,
                      color:
                        partFilter === 'ALL' ? '#ffffff' : COLORS.textSecondary,
                      fontSize: 11,
                      fontWeight: 700,
                      cursor: 'pointer',
                    }}
                  >
                    全部 ({safeParts.length})
                  </button>
                  <button
                    type="button"
                    onClick={() => setPartFilter('CHANGED')}
                    style={{
                      height: 24,
                      padding: '0 8px',
                      borderRadius: 4,
                      border: `1px solid ${partFilter === 'CHANGED' ? COLORS.primary : COLORS.border}`,
                      background:
                        partFilter === 'CHANGED'
                          ? COLORS.primary
                          : COLORS.bgCard,
                      color:
                        partFilter === 'CHANGED'
                          ? '#ffffff'
                          : COLORS.textSecondary,
                      fontSize: 11,
                      fontWeight: 700,
                      cursor: 'pointer',
                    }}
                  >
                    僅看變更 ({changedPartsCount})
                  </button>
                </div>
              </div>

              {/* Scrollable Part Diff Cards */}
              <div
                style={{
                  flex: 1,
                  overflowY: 'auto',
                  padding: 10,
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 8,
                }}
              >
                {filteredParts.length === 0 ? (
                  <div
                    style={{
                      padding: 20,
                      borderRadius: 6,
                      background: COLORS.bgCard,
                      border: `1px solid ${COLORS.border}`,
                      textAlign: 'center',
                      color: COLORS.textSecondary,
                      fontSize: 12,
                    }}
                  >
                    {safeParts.length === 0
                      ? '目前無零件層級比對資料。'
                      : '所有零件皆未發生變更。'}
                  </div>
                ) : (
                  filteredParts.map((part, idx) => {
                    const meta = getPartStatusMeta(part.status);
                    const displayName = getPartDisplayName(part);
                    const canonicalKey = getPartCanonicalKey(part);
                    const shiftVec = getPartShiftVec(part);
                    const shiftThreshold = precisionMode === 'precision' ? 0.001 : 0.01;
                    const hasShift =
                      typeof part.shift_mm === 'number' &&
                      part.shift_mm > shiftThreshold;
                    const partSummary = formatPartSummaryForDecimals(part, decimalPlaces);
                    return (
                      <div
                        key={`${displayName}-${idx}`}
                        style={{
                          padding: 10,
                          borderRadius: 6,
                          background: COLORS.bgCard,
                          border: `1px solid ${part.status !== 'UNCHANGED' ? meta.border : COLORS.border}`,
                          display: 'flex',
                          flexDirection: 'column',
                          gap: 6,
                        }}
                      >
                        <div
                          style={{
                            display: 'flex',
                            alignItems: 'flex-start',
                            justifyContent: 'space-between',
                            gap: 8,
                          }}
                        >
                          <div style={{ minWidth: 0, flex: 1 }}>
                            <div
                              title={displayName}
                              style={{
                                fontSize: 13,
                                fontWeight: 600,
                                color: COLORS.textPrimary,
                                wordBreak: 'break-word',
                              }}
                            >
                              {displayName}
                            </div>
                            {canonicalKey && canonicalKey !== displayName && (
                              <div
                                style={{
                                  fontSize: 10,
                                  color: COLORS.textMuted,
                                  fontFamily:
                                    'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
                                  marginTop: 2,
                                }}
                              >
                                Key: {canonicalKey}
                              </div>
                            )}
                          </div>

                          <span
                            style={{
                              fontSize: 11,
                              fontWeight: 700,
                              padding: '2px 7px',
                              borderRadius: 4,
                              background: meta.bg,
                              border: `1px solid ${meta.border}`,
                              color: meta.color,
                              flexShrink: 0,
                            }}
                          >
                            {meta.label}
                          </span>
                        </div>

                        {partSummary && (
                          <div
                            style={{
                              fontSize: 12,
                              color: COLORS.textSecondary,
                              lineHeight: 1.45,
                            }}
                          >
                            {partSummary}
                          </div>
                        )}

                        {(part.delta_volume !== undefined || hasShift) && (
                          <div
                            style={{
                              paddingTop: 6,
                              borderTop: `1px solid ${COLORS.border}`,
                              display: 'flex',
                              flexDirection: 'column',
                              gap: 4,
                              fontSize: 11,
                              fontVariantNumeric: 'tabular-nums',
                            }}
                          >
                            {part.delta_volume !== undefined && (
                              <div
                                style={{
                                  display: 'flex',
                                  justifyContent: 'space-between',
                                  gap: 8,
                                }}
                              >
                                <span style={{ color: COLORS.textMuted }}>
                                  體積變化 ΔV
                                </span>
                                <span
                                  style={{
                                    color: getDeltaColor(part.delta_volume),
                                    fontWeight: 600,
                                  }}
                                >
                                  {formatSigned(part.delta_volume, decimalPlaces, 'mm³')}
                                </span>
                              </div>
                            )}

                            {hasShift && (
                              <div
                                style={{
                                  display: 'flex',
                                  justifyContent: 'space-between',
                                  gap: 8,
                                }}
                              >
                                <span style={{ color: COLORS.textMuted }}>
                                  空間位移
                                </span>
                                <span
                                  style={{
                                    color: COLORS.moved,
                                    fontWeight: 600,
                                    fontFamily:
                                      'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
                                  }}
                                >
                                  {typeof part.shift_mm === 'number'
                                    ? `${formatNumber(part.shift_mm, decimalPlaces)} mm`
                                    : ''}
                                  {shiftVec
                                    ? ` (${formatSigned(shiftVec[0], decimalPlaces)}, ${formatSigned(shiftVec[1], decimalPlaces)}, ${formatSigned(shiftVec[2], decimalPlaces)})`
                                    : ''}
                                </span>
                              </div>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })
                )}
              </div>
            </div>
          )}

          {/* TAB 3: Assembly Tree Comparison */}
          {rightTab === 'tree' && (
            <div
              style={{
                flex: 1,
                display: 'flex',
                flexDirection: 'column',
                minHeight: 0,
              }}
            >
              {/* Tree View Selector + Legend */}
              <div
                style={{
                  padding: '10px 12px',
                  borderBottom: `1px solid ${COLORS.border}`,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 6,
                  flexShrink: 0,
                }}
              >
                <div style={{ display: 'flex', gap: 4 }}>
                  {(
                    [
                      ['both', '上下對照'],
                      ['old', '僅舊版'],
                      ['new', '僅新版'],
                    ] as const
                  ).map(([modeId, label]) => (
                    <button
                      key={modeId}
                      type="button"
                      onClick={() => setTreePaneMode(modeId)}
                      style={{
                        height: 24,
                        padding: '0 8px',
                        borderRadius: 4,
                        border: `1px solid ${treePaneMode === modeId ? COLORS.primary : COLORS.border}`,
                        background:
                          treePaneMode === modeId
                            ? COLORS.primary
                            : COLORS.bgCard,
                        color:
                          treePaneMode === modeId
                            ? '#ffffff'
                            : COLORS.textSecondary,
                        fontSize: 11,
                        fontWeight: 600,
                        cursor: 'pointer',
                      }}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 8,
                    fontSize: 10,
                    color: COLORS.textMuted,
                  }}
                >
                  <span style={{ color: COLORS.added }}>綠:新增</span>
                  <span style={{ color: COLORS.removed }}>紅:移除</span>
                </div>
              </div>

              {/* Tree Panes */}
              <div
                style={{
                  flex: 1,
                  display: 'flex',
                  flexDirection: 'column',
                  minHeight: 0,
                  padding: 10,
                  gap: 10,
                }}
              >
                {(treePaneMode === 'both' || treePaneMode === 'old') && (
                  <div
                    style={{
                      flex: 1,
                      minHeight: 0,
                      display: 'flex',
                      flexDirection: 'column',
                      borderRadius: 6,
                      background: COLORS.bgCard,
                      border: `1px solid ${COLORS.border}`,
                      overflow: 'hidden',
                    }}
                  >
                    <div
                      style={{
                        padding: '6px 10px',
                        background: COLORS.bgCanvas,
                        borderBottom: `1px solid ${COLORS.border}`,
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        fontSize: 11,
                        fontWeight: 700,
                        color: COLORS.textSecondary,
                      }}
                    >
                      <span>舊版組件樹 (Old)</span>
                      <span
                        style={{
                          color: COLORS.textMuted,
                          fontVariantNumeric: 'tabular-nums',
                        }}
                      >
                        {oldTreeCounts.total} 節點
                        {oldTreeCounts.changed > 0
                          ? ` / 移除 ${oldTreeCounts.changed}`
                          : ''}
                      </span>
                    </div>
                    <div style={{ flex: 1, overflowY: 'auto', padding: 6 }}>
                      {oldTree ? (
                        <DiffTreeNodeView node={oldTree} />
                      ) : (
                        <div
                          style={{
                            padding: 12,
                            fontSize: 12,
                            color: COLORS.textMuted,
                          }}
                        >
                          無舊版模型樹資料
                        </div>
                      )}
                    </div>
                  </div>
                )}

                {(treePaneMode === 'both' || treePaneMode === 'new') && (
                  <div
                    style={{
                      flex: 1,
                      minHeight: 0,
                      display: 'flex',
                      flexDirection: 'column',
                      borderRadius: 6,
                      background: COLORS.bgCard,
                      border: `1px solid ${COLORS.border}`,
                      overflow: 'hidden',
                    }}
                  >
                    <div
                      style={{
                        padding: '6px 10px',
                        background: COLORS.bgCanvas,
                        borderBottom: `1px solid ${COLORS.border}`,
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        fontSize: 11,
                        fontWeight: 700,
                        color: COLORS.textSecondary,
                      }}
                    >
                      <span>新版組件樹 (New)</span>
                      <span
                        style={{
                          color: COLORS.textMuted,
                          fontVariantNumeric: 'tabular-nums',
                        }}
                      >
                        {newTreeCounts.total} 節點
                        {newTreeCounts.changed > 0
                          ? ` / 新增 ${newTreeCounts.changed}`
                          : ''}
                      </span>
                    </div>
                    <div style={{ flex: 1, overflowY: 'auto', padding: 6 }}>
                      {newTree ? (
                        <DiffTreeNodeView node={newTree} />
                      ) : (
                        <div
                          style={{
                            padding: 12,
                            fontSize: 12,
                            color: COLORS.textMuted,
                          }}
                        >
                          無新版模型樹資料
                        </div>
                      )}
                    </div>
                  </div>
                )}
              </div>
            </div>
          )}
        </aside>
      </div>
    </div>
  );
}

export default ModelDiffWorkbench;
