import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  BookmarkCheck,
  BookmarkPlus,
  BookOpen,
  Box,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Columns2,
  Copy,
  Cpu,
  Database,
  Download,
  Eye,
  ExternalLink,
  FileOutput,
  FileText,
  History,
  Info,
  Layers,
  Loader2,
  Lock,
  Maximize2,
  Moon,
  Package,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  ShieldCheck,
  Sliders,
  Square,
  Sun,
  Trash2,
  UserCheck,
  X,
  ZoomIn,
  ZoomOut,
} from 'lucide-react';
import {
  analyseV3PartQueued,
  applyV3CompanyDrawingQueued,
  createV3Customer,
  deleteV3PersonalCase,
  deleteV3RenderHistory,
  formatCadTokens,
  formatV3Tolerance,
  normalizeV3ToleranceMode,
  getActiveV3AnalysisJob,
  getActiveV3RenderJob,
  getLatestV3RenderHistory,
  getV3Customers,
  getV3FaceMesh,
  getV3ReferenceDrawingUrl,
  getV3RenderHistoryDetail,
  getV3Stats,
  isRequestAborted,
  listV3PersonalCases,
  listV3RenderHistory,
  measureV3Faces,
  pollV3AnalysisJobById,
  pollV3RenderJobById,
  recommendV3Tolerances,
  renderV3DrawingQueued,
  saveV3DemonstrationRule,
  saveV3ToReferenceDb,
  type EngineId,
  type V3AnalysisResponse,
  type V3ApplyCompanyDrawingResponse,
  type V3CompanyMatchedItem,
  type V3CompanyUnmatchedCase,
  type V3CustomerItem,
  type V3DimensionIntent,
  type V3FaceIndexedMesh,
  type V3GeneralToleranceRow,
  type V3HeatpipeThermalZones,
  type V3PersonalCaseItem,
  type V3ProcessCalloutItem,
  type V3ReferenceSourceMode,
  type V3RenderHistoryItem,
  type V3RenderJobStatus,
  type V3RenderResult,
  type V3SimilarDrawing,
  type V3StatsResponse,
  type V3SurfaceZoneItem,
  type V3TargetDb,
  type V3ToleranceConfig,
  type V3ToleranceRecommendation,
} from './v3AagApi';
import { V3Viewport3D } from './V3Viewport3D';
import type { V3CompareReferenceOption } from './V3DrawingViewport2D';
import {
  V4NotesAndDerivedPanel,
  clearV4PanelCache,
  getProcessCalloutKey,
} from './V4NotesAndDerivedPanel';

interface Props {
  modelId: string;
  partId: string;
  partName?: string;
  isAdmin: boolean;
  candidateEngine: EngineId;
  onSelectEngine: (engine: EngineId) => void;
  onReanalyzeWholeModel?: () => void;
  isSubmittingModelReanalysis?: boolean;
  hasMultiPartAssembly?: boolean;
  onSelectFullAssembly?: () => void;
  onSwitchToFullAssembly?: (options?: { force?: boolean }) => void;
  onBusyStateChange?: (busy: boolean, label?: string) => void;
}

interface IntentOverride {
  view?: string;
  views?: string[];
  side?: string;
  placement_side?: string | null;
  clock_angle_deg?: number | null;
  pattern_count?: number;
  fit_function?: string;
  tolerance_config?: V3ToleranceConfig;
  cpk_symbol?: string | null;
  is_critical_cpk?: boolean;
  source_case_id?: string;
  source_nominal?: number;
  prefix?: string;
  decimal_places?: number;
  raw_text?: string;
  ref_anchor_uv?: number[] | null;
  ref_dimline_uv?: number[] | null;
  dim_companion_tag?: string | null;
  extra_instances?: IntentOverride[];
}

const CANONICAL_VIEWS: ReadonlyArray<{
  id: string;
  shortLabel: string;
  buttonLabel: string;
  fullLabel: string;
}> = [
    { id: 'front', shortLabel: '正', buttonLabel: '正視', fullLabel: '正視 (Front)' },
    { id: 'back', shortLabel: '背', buttonLabel: '背視', fullLabel: '背視 (Back)' },
    { id: 'top', shortLabel: '上', buttonLabel: '俯視', fullLabel: '俯視 (Top)' },
    { id: 'bottom', shortLabel: '下', buttonLabel: '仰視', fullLabel: '仰視 (Bottom)' },
    { id: 'left', shortLabel: '左', buttonLabel: '左視', fullLabel: '左視 (Left)' },
    { id: 'right', shortLabel: '右', buttonLabel: '右視', fullLabel: '右視 (Right)' },
    { id: 'section', shortLabel: '剖', buttonLabel: '剖面', fullLabel: '剖面 (Section A-A)' },
    { id: 'auxiliary', shortLabel: '輔', buttonLabel: '輔助', fullLabel: '輔助 (Auxiliary)' },
    { id: 'iso', shortLabel: '立', buttonLabel: '等角', fullLabel: '等角 (ISO 3D)' },
  ];

const CANONICAL_VIEW_SET = new Set(CANONICAL_VIEWS.map((v) => v.id));

const VIEW_SHORT_LABELS: Record<string, string> = {
  front: '正',
  back: '背',
  top: '上',
  bottom: '下',
  left: '左',
  right: '右',
  section: '剖',
  auxiliary: '輔',
  iso: '立',
};

function sortCanonicalViews(views: string[]): string[] {
  const seen = new Set<string>();
  const normalized: string[] = [];
  for (const raw of views) {
    const k = String(raw || '').toLowerCase();
    if (CANONICAL_VIEW_SET.has(k) && !seen.has(k)) {
      seen.add(k);
      normalized.push(k);
    }
  }
  const order = new Map(CANONICAL_VIEWS.map((v, i) => [v.id, i]));
  return normalized.sort((a, b) => (order.get(a) ?? 99) - (order.get(b) ?? 99));
}

function getAvailableViewsForIntent(it: V3DimensionIntent): string[] {
  const raw =
    Array.isArray(it.available_views) && it.available_views.length > 0
      ? it.available_views
      : Array.isArray(it.supported_views) && it.supported_views.length > 0
        ? it.supported_views
        : [it.preferred_view || 'front'];
  const sorted = sortCanonicalViews(raw);
  return sorted.length > 0 ? sorted : ['front'];
}

function getSelectedViewsForIntent(it: V3DimensionIntent, ov?: IntentOverride): string[] {
  const avail = getAvailableViewsForIntent(it);
  const raw =
    Array.isArray(ov?.views) && ov.views.length > 0
      ? ov.views
      : ov?.view
        ? [ov.view]
        : Array.isArray(it.default_views) && it.default_views.length > 0
          ? it.default_views
          : [it.habit?.preferred_view || it.preferred_view || avail[0]];
  const valid = sortCanonicalViews(raw).filter((v) => avail.includes(v));
  if (valid.length > 0) return valid;
  const pref = String(it.preferred_view || '').toLowerCase();
  return avail.includes(pref) ? [pref] : [avail[0]];
}

function normalizeProcessCallouts(
  raw?: Array<string | V3ProcessCalloutItem> | null,
): V3ProcessCalloutItem[] {
  if (!Array.isArray(raw)) return [];
  const out: V3ProcessCalloutItem[] = [];
  for (const item of raw) {
    if (typeof item === 'string') {
      const t = item.trim();
      if (t) out.push({ text: t });
    } else if (item && typeof item === 'object' && typeof item.text === 'string') {
      const t = item.text.trim();
      if (t) out.push({ ...item, text: t });
    }
  }
  return out;
}

function getMatchedItemsFromPreview(preview: V3ApplyCompanyDrawingResponse): V3CompanyMatchedItem[] {
  if (Array.isArray(preview.matched_items) && preview.matched_items.length > 0) {
    return preview.matched_items;
  }
  if (Array.isArray(preview.matched) && preview.matched.length > 0) {
    return preview.matched;
  }
  return [];
}

const AUTO_APPLY_COMPANY_MIN_SIMILARITY = 0.7;
const AUTO_APPLY_LAYOUT_MIN_SIMILARITY = 0.5;
const AUTO_APPLY_SNAPSHOT_MIN_SIMILARITY = 0.72;
const SNAPSHOT_EXACT_GEOMETRY_MIN_SIMILARITY = 0.96;
const AUTO_APPROVE_CALLOUTS_MIN_SIMILARITY = 0.8;
const SMART_ASSEMBLY_AUTOROUTE_MIN_SIMILARITY = 0.7;

const AUTO_GEN_STEPS: ReadonlyArray<{ step: 1 | 2 | 3; label: string }> = [
  { step: 1, label: '幾何特徵與 3D 分析中...' },
  { step: 2, label: '比對公司歷史圖庫並套用最佳參考...' },
  { step: 3, label: '自動生成多視圖 2D 工程圖...' },
];

interface PartCacheSnapshot {
  analysis: V3AnalysisResponse | null;
  mesh: V3FaceIndexedMesh | null;
  selectedIntentIds: Set<string>;
  overrides: Record<string, IntentOverride>;
  recommendations: Record<string, V3ToleranceRecommendation>;
  customIntents: V3DimensionIntent[];
  enabledViews: string[];
  viewTopologyBadge: string | null;
  appliedRefDrawing: V3SimilarDrawing | null;
  appliedDrawingNotes: string[];
  appliedGeneralTolTable: V3GeneralToleranceRow[] | null;
  appliedProcessCallouts: V3ProcessCalloutItem[];
  approvedProcessCalloutKeys: Set<string>;
  appliedViewAlignmentPlan: Record<string, any> | null;
  appliedUnmatchedCases: V3CompanyUnmatchedCase[];
  materialProcess: string;
  renderResult: V3RenderResult | null;
  statusToast: string | null;
  v4Summary: {
    includedNotes: number;
    pendingNotes: number;
    derivedCount: number;
  };
}

function clonePartCacheSnapshot(s: PartCacheSnapshot): PartCacheSnapshot {
  return {
    analysis: s.analysis,
    mesh: s.mesh,
    selectedIntentIds: new Set(s.selectedIntentIds),
    overrides: { ...s.overrides },
    recommendations: { ...s.recommendations },
    customIntents: [...s.customIntents],
    enabledViews: [...s.enabledViews],
    viewTopologyBadge: s.viewTopologyBadge,
    appliedRefDrawing: s.appliedRefDrawing,
    appliedDrawingNotes: [...s.appliedDrawingNotes],
    appliedGeneralTolTable: s.appliedGeneralTolTable ? [...s.appliedGeneralTolTable] : null,
    appliedProcessCallouts: [...s.appliedProcessCallouts],
    approvedProcessCalloutKeys: new Set(s.approvedProcessCalloutKeys),
    appliedViewAlignmentPlan: s.appliedViewAlignmentPlan ? { ...s.appliedViewAlignmentPlan } : null,
    appliedUnmatchedCases: [...s.appliedUnmatchedCases],
    materialProcess: s.materialProcess,
    renderResult: s.renderResult,
    statusToast: s.statusToast,
    v4Summary: { ...s.v4Summary },
  };
}

interface ComputedAppliedCompanyState {
  selectedIds: Set<string>;
  overrides: Record<string, IntentOverride>;
  enabledViews: string[];
  viewTopologyBadge: string | null;
  generalTolTable: V3GeneralToleranceRow[] | null;
  processCallouts: V3ProcessCalloutItem[];
  approvedCalloutKeys: Set<string>;
  viewAlignmentPlan: Record<string, any> | null;
  unmatchedCases: V3CompanyUnmatchedCase[];
  materialProcess: string;
  appliedRefDrawing: V3SimilarDrawing;
  syntheticRefIntents: V3DimensionIntent[];
  chosenCount: number;
  rawRecViewsCount: number;
}

function computeAppliedCompanyState(
  preview: V3ApplyCompanyDrawingResponse,
  analysisRes: V3AnalysisResponse | null,
  intentMap: Map<string, V3DimensionIntent>,
  options: {
    sourceDrawing: V3SimilarDrawing;
    checkedIntentIds?: Set<string>;
    mode?: 'replace' | 'merge';
    prevOverrides?: Record<string, IntentOverride>;
    prevSelectedIds?: Set<string>;
    prevEnabledViews?: string[];
    prevMaterialProcess?: string;
  },
): ComputedAppliedCompanyState {
  const mode = options.mode ?? 'replace';
  const allMatched = getMatchedItemsFromPreview(preview);
  const chosen = options.checkedIntentIds
    ? allMatched.filter((m) => options.checkedIntentIds!.has(m.intent_id))
    : allMatched;

  const nextOverrides: Record<string, IntentOverride> = {};
  for (const [k, v] of Object.entries(options.prevOverrides || {})) {
    if (mode === 'replace') {
      const {
        placement_side: _ps,
        clock_angle_deg: _ca,
        pattern_count: _pc,
        source_case_id: _sc,
        source_nominal: _sn,
        prefix: _pf,
        decimal_places: _dp,
        raw_text: _rt,
        ref_anchor_uv: _ra,
        ref_dimline_uv: _rd,
        dim_companion_tag: _ct,
        extra_instances: _ei,
        ...rest
      } = v;
      nextOverrides[k] = rest;
    } else {
      nextOverrides[k] = { ...v };
    }
  }
  const routedFeatureViews = new Set<string>();
  const syntheticRefIntents: V3DimensionIntent[] = [];
  const syntheticSeen = new Set<string>();
  const matchedSeenThisPass = new Set<string>();

  for (const m of chosen) {
    let intent = intentMap.get(m.intent_id);
    const srcView = m.source_view_type ? String(m.source_view_type).toLowerCase() : '';
    const prefView = m.preferred_view ? String(m.preferred_view).toLowerCase() : '';
    if (!intent && m.intent_id && !syntheticSeen.has(m.intent_id)) {
      syntheticSeen.add(m.intent_id);
      const fallbackView = srcView || prefView || 'front';
      const parts = m.intent_id.startsWith('ref_pp::') ? m.intent_id.split('::') : [];
      const faceIds = parts.length >= 3 ? [parts[1], parts[2]] : [];
      const dimType = String(m.dim_type || 'LINEAR');
      const nomVal = Number(m.model_nominal ?? m.source_nominal ?? 0);
      intent = {
        intent_id: m.intent_id,
        rule_id: 'REF_ANCHORED_PAIR',
        name: m.intent_name || `參考配對 ${nomVal.toFixed(2)}`,
        category: dimType,
        source_layer: 'REF_PLANE_PAIR',
        feature_family: 'REF_ANCHORED',
        measurement_role: m.measurement_role || 'STEP_HEIGHT',
        dim_type: dimType,
        nominal_value: nomVal,
        unit: dimType === 'ANGLE' ? 'deg' : 'mm',
        default_prefix: m.prefix || m.source_prefix || '',
        pattern_count: m.pattern_count,
        label: `${m.intent_name || '參考配對'} ${nomVal.toFixed(2)}`,
        face_ids: faceIds,
        preferred_view: fallbackView,
        supported_views: [fallbackView],
        available_views: [fallbackView],
        default_views: [fallbackView],
        default_side: m.default_side || 'top',
        display_geometry: {},
        priority: 80,
        default_selected: true,
        verification: { status: 'VERIFIED', checks: [] },
      };
      syntheticRefIntents.push(intent);
    }

    const avail = intent ? getAvailableViewsForIntent(intent) : CANONICAL_VIEWS.map((v) => v.id);
    let routedViews: string[];
    if (srcView && avail.includes(srcView)) {
      routedViews = [srcView];
    } else if (prefView && avail.includes(prefView)) {
      routedViews = [prefView];
    } else if (intent) {
      routedViews = getSelectedViewsForIntent(intent, nextOverrides[m.intent_id]);
    } else {
      routedViews = ['front'];
    }
    routedViews.forEach((v) => routedFeatureViews.add(v));

    const isRef = Boolean(m.is_reference || m.tolerance_config?.mode === 'REFERENCE');
    const hasTol = Boolean(m.has_explicit_tol && m.tolerance_config && m.tolerance_config.mode !== 'NONE');
    const cpkSym = m.cpk_symbol ?? m.cpk_marker ?? null;
    const effPat =
      typeof m.pattern_count === 'number' && Number.isFinite(m.pattern_count) && m.pattern_count >= 1
        ? Math.trunc(m.pattern_count)
        : undefined;
    const matchedOv: IntentOverride = {
      view: routedViews[0],
      views: routedViews,
      side: m.default_side || nextOverrides[m.intent_id]?.side,
      placement_side: m.placement_side ?? null,
      clock_angle_deg:
        typeof m.clock_angle_deg === 'number' && Number.isFinite(m.clock_angle_deg)
          ? m.clock_angle_deg
          : null,
      ...(effPat !== undefined ? { pattern_count: effPat } : {}),
      cpk_symbol: cpkSym,
      is_critical_cpk: Boolean(m.is_critical_cpk || cpkSym),
      tolerance_config: isRef
        ? { mode: 'REFERENCE' }
        : (hasTol ? m.tolerance_config : { mode: 'NONE' }),
      ...(m.source_case_id ? { source_case_id: m.source_case_id } : {}),
      ...(typeof m.source_nominal === 'number' && Number.isFinite(m.source_nominal)
        ? { source_nominal: m.source_nominal }
        : {}),
      ...(m.prefix || m.source_prefix ? { prefix: m.prefix || m.source_prefix } : {}),
      ...(typeof m.decimal_places === 'number' && Number.isFinite(m.decimal_places)
        ? { decimal_places: m.decimal_places }
        : {}),
      ...(m.raw_text ? { raw_text: m.raw_text } : {}),
      ...(Array.isArray(m.ref_anchor_uv) && m.ref_anchor_uv.length >= 2
        ? { ref_anchor_uv: m.ref_anchor_uv }
        : {}),
      ...(Array.isArray(m.ref_dimline_uv) && m.ref_dimline_uv.length >= 2
        ? { ref_dimline_uv: m.ref_dimline_uv }
        : {}),
      ...(m.dim_companion_tag ? { dim_companion_tag: m.dim_companion_tag } : {}),
    };
    if (!matchedSeenThisPass.has(m.intent_id)) {
      matchedSeenThisPass.add(m.intent_id);
      nextOverrides[m.intent_id] = {
        ...(nextOverrides[m.intent_id] || {}),
        ...matchedOv,
      };
    } else {
      const existing = nextOverrides[m.intent_id] || {};
      const prevExtras = Array.isArray(existing.extra_instances) ? existing.extra_instances : [];
      nextOverrides[m.intent_id] = {
        ...existing,
        extra_instances: [...prevExtras, matchedOv],
      };
    }
  }

  const selectedIds =
    mode === 'replace'
      ? new Set(chosen.map((m) => m.intent_id))
      : new Set([...(options.prevSelectedIds || []), ...chosen.map((m) => m.intent_id)]);

  const rawRecViews =
    Array.isArray(preview.recommended_views) && preview.recommended_views.length > 0
      ? preview.recommended_views
      : Array.isArray(preview.reference_view_topology?.views) && preview.reference_view_topology!.views.length > 0
        ? (preview.reference_view_topology!.views as Array<string | { view_type?: string }>)
          .map((v) => (typeof v === 'string' ? v : String(v?.view_type || '')))
          .filter(Boolean)
        : [];
  const inheritedViews = sortCanonicalViews([...rawRecViews, ...routedFeatureViews]);
  const baseViews =
    options.prevEnabledViews && options.prevEnabledViews.length > 0
      ? options.prevEnabledViews
      : ['front', 'right', 'top'];

  let enabledViews: string[];
  let viewTopologyBadge: string | null = null;
  if (rawRecViews.length > 0 && inheritedViews.length > 0) {
    enabledViews = inheritedViews;
    const housingSuffix = preview.reference_view_topology?.is_all_faces_housing ? ' · 多面殼體' : '';
    viewTopologyBadge = `已自動套用參考圖視角 (${inheritedViews.length} 視圖${housingSuffix})`;
  } else if (routedFeatureViews.size > 0) {
    enabledViews = sortCanonicalViews([...baseViews, ...routedFeatureViews]);
  } else {
    enabledViews = sortCanonicalViews(baseViews);
  }

  const generalTolTable =
    Array.isArray(preview.general_tolerance_table) && preview.general_tolerance_table.length > 0
      ? preview.general_tolerance_table
      : null;

  const processCallouts = normalizeProcessCallouts(preview.process_callouts);
  const similarity = Number(options.sourceDrawing?.similarity ?? 0);
  const approvedCalloutKeys =
    similarity >= AUTO_APPROVE_CALLOUTS_MIN_SIMILARITY
      ? new Set(processCallouts.map((c, idx) => getProcessCalloutKey(c, idx)))
      : new Set<string>();

  const viewAlignmentPlan =
    preview.view_alignment_plan && typeof preview.view_alignment_plan === 'object'
      ? preview.view_alignment_plan
      : null;

  const unmatchedCases = Array.isArray(preview.unmatched_cases)
    ? [...preview.unmatched_cases]
    : [];

  const materialProcess =
    preview.material_process_ui && analysisRes?.material_options?.[preview.material_process_ui]
      ? preview.material_process_ui
      : (options.prevMaterialProcess || 'UNSPECIFIED');

  return {
    selectedIds,
    overrides: nextOverrides,
    enabledViews,
    viewTopologyBadge,
    generalTolTable,
    processCallouts,
    approvedCalloutKeys,
    viewAlignmentPlan,
    unmatchedCases,
    materialProcess,
    appliedRefDrawing: options.sourceDrawing,
    syntheticRefIntents,
    chosenCount: chosen.length,
    rawRecViewsCount: rawRecViews.length,
  };
}

function getMaxExtentFromBbox(bbox?: number[] | null): number {
  if (!Array.isArray(bbox) || bbox.length === 0) return 0;
  let mx = 0;
  for (const v of bbox) {
    const a = Math.abs(Number(v) || 0);
    if (a > mx) mx = a;
  }
  return mx;
}

function computeAppliedSnapshotState(
  sd: V3SimilarDrawing,
  analysisRes: V3AnalysisResponse | null,
  allIntents: V3DimensionIntent[],
  intentMap: Map<string, V3DimensionIntent>,
  options: {
    prevOverrides?: Record<string, IntentOverride>;
    prevEnabledViews?: string[];
    prevMaterialProcess?: string;
    prevSurfaceZones?: V3SurfaceZoneItem[];
  },
) {
  const availableIds = new Set(allIntents.map((i) => i.intent_id));
  const nextSelected = new Set<string>();
  const usedIds = new Set<string>();
  const viewsToEnable = new Set<string>();
  const explicitMultiViewsToEnable = new Set<string>();
  const nextOverrides: Record<string, IntentOverride> = { ...(options.prevOverrides || {}) };
  const targetMaxExtent =
    getMaxExtentFromBbox(analysisRes?.structural_signature?.sorted_bbox_mm) ||
    getMaxExtentFromBbox(analysisRes?.aag_summary?.size);
  const sourceMaxExtent =
    Number(sd.part_max_extent_mm || 0) ||
    getMaxExtentFromBbox(sd.structural_signature?.sorted_bbox_mm);
  const sim = Number(sd.similarity ?? 0);
  const isExactGeometry = sim >= SNAPSHOT_EXACT_GEOMETRY_MIN_SIMILARITY;
  const savedViews = Array.isArray(sd.enabled_views) ? sortCanonicalViews(sd.enabled_views) : [];
  const savedViewsSet = new Set(savedViews);

  let exactIdCount = 0;
  let byRoleCount = 0;

  for (const sel of sd.selections || []) {
    let targetId: string | null = null;
    if (sel.intent_id && availableIds.has(sel.intent_id) && !usedIds.has(sel.intent_id)) {
      targetId = sel.intent_id;
      exactIdCount += 1;
    } else if (sel.measurement_role) {
      const rolePool = allIntents.filter(
        (x) => !usedIds.has(x.intent_id) && x.measurement_role === sel.measurement_role,
      );
      const typedPool =
        sel.dim_type && rolePool.some((x) => x.dim_type === sel.dim_type)
          ? rolePool.filter((x) => x.dim_type === sel.dim_type)
          : rolePool;
      if (typedPool.length > 0) {
        const selNom = typeof sel.nominal_value === 'number' && Number.isFinite(sel.nominal_value) ? sel.nominal_value : null;
        const selRatio =
          typeof sel.nominal_ratio === 'number' && Number.isFinite(sel.nominal_ratio)
            ? sel.nominal_ratio
            : selNom !== null && sourceMaxExtent > 1e-6
              ? selNom / sourceMaxExtent
              : null;
        const selView =
          Array.isArray(sel.views) && sel.views.length > 0
            ? String(sel.views[0]).toLowerCase()
            : sel.view
              ? String(sel.view).toLowerCase()
              : '';

        let bestCand: V3DimensionIntent = typedPool[0];
        let bestScore = -1e9;
        for (const cand of typedPool) {
          let score = 0;
          const candNom = typeof cand.nominal_value === 'number' && Number.isFinite(cand.nominal_value) ? cand.nominal_value : null;
          if (selRatio !== null && candNom !== null && targetMaxExtent > 1e-6) {
            const candRatio = candNom / targetMaxExtent;
            const ratioErr = Math.abs(candRatio - selRatio) / Math.max(0.12, selRatio);
            score += 0.5 * (1 - Math.min(1, ratioErr));
          }
          if (selNom !== null && candNom !== null) {
            const rawErr = Math.abs(candNom - selNom) / Math.max(5.0, Math.abs(selNom));
            score += 0.2 * (1 - Math.min(1, rawErr));
          }
          if (selView) {
            const candAvail = getAvailableViewsForIntent(cand);
            if (candAvail.includes(selView)) score += 0.2;
            if (String(cand.preferred_view || '').toLowerCase() === selView) score += 0.05;
          }
          if (cand.verification?.status === 'AUTO_VERIFIED') {
            score += 0.05;
          }
          if (score > bestScore) {
            bestScore = score;
            bestCand = cand;
          }
        }
        targetId = bestCand.intent_id;
        byRoleCount += 1;
      }
    }

    if (targetId) {
      usedIds.add(targetId);
      nextSelected.add(targetId);
      const intent = intentMap.get(targetId);
      const avail = intent ? getAvailableViewsForIntent(intent) : CANONICAL_VIEWS.map((v) => v.id);
      const rawViews =
        Array.isArray(sel.views) && sel.views.length > 0
          ? sel.views
          : sel.view
            ? [sel.view]
            : [];
      const validViews = sortCanonicalViews(rawViews).filter((v) => avail.includes(v));
      const isExplicitMultiView = validViews.length >= 2;
      const inSavedFromValid =
        savedViewsSet.size > 0 && !isExplicitMultiView
          ? validViews.filter((v) => savedViewsSet.has(v))
          : validViews;
      const inSavedFromAvail =
        savedViewsSet.size > 0 ? avail.filter((v) => savedViewsSet.has(v)) : [];
      const resolvedViews =
        inSavedFromValid.length > 0
          ? inSavedFromValid
          : inSavedFromAvail.length > 0
            ? [inSavedFromAvail[0]]
            : validViews.length > 0
              ? validViews
              : intent
                ? getSelectedViewsForIntent(intent, nextOverrides[targetId])
                : ['front'];
      resolvedViews.forEach((v) => viewsToEnable.add(v));
      if (isExplicitMultiView) {
        resolvedViews.forEach((v) => explicitMultiViewsToEnable.add(v));
      }
      const selPat =
        typeof sel.pattern_count === 'number' && Number.isFinite(sel.pattern_count) && sel.pattern_count >= 1
          ? Math.trunc(sel.pattern_count)
          : undefined;
      nextOverrides[targetId] = {
        ...(nextOverrides[targetId] || {}),
        view: resolvedViews[0],
        views: resolvedViews,
        side: sel.side || nextOverrides[targetId]?.side,
        ...(selPat !== undefined ? { pattern_count: selPat } : {}),
        fit_function: sel.fit_function || nextOverrides[targetId]?.fit_function,
        tolerance_config: sel.tolerance_config || nextOverrides[targetId]?.tolerance_config,
        cpk_symbol: sel.cpk_symbol ?? nextOverrides[targetId]?.cpk_symbol ?? null,
        is_critical_cpk: Boolean(sel.is_critical_cpk || sel.cpk_symbol || nextOverrides[targetId]?.is_critical_cpk),
      };
    }
  }

  // Exact view replacement (NEVER union with stale default views or leak views turned off by engineer),
  // while always preserving explicit per-feature multi-view selections (views.length >= 2)!
  let enabledViews: string[];
  if (savedViews.length > 0) {
    enabledViews =
      explicitMultiViewsToEnable.size > 0
        ? sortCanonicalViews([...savedViews, ...Array.from(explicitMultiViewsToEnable)])
        : savedViews;
  } else if (viewsToEnable.size > 0) {
    enabledViews = sortCanonicalViews(Array.from(viewsToEnable));
  } else {
    enabledViews = sortCanonicalViews(
      options.prevEnabledViews && options.prevEnabledViews.length > 0
        ? options.prevEnabledViews
        : ['front', 'right', 'top'],
    );
  }

  const drawingNotes = Array.isArray(sd.drawing_notes)
    ? sd.drawing_notes.map((n) => String(n || '').trim()).filter(Boolean)
    : [];

  const surfaceZones: V3SurfaceZoneItem[] =
    isExactGeometry && Array.isArray(sd.surface_zones) && sd.surface_zones.length > 0
      ? [...sd.surface_zones]
      : [...(options.prevSurfaceZones || [])];

  const generalTolTable =
    Array.isArray(sd.general_tolerance_table) && sd.general_tolerance_table.length > 0
      ? [...sd.general_tolerance_table]
      : null;

  const viewAlignmentPlan =
    isExactGeometry && sd.view_alignment_plan && typeof sd.view_alignment_plan === 'object'
      ? { ...sd.view_alignment_plan }
      : null;

  const referenceDrawingFile =
    isExactGeometry && sd.reference_drawing_file ? String(sd.reference_drawing_file) : null;

  const materialProcess =
    sd.material_process && sd.material_process !== 'UNSPECIFIED'
      ? sd.material_process
      : options.prevMaterialProcess || 'UNSPECIFIED';

  const sourceLabel = sd.source_label || (sd.source_type === 'CUSTOMER_SNAPSHOT' ? '同客戶參考圖' : '個人參考圖');
  const simPct = Math.round(sim * 100);
  const viewTopologyBadge =
    nextSelected.size > 0
      ? `已套用${sourceLabel}視角 (${enabledViews.length} 視圖 · ${simPct}%)`
      : null;

  return {
    selectedIds: nextSelected,
    overrides: nextOverrides,
    enabledViews,
    drawingNotes,
    surfaceZones,
    generalTolTable,
    viewAlignmentPlan,
    thermalZoneOverride:
      isExactGeometry && sd.thermal_zone_override && typeof sd.thermal_zone_override === 'object'
        ? { ...sd.thermal_zone_override }
        : null,
    referenceDrawingFile,
    materialProcess,
    viewTopologyBadge,
    appliedRefDrawing: sd,
    exactIdCount,
    byRoleCount,
  };
}

function buildRenderSelections(
  selectedList: V3DimensionIntent[],
  overridesMap: Record<string, IntentOverride>,
) {
  const buildOne = (it: V3DimensionIntent, ov: IntentOverride) => {
    const views = getSelectedViewsForIntent(it, ov);
    const effPat =
      typeof ov.pattern_count === 'number' && Number.isFinite(ov.pattern_count) && ov.pattern_count >= 1
        ? Math.trunc(ov.pattern_count)
        : undefined;
    return {
      intent_id: it.intent_id,
      ...(it.name ? { name: it.name } : {}),
      ...(it.measurement_role ? { measurement_role: it.measurement_role } : {}),
      ...(it.dim_type ? { dim_type: it.dim_type } : {}),
      ...(typeof it.nominal_value === 'number' && Number.isFinite(it.nominal_value)
        ? { nominal_value: it.nominal_value }
        : {}),
      view: views[0],
      views,
      side: ov.side || it.default_side,
      ...(ov.placement_side ? { placement_side: ov.placement_side } : {}),
      ...(typeof ov.clock_angle_deg === 'number' && Number.isFinite(ov.clock_angle_deg)
        ? { clock_angle_deg: ov.clock_angle_deg }
        : {}),
      ...(effPat !== undefined ? { pattern_count: effPat } : {}),
      fit_function: ov.fit_function || 'AUTO',
      tolerance_config: ov.tolerance_config,
      cpk_symbol: ov.cpk_symbol ?? null,
      is_critical_cpk: Boolean(ov.is_critical_cpk || ov.cpk_symbol),
      ...(ov.source_case_id ? { source_case_id: ov.source_case_id } : {}),
      ...(typeof ov.source_nominal === 'number' && Number.isFinite(ov.source_nominal)
        ? { source_nominal: ov.source_nominal }
        : {}),
      ...(ov.prefix ? { prefix: ov.prefix } : {}),
      ...(typeof ov.decimal_places === 'number' && Number.isFinite(ov.decimal_places)
        ? { decimal_places: ov.decimal_places }
        : {}),
      ...(ov.raw_text ? { raw_text: ov.raw_text } : {}),
      ...(Array.isArray(ov.ref_anchor_uv) && ov.ref_anchor_uv.length >= 2
        ? { ref_anchor_uv: ov.ref_anchor_uv }
        : {}),
      ...(Array.isArray(ov.ref_dimline_uv) && ov.ref_dimline_uv.length >= 2
        ? { ref_dimline_uv: ov.ref_dimline_uv }
        : {}),
      ...(ov.dim_companion_tag ? { dim_companion_tag: ov.dim_companion_tag } : {}),
      intent: it.source_layer === 'USER_FACE_PICK' ? it : undefined,
    };
  };
  const out: Array<ReturnType<typeof buildOne>> = [];
  for (const it of selectedList) {
    const ov = overridesMap[it.intent_id] || {};
    out.push(buildOne(it, ov));
    if (Array.isArray(ov.extra_instances) && ov.extra_instances.length > 0) {
      for (const extraOv of ov.extra_instances) {
        out.push(buildOne(it, extraOv));
      }
    }
  }
  return out;
}

function buildApprovedCalloutsPayload(
  callouts: V3ProcessCalloutItem[],
  approvedKeys: Set<string>,
): Array<{
  text: string;
  view_type?: string;
  rel_pos?: [number, number] | null;
  rel_tip?: [number, number] | null;
  rel_tips?: Array<[number, number]> | null;
  arrow_dir_2d?: [number, number] | null;
  layer?: string;
}> {
  return callouts
    .filter((c, idx) => approvedKeys.has(getProcessCalloutKey(c, idx)))
    .map((c) => ({
      text: c.text,
      ...(c.view_type ? { view_type: c.view_type } : {}),
      ...(Array.isArray(c.rel_pos) && c.rel_pos.length === 2 ? { rel_pos: c.rel_pos } : {}),
      ...(Array.isArray(c.rel_tip) && c.rel_tip.length === 2 ? { rel_tip: c.rel_tip } : {}),
      ...(Array.isArray(c.rel_tips) && c.rel_tips.length > 0 ? { rel_tips: c.rel_tips } : {}),
      ...(Array.isArray(c.arrow_dir_2d) && c.arrow_dir_2d.length === 2
        ? { arrow_dir_2d: c.arrow_dir_2d }
        : {}),
      ...(c.layer ? { layer: c.layer } : {}),
    }));
}

function UnmatchedCaseRow({ item }: { item: V3CompanyUnmatchedCase }) {
  const isUnmodeled = item.reason_code === 'UNMODELED_IN_3D';
  const hasNearest =
    typeof item.nearest_3d_nominal === 'number' && Number.isFinite(item.nearest_3d_nominal);
  const cleanPrefix = formatCadTokens(item.source_prefix || '');
  const nominalLabel = `${cleanPrefix}${item.source_nominal != null ? Number(item.source_nominal).toFixed(2) : '--'
    }`;
  const detailText = formatCadTokens(item.hint_text || item.reason || '') || null;

  return (
    <div
      style={{
        fontSize: 10,
        color: '#a3a3a3',
        padding: '5px 7px',
        background: '#141414',
        border: `1px solid ${isUnmodeled ? '#78350f' : '#262626'}`,
        borderRadius: 3,
        display: 'flex',
        flexDirection: 'column',
        gap: 3,
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexWrap: 'wrap' }}>
        <span style={{ fontFamily: 'monospace', fontWeight: 700, color: '#e5e5e5' }}>
          {nominalLabel}
        </span>
        <span
          style={{
            fontFamily: 'monospace',
            fontSize: 9,
            padding: '1px 5px',
            borderRadius: 2,
            background: '#262626',
            border: '1px solid #404040',
            color: item.has_explicit_tol ? '#86efac' : '#a3a3a3',
          }}
        >
          {formatCadTokens(item.tolerance_str) || '一般公差'}
        </span>
        {(item.dimension_category || item.source_role) && (
          <span style={{ color: '#a3a3a3' }}>
            {item.dimension_category || item.source_role}
          </span>
        )}
        {item.is_critical_cpk && (
          <span
            style={{
              fontSize: 9,
              padding: '1px 4px',
              borderRadius: 2,
              background: '#2b2112',
              border: '1px solid #d97706',
              color: '#fde047',
              fontFamily: 'monospace',
              fontWeight: 700,
            }}
          >
            CPK
          </span>
        )}
        {isUnmodeled ? (
          <span
            style={{
              fontSize: 9,
              padding: '1px 5px',
              borderRadius: 2,
              background: '#2b2112',
              border: '1px solid #d97706',
              color: '#fcd34d',
              fontFamily: 'monospace',
              fontWeight: 700,
            }}
          >
            UNMODELED_IN_3D
          </span>
        ) : item.reason_code ? (
          <span
            style={{
              fontSize: 9,
              padding: '1px 5px',
              borderRadius: 2,
              background: '#262626',
              border: '1px solid #404040',
              color: '#cbd5e1',
              fontFamily: 'monospace',
              fontWeight: 600,
            }}
          >
            {item.reason_code}
          </span>
        ) : null}
        {hasNearest && (
          <span
            style={{
              fontSize: 9,
              padding: '1px 5px',
              borderRadius: 2,
              background: '#172554',
              border: '1px solid #1d4ed8',
              color: '#93c5fd',
              fontFamily: 'monospace',
              fontWeight: 600,
            }}
          >
            3D 最近值 {cleanPrefix}
            {Number(item.nearest_3d_nominal).toFixed(2)}
          </span>
        )}
      </div>
      {detailText && (
        <div
          style={{
            fontSize: 10,
            lineHeight: 1.4,
            color: isUnmodeled ? '#fcd34d' : '#cbd5e1',
          }}
        >
          {detailText}
        </div>
      )}
    </div>
  );
}

function withRenderCacheBust(url: string | undefined, renderId: string): string {
  if (!url) return '';
  if (!renderId) return url;
  return url.includes('?')
    ? `${url}&t=${encodeURIComponent(renderId)}`
    : `${url}?t=${encodeURIComponent(renderId)}`;
}

function V4PanZoomPane({
  src,
  fallbackSrc,
  alt,
  resetKey,
  canvasBg,
  imgBg,
  emptyText,
}: {
  src: string;
  fallbackSrc?: string;
  alt: string;
  resetKey: string;
  canvasBg: string;
  imgBg: string;
  emptyText?: string;
}) {
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const [zoomMode, setZoomMode] = useState<'fit' | 'actual'>('fit');
  const [zoom, setZoom] = useState<number>(1);
  const [pan, setPan] = useState<{ x: number; y: number }>({ x: 0, y: 0 });
  const [dragging, setDragging] = useState<boolean>(false);
  const [dragStart, setDragStart] = useState<{ x: number; y: number }>({ x: 0, y: 0 });
  const [useFallback, setUseFallback] = useState<boolean>(false);
  const [loadErr, setLoadErr] = useState<boolean>(false);
  const [containerSize, setContainerSize] = useState<{ w: number; h: number } | null>(null);
  const [naturalSize, setNaturalSize] = useState<{ w: number; h: number } | null>(null);

  useEffect(() => {
    setZoomMode('fit');
    setZoom(1);
    setPan({ x: 0, y: 0 });
  }, [resetKey]);

  useEffect(() => {
    setUseFallback(false);
    setLoadErr(false);
    setNaturalSize(null);
  }, [src, fallbackSrc]);

  useEffect(() => {
    const el = viewportRef.current;
    if (!el) return;
    const measure = () => {
      const w = el.clientWidth;
      const h = el.clientHeight;
      if (w > 0 && h > 0) {
        setContainerSize((prev) => (prev && prev.w === w && prev.h === h ? prev : { w, h }));
      }
    };
    measure();
    if (typeof ResizeObserver !== 'undefined') {
      const ro = new ResizeObserver(measure);
      ro.observe(el);
      return () => ro.disconnect();
    }
    window.addEventListener('resize', measure);
    return () => window.removeEventListener('resize', measure);
  }, []);

  useEffect(() => {
    const el = viewportRef.current;
    if (!el) return;
    const handleWheel = (e: WheelEvent) => {
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.18 : 1 / 1.18;
      setZoom((z) => Math.min(8.0, Math.max(0.25, +(z * factor).toFixed(3))));
    };
    el.addEventListener('wheel', handleWheel, { passive: false });
    return () => el.removeEventListener('wheel', handleWheel);
  }, []);

  const effectiveSrc =
    useFallback && fallbackSrc && fallbackSrc !== src ? fallbackSrc : src;
  const isFitAtRest = zoomMode === 'fit' && Math.abs(zoom - 1) < 0.005 && pan.x === 0 && pan.y === 0;
  const isActual100 = zoomMode === 'actual' && Math.abs(zoom - 1) < 0.005;

  // Compute exact CSS pixel dimensions so Chromium re-rasterizes vector SVGs at true
  // zoomed resolution (razor-sharp up to 800%) instead of scaling a low-res bitmap texture.
  const imgStyle = useMemo<CSSProperties>(() => {
    if (naturalSize && naturalSize.w > 0 && naturalSize.h > 0 && containerSize && containerSize.w > 0 && containerSize.h > 0) {
      let baseW = naturalSize.w;
      let baseH = naturalSize.h;
      if (zoomMode === 'fit') {
        const availW = Math.max(64, containerSize.w - 24);
        const availH = Math.max(64, containerSize.h - 24);
        const fitScale = Math.min(availW / naturalSize.w, availH / naturalSize.h);
        baseW = naturalSize.w * fitScale;
        baseH = naturalSize.h * fitScale;
      }
      return {
        width: Math.max(1, Math.round(baseW * zoom)),
        height: Math.max(1, Math.round(baseH * zoom)),
        maxWidth: 'none',
        maxHeight: 'none',
        flexShrink: 0,
        objectFit: 'contain',
        transform: `translate(${pan.x}px, ${pan.y}px)`,
        boxShadow: '0 6px 24px rgba(0,0,0,0.45)',
        background: imgBg,
      };
    }
    if (zoomMode === 'fit') {
      return {
        maxWidth: '100%',
        maxHeight: '100%',
        width: 'auto',
        height: 'auto',
        objectFit: 'contain',
        transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
        transformOrigin: 'center center',
        boxShadow: '0 6px 24px rgba(0,0,0,0.45)',
        background: imgBg,
      };
    }
    return {
      maxWidth: 'none',
      maxHeight: 'none',
      width: 'auto',
      height: 'auto',
      flexShrink: 0,
      transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
      transformOrigin: 'center center',
      boxShadow: '0 6px 24px rgba(0,0,0,0.45)',
      background: imgBg,
    };
  }, [naturalSize, containerSize, zoomMode, zoom, pan.x, pan.y, imgBg]);

  return (
    <div
      style={{
        position: 'relative',
        flex: 1,
        minHeight: 0,
        minWidth: 0,
        overflow: 'hidden',
        display: 'flex',
        flexDirection: 'column',
        background: canvasBg,
      }}
    >
      {/* Floating Fit / 100% / Zoom Controls */}
      <div
        style={{
          position: 'absolute',
          top: 8,
          right: 8,
          zIndex: 10,
          display: 'flex',
          alignItems: 'center',
          gap: 4,
          background: '#171717',
          border: '1px solid #333333',
          borderRadius: 4,
          padding: '3px 5px',
        }}
      >
        <button
          type="button"
          onClick={() => {
            setZoomMode('fit');
            setZoom(1);
            setPan({ x: 0, y: 0 });
          }}
          style={{
            background: isFitAtRest ? '#2563eb' : '#262626',
            border: `1px solid ${isFitAtRest ? '#2563eb' : '#404040'}`,
            borderRadius: 3,
            color: isFitAtRest ? '#ffffff' : '#d4d4d4',
            padding: '3px 7px',
            cursor: 'pointer',
            display: 'flex',
            alignItems: 'center',
            gap: 4,
            fontSize: 10,
            fontWeight: 600,
          }}
          title="完整縮放以適應預覽畫布 (Fit)"
        >
          <Maximize2 size={11} />
          <span>適應全圖 (Fit)</span>
        </button>
        <button
          type="button"
          onClick={() => {
            setZoomMode('actual');
            setZoom(1);
            setPan({ x: 0, y: 0 });
          }}
          style={{
            background: isActual100 ? '#2563eb' : '#262626',
            border: `1px solid ${isActual100 ? '#2563eb' : '#404040'}`,
            borderRadius: 3,
            color: isActual100 ? '#ffffff' : '#d4d4d4',
            padding: '3px 7px',
            cursor: 'pointer',
            fontSize: 10,
            fontWeight: 600,
          }}
          title="切換 100% 原始尺寸檢視細節"
        >
          100%
        </button>
        <button
          type="button"
          onClick={() =>
            setZoom((z) => {
              const step = z > 2.0 ? 0.5 : 0.25;
              return Math.max(0.25, +(z - step).toFixed(2));
            })
          }
          style={{
            background: '#262626',
            border: '1px solid #404040',
            borderRadius: 3,
            color: '#d4d4d4',
            padding: '3px 5px',
            cursor: 'pointer',
            display: 'flex',
            alignItems: 'center',
          }}
          title="縮小"
        >
          <ZoomOut size={12} />
        </button>
        <span style={{ fontSize: 10, color: '#e5e5e5', minWidth: 40, textAlign: 'center', fontFamily: 'monospace' }}>
          {zoomMode === 'fit' && Math.abs(zoom - 1) < 0.005 ? 'FIT' : `${Math.round(zoom * 100)}%`}
        </span>
        <button
          type="button"
          onClick={() =>
            setZoom((z) => {
              const step = z >= 2.0 ? 0.5 : 0.25;
              return Math.min(8.0, +(z + step).toFixed(2));
            })
          }
          style={{
            background: '#262626',
            border: '1px solid #404040',
            borderRadius: 3,
            color: '#d4d4d4',
            padding: '3px 5px',
            cursor: 'pointer',
            display: 'flex',
            alignItems: 'center',
          }}
          title="放大（向量無失真最高 800%）"
        >
          <ZoomIn size={12} />
        </button>
      </div>

      <div
        ref={viewportRef}
        onMouseDown={(e) => {
          setDragging(true);
          setDragStart({ x: e.clientX - pan.x, y: e.clientY - pan.y });
        }}
        onMouseMove={(e) => {
          if (!dragging) return;
          setPan({ x: e.clientX - dragStart.x, y: e.clientY - dragStart.y });
        }}
        onMouseUp={() => setDragging(false)}
        onMouseLeave={() => setDragging(false)}
        style={{
          flex: 1,
          minHeight: 0,
          minWidth: 0,
          overflow: 'hidden',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          padding: zoomMode === 'fit' && !naturalSize ? 12 : 0,
          boxSizing: 'border-box',
          cursor: dragging ? 'grabbing' : 'grab',
          userSelect: 'none',
        }}
      >
        {loadErr || !effectiveSrc ? (
          <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 6, color: '#a3a3a3', fontSize: 12, padding: 16 }}>
            <AlertCircle size={18} color="#f59e0b" />
            <span>{emptyText || '無法載入此圖面預覽'}</span>
          </div>
        ) : (
          <img
            src={effectiveSrc}
            alt={alt}
            draggable={false}
            onLoad={(e) => {
              const img = e.currentTarget;
              if (img.naturalWidth > 0 && img.naturalHeight > 0) {
                setNaturalSize({ w: img.naturalWidth, h: img.naturalHeight });
              }
            }}
            onError={() => {
              if (!useFallback && fallbackSrc && fallbackSrc !== src) {
                setUseFallback(true);
                setNaturalSize(null);
              } else {
                setLoadErr(true);
              }
            }}
            style={imgStyle}
          />
        )}
      </div>
    </div>
  );
}

function V4DrawingViewport2D({
  result,
  compareOptions = [],
  renderTheme,
  isRendering = false,
  historyItems = [],
  onSelectHistoryItem,
  onDeleteHistoryItem,
  onOpenSaveRefModal,
  onChangeRenderTheme,
  onBackTo3D,
}: {
  result: V3RenderResult;
  compareOptions?: V3CompareReferenceOption[];
  renderTheme: 'dark' | 'light';
  isRendering?: boolean;
  historyItems?: V3RenderHistoryItem[];
  onSelectHistoryItem?: (historyId: string) => void;
  onDeleteHistoryItem?: (historyId: string) => void;
  onOpenSaveRefModal?: () => void;
  onChangeRenderTheme: (theme: 'dark' | 'light') => void;
  onBackTo3D: () => void;
}) {
  const hasCompare = compareOptions.length > 0;
  const [compareMode, setCompareMode] = useState<boolean>(false);
  const [activeRefId, setActiveRefId] = useState<string>(compareOptions[0]?.id || '');
  const [historyMenuOpen, setHistoryMenuOpen] = useState<boolean>(false);

  useEffect(() => {
    if (compareOptions.length > 0 && !compareOptions.some((o) => o.id === activeRefId)) {
      setActiveRefId(compareOptions[0].id);
    }
    if (compareOptions.length === 0) {
      setCompareMode(false);
    }
  }, [compareOptions, activeRefId, result.render_id]);

  const activeRef = compareOptions.find((o) => o.id === activeRefId) || compareOptions[0] || null;
  const audit = result.audit;
  const scaleLabel = result.paper_scale_label || (result.paper_scale ? `${result.paper_scale}:1` : 'AUTO');
  const renderedViews =
    Array.isArray(result.rendered_views) && result.rendered_views.length > 0
      ? result.rendered_views
      : result.views || [];

  const darkSvgUrl =
    result.svg_dark_url ||
    result.files.svg_dark ||
    (result.render_theme !== 'light' ? result.svg_url || result.files.svg : undefined) ||
    '';
  const darkPngUrl =
    result.png_dark_url ||
    result.files.png_dark ||
    (result.render_theme !== 'light' ? result.png_url || result.files.png : undefined) ||
    result.files.png ||
    '';
  const lightSvgUrl =
    result.svg_light_url ||
    result.files.svg_light ||
    (result.render_theme === 'light' ? result.svg_url || result.files.svg : undefined) ||
    '';
  const lightPngUrl =
    result.png_light_url ||
    result.files.png_light ||
    (result.render_theme === 'light' ? result.png_url || result.files.png : undefined) ||
    result.files.png ||
    '';

  const primaryRawUrl =
    renderTheme === 'dark'
      ? darkSvgUrl || darkPngUrl || result.svg_url || result.files.svg || ''
      : lightSvgUrl || lightPngUrl || result.svg_url || result.files.svg || '';
  const fallbackRawUrl = renderTheme === 'dark' ? darkPngUrl : lightPngUrl;

  const activeSrc = withRenderCacheBust(primaryRawUrl, result.render_id);
  const activeFallbackSrc =
    fallbackRawUrl && fallbackRawUrl !== primaryRawUrl
      ? withRenderCacheBust(fallbackRawUrl, result.render_id)
      : undefined;
  const isDarkTheme = renderTheme === 'dark';
  const canvasBg = isDarkTheme ? '#0b0f14' : '#e5e7eb';
  const imgBg = isDarkTheme ? '#0b0f14' : '#ffffff';

  return (
    <div style={{ position: 'relative', display: 'flex', flexDirection: 'column', width: '100%', height: '100%', minHeight: 0, background: '#0f0f0f' }}>
      {isRendering && (
        <div
          role="status"
          style={{
            position: 'absolute',
            top: 52,
            left: '50%',
            transform: 'translateX(-50%)',
            zIndex: 25,
            display: 'flex',
            alignItems: 'center',
            gap: 8,
            padding: '7px 14px',
            background: '#171717',
            border: '1px solid #2563eb',
            borderRadius: 4,
            color: '#f5f5f5',
            fontSize: 12,
            fontWeight: 600,
            boxShadow: '0 6px 18px rgba(0, 0, 0, 0.5)',
            pointerEvents: 'none',
          }}
        >
          <Loader2 size={14} color="#60a5fa" className="animate-spin" />
          <span>正在重新生成多視圖 2D 工程圖...</span>
        </div>
      )}
      {/* Top 2D Preview Toolbar */}
      <div
        style={{
          minHeight: 44,
          background: '#171717',
          borderBottom: '1px solid #262626',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          padding: '6px 12px',
          gap: 8,
          flexWrap: 'wrap',
          flexShrink: 0,
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
          <button
            type="button"
            onClick={onBackTo3D}
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 5,
              padding: '5px 10px',
              background: '#262626',
              border: '1px solid #404040',
              borderRadius: 4,
              color: '#f5f5f5',
              cursor: 'pointer',
              fontSize: 12,
              flexShrink: 0,
            }}
          >
            <ArrowLeft size={14} />
            <span>返回 3D 檢視</span>
          </button>
          <span style={{ fontSize: 11, color: '#a3a3a3', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
            1:1 mm · 比例 <strong style={{ color: '#f5f5f5' }}>{scaleLabel}</strong>
            {result.layout_strategy ? ` · ${result.layout_strategy}` : ''} · 視圖{' '}
            {renderedViews.map((v) => VIEW_SHORT_LABELS[v.toLowerCase()] || v.toUpperCase()).join('/')}
          </span>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0, flexWrap: 'wrap' }}>
          {/* Instant CAD Dark / Light Print Theme Toggle (Defaults to Dark) */}
          <div
            style={{ display: 'flex', border: '1px solid #404040', borderRadius: 4, overflow: 'hidden' }}
            title="即時切換 2D 圖面預覽背景主題（CAD 深色 / 淺色列印）"
          >
            <button
              type="button"
              onClick={() => onChangeRenderTheme('dark')}
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 4,
                padding: '5px 8px',
                border: 'none',
                background: isDarkTheme ? '#2563eb' : '#262626',
                color: isDarkTheme ? '#ffffff' : '#d4d4d4',
                cursor: 'pointer',
                fontSize: 11,
                fontWeight: 600,
              }}
            >
              <Moon size={12} />
              <span>CAD 深色</span>
            </button>
            <button
              type="button"
              onClick={() => onChangeRenderTheme('light')}
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 4,
                padding: '5px 8px',
                border: 'none',
                borderLeft: '1px solid #404040',
                background: !isDarkTheme ? '#2563eb' : '#262626',
                color: !isDarkTheme ? '#ffffff' : '#d4d4d4',
                cursor: 'pointer',
                fontSize: 11,
                fontWeight: 600,
              }}
            >
              <Sun size={12} />
              <span>淺色列印</span>
            </button>
          </div>

          {hasCompare && (
            <div style={{ display: 'flex', border: '1px solid #404040', borderRadius: 4, overflow: 'hidden' }}>
              <button
                type="button"
                onClick={() => setCompareMode(true)}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 4,
                  padding: '5px 8px',
                  border: 'none',
                  background: compareMode ? '#2563eb' : '#262626',
                  color: compareMode ? '#ffffff' : '#d4d4d4',
                  cursor: 'pointer',
                  fontSize: 11,
                  fontWeight: 600,
                }}
              >
                <Columns2 size={13} />
                <span>原圖對照</span>
              </button>
              <button
                type="button"
                onClick={() => setCompareMode(false)}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 4,
                  padding: '5px 8px',
                  border: 'none',
                  borderLeft: '1px solid #404040',
                  background: !compareMode ? '#2563eb' : '#262626',
                  color: !compareMode ? '#ffffff' : '#d4d4d4',
                  cursor: 'pointer',
                  fontSize: 11,
                  fontWeight: 600,
                }}
              >
                <Square size={12} />
                <span>單圖檢視</span>
              </button>
            </div>
          )}

          {onOpenSaveRefModal && (
            <button
              type="button"
              onClick={onOpenSaveRefModal}
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 5,
                padding: '5px 10px',
                background: result.saved_snapshot_id ? '#14532d' : '#1e3a8a',
                border: result.saved_snapshot_id ? '1px solid #16a34a' : '1px solid #2563eb',
                borderRadius: 4,
                color: '#ffffff',
                cursor: 'pointer',
                fontSize: 11,
                fontWeight: 600,
              }}
            >
              {result.saved_snapshot_id ? <BookmarkCheck size={13} /> : <BookmarkPlus size={13} />}
              <span>{result.saved_snapshot_id ? '已納入參考庫（更新）' : '儲存納入參考庫'}</span>
            </button>
          )}
          {historyItems.length > 0 && onSelectHistoryItem && (
            <div style={{ position: 'relative' }}>
              <button
                type="button"
                onClick={() => setHistoryMenuOpen((prev) => !prev)}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 5,
                  padding: '5px 9px',
                  background: historyMenuOpen ? '#2563eb' : '#262626',
                  border: '1px solid #404040',
                  borderRadius: 4,
                  color: '#e5e5e5',
                  cursor: 'pointer',
                  fontSize: 11,
                  fontWeight: 600,
                }}
              >
                <History size={13} />
                <span>歷史出圖 ({historyItems.length})</span>
              </button>
              {historyMenuOpen && (
                <div
                  style={{
                    position: 'absolute',
                    top: 'calc(100% + 4px)',
                    right: 0,
                    width: 310,
                    maxHeight: 320,
                    overflowY: 'auto',
                    background: '#171717',
                    border: '1px solid #404040',
                    borderRadius: 6,
                    padding: 6,
                    zIndex: 80,
                    display: 'flex',
                    flexDirection: 'column',
                    gap: 4,
                  }}
                >
                  <div style={{ fontSize: 10, color: '#a3a3a3', padding: '2px 6px 4px', borderBottom: '1px solid #262626' }}>
                    本零件自動保存紀錄（不參與推薦 · 點擊可切換預覽）
                  </div>
                  {historyItems.map((h) => {
                    const isCur = Boolean(result.history_id && h.history_id === result.history_id) || h.render_id === result.render_id;
                    return (
                      <div
                        key={h.history_id}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 6,
                          padding: '6px 8px',
                          borderRadius: 4,
                          background: isCur ? '#172554' : '#202020',
                          border: isCur ? '1px solid #2563eb' : '1px solid #2e2e2e',
                        }}
                      >
                        <button
                          type="button"
                          onClick={() => {
                            setHistoryMenuOpen(false);
                            onSelectHistoryItem(h.history_id);
                          }}
                          style={{
                            flex: 1,
                            minWidth: 0,
                            textAlign: 'left',
                            background: 'transparent',
                            border: 'none',
                            color: '#f5f5f5',
                            cursor: 'pointer',
                            padding: 0,
                          }}
                        >
                          <div style={{ fontSize: 11, fontWeight: 600, display: 'flex', alignItems: 'center', gap: 5 }}>
                            <span>比例 {h.paper_scale_label || '-'} · {h.dimension_count} 標註</span>
                            {h.saved_to_ref_db && (
                              <span style={{ fontSize: 9, padding: '1px 4px', borderRadius: 3, background: '#14532d', color: '#86efac' }}>
                                已入庫
                              </span>
                            )}
                          </div>
                          <div style={{ fontSize: 10, color: '#a3a3a3', marginTop: 2 }}>
                            {new Date(h.created_at).toLocaleString()}
                          </div>
                        </button>
                        {onDeleteHistoryItem && (
                          <button
                            type="button"
                            title="刪除此歷史紀錄"
                            onClick={(e) => {
                              e.stopPropagation();
                              onDeleteHistoryItem(h.history_id);
                            }}
                            style={{ background: '#3f1d1d', border: '1px solid #7f1d1d', color: '#fca5a5', borderRadius: 3, padding: '4px 5px', cursor: 'pointer' }}
                          >
                            <Trash2 size={11} />
                          </button>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}
          {result.files.dxf && (
            <a
              href={result.files.dxf}
              download
              title="下載 AutoCAD 雙空間標準 DXF（Model 與配置頁籤皆為完整 A3 圖面）"
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 5,
                padding: '5px 10px',
                background: '#2563eb',
                borderRadius: 4,
                color: '#ffffff',
                textDecoration: 'none',
                fontSize: 11,
                fontWeight: 600,
              }}
            >
              <Download size={13} />
              <span>下載 DXF</span>
            </a>
          )}
          {result.files.dxf_paperspace && result.files.dxf_paperspace !== result.files.dxf && (
            <a
              href={result.files.dxf_paperspace}
              download
              title="下載桌機 AutoCAD 傳統多視埠配置版 DXF（開啟後切換至 V3_ENGINEERING_SHEET 配置分頁；AutoCAD 網頁版 View-only 建議使用「下載 DXF」）"
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 4,
                padding: '5px 8px',
                background: '#262626',
                border: '1px solid #404040',
                borderRadius: 4,
                color: '#d4d4d4',
                textDecoration: 'none',
                fontSize: 11,
              }}
            >
              <Download size={12} />
              <span>配置版 DXF</span>
            </a>
          )}
          {result.files.pdf && (
            <a
              href={result.files.pdf}
              target="_blank"
              rel="noreferrer"
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 5,
                padding: '5px 9px',
                background: '#262626',
                border: '1px solid #404040',
                borderRadius: 4,
                color: '#e5e5e5',
                textDecoration: 'none',
                fontSize: 11,
              }}
            >
              <FileText size={13} />
              <span>檢視 PDF</span>
            </a>
          )}
        </div>
      </div>

      {/* Main 2D Canvas Area */}
      {compareMode && activeRef ? (
        <div style={{ flex: 1, display: 'flex', overflow: 'hidden', minHeight: 0 }}>
          <div style={{ flex: 1, display: 'flex', flexDirection: 'column', borderRight: '1px solid #333333', minWidth: 0, minHeight: 0 }}>
            <div style={{ background: '#171717', borderBottom: '1px solid #262626', padding: '6px 10px', display: 'flex', flexDirection: 'column', gap: 4 }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                  <span style={{ padding: '2px 6px', borderRadius: 3, fontSize: 10, fontWeight: 700, background: '#262626', border: '1px solid #404040', color: '#f5f5f5', flexShrink: 0 }}>
                    參考原圖 · {activeRef.badgeText}
                  </span>
                  <span style={{ fontSize: 12, fontWeight: 600, color: '#f5f5f5', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                    {activeRef.title}
                  </span>
                </div>
                {compareOptions.length > 1 && (
                  <div style={{ display: 'flex', gap: 4, flexShrink: 0 }}>
                    {compareOptions.map((opt) => (
                      <button
                        key={opt.id}
                        type="button"
                        onClick={() => setActiveRefId(opt.id)}
                        style={{
                          padding: '2px 7px',
                          borderRadius: 3,
                          fontSize: 10,
                          fontWeight: 600,
                          border: activeRef.id === opt.id ? '1px solid #2563eb' : '1px solid #404040',
                          background: activeRef.id === opt.id ? '#2563eb' : '#262626',
                          color: activeRef.id === opt.id ? '#ffffff' : '#d4d4d4',
                          cursor: 'pointer',
                        }}
                      >
                        {opt.tabLabel}
                      </button>
                    ))}
                  </div>
                )}
              </div>
              <div style={{ fontSize: 11, color: '#a3a3a3', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {activeRef.subtitle}
              </div>
            </div>
            <V4PanZoomPane
              src={activeRef.url}
              alt={activeRef.title}
              resetKey={activeRef.id}
              canvasBg="#0b0f14"
              imgBg="#0b0f14"
              emptyText="找不到此參考圖面的向量預覽"
            />
          </div>

          <div style={{ flex: 1, display: 'flex', flexDirection: 'column', minWidth: 0, minHeight: 0 }}>
            <div style={{ background: '#171717', borderBottom: '1px solid #262626', padding: '6px 10px', display: 'flex', flexDirection: 'column', gap: 4 }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                  <span style={{ padding: '2px 6px', borderRadius: 3, fontSize: 10, fontWeight: 700, background: '#2563eb', color: '#ffffff' }}>
                    自動出圖
                  </span>
                  <span style={{ fontSize: 12, fontWeight: 600, color: '#f5f5f5' }}>
                    {result.part_name}（比例 {scaleLabel}）
                  </span>
                </div>
                {audit && (
                  <span style={{ display: 'flex', alignItems: 'center', gap: 4, fontSize: 11, color: audit.passed ? '#22c55e' : '#ef4444', fontWeight: 600 }}>
                    <ShieldCheck size={13} />
                    <span>
                      {audit.dimension_count} 標註 · {audit.text_collision_pairs.length}/{audit.leader_text_intersection_count}/{audit.dimensions_inside_body_count}
                    </span>
                  </span>
                )}
              </div>
              <div style={{ fontSize: 11, color: '#a3a3a3' }}>
                視圖：{renderedViews.join(' / ')} · 預設適應全圖，滾輪縮放拖曳比對細節
              </div>
            </div>
            <V4PanZoomPane
              src={activeSrc}
              fallbackSrc={activeFallbackSrc}
              alt="Engineering Drawing"
              resetKey={result.render_id}
              canvasBg={canvasBg}
              imgBg={imgBg}
            />
          </div>
        </div>
      ) : (
        <V4PanZoomPane
          src={activeSrc}
          fallbackSrc={activeFallbackSrc}
          alt="Engineering Drawing"
          resetKey={result.render_id}
          canvasBg={canvasBg}
          imgBg={imgBg}
        />
      )}

      {/* Bottom QA Audit Telemetry Strip */}
      {audit && (
        <div
          style={{
            height: 34,
            background: '#171717',
            borderTop: '1px solid #262626',
            padding: '0 12px',
            display: 'flex',
            alignItems: 'center',
            gap: 14,
            fontSize: 11,
            color: '#d4d4d4',
            overflowX: 'auto',
            flexShrink: 0,
          }}
        >
          <span style={{ display: 'flex', alignItems: 'center', gap: 4, color: audit.passed ? '#22c55e' : '#ef4444', fontWeight: 600, flexShrink: 0 }}>
            <CheckCircle2 size={13} />
            <span>
              {audit.gates_total
                ? `${audit.passed ? 'V5 品質稽核通過' : '稽核警示'} (${audit.gates_passed_count ?? 0}/${audit.gates_total})`
                : (audit.passed ? 'V3 品質稽核通過' : '稽核警示')}
            </span>
          </span>
          <span>1:1 mm: {audit.units_mm ? 'OK' : 'FAIL'}</span>
          <span>標註數: {audit.dimension_count}</span>
          <span>碰撞: {audit.text_collision_pairs.length}</span>
          <span>引線切穿文字: {audit.leader_text_intersection_count}</span>
          <span>輪廓內標註: {audit.dimensions_inside_body_count}</span>
          <span>中心線: {audit.centerline_count}</span>
          <span>真實圓弧: {audit.circle_arc_entity_count}</span>
          <span>DXF Error/Fix: {audit.audit_error_count}/{audit.audit_fix_count}</span>
          {result.cache_hit && (
            <span style={{ color: '#38bdf8', fontWeight: 600 }}>歷史快取秒載（未消耗算力）</span>
          )}
          {result.saved_snapshot_id && (
            <span style={{ color: '#86efac', fontWeight: 600 }}>
              已儲存納入{result.saved_to_ref_db === 'company' ? '公司' : result.saved_to_ref_db === 'customer' ? '客戶' : '個人'}參考庫
            </span>
          )}
        </div>
      )}
    </div>
  );
}

const FILTER_TABS: ReadonlyArray<[string, string]> = [
  ['all', '全部'],
  ['selected', '已選'],
  ['shaft', '軸段'],
  ['hole', '孔群'],
  ['thickness', '厚度'],
  ['chamfer', '倒角'],
  ['angle', '角度'],
  ['datum_ring', '基準/同軸'],
  ['custom', '自由點面'],
];

const TIER_COLORS: Record<string, { bg: string; border: string; text: string }> = {
  TIER_1_PERSONAL: { bg: '#14291f', border: '#15803d', text: '#86efac' },
  TIER_2_CUSTOMER: { bg: '#172554', border: '#1d4ed8', text: '#93c5fd' },
  TIER_3_COMPANY_SIMILAR: { bg: '#1e1b4b', border: '#4338ca', text: '#c7d2fe' },
  TIER_4_ISO_STANDARD: { bg: '#262112', border: '#a16207', text: '#fde047' },
  TIER_5_GENERAL: { bg: '#262626', border: '#404040', text: '#a3a3a3' },
};

function tierLabel(tier?: string): string {
  switch (tier) {
    case 'TIER_1_PERSONAL': return '個人記憶';
    case 'TIER_2_CUSTOMER': return '客戶記憶';
    case 'TIER_3_COMPANY_SIMILAR': return '公司圖庫';
    case 'TIER_4_ISO_STANDARD': return 'ISO 標準';
    case 'TIER_5_GENERAL': return '一般公差';
    default: return tier || '待推薦';
  }
}

function formatSectionReason(reason?: string): string {
  switch (reason) {
    case 'rotational_impeller_or_casing':
      return '旋轉葉輪／外框件，建議開啟剖面 A-A 顯示內部孔階';
    case 'coaxial_stepped_internal_bore':
      return '偵測到同軸階梯內孔／沉頭孔，建議開啟剖面 A-A';
    case 'coaxial_bore_with_stepped_hub':
      return '偵測到同軸內孔與階梯輪轂結構，建議開啟剖面 A-A';
    case 'rotational_hollow_part':
      return '旋轉對稱中空件，建議開啟剖面 A-A';
    case 'solid_shaft_no_internal_bore':
      return '實心軸件無內部同軸孔，預設不需剖面視圖';
    case 'thin_plate_no_deep_stepped_bore':
      return '薄板件無深階梯內孔，預設不需剖面視圖';
    case 'no_internal_stepped_geometry':
      return '無內部階梯幾何結構，預設不需剖面視圖';
    default:
      return reason || '';
  }
}

function extractApiError(err: any, fallback: string): string {
  const detail = err?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (detail && typeof detail === 'object') {
    if (typeof detail.message === 'string') return detail.message;
    try { return JSON.stringify(detail); } catch { /* ignore */ }
  }
  return err?.message || fallback;
}

export function V3AagWorkbenchPanel({
  modelId,
  partId,
  partName,
  isAdmin,
  candidateEngine,
  onSelectEngine,
  onReanalyzeWholeModel,
  isSubmittingModelReanalysis = false,
  hasMultiPartAssembly = false,
  onSelectFullAssembly,
  onSwitchToFullAssembly,
  onBusyStateChange,
}: Props) {
  const [stats, setStats] = useState<V3StatsResponse | null>(null);
  const [customers, setCustomers] = useState<V3CustomerItem[]>([]);
  const [selectedCustomerId, setSelectedCustomerId] = useState<string>('');
  const [creatingCustomer, setCreatingCustomer] = useState(false);
  const [newCustomerName, setNewCustomerName] = useState('');

  const [analysis, setAnalysis] = useState<V3AnalysisResponse | null>(null);
  const [mesh, setMesh] = useState<V3FaceIndexedMesh | null>(null);
  const [isLoadingAnalysis, setIsLoadingAnalysis] = useState(false);
  const [isLoadingMesh, setIsLoadingMesh] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [statusToast, setStatusToast] = useState<string | null>(null);

  const [customIntents, setCustomIntents] = useState<V3DimensionIntent[]>([]);
  const [selectedIntentIds, setSelectedIntentIds] = useState<Set<string>>(new Set());
  const [hoveredIntentId, setHoveredIntentId] = useState<string | null>(null);
  const [expandedIntentIds, setExpandedIntentIds] = useState<Set<string>>(new Set());
  const [overrides, setOverrides] = useState<Record<string, IntentOverride>>({});

  const [materialProcess, setMaterialProcess] = useState<string>('UNSPECIFIED');
  const [includeCompanyCases, setIncludeCompanyCases] = useState<boolean>(true);
  const [enabledViews, setEnabledViews] = useState<string[]>(['front', 'right', 'top']);
  const [viewTopologyBadge, setViewTopologyBadge] = useState<string | null>(null);
  const [appliedGeneralTolTable, setAppliedGeneralTolTable] = useState<V3GeneralToleranceRow[] | null>(null);
  const [appliedProcessCallouts, setAppliedProcessCallouts] = useState<V3ProcessCalloutItem[]>([]);
  const [approvedProcessCalloutKeys, setApprovedProcessCalloutKeys] = useState<Set<string>>(new Set());
  const [appliedViewAlignmentPlan, setAppliedViewAlignmentPlan] = useState<Record<string, any> | null>(null);
  const [appliedUnmatchedCases, setAppliedUnmatchedCases] = useState<V3CompanyUnmatchedCase[]>([]);
  const [showAppliedUnmatched, setShowAppliedUnmatched] = useState<boolean>(false);
  const [renderTheme, setRenderTheme] = useState<'dark' | 'light'>('dark');
  const [rightTab, setRightTab] = useState<'dimensions' | 'notes' | 'derived'>('dimensions');
  const [v4Summary, setV4Summary] = useState<{
    includedNotes: number;
    pendingNotes: number;
    derivedCount: number;
  }>({ includedNotes: 0, pendingNotes: 0, derivedCount: 0 });
  const [simplifiedViews, setSimplifiedViews] = useState<boolean>(false);
  const [forceRerender, setForceRerender] = useState<boolean>(false);
  const [referenceSourceMode, setReferenceSourceMode] = useState<V3ReferenceSourceMode>('COMPANY_ONLY');
  const [partRenderHistory, setPartRenderHistory] = useState<V3RenderHistoryItem[]>([]);
  const [activeQueueJob, setActiveQueueJob] = useState<V3RenderJobStatus | null>(null);
  const [saveRefModalOpen, setSaveRefModalOpen] = useState<boolean>(false);
  const [saveRefDisplayName, setSaveRefDisplayName] = useState<string>('');
  const [saveRefTargetDb, setSaveRefTargetDb] = useState<V3TargetDb>('personal');
  const [saveRefCustomerId, setSaveRefCustomerId] = useState<string>('');
  const [saveRefNewCustomer, setSaveRefNewCustomer] = useState<string>('');
  const [isSavingRef, setIsSavingRef] = useState<boolean>(false);

  const [recommendations, setRecommendations] = useState<Record<string, V3ToleranceRecommendation>>({});
  const [isRecommending, setIsRecommending] = useState(false);
  const [isApplyingDrawing, setIsApplyingDrawing] = useState(false);
  const [appliedRefDrawing, setAppliedRefDrawing] = useState<V3SimilarDrawing | null>(null);
  const [appliedDrawingNotes, setAppliedDrawingNotes] = useState<string[]>([]);
  const [similarSourceFilter, setSimilarSourceFilter] = useState<'all' | 'customer' | 'personal' | 'company'>('company');
  const [similarCustomerFilter, setSimilarCustomerFilter] = useState<string>('all');
  const lastSimilarResetKeyRef = useRef<string>('');
  const [companyApplyModal, setCompanyApplyModal] = useState<{
    sourceDrawing: V3SimilarDrawing;
    preview: V3ApplyCompanyDrawingResponse;
    checkedIntentIds: Set<string>;
    showUnmatched: boolean;
  } | null>(null);

  const [isRendering, setIsRendering] = useState(false);
  const [renderResult, setRenderResult] = useState<V3RenderResult | null>(null);
  const [loadStageLabel, setLoadStageLabel] = useState<string | null>(null);
  const [displaySurface, setDisplaySurface] = useState<'2d' | '3d'>('2d');
  const [autoGenStep, setAutoGenStep] = useState<0 | 1 | 2 | 3>(0);
  const [autoRouteNotice, setAutoRouteNotice] = useState<string | null>(null);

  // Per-part session cache, abort controller, sequence guard & live refs
  const partCacheRef = useRef<Map<string, PartCacheSnapshot>>(new Map());
  const didAutoRouteAssemblyRef = useRef<Set<string>>(new Set());
  const cachedModelIdRef = useRef<string>('');
  const activeCacheKeyRef = useRef<string | null>(null);
  const prevCustomerIdRef = useRef<string>('');
  const abortCtrlRef = useRef<AbortController | null>(null);
  const toastTimeoutRef = useRef<number | null>(null);
  const reqSeqRef = useRef<number>(0);
  const onBusyStateChangeRef = useRef(onBusyStateChange);
  onBusyStateChangeRef.current = onBusyStateChange;
  const onSelectFullAssemblyRef = useRef(onSelectFullAssembly);
  onSelectFullAssemblyRef.current = onSelectFullAssembly;
  const onSwitchToFullAssemblyRef = useRef(onSwitchToFullAssembly);
  onSwitchToFullAssemblyRef.current = onSwitchToFullAssembly;
  const hasMultiPartAssemblyRef = useRef(hasMultiPartAssembly);
  hasMultiPartAssemblyRef.current = hasMultiPartAssembly;
  const renderThemeRef = useRef(renderTheme);
  renderThemeRef.current = renderTheme;
  const simplifiedViewsRef = useRef(simplifiedViews);
  simplifiedViewsRef.current = simplifiedViews;
  const partNameRef = useRef(partName);
  partNameRef.current = partName;
  const [customDrawingTitle, setCustomDrawingTitle] = useState<string>(partName || partId);
  const customDrawingTitleRef = useRef(customDrawingTitle);
  customDrawingTitleRef.current = customDrawingTitle;

  useEffect(() => {
    setCustomDrawingTitle(partName || partId);
  }, [modelId, partId, partName]);

  const triggerFullAssemblySwitch = useCallback((force = false) => {
    if (onSwitchToFullAssemblyRef.current) {
      onSwitchToFullAssemblyRef.current({ force });
    } else {
      onSelectFullAssemblyRef.current?.();
    }
  }, []);

  const latestStateRef = useRef<PartCacheSnapshot>({
    analysis: null,
    mesh: null,
    selectedIntentIds: new Set(),
    overrides: {},
    recommendations: {},
    customIntents: [],
    enabledViews: ['front', 'right', 'top'],
    viewTopologyBadge: null,
    appliedRefDrawing: null,
    appliedDrawingNotes: [],
    appliedGeneralTolTable: null,
    appliedProcessCallouts: [],
    approvedProcessCalloutKeys: new Set(),
    appliedViewAlignmentPlan: null,
    appliedUnmatchedCases: [],
    materialProcess: 'UNSPECIFIED',
    renderResult: null,
    statusToast: null,
    v4Summary: { includedNotes: 0, pendingNotes: 0, derivedCount: 0 },
  });
  latestStateRef.current = {
    analysis,
    mesh,
    selectedIntentIds,
    overrides,
    recommendations,
    customIntents,
    enabledViews,
    viewTopologyBadge,
    appliedRefDrawing,
    appliedDrawingNotes,
    appliedGeneralTolTable,
    appliedProcessCallouts,
    approvedProcessCalloutKeys,
    appliedViewAlignmentPlan,
    appliedUnmatchedCases,
    materialProcess,
    renderResult,
    statusToast,
    v4Summary,
  };

  useEffect(() => {
    setSimilarCustomerFilter(selectedCustomerId || 'all');
  }, [selectedCustomerId]);

  useEffect(() => {
    const partResetKey = `${modelId}::${partId}`;
    if (lastSimilarResetKeyRef.current === partResetKey) return;
    const allSims = analysis?.similar_drawings || [];
    if (!analysis) return;
    lastSimilarResetKeyRef.current = partResetKey;
    if (allSims.length === 0) {
      setSimilarSourceFilter('company');
      return;
    }
    const hasCompany = allSims.some((s) => s.source_type === 'COMPANY_HISTORICAL');
    setSimilarSourceFilter(hasCompany ? 'company' : 'all');
  }, [analysis, modelId, partId]);

  const isPartBusy =
    loadStageLabel !== null || isLoadingAnalysis || isRendering || isApplyingDrawing;
  const effectiveBusyLabel =
    loadStageLabel ||
    (isLoadingAnalysis
      ? '正在解析 3D 特徵...'
      : isApplyingDrawing
        ? '套用最相似歷史圖面規則...'
        : isRendering
          ? '正在生成 V4 工程圖...'
          : '');

  useEffect(() => {
    onBusyStateChangeRef.current?.(isPartBusy, effectiveBusyLabel || undefined);
  }, [isPartBusy, effectiveBusyLabel]);

  useEffect(() => {
    return () => {
      abortCtrlRef.current?.abort();
      abortCtrlRef.current = null;
      if (toastTimeoutRef.current !== null) {
        window.clearTimeout(toastTimeoutRef.current);
        toastTimeoutRef.current = null;
      }
      reqSeqRef.current += 1;
      onBusyStateChangeRef.current?.(false);
    };
  }, []);

  // 3D viewport state
  const [interactionMode, setInteractionMode] = useState<'feature' | 'face_pick'>('feature');
  const [categoryFilter3D, setCategoryFilter3D] = useState<string>('all');
  const [pickedFaceIds, setPickedFaceIds] = useState<string[]>([]);
  const [livePickedPreview, setLivePickedPreview] = useState<V3DimensionIntent[]>([]);

  // V5.7 Surface Zones, Thermal Zones & Overlay Toggles state
  const [surfaceZones, setSurfaceZones] = useState<V3SurfaceZoneItem[]>([]);
  const [hoveredZoneId, setHoveredZoneId] = useState<string | null>(null);
  const [heatpipeThermalZones, setHeatpipeThermalZones] = useState<V3HeatpipeThermalZones | null>(null);
  const [thermalOverride, setThermalOverride] = useState<{
    heating_len_mm?: string;
    cooling_len_mm?: string;
    qin_text?: string;
  }>({});
  const [showDatumSymbols, setShowDatumSymbols] = useState<boolean>(true);
  const [showOverlayCircles, setShowOverlayCircles] = useState<boolean>(true);
  const [refDatumCount, setRefDatumCount] = useState<number>(0);
  const [refOverlayCircleCount, setRefOverlayCircleCount] = useState<number>(0);
  const [showSurfaceZonesPanel, setShowSurfaceZonesPanel] = useState<boolean>(true);

  const handleChangeInteractionMode = useCallback((mode: 'feature' | 'face_pick') => {
    setInteractionMode(mode);
    if (mode === 'face_pick') {
      setDisplaySurface('3d');
    }
  }, []);

  // Right list filters
  const [listFilter, setListFilter] = useState<string>('all');
  const [searchText, setSearchText] = useState<string>('');

  // Reference SVG modal (with interactive Pan/Zoom) & Personal memory drawer
  const [previewRefModal, setPreviewRefModal] = useState<{
    title: string;
    subtitle: string;
    url: string;
    altUrl?: string;
    altLabel?: string;
  } | null>(null);
  const [modalZoom, setModalZoom] = useState<number>(1);
  const [modalPan, setModalPan] = useState<{ x: number; y: number }>({ x: 0, y: 0 });
  const [modalDragging, setModalDragging] = useState<boolean>(false);
  const [modalDragStart, setModalDragStart] = useState<{ x: number; y: number }>({ x: 0, y: 0 });
  const [memoryDrawerOpen, setMemoryDrawerOpen] = useState(false);
  const [personalCases, setPersonalCases] = useState<V3PersonalCaseItem[]>([]);
  const [isLoadingCases, setIsLoadingCases] = useState(false);

  const allIntents = useMemo(() => {
    const base = analysis?.intents || [];
    const seen = new Set(base.map((i) => i.intent_id));
    return [...base, ...customIntents.filter((c) => !seen.has(c.intent_id))];
  }, [analysis, customIntents]);

  const clearToast = useCallback(() => {
    if (toastTimeoutRef.current !== null) {
      window.clearTimeout(toastTimeoutRef.current);
      toastTimeoutRef.current = null;
    }
    setStatusToast(null);
  }, []);

  const showToast = useCallback((msg: string) => {
    if (toastTimeoutRef.current !== null) {
      window.clearTimeout(toastTimeoutRef.current);
      toastTimeoutRef.current = null;
    }
    setStatusToast(msg);
    toastTimeoutRef.current = window.setTimeout(() => {
      toastTimeoutRef.current = null;
      setStatusToast((prev) => (prev === msg ? null : prev));
    }, 4500);
  }, []);

  const refreshStatsAndCustomers = useCallback(async () => {
    try {
      const [s, c] = await Promise.all([getV3Stats(), getV3Customers()]);
      setStats(s);
      setCustomers(c);
    } catch {
      // Non-fatal metadata fetch
    }
  }, []);

  useEffect(() => {
    refreshStatsAndCustomers();
  }, [refreshStatsAndCustomers]);

  useEffect(() => {
    const onCustomersChanged = async () => {
      try {
        const list = await getV3Customers();
        setCustomers(list);
        setSelectedCustomerId((prev) => (prev && !list.some((c) => c.customer_id === prev) ? '' : prev));
      } catch {
        // ignore transient refresh failure
      }
    };
    window.addEventListener('v3-customers-updated', onCustomersChanged);
    return () => window.removeEventListener('v3-customers-updated', onCustomersChanged);
  }, []);

  const persistCurrentPartToCache = useCallback(() => {
    const prevKey = activeCacheKeyRef.current;
    if (!prevKey) return;
    const cur = latestStateRef.current;
    if (!cur.analysis) return;
    partCacheRef.current.set(prevKey, clonePartCacheSnapshot(cur));
  }, []);

  const loadPartV3 = useCallback(
    async (opts?: { forceRefresh?: boolean }) => {
      if (!modelId || !partId) return;

      if (cachedModelIdRef.current !== modelId) {
        partCacheRef.current.clear();
        cachedModelIdRef.current = modelId;
        activeCacheKeyRef.current = null;
      }

      if (prevCustomerIdRef.current !== selectedCustomerId) {
        prevCustomerIdRef.current = selectedCustomerId;
        partCacheRef.current.clear();
        activeCacheKeyRef.current = null;
      }

      const cacheKey = `${modelId}::${partId}`;
      const forceRefresh = Boolean(opts?.forceRefresh);

      // Save outgoing part edits before switching away
      if (!forceRefresh && activeCacheKeyRef.current && activeCacheKeyRef.current !== cacheKey) {
        persistCurrentPartToCache();
      }

      // Always enter 2D surface seamlessly on any part switch (never flash 3D viewer)
      setDisplaySurface('2d');
      setInteractionMode('feature');
      if (partId !== '__full_assembly__' && partId !== '_full_assembly') {
        setAutoRouteNotice(null);
      }

      // Synchronous 0ms restore on per-part session cache hit
      if (!forceRefresh) {
        const cached = partCacheRef.current.get(cacheKey);
        if (cached && cached.analysis) {
          abortCtrlRef.current?.abort();
          abortCtrlRef.current = null;
          reqSeqRef.current += 1;
          activeCacheKeyRef.current = cacheKey;
          setErrorMsg(null);
          setCompanyApplyModal(null);
          setPickedFaceIds([]);
          setLivePickedPreview([]);
          setAutoGenStep(0);
          setLoadStageLabel(null);
          setAutoRouteNotice(null);
          setIsLoadingAnalysis(false);
          setIsLoadingMesh(false);
          setAnalysis(cached.analysis);
          setMesh(cached.mesh);
          setSelectedIntentIds(new Set(cached.selectedIntentIds));
          setOverrides({ ...cached.overrides });
          setRecommendations({ ...cached.recommendations });
          setCustomIntents([...cached.customIntents]);
          setEnabledViews([...cached.enabledViews]);
          setViewTopologyBadge(cached.viewTopologyBadge);
          setAppliedRefDrawing(cached.appliedRefDrawing);
          setAppliedDrawingNotes([...cached.appliedDrawingNotes]);
          setAppliedGeneralTolTable(
            cached.appliedGeneralTolTable ? [...cached.appliedGeneralTolTable] : null,
          );
          setAppliedProcessCallouts([...cached.appliedProcessCallouts]);
          setApprovedProcessCalloutKeys(new Set(cached.approvedProcessCalloutKeys));
          setAppliedViewAlignmentPlan(
            cached.appliedViewAlignmentPlan ? { ...cached.appliedViewAlignmentPlan } : null,
          );
          setAppliedUnmatchedCases([...cached.appliedUnmatchedCases]);
          setShowAppliedUnmatched(false);
          setMaterialProcess(cached.materialProcess);
          setRenderResult(cached.renderResult);
          setV4Summary({ ...cached.v4Summary });
          if (cached.statusToast) {
            showToast(cached.statusToast);
          } else {
            showToast(`已從快取即時載入零件「${partNameRef.current || partId}」。`);
          }
          return;
        }
      } else {
        partCacheRef.current.delete(cacheKey);
        clearV4PanelCache(modelId, partId);
      }

      abortCtrlRef.current?.abort();
      const controller = new AbortController();
      abortCtrlRef.current = controller;
      const seq = ++reqSeqRef.current;
      const isStale = () => controller.signal.aborted || seq !== reqSeqRef.current;
      activeCacheKeyRef.current = null;

      clearToast();
      setErrorMsg(null);
      setAnalysis(null);
      setMesh(null);
      setRenderResult(null);
      setAppliedRefDrawing(null);
      setAppliedDrawingNotes([]);
      setViewTopologyBadge(null);
      setAppliedGeneralTolTable(null);
      setAppliedProcessCallouts([]);
      setApprovedProcessCalloutKeys(new Set());
      setAppliedViewAlignmentPlan(null);
      setAppliedUnmatchedCases([]);
      setShowAppliedUnmatched(false);
      setV4Summary({ includedNotes: 0, pendingNotes: 0, derivedCount: 0 });
      setCompanyApplyModal(null);
      setRecommendations({});
      setCustomIntents([]);
      setSelectedIntentIds(new Set());
      setPickedFaceIds([]);
      setLivePickedPreview([]);
      setOverrides({});
      setMaterialProcess('UNSPECIFIED');
      setIsLoadingAnalysis(true);
      setIsLoadingMesh(true);
      setAutoGenStep(1);
      setLoadStageLabel(AUTO_GEN_STEPS[0].label);

      // F5 Refresh Recovery & Instant Return-from-Home Cache Check:
      // Run active-job check AND latest auto-saved render history check IN PARALLEL right at the start!
      let resumableRenderJob: V3RenderJobStatus | null = null;
      let resumableAnalyseJob: V3RenderJobStatus | null = null;
      let resumableApplyJob: V3RenderJobStatus | null = null;
      let resumedRenderPromise: Promise<V3RenderResult> | null = null;
      let prefetchedHistoryItem: {
        history_id: string;
        created_at: string;
        result: V3RenderResult;
        request_payload?: Record<string, any>;
      } | null = null;
      if (!forceRefresh) {
        const [activeRenderRes, activeAnalysisRes, latestHistRes] = await Promise.all([
          getActiveV3RenderJob(controller.signal).catch(() => ({ active: false, job: null })),
          getActiveV3AnalysisJob(controller.signal).catch(() => ({ active: false, job: null })),
          getLatestV3RenderHistory(modelId, partId, controller.signal).catch(() => ({ found: false, item: null })),
        ]);
        if (isStale()) return;
        if (
          activeRenderRes.active &&
          activeRenderRes.job &&
          activeRenderRes.job.model_id === modelId &&
          activeRenderRes.job.part_id === partId
        ) {
          resumableRenderJob = activeRenderRes.job;
          setAutoGenStep(3);
          setLoadStageLabel(AUTO_GEN_STEPS[2].label);
          setActiveQueueJob(resumableRenderJob);
          setIsRendering(true);
          resumedRenderPromise = pollV3RenderJobById(resumableRenderJob, {
            signal: controller.signal,
            onJobUpdate: (job) => {
              if (!isStale()) setActiveQueueJob(job);
            },
          });
        } else if (latestHistRes.found && latestHistRes.item?.result) {
          // Immediately show last rendered 2D drawing (~50ms) instead of flashing a 3-step loading screen!
          prefetchedHistoryItem = latestHistRes.item as any;
          setRenderResult(latestHistRes.item.result);
          setAutoGenStep(0);
          setLoadStageLabel(null);
        }
        if (
          activeAnalysisRes.active &&
          activeAnalysisRes.job &&
          activeAnalysisRes.job.model_id === modelId &&
          activeAnalysisRes.job.part_id === partId
        ) {
          if (activeAnalysisRes.job.operation === 'v3_apply_company_drawing') {
            resumableApplyJob = activeAnalysisRes.job;
          } else {
            resumableAnalyseJob = activeAnalysisRes.job;
          }
        }
      }

      let res: V3AnalysisResponse;
      try {
        if (resumableAnalyseJob) {
          setActiveQueueJob(resumableAnalyseJob);
          res = await pollV3AnalysisJobById<V3AnalysisResponse>(resumableAnalyseJob, {
            signal: controller.signal,
            keepQueueBadgeOnComplete: true,
            onJobUpdate: (job) => {
              if (!isStale() && !resumableRenderJob) setActiveQueueJob(job);
            },
          });
        } else {
          res = await analyseV3PartQueued(modelId, partId, selectedCustomerId || null, {
            force_refresh: forceRefresh,
            part_name: (customDrawingTitleRef.current || partNameRef.current || partId).trim() || partId,
            signal: controller.signal,
            onJobUpdate: (job) => {
              if (!isStale() && !resumableRenderJob) setActiveQueueJob(job);
            },
          });
        }
      } catch (err: any) {
        if (resumedRenderPromise) {
          resumedRenderPromise.catch(() => { });
        }
        if (!isStale()) {
          setActiveQueueJob(null);
          setIsRendering(false);
        }
        if (isStale() || isRequestAborted(err)) return;
        setAnalysis(null);
        setErrorMsg(extractApiError(err, 'V5.8 AAG 幾何分析失敗，請稍後再試。'));
        setIsLoadingAnalysis(false);
        setIsLoadingMesh(false);
        setAutoGenStep(0);
        setLoadStageLabel(null);
        setAutoRouteNotice(null);
        return;
      }
      if (isStale()) return;

      // Smart Assembly Auto-Routing (Approved Decision A1):
      // Runs at most ONCE per opened modelId. When a multi-part STEP opens on its initial
      // leaf part and matches a company assembly drawing (similarity >= 0.80), route directly
      // to [__full_assembly__] BEFORE wasting time rendering the incomplete single leaf part.
      if (!forceRefresh && !resumableRenderJob && !resumableApplyJob && !didAutoRouteAssemblyRef.current.has(modelId)) {
        didAutoRouteAssemblyRef.current.add(modelId);
        const isLeafPart = partId !== '__full_assembly__' && partId !== '_full_assembly';
        const canSwitchFullAssembly = Boolean(
          onSwitchToFullAssemblyRef.current || onSelectFullAssemblyRef.current,
        );
        if (hasMultiPartAssemblyRef.current && isLeafPart && canSwitchFullAssembly) {
          const topCompanyForHint = (res.similar_drawings || [])
            .filter((sd) => sd.source_type === 'COMPANY_HISTORICAL')
            .sort((a, b) => Number(b.similarity ?? 0) - Number(a.similarity ?? 0))[0];
          const hint = res.assembly_hint;
          const shouldSuggestAssembly = Boolean(
            hint && (hint.should_suggest_full_assembly ?? hint.recommended),
          );
          const hintSimilarity =
            typeof hint?.similarity === 'number'
              ? hint.similarity
              : Number(topCompanyForHint?.similarity ?? 0);
          if (shouldSuggestAssembly && hintSimilarity >= SMART_ASSEMBLY_AUTOROUTE_MIN_SIMILARITY) {
            const simPct = Math.round(hintSimilarity * 100);
            const refLabel = hint?.ref_drawing || topCompanyForHint?.drawing_file || '';
            setAutoGenStep(2);
            setLoadStageLabel('比對公司歷史圖庫並套用最佳參考...');
            setAutoRouteNotice(
              refLabel
                ? `已命中高相似度組合件原圖 ${refLabel}（${simPct}%），自動切換至 [完整組合件] 生成 2D 工程圖。`
                : `已命中高相似度組合件原圖（${simPct}%），自動切換至 [完整組合件] 生成 2D 工程圖。`,
            );
            setIsLoadingAnalysis(false);
            setIsLoadingMesh(false);
            triggerFullAssemblySwitch(true);
            return;
          }
        }
      }

      // Start loading face-indexed 3D mesh concurrently once STEP shape is cached on backend
      let resolvedMesh: V3FaceIndexedMesh | null = null;
      const meshPromise = getV3FaceMesh(modelId, partId, controller.signal, forceRefresh)
        .then((m) => {
          resolvedMesh = m;
          const snap = partCacheRef.current.get(cacheKey);
          if (snap) {
            snap.mesh = m;
          }
          if (!isStale()) {
            setMesh(m);
          }
          return m;
        })
        .catch(() => {
          if (!isStale()) {
            setMesh(null);
          }
          return null;
        })
        .finally(() => {
          if (!isStale()) {
            setIsLoadingMesh(false);
          }
        });

      const fam = res.classification?.part_family;
      const wantSection =
        typeof res.recommended_include_section === 'boolean'
          ? res.recommended_include_section
          : fam === 'CASING_RING' || fam === 'IMPELLER_BLADE';
      const defaultEnabledViews = wantSection
        ? ['front', 'right', 'top', 'section']
        : ['front', 'right', 'top'];
      const intents = res.intents || [];
      const intentMap = new Map(intents.map((i) => [i.intent_id, i]));
      const defaultSelected = new Set<string>();
      const initOverrides: Record<string, IntentOverride> = {};
      for (const it of intents) {
        // Respect backend v3_main.py deduplicated & capped default_selected (<=14);
        // never OR raw role-level habit.auto_precheck which explodes cold-start parts to 90+ dims.
        if (it.default_selected || it.selection_reason?.auto_selected) {
          defaultSelected.add(it.intent_id);
        }
        const initViews = getSelectedViewsForIntent(it);
        initOverrides[it.intent_id] = {
          view: initViews[0],
          views: initViews,
          side: it.habit?.preferred_side || it.default_side,
          fit_function: it.inherited_fit_function || 'AUTO',
          tolerance_config: it.inherited_tolerance_config || undefined,
        };
      }
      if (defaultSelected.size === 0) {
        intents.slice(0, Math.min(12, intents.length)).forEach((i) => defaultSelected.add(i.intent_id));
      }

      let finalSelectedIds = defaultSelected;
      let finalOverrides = initOverrides;
      let finalEnabledViews = defaultEnabledViews;
      let finalViewTopologyBadge: string | null = null;
      let finalGeneralTolTable: V3GeneralToleranceRow[] | null = null;
      let finalProcessCallouts: V3ProcessCalloutItem[] = [];
      let finalApprovedCalloutKeys = new Set<string>();
      let finalViewAlignmentPlan: Record<string, any> | null = null;
      let finalUnmatchedCases: V3CompanyUnmatchedCase[] = [];
      let finalMaterialProcess = 'UNSPECIFIED';
      let finalAppliedRef: V3SimilarDrawing | null = null;
      let finalSyntheticRefIntents: V3DimensionIntent[] = [];
      let finalDrawingNotes: string[] = [];
      let finalThermalOverride: { heating_len_mm?: string; cooling_len_mm?: string; qin_text?: string } = {};
      let finalSnapshotRefDrawingFile: string | null = null;
      let autoApplyTier: 'full' | 'layout' | 'snapshot' | null = null;

      const effRefMode: V3ReferenceSourceMode = res.reference_source_mode || referenceSourceMode;

      // Step 2: Mode-aware auto-apply:
      //   - COMPANY_ONLY: identical to V5.8 company historical two-tier auto-apply (zero regression!),
      //     falling back to COMPANY_SAVED_SNAPSHOT (>=0.72) only when no full-tier company DXF matches.
      //   - PERSONAL_ONLY: automatically apply top PERSONAL_SNAPSHOT / CUSTOMER_SNAPSHOT (>=0.72).
      //   - BOTH: prefer PERSONAL/CUSTOMER snapshot when exact-same-part (>=0.98), higher sim (> company + 0.02),
      //     or no company match; otherwise preserve full V5.8 company historical priority.
      const topCompany = (res.similar_drawings || [])
        .filter(
          (sd) =>
            sd.source_type === 'COMPANY_HISTORICAL' &&
            Boolean(sd.drawing_file) &&
            Number(sd.similarity ?? 0) >= AUTO_APPLY_LAYOUT_MIN_SIMILARITY,
        )
        .sort((a, b) => Number(b.similarity ?? 0) - Number(a.similarity ?? 0))[0];

      const topPersonalSnapshot = (res.similar_drawings || [])
        .filter((sd) => {
          if (sd.source_type !== 'PERSONAL_SNAPSHOT' && sd.source_type !== 'CUSTOMER_SNAPSHOT') {
            return false;
          }
          if (sd.source_type === 'CUSTOMER_SNAPSHOT' && selectedCustomerId && sd.customer_id !== selectedCustomerId) {
            return false;
          }
          return (
            Array.isArray(sd.selections) &&
            sd.selections.length > 0 &&
            Number(sd.similarity ?? 0) >= AUTO_APPLY_SNAPSHOT_MIN_SIMILARITY
          );
        })
        .sort((a, b) => {
          const aCust = selectedCustomerId && a.customer_id === selectedCustomerId ? 1 : 0;
          const bCust = selectedCustomerId && b.customer_id === selectedCustomerId ? 1 : 0;
          if (aCust !== bCust) return bCust - aCust;
          return Number(b.similarity ?? 0) - Number(a.similarity ?? 0);
        })[0];

      const topCompanySavedSnapshot = (res.similar_drawings || [])
        .filter(
          (sd) =>
            sd.source_type === 'COMPANY_SAVED_SNAPSHOT' &&
            Array.isArray(sd.selections) &&
            sd.selections.length > 0 &&
            Number(sd.similarity ?? 0) >= AUTO_APPLY_SNAPSHOT_MIN_SIMILARITY,
        )
        .sort((a, b) => Number(b.similarity ?? 0) - Number(a.similarity ?? 0))[0];

      let chosenSnapshotForAuto: V3SimilarDrawing | null = null;
      if (effRefMode === 'PERSONAL_ONLY') {
        chosenSnapshotForAuto = topPersonalSnapshot || null;
      } else if (effRefMode === 'BOTH') {
        const compSim = Number(topCompany?.similarity ?? 0);
        const persSim = Number(topPersonalSnapshot?.similarity ?? 0);
        if (
          topPersonalSnapshot &&
          (!topCompany || persSim >= 0.98 || persSim > compSim + 0.02)
        ) {
          chosenSnapshotForAuto = topPersonalSnapshot;
        } else if (!topCompany && topCompanySavedSnapshot) {
          chosenSnapshotForAuto = topCompanySavedSnapshot;
        }
      } else if (effRefMode === 'COMPANY_ONLY') {
        if ((!topCompany || Number(topCompany.similarity ?? 0) < AUTO_APPLY_COMPANY_MIN_SIMILARITY) && topCompanySavedSnapshot) {
          chosenSnapshotForAuto = topCompanySavedSnapshot;
        }
      }

      const allowAutoHistory = res.profile_preferences?.auto_load_render_history !== false;
      const canInstantRestoreHistory = Boolean(
        !forceRefresh && !resumableRenderJob && allowAutoHistory && prefetchedHistoryItem?.result,
      );

      let finalSurfaceZones: V3SurfaceZoneItem[] = Array.isArray(res.surface_zones) ? [...res.surface_zones] : [];
      let finalThermalZones: V3HeatpipeThermalZones | null = res.heatpipe_thermal_zones || null;
      let finalDatumSymCount = 0;
      let finalOverlayCircleCount = 0;

      if (canInstantRestoreHistory && prefetchedHistoryItem) {
        // Hydrate full workbench state (selections, tolerances, views, notes, surface zones, ref drawing)
        // directly from the auto-saved render history request_payload — ZERO Step 2 apply wait & ZERO re-render!
        const reqP = prefetchedHistoryItem.request_payload || {};
        const reqSels = Array.isArray(reqP.selections) ? reqP.selections : [];
        if (reqSels.length > 0) {
          const histSelected = new Set<string>();
          const histOverrides: Record<string, IntentOverride> = { ...initOverrides };
          const histCustom: V3DimensionIntent[] = [];
          for (const sel of reqSels) {
            const iid = String(sel?.intent_id || '').trim();
            if (!iid) continue;
            if (!intentMap.has(iid) && sel?.intent && typeof sel.intent === 'object') {
              histCustom.push(sel.intent as V3DimensionIntent);
            }
            if (intentMap.has(iid) || sel?.intent) {
              histSelected.add(iid);
              const rawV =
                Array.isArray(sel.views) && sel.views.length > 0
                  ? sel.views.map((v: any) => String(v))
                  : sel.view
                    ? [String(sel.view)]
                    : [];
              const sortedV = sortCanonicalViews(rawV);
              histOverrides[iid] = {
                ...(histOverrides[iid] || {}),
                ...(sortedV.length > 0 ? { view: sortedV[0], views: sortedV } : {}),
                ...(sel.side ? { side: sel.side } : {}),
                ...(typeof sel.pattern_count === 'number' && sel.pattern_count >= 1
                  ? { pattern_count: Math.trunc(sel.pattern_count) }
                  : {}),
                ...(sel.fit_function ? { fit_function: sel.fit_function } : {}),
                ...(sel.tolerance_config ? { tolerance_config: sel.tolerance_config } : {}),
                cpk_symbol: sel.cpk_symbol ?? histOverrides[iid]?.cpk_symbol ?? null,
                is_critical_cpk: Boolean(
                  sel.is_critical_cpk || sel.cpk_symbol || histOverrides[iid]?.is_critical_cpk,
                ),
              };
            }
          }
          if (histSelected.size > 0) {
            finalSelectedIds = histSelected;
            finalOverrides = histOverrides;
            finalSyntheticRefIntents = histCustom;
          }
        }
        if (Array.isArray(reqP.enabled_views) && reqP.enabled_views.length > 0) {
          const restoredViews = sortCanonicalViews(reqP.enabled_views.map((v: any) => String(v)));
          if (restoredViews.length > 0) {
            finalEnabledViews = restoredViews;
            finalViewTopologyBadge = `已從自動暫存還原 (${restoredViews.length} 視圖)`;
          }
        }
        if (Array.isArray(reqP.drawing_notes)) {
          finalDrawingNotes = reqP.drawing_notes.map((n: any) => String(n || '').trim()).filter(Boolean);
        }
        if (typeof reqP.material_process === 'string' && reqP.material_process) {
          finalMaterialProcess = reqP.material_process;
        }
        if (Array.isArray(reqP.general_tolerance_table) && reqP.general_tolerance_table.length > 0) {
          finalGeneralTolTable = [...reqP.general_tolerance_table];
        }
        if (reqP.view_alignment_plan && typeof reqP.view_alignment_plan === 'object') {
          finalViewAlignmentPlan = { ...reqP.view_alignment_plan };
        }
        if (Array.isArray(reqP.approved_process_callouts) && reqP.approved_process_callouts.length > 0) {
          finalProcessCallouts = normalizeProcessCallouts(reqP.approved_process_callouts);
          finalApprovedCalloutKeys = new Set(
            finalProcessCallouts.map((c, idx) => getProcessCalloutKey(c, idx)),
          );
        }
        if (Array.isArray(reqP.surface_zone_overrides) && reqP.surface_zone_overrides.length > 0) {
          const ovById = new Map(
            reqP.surface_zone_overrides.map((z: any) => [String(z.zone_id || ''), z]),
          );
          finalSurfaceZones = finalSurfaceZones.map((z) => {
            const ov = ovById.get(z.zone_id);
            return ov ? { ...z, label: ov.label ?? z.label, enabled: Boolean(ov.enabled) } : z;
          });
          for (const ov of reqP.surface_zone_overrides) {
            if (ov?.zone_id && !finalSurfaceZones.some((z) => z.zone_id === ov.zone_id)) {
              finalSurfaceZones.push(ov as V3SurfaceZoneItem);
            }
          }
        }
        if (reqP.thermal_zone_override && typeof reqP.thermal_zone_override === 'object') {
          const tz = reqP.thermal_zone_override;
          finalThermalOverride = {
            heating_len_mm: tz.heating_len_mm != null ? String(tz.heating_len_mm) : undefined,
            cooling_len_mm: tz.cooling_len_mm != null ? String(tz.cooling_len_mm) : undefined,
            qin_text: tz.qin_text != null ? String(tz.qin_text) : undefined,
          };
        }
        const histRefFile = typeof reqP.reference_drawing_file === 'string' ? reqP.reference_drawing_file : '';
        if (histRefFile) {
          const matchedSim = (res.similar_drawings || []).find((sd) => sd.drawing_file === histRefFile);
          if (matchedSim) {
            finalAppliedRef = matchedSim;
          }
        }
      } else {
        if (!resumableRenderJob) {
          setAutoGenStep(2);
          setLoadStageLabel(
            chosenSnapshotForAuto
              ? '套用個人／客戶參考庫最佳範本...'
              : AUTO_GEN_STEPS[1].label,
          );
        }

        if (chosenSnapshotForAuto) {
          const snapApplied = computeAppliedSnapshotState(
            chosenSnapshotForAuto,
            res,
            intents,
            intentMap,
            {
              prevOverrides: initOverrides,
              prevEnabledViews: defaultEnabledViews,
              prevMaterialProcess: 'UNSPECIFIED',
              prevSurfaceZones: finalSurfaceZones,
            },
          );
          if (snapApplied.selectedIds.size > 0) {
            finalSelectedIds = snapApplied.selectedIds;
            finalOverrides = snapApplied.overrides;
            finalEnabledViews = snapApplied.enabledViews;
            finalViewTopologyBadge = snapApplied.viewTopologyBadge;
            finalGeneralTolTable = snapApplied.generalTolTable;
            finalViewAlignmentPlan = snapApplied.viewAlignmentPlan;
            finalMaterialProcess = snapApplied.materialProcess;
            finalAppliedRef = snapApplied.appliedRefDrawing;
            finalDrawingNotes = snapApplied.drawingNotes;
            finalSurfaceZones = snapApplied.surfaceZones;
            finalSnapshotRefDrawingFile = snapApplied.referenceDrawingFile;
            if (snapApplied.thermalZoneOverride) {
              finalThermalOverride = {
                heating_len_mm:
                  snapApplied.thermalZoneOverride.heating_len_mm != null
                    ? String(snapApplied.thermalZoneOverride.heating_len_mm)
                    : undefined,
                cooling_len_mm:
                  snapApplied.thermalZoneOverride.cooling_len_mm != null
                    ? String(snapApplied.thermalZoneOverride.cooling_len_mm)
                    : undefined,
                qin_text:
                  snapApplied.thermalZoneOverride.qin_text != null
                    ? String(snapApplied.thermalZoneOverride.qin_text)
                    : undefined,
              };
            }
            autoApplyTier = 'snapshot';
          }
        }

        if (!autoApplyTier && topCompany && topCompany.drawing_file) {
          const topCompanySim = Number(topCompany.similarity ?? 0);
          const isFullTier = topCompanySim >= AUTO_APPLY_COMPANY_MIN_SIMILARITY;
          try {
            const preview = resumableApplyJob
              ? await pollV3AnalysisJobById<V3ApplyCompanyDrawingResponse>(resumableApplyJob, {
                signal: controller.signal,
                keepQueueBadgeOnComplete: true,
                onJobUpdate: (job) => {
                  if (!isStale() && !resumableRenderJob) setActiveQueueJob(job);
                },
              })
              : await applyV3CompanyDrawingQueued(
                {
                  model_id: modelId,
                  part_id: partId,
                  drawing_ref: topCompany.drawing_file,
                  customer_id: selectedCustomerId || null,
                  force_refresh: forceRefresh,
                },
                {
                  signal: controller.signal,
                  keepQueueBadgeOnComplete: true,
                  onJobUpdate: (job) => {
                    if (!isStale() && !resumableRenderJob) setActiveQueueJob(job);
                  },
                },
              );
            if (isStale()) return;
            const matched = getMatchedItemsFromPreview(preview);
            if (Array.isArray(preview.surface_zones)) {
              finalSurfaceZones = [...preview.surface_zones];
            }
            if (preview.heatpipe_thermal_zones !== undefined) {
              finalThermalZones = preview.heatpipe_thermal_zones || null;
            }
            finalDatumSymCount = Array.isArray(preview.ref_datum_symbols) ? preview.ref_datum_symbols.length : 0;
            finalOverlayCircleCount = Array.isArray(preview.ref_overlay_circles) ? preview.ref_overlay_circles.length : 0;
            if (isFullTier && matched.length > 0) {
              const computed = computeAppliedCompanyState(preview, res, intentMap, {
                sourceDrawing: topCompany,
                mode: 'replace',
                prevOverrides: initOverrides,
                prevSelectedIds: defaultSelected,
                prevEnabledViews: defaultEnabledViews,
                prevMaterialProcess: 'UNSPECIFIED',
              });
              finalSelectedIds = computed.selectedIds;
              finalOverrides = computed.overrides;
              finalEnabledViews = computed.enabledViews;
              finalViewTopologyBadge = computed.viewTopologyBadge;
              finalGeneralTolTable = computed.generalTolTable;
              finalProcessCallouts = computed.processCallouts;
              finalApprovedCalloutKeys = computed.approvedCalloutKeys;
              finalViewAlignmentPlan = computed.viewAlignmentPlan;
              finalUnmatchedCases = computed.unmatchedCases;
              finalMaterialProcess = computed.materialProcess;
              finalAppliedRef = computed.appliedRefDrawing;
              finalSyntheticRefIntents = computed.syntheticRefIntents;
              autoApplyTier = 'full';
            } else {
              // Tier 2 (0.50 <= similarity < 0.70, or >= 0.70 with 0 matched intents):
              // Inherit ONLY view topology, viewAlignmentPlan, and reference_drawing_file;
              // keep universal cold-start selected intents & safe general tolerances.
              const rawRecViews =
                Array.isArray(preview.recommended_views) && preview.recommended_views.length > 0
                  ? preview.recommended_views
                  : Array.isArray(preview.reference_view_topology?.views) &&
                    preview.reference_view_topology!.views.length > 0
                    ? (preview.reference_view_topology!.views as Array<string | { view_type?: string }>)
                      .map((v) => (typeof v === 'string' ? v : String(v?.view_type || '')))
                      .filter(Boolean)
                    : [];
              const inheritedLayoutViews = sortCanonicalViews(rawRecViews);
              if (inheritedLayoutViews.length > 0) {
                finalEnabledViews = inheritedLayoutViews;
                const housingSuffix = preview.reference_view_topology?.is_all_faces_housing ? ' · 多面殼體' : '';
                finalViewTopologyBadge = `已自動繼承參考視圖佈局 (${inheritedLayoutViews.length} 視圖${housingSuffix} · 通用安全公差)`;
              }
              if (preview.view_alignment_plan && typeof preview.view_alignment_plan === 'object') {
                finalViewAlignmentPlan = preview.view_alignment_plan;
              }
              finalAppliedRef = topCompany;
              autoApplyTier = 'layout';
            }
          } catch (err: any) {
            if (isStale() || isRequestAborted(err)) return;
            // Non-fatal: continue with universal cold-start selection
          }
        }
      }

      if (isStale()) return;

      // Batch-apply analysis & company rules together so V4NotesAndDerivedPanel mounts once with reference set
      setAnalysis(res);
      setCustomIntents(finalSyntheticRefIntents);
      setAppliedRefDrawing(finalAppliedRef);
      setSelectedIntentIds(finalSelectedIds);
      setOverrides(finalOverrides);
      setEnabledViews(finalEnabledViews);
      setViewTopologyBadge(finalViewTopologyBadge);
      setAppliedGeneralTolTable(finalGeneralTolTable);
      setAppliedProcessCallouts(finalProcessCallouts);
      setApprovedProcessCalloutKeys(finalApprovedCalloutKeys);
      setAppliedViewAlignmentPlan(finalViewAlignmentPlan);
      setAppliedUnmatchedCases(finalUnmatchedCases);
      setAppliedDrawingNotes(finalDrawingNotes);
      setMaterialProcess(finalMaterialProcess);
      setSurfaceZones(finalSurfaceZones);
      setHeatpipeThermalZones(finalThermalZones);
      setThermalOverride(finalThermalOverride);
      setRefDatumCount(finalDatumSymCount);
      setRefOverlayCircleCount(finalOverlayCircleCount);
      setShowDatumSymbols(true);
      setShowOverlayCircles(true);
      if (res.reference_source_mode) {
        setReferenceSourceMode(res.reference_source_mode);
      }
      if (res.profile_preferences?.default_render_theme) {
        setRenderTheme(res.profile_preferences.default_render_theme);
      }
      setIsLoadingAnalysis(false);
      activeCacheKeyRef.current = cacheKey;

      // Refresh per-part auto-saved render history list (non-recommending)
      listV3RenderHistory({ model_id: modelId, part_id: partId, limit: 15 })
        .then((hRes) => {
          if (!isStale()) setPartRenderHistory(hRes.items || []);
        })
        .catch(() => { });

      // Step 3: If an in-flight render job from before F5 refresh was found, await it directly!
      // Otherwise check auto-saved render history first (instant load, zero queue slot!),
      // and only queue a fresh V5.5 render if no prior completed render exists.
      let autoRenderRes: V3RenderResult | null = null;
      let autoToastMsg: string | null = null;
      if (resumedRenderPromise) {
        setAutoGenStep(3);
        setLoadStageLabel(AUTO_GEN_STEPS[2].label);
        try {
          const rendered = await resumedRenderPromise;
          if (isStale()) return;
          setIsRendering(false);
          setActiveQueueJob(null);
          autoRenderRes = rendered;
          setRenderResult(rendered);
          listV3RenderHistory({ model_id: modelId, part_id: partId, limit: 15 })
            .then((hRes) => {
              if (!isStale()) setPartRenderHistory(hRes.items || []);
            })
            .catch(() => { });
          const qaLabel = rendered.audit?.passed ? 'QA 通過' : 'QA 警示';
          autoToastMsg = `已自動銜接重新整理前之 V5.8 出圖進度並完成顯示（${qaLabel}）。`;
          showToast(autoToastMsg);
        } catch (err: any) {
          setIsRendering(false);
          setActiveQueueJob(null);
          if (isStale() || isRequestAborted(err)) return;
          setErrorMsg(
            extractApiError(err, '銜接背景出圖任務失敗，請點選下方「生成工程圖」重試。'),
          );
        }
      } else if (canInstantRestoreHistory && prefetchedHistoryItem?.result) {
        autoRenderRes = prefetchedHistoryItem.result;
        setRenderResult(autoRenderRes);
        autoToastMsg = `已從自動暫存秒載上次標註結果（比例 ${autoRenderRes.paper_scale_label || '-'} · 保留手動調整 · 未消耗伺服器算力）。`;
        showToast(autoToastMsg);
      } else if (!allowAutoHistory && prefetchedHistoryItem) {
        // User explicitly disabled auto_load_render_history in profile -> clear early preview and render fresh
        setRenderResult(null);
      }

      const mergedIntents = finalSyntheticRefIntents.length > 0
        ? [...intents, ...finalSyntheticRefIntents]
        : intents;
      const selectedIntentsList = mergedIntents.filter((i) => finalSelectedIds.has(i.intent_id));
      if (!resumedRenderPromise && !autoRenderRes && selectedIntentsList.length > 0) {
        setAutoGenStep(3);
        setLoadStageLabel(AUTO_GEN_STEPS[2].label);
        try {
          const selections = buildRenderSelections(selectedIntentsList, finalOverrides);
          const approvedCalloutsPayload = buildApprovedCalloutsPayload(
            finalProcessCallouts,
            finalApprovedCalloutKeys,
          );
          const effectiveViews = sortCanonicalViews(
            finalEnabledViews.length > 0 ? finalEnabledViews : ['front', 'right', 'top'],
          );
          const matchedSimForAuto =
            finalAppliedRef ||
            (res.similar_drawings || []).find(
              (sd) => Boolean(sd.drawing_file) && Number(sd.similarity ?? 0) >= AUTO_APPLY_LAYOUT_MIN_SIMILARITY,
            ) ||
            null;
          const refDrawingFile =
            autoApplyTier === 'snapshot'
              ? finalSnapshotRefDrawingFile
              : matchedSimForAuto?.drawing_file || null;
          const refDrawingMeta = refDrawingFile
            ? {
              drawing_file: refDrawingFile,
              similarity: matchedSimForAuto?.similarity,
              source: matchedSimForAuto?.source_label || matchedSimForAuto?.source_type || 'company_kb',
              title: matchedSimForAuto?.title_raw || '',
            }
            : null;
          const autoSzOverrides =
            autoApplyTier === 'snapshot' && finalSurfaceZones.length > 0
              ? finalSurfaceZones.map((z) => ({
                zone_id: z.zone_id,
                zone_type: z.zone_type,
                label: z.label,
                view_type: z.view_type,
                face_ids: z.face_ids,
                enabled: z.enabled,
              }))
              : null;
          const autoTzOverride =
            finalThermalOverride.heating_len_mm ||
              finalThermalOverride.cooling_len_mm ||
              finalThermalOverride.qin_text
              ? {
                heating_len_mm: finalThermalOverride.heating_len_mm
                  ? Number(finalThermalOverride.heating_len_mm)
                  : null,
                cooling_len_mm: finalThermalOverride.cooling_len_mm
                  ? Number(finalThermalOverride.cooling_len_mm)
                  : null,
                qin_text: finalThermalOverride.qin_text?.trim() || null,
              }
              : null;
          const rendered = await renderV3DrawingQueued(
            {
              model_id: modelId,
              part_id: partId,
              part_name: (customDrawingTitleRef.current || partNameRef.current || partId).trim() || partId,
              selections,
              customer_id: selectedCustomerId || null,
              material_process: finalMaterialProcess,
              drawing_notes: finalDrawingNotes,
              include_section: effectiveViews.includes('section'),
              enabled_views: effectiveViews,
              view_alignment_plan: finalViewAlignmentPlan,
              render_theme: res.profile_preferences?.default_render_theme || renderThemeRef.current,
              reference_drawing_file: refDrawingFile,
              reference_drawing_meta: refDrawingMeta,
              general_tolerance_table:
                finalGeneralTolTable && finalGeneralTolTable.length > 0 ? finalGeneralTolTable : null,
              approved_process_callouts:
                approvedCalloutsPayload.length > 0 ? approvedCalloutsPayload : null,
              surface_zone_overrides: autoSzOverrides,
              thermal_zone_override: autoTzOverride,
              simplified_views: simplifiedViewsRef.current,
              archive_to_personal: false,
              force_rerender: forceRefresh,
            },
            {
              signal: controller.signal,
              onJobUpdate: (job) => {
                if (!isStale()) setActiveQueueJob(job);
              },
            },
          );
          if (isStale()) return;
          setActiveQueueJob(null);
          autoRenderRes = rendered;
          setRenderResult(rendered);
          listV3RenderHistory({ model_id: modelId, part_id: partId, limit: 15 })
            .then((hRes) => {
              if (!isStale()) setPartRenderHistory(hRes.items || []);
            })
            .catch(() => { });
          const qaLabel = rendered.audit?.passed ? 'QA 通過' : 'QA 警示';
          if (rendered.cache_hit) {
            autoToastMsg = `命中伺服器歷史出圖快取（${qaLabel} · 未消耗算力）。`;
          } else if (autoApplyTier === 'snapshot' && finalAppliedRef) {
            const simPct = Math.round(Number(finalAppliedRef.similarity ?? 0) * 100);
            const srcLabel = finalAppliedRef.source_label || '個人參考庫';
            autoToastMsg = `已自動套用${srcLabel}「${finalAppliedRef.part_name}」(${simPct}%) 並生成 V5.8 工程圖（${qaLabel}）。`;
          } else if (autoApplyTier === 'full' && finalAppliedRef) {
            const simPct = Math.round(Number(finalAppliedRef.similarity ?? 0) * 100);
            const calloutNote =
              finalApprovedCalloutKeys.size > 0
                ? `（已自動核准 ${finalApprovedCalloutKeys.size} 條製程標註）`
                : '';
            autoToastMsg = `已自動套用歷史原圖「${finalAppliedRef.part_name}」(${simPct}%)${calloutNote} 並生成 V5.8 工程圖（${qaLabel}）。`;
          } else if (autoApplyTier === 'layout' && finalAppliedRef) {
            const simPct = Math.round(Number(finalAppliedRef.similarity ?? 0) * 100);
            autoToastMsg = `相似度 ${simPct}%，已自動繼承參考視圖佈局並以通用安全公差生成 V5.8 工程圖（${qaLabel}）。`;
          } else {
            autoToastMsg = `已完成 3D 幾何解析並生成 V5.8 工程圖（${qaLabel}）。`;
          }
          showToast(autoToastMsg);
        } catch (err: any) {
          setActiveQueueJob(null);
          if (isStale() || isRequestAborted(err)) return;
          setErrorMsg(
            extractApiError(err, '自動生成 V5.8 工程圖失敗，請點選下方「生成工程圖」重試。'),
          );
        }
      }

      if (isStale()) return;
      setActiveQueueJob(null);
      void meshPromise;
      partCacheRef.current.set(cacheKey, {
        analysis: res,
        mesh: resolvedMesh,
        selectedIntentIds: new Set(finalSelectedIds),
        overrides: { ...finalOverrides },
        recommendations: {},
        customIntents: [...finalSyntheticRefIntents],
        enabledViews: [...finalEnabledViews],
        viewTopologyBadge: finalViewTopologyBadge,
        appliedRefDrawing: finalAppliedRef,
        appliedDrawingNotes: [...finalDrawingNotes],
        appliedGeneralTolTable: finalGeneralTolTable ? [...finalGeneralTolTable] : null,
        appliedProcessCallouts: [...finalProcessCallouts],
        approvedProcessCalloutKeys: new Set(finalApprovedCalloutKeys),
        appliedViewAlignmentPlan: finalViewAlignmentPlan ? { ...finalViewAlignmentPlan } : null,
        appliedUnmatchedCases: [...finalUnmatchedCases],
        materialProcess: finalMaterialProcess,
        renderResult: autoRenderRes,
        statusToast: autoToastMsg,
        v4Summary: { ...latestStateRef.current.v4Summary },
      });
      setAutoGenStep(0);
      setLoadStageLabel(null);
      setAutoRouteNotice(null);
    },
    [modelId, partId, selectedCustomerId, persistCurrentPartToCache, clearToast, showToast, triggerFullAssemblySwitch],
  );

  useEffect(() => {
    void loadPartV3();
  }, [loadPartV3]);

  // Live preview when picking 1~2 faces
  useEffect(() => {
    if (interactionMode !== 'face_pick' || pickedFaceIds.length === 0 || !modelId || !partId) {
      setLivePickedPreview([]);
      return;
    }
    let active = true;
    measureV3Faces(modelId, partId, pickedFaceIds)
      .then((res) => {
        if (active) setLivePickedPreview(res);
      })
      .catch(() => {
        if (active) setLivePickedPreview([]);
      });
    return () => { active = false; };
  }, [interactionMode, pickedFaceIds, modelId, partId]);

  const handleTogglePickFace = useCallback((faceId: string) => {
    setPickedFaceIds((prev) => {
      if (prev.includes(faceId)) return prev.filter((id) => id !== faceId);
      if (prev.length >= 2) return [prev[1], faceId];
      return [...prev, faceId];
    });
  }, []);

  const handleAddPreviewIntent = useCallback((it: V3DimensionIntent) => {
    const initViews = getSelectedViewsForIntent(it);
    setCustomIntents((prev) => (prev.some((x) => x.intent_id === it.intent_id) ? prev : [...prev, it]));
    setSelectedIntentIds((prev) => new Set([...prev, it.intent_id]));
    setOverrides((prev) => ({
      ...prev,
      [it.intent_id]: prev[it.intent_id] || {
        view: initViews[0],
        views: initViews,
        side: it.default_side,
        fit_function: 'AUTO',
      },
    }));
    showToast(`已加入自由量測特徵：${it.name}`);
  }, [showToast]);

  const handleConfirmMeasureFaces = useCallback(() => {
    if (livePickedPreview.length === 0) return;
    livePickedPreview.forEach((it) => handleAddPreviewIntent(it));
    setPickedFaceIds([]);
    setLivePickedPreview([]);
  }, [livePickedPreview, handleAddPreviewIntent]);

  const handleSaveDemoRule = useCallback(async (it: V3DimensionIntent) => {
    if (!it.face_ids || it.face_ids.length === 0) return;
    try {
      await saveV3DemonstrationRule({
        model_id: modelId,
        part_id: partId,
        face_ids: it.face_ids,
        customer_id: selectedCustomerId || null,
        rule_name: it.name,
        measurement_role: it.measurement_role,
        tolerance_config: overrides[it.intent_id]?.tolerance_config || null,
      });
      showToast(`已將「${it.name}」儲存為個人示範規則，未來類似零件將自動提取。`);
      refreshStatsAndCustomers();
    } catch (err: any) {
      setErrorMsg(extractApiError(err, '儲存示範規則失敗'));
    }
  }, [modelId, partId, selectedCustomerId, overrides, showToast, refreshStatsAndCustomers]);

  const handleToggleIntent = useCallback((id: string) => {
    setSelectedIntentIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const activeReferenceDrawingFile = useMemo(() => {
    if (appliedRefDrawing?.drawing_file) return appliedRefDrawing.drawing_file;
    const sims = analysis?.similar_drawings || [];
    const qualified = sims.find(
      (sd) => Boolean(sd.drawing_file) && Number(sd.similarity ?? 0) >= AUTO_APPLY_LAYOUT_MIN_SIMILARITY,
    );
    return qualified?.drawing_file;
  }, [appliedRefDrawing, analysis]);

  const handleRecommendTolerances = useCallback(async () => {
    if (!modelId || !partId) return;
    setIsRecommending(true);
    setErrorMsg(null);
    try {
      const fitMap: Record<string, string> = {};
      for (const [id, ov] of Object.entries(overrides)) {
        if (ov.fit_function && ov.fit_function !== 'AUTO') {
          fitMap[id] = ov.fit_function;
        }
      }
      const res = await recommendV3Tolerances({
        model_id: modelId,
        part_id: partId,
        extra_intents: customIntents,
        customer_id: selectedCustomerId || null,
        material_process: materialProcess,
        fit_functions: fitMap,
        include_company_cases: includeCompanyCases,
        company_source: 'auto',
        ...(activeReferenceDrawingFile ? { reference_drawing_file: activeReferenceDrawingFile } : {}),
      });
      const recMap = res.recommendations || {};
      setRecommendations(recMap);
      let appliedCount = 0;
      let confirmedGeneralCount = 0;
      for (const rec of Object.values(recMap)) {
        if (rec?.tolerance_config && normalizeV3ToleranceMode(rec.tolerance_config.mode) !== 'NONE') {
          appliedCount += 1;
        } else if (rec?.is_general_tolerance_confirmed) {
          confirmedGeneralCount += 1;
        }
      }
      setOverrides((prev) => {
        const next = { ...prev };
        for (const [iid, rec] of Object.entries(recMap)) {
          if (rec?.tolerance_config && normalizeV3ToleranceMode(rec.tolerance_config.mode) !== 'NONE') {
            next[iid] = { ...(next[iid] || {}), tolerance_config: rec.tolerance_config };
          } else if (rec?.is_general_tolerance_confirmed) {
            next[iid] = {
              ...(next[iid] || {}),
              tolerance_config: rec.tolerance_config || { mode: 'NONE' },
            };
          }
        }
        return next;
      });
      const generalSuffix = confirmedGeneralCount > 0 ? `，另有 ${confirmedGeneralCount} 項由原圖確認為一般公差` : '';
      showToast(`完成公差推薦：已為 ${appliedCount} 個特徵填入建議公差${generalSuffix}（請工程師覆核）。`);
    } catch (err: any) {
      setErrorMsg(extractApiError(err, '公差推薦執行失敗'));
    } finally {
      setIsRecommending(false);
    }
  }, [modelId, partId, overrides, customIntents, selectedCustomerId, materialProcess, includeCompanyCases, activeReferenceDrawingFile, showToast]);

  const openRefPreviewModal = useCallback((info: {
    title: string;
    subtitle: string;
    url: string;
    altUrl?: string;
    altLabel?: string;
  }) => {
    setModalZoom(1);
    setModalPan({ x: 0, y: 0 });
    setModalDragging(false);
    setPreviewRefModal(info);
  }, []);

  const handleToggleSheetView = useCallback((viewId: string) => {
    setEnabledViews((prev) => {
      const exists = prev.includes(viewId);
      if (exists) {
        if (prev.length <= 1) return prev;
        return prev.filter((v) => v !== viewId);
      }
      return sortCanonicalViews([...prev, viewId]);
    });
  }, []);

  const handleToggleIntentViewChip = useCallback((it: V3DimensionIntent, viewId: string) => {
    const avail = getAvailableViewsForIntent(it);
    if (!avail.includes(viewId)) return;
    const curOv = latestStateRef.current.overrides[it.intent_id] || {};
    const curViews = getSelectedViewsForIntent(it, curOv);
    const isRemoving = curViews.includes(viewId);
    if (isRemoving && curViews.length <= 1) return;
    const nextViews = isRemoving
      ? curViews.filter((v) => v !== viewId)
      : sortCanonicalViews([...curViews, viewId]);
    setOverrides((prev) => ({
      ...prev,
      [it.intent_id]: {
        ...(prev[it.intent_id] || {}),
        views: nextViews,
        view: nextViews[0],
      },
    }));
    if (!isRemoving) {
      setEnabledViews((prev) => {
        if (prev.includes(viewId)) return prev;
        return sortCanonicalViews([...prev, viewId]);
      });
    }
  }, []);

  const handleToggleProcessCallout = useCallback((key: string) => {
    setApprovedProcessCalloutKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  const handleSetAllProcessCallouts = useCallback(
    (approveAll: boolean) => {
      if (!approveAll) {
        setApprovedProcessCalloutKeys(new Set());
        return;
      }
      setApprovedProcessCalloutKeys(
        new Set(appliedProcessCallouts.map((c, idx) => getProcessCalloutKey(c, idx))),
      );
    },
    [appliedProcessCallouts],
  );

  const handleApplySimilarDrawing = useCallback(async (sd: V3SimilarDrawing) => {
    setErrorMsg(null);
    if (sd.source_type === 'COMPANY_HISTORICAL') {
      const ref = sd.drawing_file || sd.part_name;
      if (!ref) return;
      setIsApplyingDrawing(true);
      try {
        const preview = await applyV3CompanyDrawingQueued(
          {
            model_id: modelId,
            part_id: partId,
            drawing_ref: ref,
            customer_id: selectedCustomerId || null,
          },
          {
            onJobUpdate: (job) => setActiveQueueJob(job),
          },
        );
        setActiveQueueJob(null);
        const matchedItems = getMatchedItemsFromPreview(preview);
        setCompanyApplyModal({
          sourceDrawing: sd,
          preview,
          checkedIntentIds: new Set(matchedItems.map((m) => m.intent_id)),
          showUnmatched: matchedItems.length === 0,
        });
      } catch (err: any) {
        setActiveQueueJob(null);
        setErrorMsg(extractApiError(err, '套用公司原圖規則失敗'));
      } finally {
        setIsApplyingDrawing(false);
      }
      return;
    }

    // Personal, Customer, or Company-Saved snapshot mapping (exact views, notes, tolerances & smart cross-model match)
    const intentById = new Map(allIntents.map((i) => [i.intent_id, i]));
    const snapApplied = computeAppliedSnapshotState(sd, analysis, allIntents, intentById, {
      prevOverrides: overrides,
      prevEnabledViews: enabledViews,
      prevMaterialProcess: materialProcess,
      prevSurfaceZones: surfaceZones,
    });
    if (snapApplied.selectedIds.size > 0) {
      setOverrides(snapApplied.overrides);
      setEnabledViews(snapApplied.enabledViews);
      setViewTopologyBadge(snapApplied.viewTopologyBadge);
      setSelectedIntentIds(snapApplied.selectedIds);
      setAppliedRefDrawing(snapApplied.appliedRefDrawing);
      setAppliedDrawingNotes(snapApplied.drawingNotes);
      setAppliedGeneralTolTable(snapApplied.generalTolTable);
      setAppliedViewAlignmentPlan(snapApplied.viewAlignmentPlan);
      setSurfaceZones(snapApplied.surfaceZones);
      if (snapApplied.thermalZoneOverride) {
        setThermalOverride({
          heating_len_mm:
            snapApplied.thermalZoneOverride.heating_len_mm != null
              ? String(snapApplied.thermalZoneOverride.heating_len_mm)
              : undefined,
          cooling_len_mm:
            snapApplied.thermalZoneOverride.cooling_len_mm != null
              ? String(snapApplied.thermalZoneOverride.cooling_len_mm)
              : undefined,
          qin_text:
            snapApplied.thermalZoneOverride.qin_text != null
              ? String(snapApplied.thermalZoneOverride.qin_text)
              : undefined,
        });
      }
      if (snapApplied.materialProcess && snapApplied.materialProcess !== materialProcess) {
        setMaterialProcess(snapApplied.materialProcess);
      }
      setAppliedUnmatchedCases([]);
      setShowAppliedUnmatched(false);
      const notesHint = snapApplied.drawingNotes.length > 0 ? `、${snapApplied.drawingNotes.length} 條註記` : '';
      showToast(
        `已沿用歸檔「${sd.part_name}」的 ${snapApplied.selectedIds.size} 項標註、${snapApplied.enabledViews.length} 個視圖${notesHint}與公差設定。`,
      );
    } else {
      showToast('此歸檔與當前零件幾何角色差異較大，未找到可直接映射之特徵。');
    }
  }, [modelId, partId, selectedCustomerId, allIntents, analysis, overrides, enabledViews, materialProcess, surfaceZones, showToast]);

  const confirmApplyCompanyModal = useCallback((mode: 'replace' | 'merge') => {
    if (!companyApplyModal) return;
    const { sourceDrawing, preview, checkedIntentIds } = companyApplyModal;
    const intentById = new Map(allIntents.map((i) => [i.intent_id, i]));
    const computed = computeAppliedCompanyState(preview, analysis, intentById, {
      sourceDrawing,
      checkedIntentIds,
      mode,
      prevOverrides: overrides,
      prevSelectedIds: selectedIntentIds,
      prevEnabledViews: enabledViews,
      prevMaterialProcess: materialProcess,
    });
    if (computed.chosenCount === 0) {
      setCompanyApplyModal(null);
      return;
    }

    setOverrides(computed.overrides);
    setSelectedIntentIds(computed.selectedIds);
    setCustomIntents((prev) => {
      const keepPrev = mode === 'replace'
        ? prev.filter((c) => c.source_layer !== 'REF_PLANE_PAIR')
        : prev;
      const existingIds = new Set(keepPrev.map((c) => c.intent_id));
      return [
        ...keepPrev,
        ...computed.syntheticRefIntents.filter((c) => !existingIds.has(c.intent_id)),
      ];
    });
    setEnabledViews(computed.enabledViews);
    if (computed.viewTopologyBadge) {
      setViewTopologyBadge(computed.viewTopologyBadge);
    }
    setAppliedGeneralTolTable(computed.generalTolTable);
    setAppliedProcessCallouts(computed.processCallouts);
    setApprovedProcessCalloutKeys(computed.approvedCalloutKeys);
    setAppliedViewAlignmentPlan(computed.viewAlignmentPlan);
    setAppliedUnmatchedCases(computed.unmatchedCases);
    setShowAppliedUnmatched(false);
    setAppliedRefDrawing(computed.appliedRefDrawing);
    if (Array.isArray(preview.surface_zones)) {
      setSurfaceZones([...preview.surface_zones]);
    }
    if (preview.heatpipe_thermal_zones !== undefined) {
      setHeatpipeThermalZones(preview.heatpipe_thermal_zones || null);
    }
    setRefDatumCount(Array.isArray(preview.ref_datum_symbols) ? preview.ref_datum_symbols.length : 0);
    setRefOverlayCircleCount(Array.isArray(preview.ref_overlay_circles) ? preview.ref_overlay_circles.length : 0);
    setShowDatumSymbols(true);
    setShowOverlayCircles(true);
    if (computed.materialProcess !== materialProcess) {
      setMaterialProcess(computed.materialProcess);
    }
    setCompanyApplyModal(null);

    const extraInfo: string[] = [];
    if (computed.rawRecViewsCount > 0) extraInfo.push(`自動啟用 ${computed.enabledViews.length} 個參考視圖`);
    if (computed.processCallouts.length > 0) {
      if (computed.approvedCalloutKeys.size > 0) {
        extraInfo.push(`已自動核准 ${computed.approvedCalloutKeys.size} 條局部製程標註（可於 Notes 分頁微調）`);
      } else {
        extraInfo.push(`${computed.processCallouts.length} 條局部製程標註待於 Notes 分頁核准`);
      }
    }
    if (preview.unmatched_count > 0) extraInfo.push(`另有 ${preview.unmatched_count} 項原圖尺寸可於 3D 自由點面補選`);
    showToast(
      `已套用公司原圖「${preview.part_name}${preview.title_raw ? ` (${preview.title_raw})` : ''}」的 ${computed.chosenCount} 項特徵與公差規則`
      + (extraInfo.length > 0 ? `（${extraInfo.join('；')}）` : ''),
    );
  }, [
    companyApplyModal,
    allIntents,
    analysis,
    overrides,
    selectedIntentIds,
    enabledViews,
    materialProcess,
    showToast,
  ]);

  const handleRender = useCallback(async () => {
    const selectedList = allIntents.filter((i) => selectedIntentIds.has(i.intent_id));
    if (selectedList.length === 0) {
      setErrorMsg('請至少勾選 1 個特徵再執行出圖。');
      return;
    }
    setDisplaySurface('2d');
    setInteractionMode('feature');
    setAutoGenStep(3);
    setIsRendering(true);
    setErrorMsg(null);
    try {
      const selections = buildRenderSelections(selectedList, overrides);
      const approvedCalloutsPayload = buildApprovedCalloutsPayload(
        appliedProcessCallouts,
        approvedProcessCalloutKeys,
      );
      const explicitMultiViews = selections.flatMap((s) =>
        Array.isArray(s.views) && s.views.length >= 2 ? s.views : [],
      );
      const effectiveViews = sortCanonicalViews([
        ...(enabledViews.length > 0 ? enabledViews : ['front', 'right', 'top']),
        ...explicitMultiViews,
      ]);
      const szOverridesPayload = surfaceZones.map((z) => ({
        zone_id: z.zone_id,
        zone_type: z.zone_type,
        label: z.label,
        view_type: z.view_type,
        face_ids: z.face_ids,
        enabled: z.enabled,
      }));
      const tzOvPayload =
        thermalOverride.heating_len_mm || thermalOverride.cooling_len_mm || thermalOverride.qin_text
          ? {
            heating_len_mm: thermalOverride.heating_len_mm ? Number(thermalOverride.heating_len_mm) : null,
            cooling_len_mm: thermalOverride.cooling_len_mm ? Number(thermalOverride.cooling_len_mm) : null,
            qin_text: thermalOverride.qin_text?.trim() || null,
          }
          : null;
      const matchedManualSim = (analysis?.similar_drawings || []).find(
        (sd) => sd.drawing_file === activeReferenceDrawingFile,
      );
      const manualRefMeta = activeReferenceDrawingFile
        ? {
          drawing_file: activeReferenceDrawingFile,
          similarity: matchedManualSim?.similarity,
          source: matchedManualSim?.source_label || matchedManualSim?.source_type || 'company_kb',
          title: matchedManualSim?.title_raw || '',
        }
        : null;
      const res = await renderV3DrawingQueued(
        {
          model_id: modelId,
          part_id: partId,
          part_name: (customDrawingTitle || partName || partId).trim() || partId,
          selections,
          customer_id: selectedCustomerId || null,
          material_process: materialProcess,
          drawing_notes: appliedDrawingNotes,
          include_section: effectiveViews.includes('section'),
          enabled_views: effectiveViews,
          view_alignment_plan: appliedViewAlignmentPlan,
          render_theme: renderTheme,
          reference_drawing_file: activeReferenceDrawingFile || null,
          reference_drawing_meta: manualRefMeta,
          general_tolerance_table:
            appliedGeneralTolTable && appliedGeneralTolTable.length > 0 ? appliedGeneralTolTable : null,
          approved_process_callouts:
            approvedCalloutsPayload.length > 0 ? approvedCalloutsPayload : null,
          surface_zone_overrides: szOverridesPayload.length > 0 ? szOverridesPayload : null,
          thermal_zone_override: tzOvPayload,
          show_datum_symbols: showDatumSymbols,
          show_overlay_circles: showOverlayCircles,
          simplified_views: simplifiedViews,
          archive_to_personal: false,
          force_rerender: forceRerender,
        },
        {
          onJobUpdate: (job) => setActiveQueueJob(job),
        },
      );
      setActiveQueueJob(null);
      setRenderResult(res);
      listV3RenderHistory({ model_id: modelId, part_id: partId, limit: 15 })
        .then((hRes) => setPartRenderHistory(hRes.items || []))
        .catch(() => { });
      const renderToastMsg = res.cache_hit
        ? `命中歷史出圖快取（${res.audit?.passed ? 'QA 通過' : 'QA 警示'} · 未消耗伺服器算力）。`
        : `出圖完成（${res.audit?.passed ? 'QA 通過' : 'QA 警示'}），已自動保存至歷史紀錄；滿意後可點右上角「儲存納入參考庫」。`;
      const curKey = activeCacheKeyRef.current;
      if (curKey) {
        partCacheRef.current.set(
          curKey,
          clonePartCacheSnapshot({ ...latestStateRef.current, renderResult: res, statusToast: renderToastMsg }),
        );
      }
      showToast(renderToastMsg);
    } catch (err: any) {
      setActiveQueueJob(null);
      if (isRequestAborted(err)) return;
      setErrorMsg(extractApiError(err, 'V5.8 出圖失敗（可能系統忙碌、已有執行中任務或維護中，請稍後重試）'));
    } finally {
      setIsRendering(false);
      setAutoGenStep(0);
    }
  }, [
    allIntents,
    selectedIntentIds,
    overrides,
    modelId,
    partId,
    partName,
    selectedCustomerId,
    materialProcess,
    appliedDrawingNotes,
    enabledViews,
    appliedViewAlignmentPlan,
    renderTheme,
    activeReferenceDrawingFile,
    appliedGeneralTolTable,
    appliedProcessCallouts,
    approvedProcessCalloutKeys,
    simplifiedViews,
    forceRerender,
    showToast,
  ]);

  const handleOpenSaveRefModal = useCallback(() => {
    setSaveRefDisplayName((customDrawingTitle || partName || partId).trim());
    setSaveRefTargetDb(selectedCustomerId ? 'customer' : 'personal');
    setSaveRefCustomerId(selectedCustomerId || '');
    setSaveRefNewCustomer('');
    setSaveRefModalOpen(true);
  }, [selectedCustomerId, customDrawingTitle, partName, partId]);

  const handleConfirmSaveRef = useCallback(async () => {
    const activeRes = latestStateRef.current.renderResult;
    const selectedList = allIntents.filter((i) => selectedIntentIds.has(i.intent_id));
    const selections = buildRenderSelections(selectedList, overrides);
    const explicitMultiViews = selections.flatMap((s) =>
      Array.isArray(s.views) && s.views.length >= 2 ? s.views : [],
    );
    const effectiveSaveViews = sortCanonicalViews([
      ...(enabledViews.length > 0 ? enabledViews : ['front', 'right', 'top']),
      ...explicitMultiViews,
    ]);
    const finalRefDisplayName =
      saveRefDisplayName.trim() || (customDrawingTitle || partName || partId).trim() || partId;
    const szPayload = surfaceZones.map((z) => ({
      zone_id: z.zone_id,
      zone_type: z.zone_type,
      label: z.label,
      view_type: z.view_type,
      face_ids: z.face_ids,
      color_hex: z.color_hex,
      source_tier: z.source_tier,
      enabled: z.enabled,
    }));
    const tzPayload =
      thermalOverride.heating_len_mm || thermalOverride.cooling_len_mm || thermalOverride.qin_text
        ? {
          heating_len_mm: thermalOverride.heating_len_mm ? Number(thermalOverride.heating_len_mm) : null,
          cooling_len_mm: thermalOverride.cooling_len_mm ? Number(thermalOverride.cooling_len_mm) : null,
          qin_text: thermalOverride.qin_text?.trim() || null,
        }
        : null;
    setIsSavingRef(true);
    try {
      const saved = await saveV3ToReferenceDb({
        model_id: modelId,
        part_id: partId,
        part_name: finalRefDisplayName,
        selections: selections.length > 0 ? selections : undefined,
        target_db: saveRefTargetDb,
        customer_id: saveRefTargetDb === 'customer' ? (saveRefCustomerId || null) : null,
        customer_name: saveRefTargetDb === 'customer' && !saveRefCustomerId ? saveRefNewCustomer.trim() : undefined,
        material_process: materialProcess,
        render_id: activeRes?.render_id || '',
        history_id: activeRes?.history_id || undefined,
        enabled_views: effectiveSaveViews,
        include_section: effectiveSaveViews.includes('section'),
        drawing_notes: appliedDrawingNotes,
        surface_zones: szPayload.length > 0 ? szPayload : [],
        general_tolerance_table:
          appliedGeneralTolTable && appliedGeneralTolTable.length > 0 ? appliedGeneralTolTable : null,
        view_alignment_plan: appliedViewAlignmentPlan || null,
        thermal_zone_override: tzPayload,
        reference_drawing_file: activeReferenceDrawingFile || null,
      });
      setSaveRefModalOpen(false);
      if (activeRes) {
        const updatedRes: V3RenderResult = {
          ...activeRes,
          saved_to_ref_db: saved.target_db,
          saved_snapshot_id: saved.snapshot_id,
        };
        setRenderResult(updatedRes);
      }
      refreshStatsAndCustomers();
      if (saveRefTargetDb === 'customer' && !saveRefCustomerId && saveRefNewCustomer.trim()) {
        window.dispatchEvent(new CustomEvent('v3-customers-updated'));
      }
      partCacheRef.current.delete(`${modelId}::${partId}`);
      // Immediately refresh similar_drawings (~80ms disk cache hit) so the newly saved drawing appears live!
      analyseV3PartQueued(modelId, partId, selectedCustomerId || null, {
        part_name: (customDrawingTitle || partName || partId).trim() || partId,
      })
        .then((refreshed) => {
          setAnalysis((prev) =>
            prev
              ? {
                ...prev,
                similar_drawings: refreshed.similar_drawings || prev.similar_drawings,
                reference_source_mode: refreshed.reference_source_mode || prev.reference_source_mode,
              }
              : refreshed,
          );
          if (saved.target_db === 'personal') {
            setSimilarSourceFilter('personal');
          } else if (saved.target_db === 'customer') {
            setSimilarSourceFilter('customer');
            if (saved.customer_id) {
              setSimilarCustomerFilter(saved.customer_id);
            }
          } else if (saved.target_db === 'company') {
            setSimilarSourceFilter('company');
          }
        })
        .catch(() => { });
      listV3RenderHistory({ model_id: modelId, part_id: partId, limit: 15 })
        .then((hRes) => setPartRenderHistory(hRes.items || []))
        .catch(() => { });
      const dbName =
        saved.target_db === 'company' ? '公司參考資料庫' : saved.target_db === 'customer' ? '客戶專屬資料庫' : '個人參考資料庫';
      const replaceNote = saved.superseded_snapshots > 0 ? `（已取代舊版 ${saved.superseded_snapshots} 筆，僅留最新）` : '';
      const modeHint =
        saved.target_db !== 'company' && saved.reference_source_mode === 'COMPANY_ONLY'
          ? '。目前預設為「僅參考公司圖庫」，如需自動套用個人案例可至帳號設定切換。'
          : '。';
      showToast(`已儲存納入${dbName}${replaceNote}${modeHint}`);
    } catch (err: any) {
      setErrorMsg(extractApiError(err, '儲存納入參考資料庫失敗'));
    } finally {
      setIsSavingRef(false);
    }
  }, [
    allIntents,
    selectedIntentIds,
    overrides,
    modelId,
    partId,
    partName,
    customDrawingTitle,
    saveRefDisplayName,
    saveRefTargetDb,
    saveRefCustomerId,
    saveRefNewCustomer,
    selectedCustomerId,
    materialProcess,
    enabledViews,
    appliedDrawingNotes,
    surfaceZones,
    appliedGeneralTolTable,
    appliedViewAlignmentPlan,
    thermalOverride,
    activeReferenceDrawingFile,
    refreshStatsAndCustomers,
    showToast,
  ]);

  const handleSelectHistoryItem = useCallback(
    async (historyId: string) => {
      try {
        const detail = await getV3RenderHistoryDetail(historyId);
        if (detail?.result) {
          const restored: V3RenderResult = {
            ...detail.result,
            history_id: detail.history_id,
            cache_hit: true,
            saved_to_ref_db: detail.saved_to_ref_db || '',
            saved_snapshot_id: detail.saved_snapshot_id || '',
          };
          setRenderResult(restored);
          setDisplaySurface('2d');
          showToast(`已切換預覽歷史出圖（${new Date(detail.created_at).toLocaleString()}）。`);
        }
      } catch (err: any) {
        setErrorMsg(extractApiError(err, '載入歷史出圖失敗'));
      }
    },
    [showToast],
  );

  const handleDeleteHistoryItem = useCallback(
    async (historyId: string) => {
      if (!window.confirm('確定刪除此筆歷史出圖？')) return;
      try {
        await deleteV3RenderHistory(historyId);
        setPartRenderHistory((prev) => prev.filter((item) => item.history_id !== historyId));
        showToast('已刪除歷史出圖紀錄。');
      } catch (err: any) {
        setErrorMsg(extractApiError(err, '刪除歷史出圖失敗'));
      }
    },
    [showToast],
  );

  useEffect(() => {
    const onProfileChanged = (evt: Event) => {
      const detail = (evt as CustomEvent).detail;
      if (detail?.reference_source_mode) {
        const nextMode = detail.reference_source_mode as V3ReferenceSourceMode;
        setReferenceSourceMode(nextMode);
        partCacheRef.current.clear();
        if (nextMode === 'PERSONAL_ONLY') {
          setSimilarSourceFilter('personal');
        } else if (nextMode === 'COMPANY_ONLY') {
          setSimilarSourceFilter('company');
        } else {
          setSimilarSourceFilter('all');
        }
        if (modelId && partId) {
          analyseV3PartQueued(modelId, partId, selectedCustomerId || null, {
            part_name: (customDrawingTitleRef.current || partNameRef.current || partId).trim() || partId,
          })
            .then((refreshed) => {
              setAnalysis((prev) =>
                prev
                  ? {
                    ...prev,
                    similar_drawings: refreshed.similar_drawings || prev.similar_drawings,
                    reference_source_mode: nextMode,
                  }
                  : refreshed,
              );
            })
            .catch(() => { });
        }
      }
      if (detail?.default_render_theme) {
        setRenderTheme(detail.default_render_theme);
      }
    };
    window.addEventListener('v3-profile-updated', onProfileChanged);
    return () => window.removeEventListener('v3-profile-updated', onProfileChanged);
  }, [modelId, partId, selectedCustomerId]);

  const handleCreateCustomer = async () => {
    const name = newCustomerName.trim();
    if (!name) return;
    try {
      const created = await createV3Customer(name);
      setCustomers((prev) => [...prev, created]);
      setSelectedCustomerId(created.customer_id);
      setNewCustomerName('');
      setCreatingCustomer(false);
      window.dispatchEvent(new CustomEvent('v3-customers-updated'));
      refreshStatsAndCustomers();
      showToast(`已建立客戶分組：${created.name}`);
    } catch (err: any) {
      setErrorMsg(extractApiError(err, '建立客戶失敗'));
    }
  };

  const openMemoryDrawer = async () => {
    setMemoryDrawerOpen(true);
    setIsLoadingCases(true);
    try {
      const list = await listV3PersonalCases(selectedCustomerId || null);
      setPersonalCases(list);
    } catch {
      setPersonalCases([]);
    } finally {
      setIsLoadingCases(false);
    }
  };

  const handleDeletePersonalCase = async (caseId: string) => {
    try {
      await deleteV3PersonalCase(caseId);
      setPersonalCases((prev) => prev.filter((c) => c.case_id !== caseId));
      refreshStatsAndCustomers();
    } catch (err: any) {
      setErrorMsg(extractApiError(err, '刪除個人案例失敗'));
    }
  };

  const filteredIntents = useMemo(() => {
    const q = searchText.trim().toLowerCase();
    return allIntents.filter((it) => {
      if (listFilter === 'selected' && !selectedIntentIds.has(it.intent_id)) return false;
      if (listFilter === 'custom' && it.source_layer !== 'USER_FACE_PICK' && it.source_layer !== 'DEMONSTRATED_RULE') return false;
      if (listFilter !== 'all' && listFilter !== 'selected' && listFilter !== 'custom') {
        if (listFilter === 'chamfer') {
          if (it.category !== 'chamfer' && it.category !== 'fillet') return false;
        } else if (listFilter === 'datum_ring') {
          const isDR =
            it.intent_id.startsWith('ref_pp::') ||
            it.intent_id.startsWith('ref_ring::') ||
            it.feature_family === 'DATUM_STEP' ||
            it.feature_family === 'COAXIAL_RING';
          if (!isDR) return false;
        } else if (it.category !== listFilter) {
          return false;
        }
      }
      if (!q) return true;
      return (
        it.name.toLowerCase().includes(q) ||
        it.intent_id.toLowerCase().includes(q) ||
        it.measurement_role.toLowerCase().includes(q) ||
        String(it.nominal_value).includes(q)
      );
    });
  }, [allIntents, listFilter, selectedIntentIds, searchText]);

  const compareOptions = useMemo<V3CompareReferenceOption[]>(() => {
    const opts: V3CompareReferenceOption[] = [];
    const seen = new Set<string>();
    const addCompany = (sd: V3SimilarDrawing, labelPrefix: string) => {
      const ref = sd.drawing_file || sd.part_name;
      if (!ref || seen.has(ref)) return;
      seen.add(ref);
      opts.push({
        id: ref,
        tabLabel: `${labelPrefix} ${Math.round(sd.similarity * 100)}%`,
        title: ref,
        subtitle: `${sd.source_label || '公司歷史圖庫'} · ${sd.part_family} · 相似度 ${Math.round(sd.similarity * 100)}%`,
        url: getV3ReferenceDrawingUrl(ref),
        badgeText: `${Math.round(sd.similarity * 100)}% 相似`,
      });
    };
    if (appliedRefDrawing && appliedRefDrawing.source_type === 'COMPANY_HISTORICAL') {
      addCompany(appliedRefDrawing, '已套用');
    }
    for (const sd of analysis?.similar_drawings || []) {
      if (sd.source_type === 'COMPANY_HISTORICAL') {
        addCompany(sd, '公司庫');
        if (opts.length >= 3) break;
      }
    }
    return opts;
  }, [appliedRefDrawing, analysis]);

  const selectedTolerancesForV4 = useMemo(() => {
    return allIntents
      .filter((it) => selectedIntentIds.has(it.intent_id))
      .map((it) => {
        const ov = overrides[it.intent_id];
        const rec = recommendations[it.intent_id];
        const cfg = ov?.tolerance_config || rec?.tolerance_config;
        let normalizedCfg: Record<string, unknown> = { mode: 'NONE' };
        if (cfg) {
          normalizedCfg = { ...cfg };
          const normMode = normalizeV3ToleranceMode(cfg.mode);
          if (normMode === 'SYMMETRIC') {
            const dVal = typeof cfg.dev === 'number' && Number.isFinite(cfg.dev)
              ? Math.abs(cfg.dev)
              : Math.abs(typeof cfg.upper_dev === 'number' ? cfg.upper_dev : 0);
            normalizedCfg.symmetric_tol = dVal;
            normalizedCfg.upper_dev = dVal;
            normalizedCfg.lower_dev = -dVal;
          }
        }
        return {
          intent_id: it.intent_id,
          measurement_role: it.measurement_role,
          nominal_value: it.nominal_value,
          tolerance_config: normalizedCfg,
          tolerance_str: formatV3Tolerance(cfg),
        };
      });
  }, [allIntents, selectedIntentIds, overrides, recommendations]);

  const updateOverride = (intentId: string, patch: Partial<IntentOverride>) => {
    setOverrides((prev) => ({
      ...prev,
      [intentId]: { ...(prev[intentId] || {}), ...patch },
    }));
  };

  const approvedCalloutsCount = useMemo(
    () =>
      appliedProcessCallouts.filter((c, idx) =>
        approvedProcessCalloutKeys.has(getProcessCalloutKey(c, idx)),
      ).length,
    [appliedProcessCallouts, approvedProcessCalloutKeys],
  );
  const unapprovedCalloutsCount = Math.max(0, appliedProcessCallouts.length - approvedCalloutsCount);
  const totalIncludedNotesBadge = v4Summary.includedNotes + approvedCalloutsCount;
  const totalPendingNotesBadge = v4Summary.pendingNotes + unapprovedCalloutsCount;

  const cacheKeyForCurrentPart = modelId && partId ? `${modelId}::${partId}` : '';
  const currentPartAnalysis =
    analysis && analysis.model_id === modelId && analysis.part_id === partId
      ? analysis
      : null;
  const currentPartRenderResult =
    renderResult && renderResult.model_id === modelId && renderResult.part_id === partId
      ? renderResult
      : cacheKeyForCurrentPart
        ? partCacheRef.current.get(cacheKeyForCurrentPart)?.renderResult ?? null
        : null;
  const isPartTransitioning = Boolean(
    modelId && partId && activeCacheKeyRef.current !== cacheKeyForCurrentPart && !currentPartRenderResult,
  );
  const isGenerating2D =
    isPartTransitioning ||
    loadStageLabel !== null ||
    isLoadingAnalysis ||
    isApplyingDrawing ||
    isRendering;
  const effectiveAutoGenStep: 1 | 2 | 3 =
    autoGenStep !== 0
      ? autoGenStep
      : isRendering
        ? 3
        : isApplyingDrawing
          ? 2
          : 1;

  return (
    <div style={{ display: 'flex', flex: 1, minHeight: 0, overflow: 'hidden', background: '#0f0f0f' }}>
      {/* Center 2D / 3D Viewport (Defaults strictly to 2D surface on part open/switch) */}
      <div style={{ position: 'relative', flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', borderRight: '1px solid #262626' }}>
        {displaySurface === '3d' ? (
          <>
            {currentPartRenderResult && (
              <button
                type="button"
                onClick={() => {
                  setInteractionMode('feature');
                  setDisplaySurface('2d');
                }}
                style={{
                  position: 'absolute',
                  top: 10,
                  right: 12,
                  zIndex: 25,
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  padding: '6px 11px',
                  background: '#2563eb',
                  border: '1px solid #2563eb',
                  borderRadius: 4,
                  color: '#ffffff',
                  fontSize: 12,
                  fontWeight: 600,
                  cursor: 'pointer',
                  boxShadow: '0 4px 12px rgba(0, 0, 0, 0.45)',
                }}
                title="返回已生成的 2D 工程圖預覽"
              >
                <FileText size={13} />
                <span>返回 2D 圖面</span>
              </button>
            )}
            <V3Viewport3D
              mesh={mesh}
              intents={allIntents}
              selectedIntentIds={selectedIntentIds}
              hoveredIntentId={hoveredIntentId}
              categoryFilter={categoryFilter3D}
              interactionMode={interactionMode}
              pickedFaceIds={pickedFaceIds}
              livePickedPreview={livePickedPreview}
              surfaceZones={surfaceZones}
              hoveredZoneId={hoveredZoneId}
              heatpipeThermalZones={heatpipeThermalZones}
              isLoadingMesh={isLoadingMesh}
              onChangeMode={handleChangeInteractionMode}
              onChangeCategory={setCategoryFilter3D}
              onHoverIntent={setHoveredIntentId}
              onToggleIntent={handleToggleIntent}
              onTogglePickFace={handleTogglePickFace}
              onAddPreviewIntent={handleAddPreviewIntent}
              onConfirmMeasureFaces={handleConfirmMeasureFaces}
              onClearPickedFaces={() => { setPickedFaceIds([]); setLivePickedPreview([]); }}
              onAssignPickedFacesToZone={(ztype) => {
                if (pickedFaceIds.length === 0) return;
                const presetMap = {
                  PAINT_COATING: { label: '烤漆區域 (自訂)', color: '#22c55e', pattern: 'ANSI31' },
                  HEAT_SOURCE_CONTACT: { label: '熱源接觸面 (自訂)', color: '#f97316', pattern: 'ANSI31' },
                  KEEP_OUT_MASK: { label: '不烤漆／遮噴區域', color: '#a3a3a3', pattern: 'NONE' },
                };
                const ps = presetMap[ztype];
                const newZone: V3SurfaceZoneItem = {
                  zone_id: `SZ_USER_${ztype}_${Date.now().toString(36)}`,
                  zone_type: ztype,
                  label: ps.label,
                  view_type: 'front',
                  face_ids: [...pickedFaceIds],
                  hatch_pattern: ps.pattern,
                  color_hex: ps.color,
                  draw_callout: true,
                  source_tier: 'TIER_4_USER_3D_PICK',
                  confirmation_status: 'USER_CONFIRMED',
                  enabled: true,
                };
                setSurfaceZones((prev) => [...prev, newZone]);
                setShowSurfaceZonesPanel(true);
                setPickedFaceIds([]);
                setLivePickedPreview([]);
                showToast(`已將 ${newZone.face_ids?.length || 0} 個 3D 面加入「${ps.label}」，點擊生成工程圖即可套用。`);
              }}
            />
          </>
        ) : currentPartRenderResult ? (
          <V4DrawingViewport2D
            result={currentPartRenderResult}
            compareOptions={compareOptions}
            renderTheme={renderTheme}
            isRendering={isRendering}
            historyItems={partRenderHistory}
            onSelectHistoryItem={handleSelectHistoryItem}
            onDeleteHistoryItem={handleDeleteHistoryItem}
            onOpenSaveRefModal={handleOpenSaveRefModal}
            onChangeRenderTheme={setRenderTheme}
            onBackTo3D={() => setDisplaySurface('3d')}
          />
        ) : isGenerating2D ? (
          <div
            role="status"
            style={{
              flex: 1,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              padding: 24,
              background: '#0f0f0f',
            }}
          >
            <div
              style={{
                width: '100%',
                maxWidth: 440,
                background: '#171717',
                border: '1px solid #262626',
                borderRadius: 6,
                padding: '22px 24px',
                display: 'flex',
                flexDirection: 'column',
                gap: 16,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                <div
                  style={{
                    width: 34,
                    height: 34,
                    borderRadius: 4,
                    background: '#172554',
                    border: '1px solid #2563eb',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    flexShrink: 0,
                  }}
                >
                  <Loader2 size={18} color="#60a5fa" className="animate-spin" />
                </div>
                <div style={{ minWidth: 0, display: 'flex', flexDirection: 'column', gap: 2 }}>
                  <span style={{ fontSize: 14, fontWeight: 700, color: '#f5f5f5' }}>
                    自動生成 2D 工程圖
                  </span>
                  <span
                    style={{
                      fontSize: 11,
                      color: '#a3a3a3',
                      fontFamily: 'monospace',
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    {partName || partId}
                  </span>
                </div>
              </div>

              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {activeQueueJob && (activeQueueJob.status === 'queued' || activeQueueJob.status === 'processing') && (
                  <div
                    style={{
                      padding: '8px 11px',
                      borderRadius: 4,
                      background: activeQueueJob.queue_position > 0 ? '#262112' : '#172554',
                      border: activeQueueJob.queue_position > 0 ? '1px solid #a16207' : '1px solid #2563eb',
                      color: activeQueueJob.queue_position > 0 ? '#fde68a' : '#bfdbfe',
                      fontSize: 11,
                      fontWeight: 600,
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 8,
                    }}
                  >
                    <span>
                      {activeQueueJob.queue_position > 0
                        ? `伺服器排隊中：第 ${activeQueueJob.queue_position} 位（佇列共 ${activeQueueJob.queue_length} 筆）`
                        : activeQueueJob.message || '已取得伺服器算力，正在處理...'}
                    </span>
                    <span style={{ opacity: 0.85, flexShrink: 0 }}>
                      Worker 上限 {activeQueueJob.worker_limit || 1}
                    </span>
                  </div>
                )}
                {AUTO_GEN_STEPS.map(({ step, label }) => {
                  const isDone = step < effectiveAutoGenStep;
                  const isActive = step === effectiveAutoGenStep;
                  return (
                    <div
                      key={step}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 10,
                        padding: '9px 12px',
                        borderRadius: 4,
                        background: isActive ? '#172554' : isDone ? '#14291f' : '#262626',
                        border: `1px solid ${isActive ? '#2563eb' : isDone ? '#16a34a' : '#333333'}`,
                        color: isActive ? '#ffffff' : isDone ? '#86efac' : '#a3a3a3',
                        fontSize: 12,
                        fontWeight: isActive ? 600 : 500,
                      }}
                    >
                      {isDone ? (
                        <CheckCircle2 size={15} color="#22c55e" style={{ flexShrink: 0 }} />
                      ) : isActive ? (
                        <Loader2 size={15} color="#60a5fa" className="animate-spin" style={{ flexShrink: 0 }} />
                      ) : (
                        <span
                          style={{
                            width: 15,
                            height: 15,
                            borderRadius: 3,
                            background: '#171717',
                            border: '1px solid #404040',
                            color: '#737373',
                            fontSize: 10,
                            fontFamily: 'monospace',
                            display: 'inline-flex',
                            alignItems: 'center',
                            justifyContent: 'center',
                            flexShrink: 0,
                          }}
                        >
                          {step}
                        </span>
                      )}
                      <span>{label}</span>
                    </div>
                  );
                })}
              </div>

              {autoRouteNotice && (
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'flex-start',
                    gap: 8,
                    padding: '8px 10px',
                    borderRadius: 4,
                    background: '#262626',
                    border: '1px solid #2563eb',
                    color: '#bfdbfe',
                    fontSize: 11,
                    lineHeight: 1.45,
                  }}
                >
                  <Layers size={14} color="#60a5fa" style={{ flexShrink: 0, marginTop: 1 }} />
                  <span>{autoRouteNotice}</span>
                </div>
              )}
            </div>
          </div>
        ) : (
          <div
            style={{
              flex: 1,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              padding: 24,
              background: '#0f0f0f',
            }}
          >
            <div
              style={{
                width: '100%',
                maxWidth: 440,
                background: '#171717',
                border: '1px solid #333333',
                borderRadius: 6,
                padding: '22px 24px',
                display: 'flex',
                flexDirection: 'column',
                gap: 14,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10 }}>
                <AlertCircle size={20} color="#f59e0b" style={{ flexShrink: 0, marginTop: 1 }} />
                <div style={{ display: 'flex', flexDirection: 'column', gap: 4, minWidth: 0 }}>
                  <span style={{ fontSize: 14, fontWeight: 700, color: '#f5f5f5' }}>
                    2D 工程圖尚未完成生成
                  </span>
                  <span style={{ fontSize: 12, color: '#d4d4d4', lineHeight: 1.5, wordBreak: 'break-word' }}>
                    {errorMsg || '此零件尚未取得可顯示的 2D 工程圖，可重新執行自動生成或切換至 3D 檢視檢查特徵。'}
                  </span>
                </div>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <button
                  type="button"
                  onClick={() => {
                    if (currentPartAnalysis && allIntents.length > 0 && selectedIntentIds.size > 0) {
                      void handleRender();
                    } else {
                      void loadPartV3({ forceRefresh: true });
                    }
                  }}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                    padding: '7px 14px',
                    background: '#2563eb',
                    border: 'none',
                    borderRadius: 4,
                    color: '#ffffff',
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: 'pointer',
                  }}
                >
                  <RefreshCw size={13} />
                  <span>重新生成 2D 圖面</span>
                </button>
                <button
                  type="button"
                  onClick={() => setDisplaySurface('3d')}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                    padding: '7px 14px',
                    background: '#262626',
                    border: '1px solid #404040',
                    borderRadius: 4,
                    color: '#e5e5e5',
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: 'pointer',
                  }}
                >
                  <Box size={13} />
                  <span>切換 3D 檢視</span>
                </button>
              </div>
            </div>
          </div>
        )}
      </div>

      {/* Right V3 AAG Controller Panel */}
      <div style={{ width: '42%', minWidth: 380, maxWidth: 620, display: 'flex', flexDirection: 'column', background: '#0f0f0f', minHeight: 0 }}>
        {/* Header Bar */}
        <div
          style={{
            height: 44,
            borderBottom: '1px solid #262626',
            background: '#171717',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            padding: '0 12px',
            gap: 6,
            flexShrink: 0,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, fontWeight: 600, color: '#f5f5f5', minWidth: 0 }}>
            <Layers size={15} color="#2563eb" />
            <span style={{ whiteSpace: 'nowrap' }}>標註控制台</span>
            {analysis?.classification?.part_family && (
              <span style={{ fontSize: 10, padding: '2px 6px', borderRadius: 3, background: '#1e3a8a', color: '#bfdbfe', fontWeight: 600 }}>
                {analysis.classification.part_family}
              </span>
            )}
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
            {isAdmin ? (
              <div style={{ display: 'flex', border: '1px solid #404040', borderRadius: 4, overflow: 'hidden' }}>
                {(
                  [
                    ['v3_aag', 'V5.8 AAG'],
                    ['experimental_v026', 'V2 [Archive]'],
                    ['legacy_smart', 'V1 [Archive]'],
                  ] as const
                ).map(([eid, lbl], idx) => (
                  <button
                    key={eid}
                    type="button"
                    disabled={isPartBusy}
                    onClick={() => onSelectEngine(eid)}
                    style={{
                      background: candidateEngine === eid ? '#2563eb' : '#262626',
                      color: candidateEngine === eid ? '#ffffff' : '#a3a3a3',
                      border: 'none',
                      borderRight: idx < 2 ? '1px solid #404040' : 'none',
                      padding: '4px 7px',
                      fontSize: 10,
                      fontWeight: 600,
                      cursor: isPartBusy ? 'not-allowed' : 'pointer',
                      opacity: isPartBusy ? 0.5 : 1,
                    }}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
            ) : (
              <span style={{ fontSize: 10, padding: '3px 7px', borderRadius: 4, background: '#172554', border: '1px solid #2563eb', color: '#bfdbfe', fontWeight: 600 }}>
                V5.8 AAG 最新版
              </span>
            )}

            {onReanalyzeWholeModel && (
              <button
                type="button"
                onClick={onReanalyzeWholeModel}
                disabled={isSubmittingModelReanalysis || isPartBusy}
                title="重新解析整個 STEP 模型"
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 3,
                  padding: '4px 7px',
                  borderRadius: 4,
                  border: '1px solid #404040',
                  background: '#262626',
                  color: '#d4d4d4',
                  fontSize: 10,
                  cursor: (isSubmittingModelReanalysis || isPartBusy) ? 'not-allowed' : 'pointer',
                  opacity: (isSubmittingModelReanalysis || isPartBusy) ? 0.55 : 1,
                }}
              >
                <RotateCcw size={11} className={isSubmittingModelReanalysis ? 'animate-spin' : ''} />
                <span>重析</span>
              </button>
            )}

            <button
              type="button"
              onClick={() => { void loadPartV3({ forceRefresh: true }); }}
              disabled={isPartBusy}
              title="強制重新解析此零件 V5.8 AAG 分析（清除快取）"
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                padding: '4px 6px',
                borderRadius: 4,
                border: '1px solid #404040',
                background: '#262626',
                color: '#d4d4d4',
                cursor: isPartBusy ? 'not-allowed' : 'pointer',
                opacity: isPartBusy ? 0.55 : 1,
              }}
            >
              <RefreshCw size={11} className={isPartBusy ? 'animate-spin' : ''} />
            </button>

            <span style={{ fontSize: 11, background: '#262626', color: '#d4d4d4', border: '1px solid #333333', padding: '2px 7px', borderRadius: 4, fontWeight: 600 }}>
              {selectedIntentIds.size}/{allIntents.length}
            </span>
          </div>
        </div>

        {/* Status / Error Banners */}
        {errorMsg && (
          <div style={{ padding: '7px 12px', background: '#2a1717', borderBottom: '1px solid #7f1d1d', color: '#fca5a5', fontSize: 11, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <AlertTriangle size={13} style={{ flexShrink: 0 }} />
              <span>{errorMsg}</span>
            </div>
            <button type="button" onClick={() => setErrorMsg(null)} style={{ background: 'none', border: 'none', color: '#fca5a5', cursor: 'pointer', padding: 0 }}>
              <X size={13} />
            </button>
          </div>
        )}
        {statusToast && (
          <div style={{ padding: '6px 12px', background: '#14291f', borderBottom: '1px solid #15803d', color: '#86efac', fontSize: 11, display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
            <CheckCircle2 size={13} style={{ flexShrink: 0 }} />
            <span>{statusToast}</span>
          </div>
        )}

        {/* Busy Lock Banner for Right Annotation Workbench */}
        {isPartBusy && (
          <div
            role="status"
            style={{
              padding: '7px 12px',
              background: activeQueueJob && activeQueueJob.queue_position > 0 ? '#262112' : '#111827',
              borderBottom: `1px solid ${activeQueueJob && activeQueueJob.queue_position > 0 ? '#a16207' : '#1d4ed8'}`,
              color: activeQueueJob && activeQueueJob.queue_position > 0 ? '#fde68a' : '#bfdbfe',
              fontSize: 11,
              fontWeight: 600,
              display: 'flex',
              alignItems: 'center',
              gap: 7,
              flexShrink: 0,
            }}
          >
            <Lock size={13} style={{ flexShrink: 0 }} />
            <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {activeQueueJob && activeQueueJob.queue_position > 0
                ? `伺服器排隊中（第 ${activeQueueJob.queue_position} 位），暫時鎖定右側標註控制台...`
                : `${effectiveBusyLabel || '出圖與分析進行中'}，暫時鎖定右側標註控制台...`}
            </span>
          </div>
        )}

        {/* Right Workbench 3-Tab Top Bar (Always visible, zero scroll required) */}
        <div
          aria-disabled={isPartBusy}
          style={{
            flex: 1,
            minHeight: 0,
            display: 'flex',
            flexDirection: 'column',
            pointerEvents: isPartBusy ? 'none' : 'auto',
            opacity: isPartBusy ? 0.55 : 1,
            userSelect: isPartBusy ? 'none' : 'auto',
          }}
        >
          <div
            style={{
              display: 'grid',
              gridTemplateColumns: '1fr 1.25fr 1fr',
              background: '#171717',
              borderBottom: '1px solid #262626',
              flexShrink: 0,
            }}
          >
            <button
              type="button"
              onClick={() => setRightTab('dimensions')}
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                gap: 5,
                padding: '8px 6px',
                border: 'none',
                borderBottom: rightTab === 'dimensions' ? '2px solid #2563eb' : '2px solid transparent',
                background: rightTab === 'dimensions' ? '#202020' : '#171717',
                color: rightTab === 'dimensions' ? '#ffffff' : '#a3a3a3',
                fontSize: 11,
                fontWeight: 600,
                cursor: 'pointer',
                whiteSpace: 'nowrap',
              }}
            >
              <Sliders size={12} color={rightTab === 'dimensions' ? '#2563eb' : '#737373'} />
              <span>標註與公差</span>
            </button>

            <button
              type="button"
              onClick={() => setRightTab('notes')}
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                gap: 5,
                padding: '8px 6px',
                border: 'none',
                borderLeft: '1px solid #262626',
                borderRight: '1px solid #262626',
                borderBottom: rightTab === 'notes' ? '2px solid #2563eb' : '2px solid transparent',
                background: rightTab === 'notes' ? '#202020' : '#171717',
                color: rightTab === 'notes' ? '#ffffff' : '#a3a3a3',
                fontSize: 11,
                fontWeight: 600,
                cursor: 'pointer',
                whiteSpace: 'nowrap',
                overflow: 'hidden',
              }}
              title={`已納入 ${totalIncludedNotesBadge} 條，待審核 ${totalPendingNotesBadge} 條`}
            >
              <FileText size={12} color={rightTab === 'notes' ? '#2563eb' : '#737373'} style={{ flexShrink: 0 }} />
              <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
                工程 Notes (已選 {totalIncludedNotesBadge} / 待審 {totalPendingNotesBadge})
              </span>
            </button>

            <button
              type="button"
              onClick={() => setRightTab('derived')}
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                gap: 5,
                padding: '8px 6px',
                border: 'none',
                borderBottom: rightTab === 'derived' ? '2px solid #2563eb' : '2px solid transparent',
                background: rightTab === 'derived' ? '#202020' : '#171717',
                color: rightTab === 'derived' ? '#ffffff' : '#a3a3a3',
                fontSize: 11,
                fontWeight: 600,
                cursor: 'pointer',
                whiteSpace: 'nowrap',
              }}
            >
              <Package size={12} color={rightTab === 'derived' ? '#2563eb' : '#737373'} />
              <span>BOM 衍生材料 ({v4Summary.derivedCount})</span>
            </button>
          </div>

          {/* Scrollable Controller Content */}
          <div style={{ flex: 1, overflowY: 'auto', minHeight: 0, display: 'flex', flexDirection: 'column' }}>
            {/* TAB 1: Dimensions, Tolerances & View Set Control */}
            <div style={{ display: rightTab === 'dimensions' ? 'flex' : 'none', flexDirection: 'column' }}>
              {/* Knowledge & Personal Learning Telemetry */}
              <div style={{ padding: '8px 12px', background: '#141414', borderBottom: '1px solid #262626', display: 'flex', flexDirection: 'column', gap: 8 }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 6 }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 11, color: '#d4d4d4' }}>
                    <Database size={13} color="#3b82f6" />
                    <span>
                      公司庫 <strong style={{ color: '#f5f5f5' }}>{stats?.historical_db?.total_drawings ?? 3090}</strong> 張
                      （<strong style={{ color: '#93c5fd' }}>{stats?.historical_db?.eligible_cases ?? 10479}</strong> 公差案例）
                    </span>
                  </div>
                  <button
                    type="button"
                    onClick={openMemoryDrawer}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 4,
                      padding: '3px 8px',
                      background: '#262626',
                      border: '1px solid #404040',
                      borderRadius: 4,
                      color: '#93c5fd',
                      fontSize: 11,
                      cursor: 'pointer',
                    }}
                  >
                    <UserCheck size={12} />
                    <span>
                      參考：{referenceSourceMode === 'COMPANY_ONLY' ? '僅公司庫' : referenceSourceMode === 'PERSONAL_ONLY' ? '僅個人庫' : '公司+個人'} · {stats?.personal_learning?.personal_cases_count ?? 0} 個人案例
                    </span>
                  </button>
                </div>

                {/* Customer + Material Row */}
                <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
                    <span style={{ fontSize: 10, color: '#a3a3a3' }}>客戶規範 / 記憶分組</span>
                    {creatingCustomer ? (
                      <div style={{ display: 'flex', gap: 4 }}>
                        <input
                          type="text"
                          value={newCustomerName}
                          onChange={(e) => setNewCustomerName(e.target.value)}
                          placeholder="輸入客戶名稱"
                          onKeyDown={(e) => { if (e.key === 'Enter') handleCreateCustomer(); }}
                          style={{ flex: 1, minWidth: 0, background: '#262626', border: '1px solid #2563eb', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 6px' }}
                        />
                        <button type="button" onClick={handleCreateCustomer} style={{ padding: '4px 7px', background: '#2563eb', border: 'none', borderRadius: 3, color: '#fff', fontSize: 11, cursor: 'pointer' }}>
                          存
                        </button>
                        <button type="button" onClick={() => setCreatingCustomer(false)} style={{ padding: '4px 6px', background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#a3a3a3', fontSize: 11, cursor: 'pointer' }}>
                          <X size={11} />
                        </button>
                      </div>
                    ) : (
                      <div style={{ display: 'flex', gap: 4 }}>
                        <select
                          aria-label="客戶分組"
                          value={selectedCustomerId}
                          onChange={(e) => setSelectedCustomerId(e.target.value)}
                          style={{ flex: 1, minWidth: 0, background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 6px' }}
                        >
                          <option value="">通用（不限客戶）</option>
                          {customers.map((c) => (
                            <option key={c.customer_id} value={c.customer_id}>
                              {c.name}
                            </option>
                          ))}
                        </select>
                        <button
                          type="button"
                          title="新增客戶規範分組"
                          onClick={() => setCreatingCustomer(true)}
                          style={{ padding: '4px 6px', background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#d4d4d4', cursor: 'pointer' }}
                        >
                          <Plus size={12} />
                        </button>
                      </div>
                    )}
                  </div>

                  <div style={{ display: 'flex', flexDirection: 'column', gap: 3, gridColumn: '1 / -1' }}>
                    <span style={{ fontSize: 10, color: '#a3a3a3' }}>圖面標題欄名稱（PART NO.，重新生成即套用）</span>
                    <input
                      type="text"
                      aria-label="圖面標題欄名稱"
                      value={customDrawingTitle}
                      onChange={(e) => setCustomDrawingTitle(e.target.value)}
                      placeholder={partName || partId}
                      maxLength={120}
                      style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 7px' }}
                    />
                  </div>

                  <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
                    <span style={{ fontSize: 10, color: '#a3a3a3' }}>材質 / 製程（自動套用製程公差）</span>
                    <select
                      aria-label="材質與製程"
                      value={materialProcess}
                      onChange={(e) => setMaterialProcess(e.target.value)}
                      style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 6px' }}
                    >
                      <option value="UNSPECIFIED">自動依幾何與歷史圖推斷</option>
                      {Object.entries(analysis?.material_options || {}).map(([code, meta]) => (
                        <option key={code} value={code}>
                          {meta.label || code}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                {/* Assembly Recommendation Banner (GAP-01) */}
                {partId !== '__full_assembly__' && hasMultiPartAssembly && analysis?.assembly_hint?.recommended && (
                  <div
                    style={{
                      background: '#1f2937',
                      border: '1px solid #334155',
                      borderLeft: '3px solid #3b82f6',
                      borderRadius: 4,
                      padding: '8px 10px',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 6,
                    }}
                  >
                    <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 8 }}>
                      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 7, minWidth: 0 }}>
                        <Layers size={14} color="#3b82f6" style={{ flexShrink: 0, marginTop: 1 }} />
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 3, minWidth: 0 }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                            <span style={{ fontSize: 11, fontWeight: 700, color: '#f5f5f5' }}>
                              建議切換至完整組合件分析
                            </span>
                            {analysis.assembly_hint.ref_drawing && (
                              <span
                                style={{
                                  fontSize: 10,
                                  fontFamily: 'monospace',
                                  padding: '1px 5px',
                                  borderRadius: 3,
                                  background: '#171717',
                                  border: '1px solid #404040',
                                  color: '#93c5fd',
                                }}
                              >
                                {analysis.assembly_hint.ref_drawing}
                              </span>
                            )}
                          </div>
                          <span style={{ fontSize: 10, color: '#cbd5e1', lineHeight: 1.45 }}>
                            {analysis.assembly_hint.reason}
                          </span>
                          {typeof analysis.assembly_hint.ref_height_mm === 'number' &&
                            typeof analysis.assembly_hint.part_height_mm === 'number' && (
                              <span style={{ fontSize: 10, color: '#94a3b8', fontFamily: 'monospace' }}>
                                原圖高度 {analysis.assembly_hint.ref_height_mm.toFixed(1)} mm · 當前單件 {analysis.assembly_hint.part_height_mm.toFixed(1)} mm
                              </span>
                            )}
                        </div>
                      </div>
                      {(onSwitchToFullAssembly || onSelectFullAssembly) && (
                        <button
                          type="button"
                          onClick={() => triggerFullAssemblySwitch(false)}
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 4,
                            padding: '5px 9px',
                            background: '#2563eb',
                            border: 'none',
                            borderRadius: 4,
                            color: '#ffffff',
                            fontSize: 11,
                            fontWeight: 600,
                            cursor: 'pointer',
                            whiteSpace: 'nowrap',
                            flexShrink: 0,
                          }}
                        >
                          <Layers size={12} />
                          <span>切換至完整組合件分析</span>
                        </button>
                      )}
                    </div>
                  </div>
                )}

                {/* Similar Historical Drawings Card with 4-Source Database Selector */}
                {analysis && analysis.similar_drawings && analysis.similar_drawings.length > 0 && (() => {
                  const allSims = analysis.similar_drawings;
                  const custSimsAll = allSims.filter((s) => s.source_type === 'CUSTOMER_SNAPSHOT');
                  const persSims = allSims.filter((s) => s.source_type === 'PERSONAL_SNAPSHOT');
                  const compSims = allSims.filter(
                    (s) => s.source_type === 'COMPANY_HISTORICAL' || s.source_type === 'COMPANY_SAVED_SNAPSHOT',
                  );
                  const customerFilterOptions: Array<{ id: string; name: string; count: number }> = [];
                  const seenCustIds = new Set<string>();
                  for (const c of customers) {
                    const cnt = custSimsAll.filter((s) => s.customer_id === c.customer_id).length;
                    customerFilterOptions.push({ id: c.customer_id, name: c.name, count: cnt });
                    seenCustIds.add(c.customer_id);
                  }
                  for (const s of custSimsAll) {
                    if (s.customer_id && !seenCustIds.has(s.customer_id)) {
                      const cnt = custSimsAll.filter((x) => x.customer_id === s.customer_id).length;
                      customerFilterOptions.push({
                        id: s.customer_id,
                        name: s.customer_name || '客戶庫',
                        count: cnt,
                      });
                      seenCustIds.add(s.customer_id);
                    }
                  }
                  const activeCustFilter =
                    similarCustomerFilter !== 'all' &&
                    customerFilterOptions.some((o) => o.id === similarCustomerFilter)
                      ? similarCustomerFilter
                      : 'all';
                  const custSims =
                    activeCustFilter === 'all'
                      ? custSimsAll
                      : custSimsAll.filter((s) => s.customer_id === activeCustFilter);
                  const filteredSims =
                    similarSourceFilter === 'customer'
                      ? custSims
                      : similarSourceFilter === 'personal'
                        ? persSims
                        : similarSourceFilter === 'company'
                          ? compSims
                          : allSims;

                  return (
                    <div style={{ background: '#171717', border: '1px solid #2563eb', borderRadius: 4, padding: '8px 9px', display: 'flex', flexDirection: 'column', gap: 6 }}>
                      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                        <span style={{ fontSize: 11, fontWeight: 600, color: '#e5e5e5', display: 'flex', alignItems: 'center', gap: 5 }}>
                          <BookOpen size={12} color="#3b82f6" />
                          <span>相似歷史圖面（依純 3D 幾何檢索）</span>
                        </span>
                        <span style={{ fontSize: 10, color: '#737373' }}>顯示 {Math.min(6, filteredSims.length)} / {filteredSims.length}</span>
                      </div>

                      {/* 4-Source Database Filter Bar */}
                      <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }}>
                        {(
                          [
                            ['company', `公司原圖庫 (${compSims.length})`],
                            ['all', `全部 (${allSims.length})`],
                            ['customer', `客戶歸檔 (${custSimsAll.length})`],
                            ['personal', `個人歸檔 (${persSims.length})`],
                          ] as const
                        ).map(([key, lbl]) => (
                          <button
                            key={key}
                            type="button"
                            onClick={() => setSimilarSourceFilter(key)}
                            style={{
                              padding: '2px 7px',
                              fontSize: 10,
                              borderRadius: 3,
                              border: `1px solid ${similarSourceFilter === key ? '#2563eb' : '#404040'}`,
                              background: similarSourceFilter === key ? '#2563eb' : '#262626',
                              color: similarSourceFilter === key ? '#ffffff' : '#d4d4d4',
                              cursor: 'pointer',
                              fontWeight: similarSourceFilter === key ? 600 : 400,
                            }}
                          >
                            {lbl}
                          </button>
                        ))}
                      </div>

                      {/* Per-Customer Selector when Customer Archive tab is active */}
                      {similarSourceFilter === 'customer' && (
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                          <span style={{ fontSize: 10, color: '#a3a3a3', whiteSpace: 'nowrap' }}>篩選客戶：</span>
                          <select
                            value={activeCustFilter}
                            onChange={(e) => setSimilarCustomerFilter(e.target.value)}
                            style={{
                              flex: 1,
                              minWidth: 0,
                              padding: '3px 6px',
                              background: '#262626',
                              border: '1px solid #404040',
                              borderRadius: 3,
                              color: '#f5f5f5',
                              fontSize: 10,
                            }}
                          >
                            <option value="all">全部客戶 ({custSimsAll.length})</option>
                            {customerFilterOptions.map((c) => (
                              <option key={c.id} value={c.id}>
                                {c.name} ({c.count})
                              </option>
                            ))}
                          </select>
                        </div>
                      )}

                      {filteredSims.length === 0 ? (
                        <div style={{ fontSize: 10, color: '#a3a3a3', padding: '4px 2px' }}>
                          {similarSourceFilter === 'customer'
                            ? activeCustFilter === 'all'
                              ? '目前尚無相似的客戶歸檔圖面，可於右上角「儲存納入參考庫」選擇客戶歸檔。'
                              : '此客戶尚無與本零件相似的歸檔圖面，可切換「全部客戶」或「全部」檢視。'
                            : '此資料庫來源目前尚無相似舊圖，可切換「全部」或「公司原圖庫」檢視。'}
                        </div>
                      ) : (
                        filteredSims.slice(0, 6).map((sd) => {
                          const isCompany = sd.source_type === 'COMPANY_HISTORICAL';
                          const isCustomerSnap = sd.source_type === 'CUSTOMER_SNAPSHOT';
                          const refName = sd.drawing_file || sd.part_name;
                          const primaryUrl = isCompany
                            ? getV3ReferenceDrawingUrl(refName, { source: 'company' })
                            : getV3ReferenceDrawingUrl(refName, { source: 'personal', renderId: sd.render_id });
                          const altUrl = !isCompany
                            ? getV3ReferenceDrawingUrl(refName, { source: 'company' })
                            : undefined;
                          const canPreview = Boolean(isCompany ? refName : sd.render_id);

                          return (
                            <div
                              key={sd.snapshot_id}
                              style={{
                                display: 'flex',
                                alignItems: 'center',
                                justifyContent: 'space-between',
                                gap: 6,
                                padding: '5px 7px',
                                background: '#1f1f1f',
                                border: '1px solid #333333',
                                borderRadius: 3,
                              }}
                            >
                              <div style={{ minWidth: 0, flex: 1 }}>
                                <div style={{ display: 'flex', alignItems: 'center', gap: 5 }}>
                                  <span style={{ fontSize: 10, padding: '1px 5px', borderRadius: 3, background: isCompany ? '#1e3a8a' : isCustomerSnap ? '#164e63' : '#14532d', color: isCompany ? '#bfdbfe' : isCustomerSnap ? '#a5f3fc' : '#bbf7d0', fontWeight: 600, flexShrink: 0 }}>
                                    {Math.round(sd.similarity * 100)}%
                                  </span>
                                  <span style={{ fontSize: 11, fontWeight: 600, color: '#f5f5f5', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                    {refName}{sd.title_raw ? ` (${sd.title_raw})` : ''}
                                  </span>
                                </div>
                                <div style={{ fontSize: 10, color: '#a3a3a3', marginTop: 2, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                  {sd.source_label || (isCompany ? '公司歷史圖庫' : '個人歸檔')} · {sd.part_family}
                                  {sd.selections?.length ? ` · ${sd.selections.length} 標註` : ''}
                                  {sd.material_raw ? ` · ${sd.material_raw}` : ''}
                                </div>
                              </div>
                              <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexShrink: 0 }}>
                                {canPreview && (
                                  <button
                                    type="button"
                                    onClick={() =>
                                      openRefPreviewModal({
                                        title: `${sd.source_label || (isCompany ? '公司原圖' : '個人 V3 歸檔')}：${refName}${sd.title_raw ? ` (${sd.title_raw})` : ''}`,
                                        subtitle: `相似度 ${Math.round(sd.similarity * 100)}% · ${sd.part_family}${isAdmin && sd.drawn_by ? ` · 繪圖 ${sd.drawn_by}` : ''}`,
                                        url: primaryUrl,
                                        altUrl,
                                        altLabel: altUrl ? '切換看公司原圖' : undefined,
                                      })
                                    }
                                    style={{
                                      display: 'flex',
                                      alignItems: 'center',
                                      gap: 3,
                                      padding: '3px 6px',
                                      background: '#262626',
                                      border: '1px solid #404040',
                                      borderRadius: 3,
                                      color: '#d4d4d4',
                                      fontSize: 10,
                                      cursor: 'pointer',
                                    }}
                                    title="檢視歷史參考圖面預覽"
                                  >
                                    <Eye size={11} />
                                    <span>{isCompany ? '原圖' : '預覽'}</span>
                                  </button>
                                )}
                                <button
                                  type="button"
                                  disabled={isApplyingDrawing}
                                  onClick={() => handleApplySimilarDrawing(sd)}
                                  style={{
                                    display: 'flex',
                                    alignItems: 'center',
                                    gap: 3,
                                    padding: '3px 7px',
                                    background: '#2563eb',
                                    border: 'none',
                                    borderRadius: 3,
                                    color: '#ffffff',
                                    fontSize: 10,
                                    fontWeight: 600,
                                    cursor: isApplyingDrawing ? 'not-allowed' : 'pointer',
                                  }}
                                >
                                  <Copy size={11} />
                                  <span>{isApplyingDrawing ? '比對中...' : '套用規則'}</span>
                                </button>
                              </div>
                            </div>
                          );
                        })
                      )}
                    </div>
                  );
                })()}

                {/* Sheet View Set Control (GAP-15: Auto-Inherited + Manual 6-Face / Section Toggles) */}
                <div
                  style={{
                    background: '#171717',
                    border: '1px solid #262626',
                    borderRadius: 4,
                    padding: '7px 9px',
                    display: 'flex',
                    flexDirection: 'column',
                    gap: 6,
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, flexWrap: 'wrap' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 11, fontWeight: 600, color: '#e5e5e5' }}>
                      <Layers size={12} color="#2563eb" />
                      <span>視圖配置列</span>
                      <span style={{ fontSize: 10, color: '#a3a3a3', fontWeight: 400 }}>
                        ({enabledViews.length} 視圖)
                      </span>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }}>
                      {viewTopologyBadge && (
                        <span
                          style={{
                            fontSize: 9,
                            padding: '1px 6px',
                            borderRadius: 3,
                            background: '#172554',
                            border: '1px solid #2563eb',
                            color: '#93c5fd',
                            fontWeight: 600,
                          }}
                        >
                          {viewTopologyBadge}
                        </span>
                      )}
                      {appliedGeneralTolTable && appliedGeneralTolTable.length > 0 && (
                        <span
                          title={appliedGeneralTolTable.map((r) => `${r.range_label}: ${r.tol_label}`).join(' | ')}
                          style={{
                            fontSize: 9,
                            padding: '1px 6px',
                            borderRadius: 3,
                            background: '#14291f',
                            border: '1px solid #16a34a',
                            color: '#86efac',
                            fontWeight: 600,
                          }}
                        >
                          一般公差表 ({appliedGeneralTolTable.length} 階)
                        </span>
                      )}
                    </div>
                  </div>
                  <div style={{ display: 'grid', gridTemplateColumns: 'repeat(9, 1fr)', gap: 3 }}>
                    {CANONICAL_VIEWS.map((v) => {
                      const active = enabledViews.includes(v.id);
                      const isLastActive = active && enabledViews.length <= 1;
                      return (
                        <button
                          key={v.id}
                          type="button"
                          onClick={() => handleToggleSheetView(v.id)}
                          disabled={isLastActive}
                          title={isLastActive ? `${v.fullLabel}（至少須保留 1 個視圖）` : `切換${v.fullLabel}`}
                          style={{
                            padding: '4px 1px',
                            borderRadius: 3,
                            border: `1px solid ${active ? '#2563eb' : '#404040'}`,
                            background: active ? '#2563eb' : '#262626',
                            color: active ? '#ffffff' : '#a3a3a3',
                            fontSize: 10,
                            fontWeight: active ? 700 : 500,
                            cursor: isLastActive ? 'not-allowed' : 'pointer',
                            textAlign: 'center',
                          }}
                        >
                          {v.buttonLabel}
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* V5.7 Surface Zones, Heatpipe Thermal Zones & Overlay Controls (Contextual — only shown when active/detected) */}
                {(surfaceZones.length > 0 || heatpipeThermalZones || refDatumCount > 0 || refOverlayCircleCount > 0) && (
                  <div
                    style={{
                      background: '#171717',
                      border: '1px solid #262626',
                      borderRadius: 4,
                      padding: '6px 9px',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 6,
                    }}
                  >
                    <button
                      type="button"
                      onClick={() => setShowSurfaceZonesPanel((prev) => !prev)}
                      style={{
                        background: 'none',
                        border: 'none',
                        padding: 0,
                        width: '100%',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 6,
                        cursor: 'pointer',
                        textAlign: 'left',
                      }}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 11, fontWeight: 600, color: '#e5e5e5' }}>
                        {showSurfaceZonesPanel ? <ChevronDown size={13} color="#a3a3a3" /> : <ChevronRight size={13} color="#a3a3a3" />}
                        <Layers size={12} color="#22c55e" />
                        <span>表面區域／熱區與工藝覆蓋層 (V5.8)</span>
                      </div>
                      <span style={{ fontSize: 10, color: '#a3a3a3', fontFamily: 'monospace' }}>
                        {surfaceZones.filter((z) => z.enabled).length}/{surfaceZones.length} 區
                      </span>
                    </button>
                    {showSurfaceZonesPanel && (
                      <div style={{ borderTop: '1px solid #262626', paddingTop: 6, display: 'flex', flexDirection: 'column', gap: 5 }}>
                        {surfaceZones.map((z) => (
                          <div
                            key={z.zone_id}
                            onMouseEnter={() => setHoveredZoneId(z.zone_id)}
                            onMouseLeave={() => setHoveredZoneId(null)}
                            style={{
                              display: 'flex',
                              alignItems: 'center',
                              gap: 6,
                              padding: '4px 6px',
                              background: hoveredZoneId === z.zone_id ? '#262626' : '#1c1c1c',
                              border: `1px solid ${z.enabled ? '#333333' : '#262626'}`,
                              borderRadius: 3,
                              fontSize: 11,
                            }}
                          >
                            <input
                              type="checkbox"
                              checked={z.enabled}
                              onChange={(e) => {
                                const checked = e.target.checked;
                                setSurfaceZones((prev) =>
                                  prev.map((item) => (item.zone_id === z.zone_id ? { ...item, enabled: checked } : item)),
                                );
                              }}
                              style={{ cursor: 'pointer' }}
                            />
                            <span
                              style={{
                                width: 9,
                                height: 9,
                                borderRadius: 2,
                                background: z.color_hex || '#22c55e',
                                flexShrink: 0,
                              }}
                            />
                            <input
                              type="text"
                              value={z.label}
                              onChange={(e) => {
                                const val = e.target.value;
                                setSurfaceZones((prev) =>
                                  prev.map((item) => (item.zone_id === z.zone_id ? { ...item, label: val } : item)),
                                );
                              }}
                              style={{
                                flex: 1,
                                minWidth: 0,
                                background: 'transparent',
                                border: 'none',
                                color: z.enabled ? '#e5e5e5' : '#737373',
                                fontSize: 11,
                                outline: 'none',
                              }}
                            />
                            <span style={{ fontSize: 9, color: '#a3a3a3', fontFamily: 'monospace', whiteSpace: 'nowrap' }}>
                              {VIEW_SHORT_LABELS[z.view_type] || z.view_type}
                            </span>
                            {z.source_tier === 'TIER_4_USER_3D_PICK' && (
                              <button
                                type="button"
                                title="移除自訂表面區域"
                                onClick={() => setSurfaceZones((prev) => prev.filter((item) => item.zone_id !== z.zone_id))}
                                style={{ background: 'none', border: 'none', color: '#a3a3a3', cursor: 'pointer', padding: 1 }}
                              >
                                <Trash2 size={11} />
                              </button>
                            )}
                          </div>
                        ))}
                        {heatpipeThermalZones && (
                          <div
                            style={{
                              padding: '5px 6px',
                              background: '#1c1c1c',
                              border: '1px solid #333333',
                              borderRadius: 3,
                              display: 'flex',
                              flexDirection: 'column',
                              gap: 4,
                              fontSize: 10,
                              color: '#d4d4d4',
                            }}
                          >
                            <div style={{ fontWeight: 600, color: '#93c5fd' }}>
                              熱管測試熱區 ({heatpipeThermalZones.zone_style === 'EN_HATCH' ? '英文斜線區' : '標準尺寸區'})
                            </div>
                            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: 4 }}>
                              <label style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                                <span style={{ color: '#a3a3a3' }}>加熱區 mm</span>
                                <input
                                  type="number"
                                  step="0.5"
                                  placeholder={String(heatpipeThermalZones.heating_zone?.length_mm ?? '')}
                                  value={thermalOverride.heating_len_mm ?? ''}
                                  onChange={(e) => setThermalOverride((p) => ({ ...p, heating_len_mm: e.target.value }))}
                                  style={{ background: '#171717', border: '1px solid #404040', borderRadius: 2, color: '#f5f5f5', padding: '2px 4px', fontSize: 10 }}
                                />
                              </label>
                              <label style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                                <span style={{ color: '#a3a3a3' }}>散熱區 mm</span>
                                <input
                                  type="number"
                                  step="0.5"
                                  placeholder={String(heatpipeThermalZones.cooling_zone?.length_mm ?? '')}
                                  value={thermalOverride.cooling_len_mm ?? ''}
                                  onChange={(e) => setThermalOverride((p) => ({ ...p, cooling_len_mm: e.target.value }))}
                                  style={{ background: '#171717', border: '1px solid #404040', borderRadius: 2, color: '#f5f5f5', padding: '2px 4px', fontSize: 10 }}
                                />
                              </label>
                              <label style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                                <span style={{ color: '#a3a3a3' }}>瓦數 QIN</span>
                                <input
                                  type="text"
                                  placeholder={heatpipeThermalZones.heating_zone?.qin_text || 'Power : 56W'}
                                  value={thermalOverride.qin_text ?? ''}
                                  onChange={(e) => setThermalOverride((p) => ({ ...p, qin_text: e.target.value }))}
                                  style={{ background: '#171717', border: '1px solid #404040', borderRadius: 2, color: '#f5f5f5', padding: '2px 4px', fontSize: 10 }}
                                />
                              </label>
                            </div>
                          </div>
                        )}
                        {(refDatumCount > 0 || refOverlayCircleCount > 0) && (
                          <div style={{ display: 'flex', gap: 10, fontSize: 10, color: '#d4d4d4', paddingTop: 2 }}>
                            {refDatumCount > 0 && (
                              <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
                                <input
                                  type="checkbox"
                                  checked={showDatumSymbols}
                                  onChange={(e) => setShowDatumSymbols(e.target.checked)}
                                />
                                <span>ISO 5459 基準框 ({refDatumCount})</span>
                              </label>
                            )}
                            {refOverlayCircleCount > 0 && (
                              <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
                                <input
                                  type="checkbox"
                                  checked={showOverlayCircles}
                                  onChange={(e) => setShowOverlayCircles(e.target.checked)}
                                />
                                <span>參考圓覆蓋層 ({refOverlayCircleCount})</span>
                              </label>
                            )}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                )}

                {/* Applied Reference Unmatched Cases Notice (C2-2: UNMODELED_IN_3D Fillet Hints) */}
                {appliedUnmatchedCases.length > 0 && (() => {
                  const unmodeledCount = appliedUnmatchedCases.filter(
                    (u) => u.reason_code === 'UNMODELED_IN_3D',
                  ).length;
                  return (
                    <div
                      style={{
                        background: '#171717',
                        border: `1px solid ${unmodeledCount > 0 ? '#78350f' : '#262626'}`,
                        borderRadius: 4,
                        padding: '6px 9px',
                        display: 'flex',
                        flexDirection: 'column',
                        gap: 6,
                      }}
                    >
                      <button
                        type="button"
                        onClick={() => setShowAppliedUnmatched((prev) => !prev)}
                        style={{
                          background: 'none',
                          border: 'none',
                          padding: 0,
                          width: '100%',
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 6,
                          cursor: 'pointer',
                          textAlign: 'left',
                        }}
                      >
                        <div
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 5,
                            fontSize: 11,
                            fontWeight: 600,
                            color: unmodeledCount > 0 ? '#fcd34d' : '#d4d4d4',
                            minWidth: 0,
                          }}
                        >
                          {showAppliedUnmatched ? (
                            <ChevronDown size={13} color="#a3a3a3" style={{ flexShrink: 0 }} />
                          ) : (
                            <ChevronRight size={13} color="#a3a3a3" style={{ flexShrink: 0 }} />
                          )}
                          {unmodeledCount > 0 ? (
                            <AlertTriangle size={12} color="#f59e0b" style={{ flexShrink: 0 }} />
                          ) : (
                            <Info size={12} color="#93c5fd" style={{ flexShrink: 0 }} />
                          )}
                          <span>
                            原圖未對應項目 ({appliedUnmatchedCases.length}) — 點擊檢視
                            {unmodeledCount > 0 ? '（含 3D 未建模圓角提示）' : ''}
                          </span>
                        </div>
                        {unmodeledCount > 0 && (
                          <span
                            style={{
                              fontSize: 9,
                              padding: '1px 5px',
                              borderRadius: 3,
                              background: '#2b2112',
                              border: '1px solid #d97706',
                              color: '#fcd34d',
                              fontFamily: 'monospace',
                              fontWeight: 700,
                              whiteSpace: 'nowrap',
                              flexShrink: 0,
                            }}
                          >
                            UNMODELED_IN_3D ({unmodeledCount})
                          </span>
                        )}
                      </button>
                      {showAppliedUnmatched && (
                        <div
                          style={{
                            borderTop: '1px solid #262626',
                            paddingTop: 6,
                            display: 'flex',
                            flexDirection: 'column',
                            gap: 4,
                            maxHeight: 190,
                            overflowY: 'auto',
                          }}
                        >
                          {appliedUnmatchedCases.map((u, idx) => (
                            <UnmatchedCaseRow key={u.source_case_id || idx} item={u} />
                          ))}
                        </div>
                      )}
                    </div>
                  );
                })()}

                {/* One-Click Tolerance Recommend Bar */}
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                  <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 11, color: '#d4d4d4', cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={includeCompanyCases}
                      onChange={(e) => setIncludeCompanyCases(e.target.checked)}
                      style={{ accentColor: '#2563eb' }}
                    />
                    <span>結合公司歷史圖庫推薦（否則僅用個人／客戶記憶）</span>
                  </label>
                  <button
                    type="button"
                    onClick={handleRecommendTolerances}
                    disabled={isRecommending || allIntents.length === 0}
                    title={activeReferenceDrawingFile ? `優先對齊參考原圖：${activeReferenceDrawingFile}` : '依幾何與歷史案例計算智慧公差推薦'}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 5,
                      padding: '5px 10px',
                      background: '#2563eb',
                      border: 'none',
                      borderRadius: 4,
                      color: '#ffffff',
                      fontSize: 11,
                      fontWeight: 600,
                      cursor: isRecommending || allIntents.length === 0 ? 'not-allowed' : 'pointer',
                      opacity: isRecommending || allIntents.length === 0 ? 0.6 : 1,
                      flexShrink: 0,
                    }}
                  >
                    {isRecommending ? <Loader2 size={12} className="animate-spin" /> : <Cpu size={12} />}
                    <span>{isRecommending ? '推薦計算中...' : '智慧公差推薦'}</span>
                  </button>
                </div>
              </div>

              {/* Filter & Search Bar */}
              <div style={{ padding: '7px 12px', background: '#171717', borderBottom: '1px solid #262626', display: 'flex', flexDirection: 'column', gap: 6 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                  <div style={{ position: 'relative', flex: 1 }}>
                    <Search size={12} color="#737373" style={{ position: 'absolute', left: 7, top: 7 }} />
                    <input
                      type="text"
                      value={searchText}
                      onChange={(e) => setSearchText(e.target.value)}
                      placeholder="搜尋特徵名稱、角色或數值..."
                      style={{ width: '100%', boxSizing: 'border-box', background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 8px 4px 24px' }}
                    />
                  </div>
                  <button
                    type="button"
                    onClick={() => setSelectedIntentIds(new Set(filteredIntents.map((i) => i.intent_id)))}
                    style={{ padding: '4px 7px', background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#d4d4d4', fontSize: 10, cursor: 'pointer' }}
                  >
                    全選
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      const core = new Set(
                        allIntents
                          .filter((i) => i.default_selected || i.selection_reason?.auto_selected)
                          .map((i) => i.intent_id),
                      );
                      setSelectedIntentIds(core);
                    }}
                    style={{ padding: '4px 7px', background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#d4d4d4', fontSize: 10, cursor: 'pointer' }}
                  >
                    預設核心
                  </button>
                  <button
                    type="button"
                    onClick={() => setSelectedIntentIds(new Set())}
                    style={{ padding: '4px 7px', background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#a3a3a3', fontSize: 10, cursor: 'pointer' }}
                  >
                    清空
                  </button>
                </div>
                <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                  {FILTER_TABS.map(([id, lbl]) => (
                    <button
                      key={id}
                      type="button"
                      onClick={() => setListFilter(id)}
                      style={{
                        padding: '2px 7px',
                        fontSize: 10,
                        borderRadius: 3,
                        border: `1px solid ${listFilter === id ? '#2563eb' : '#333333'}`,
                        background: listFilter === id ? '#1e3a8a' : '#262626',
                        color: listFilter === id ? '#ffffff' : '#a3a3a3',
                        cursor: 'pointer',
                      }}
                    >
                      {lbl}
                    </button>
                  ))}
                </div>
              </div>

              {/* Intents List */}
              <div style={{ padding: '8px 10px', display: 'flex', flexDirection: 'column', gap: 6 }}>
                {isLoadingAnalysis ? (
                  <div style={{ padding: 28, display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8, color: '#a3a3a3', fontSize: 12 }}>
                    <Loader2 size={16} className="animate-spin" color="#2563eb" />
                    <span>正在執行 V3 B-Rep AAG 幾何拓樸特徵提取...</span>
                  </div>
                ) : filteredIntents.length === 0 ? (
                  <div style={{ padding: 24, textAlign: 'center', color: '#737373', fontSize: 12 }}>
                    沒有符合條件的特徵；可切換「自由點面量測」直接在 3D 模型上點選任意面。
                  </div>
                ) : (
                  filteredIntents.map((it) => {
                    const isSel = selectedIntentIds.has(it.intent_id);
                    const isHov = hoveredIntentId === it.intent_id;
                    const isExp = expandedIntentIds.has(it.intent_id);
                    const ov = overrides[it.intent_id] || {};
                    const availViews = getAvailableViewsForIntent(it);
                    const activeViews = getSelectedViewsForIntent(it, ov);
                    const viewSummaryLabel = activeViews
                      .map((v) => VIEW_SHORT_LABELS[v] || v.toUpperCase())
                      .join('+');
                    const cpkBadgeText = ov.cpk_symbol || (ov.is_critical_cpk ? 'CPK' : null);
                    const rec = recommendations[it.intent_id];
                    const tolCfg = ov.tolerance_config || rec?.tolerance_config;
                    const tolStr = formatV3Tolerance(tolCfg);
                    const isGeneralConfirmed =
                      Boolean(rec?.is_general_tolerance_confirmed) &&
                      (!tolCfg || !tolCfg.mode || tolCfg.mode === 'NONE');
                    const matchedRefDrawing = rec?.matched_reference_drawing;
                    const badgeTolText = isGeneralConfirmed ? '一般公差 (原圖確認)' : tolStr;
                    const tierStyle = isGeneralConfirmed
                      ? { bg: '#14291f', border: '#15803d', text: '#86efac' }
                      : TIER_COLORS[rec?.tier_level || 'TIER_5_GENERAL'] || TIER_COLORS.TIER_5_GENERAL;
                    const badgeTooltip = [
                      isGeneralConfirmed ? '一般公差 (原圖確認)' : null,
                      matchedRefDrawing ? `匹配原圖：${matchedRefDrawing}` : null,
                      rec?.reasoning || '點擊展開調整公差',
                    ]
                      .filter(Boolean)
                      .join(' · ');

                    return (
                      <div
                        key={it.intent_id}
                        onMouseEnter={() => setHoveredIntentId(it.intent_id)}
                        onMouseLeave={() => setHoveredIntentId(null)}
                        style={{
                          background: isHov ? '#202633' : isSel ? '#171d29' : '#171717',
                          border: `1px solid ${isHov ? '#fbbf24' : isSel ? '#2563eb' : '#262626'}`,
                          borderRadius: 4,
                          padding: '7px 9px',
                          display: 'flex',
                          flexDirection: 'column',
                          gap: 5,
                        }}
                      >
                        <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                          <input
                            type="checkbox"
                            checked={isSel}
                            onChange={() => handleToggleIntent(it.intent_id)}
                            style={{ accentColor: '#2563eb', cursor: 'pointer', flexShrink: 0 }}
                          />
                          <div style={{ flex: 1, minWidth: 0 }}>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexWrap: 'wrap' }}>
                              <span style={{ fontSize: 12, fontWeight: 600, color: '#f5f5f5' }}>{formatCadTokens(it.name)}</span>
                              <span style={{ fontSize: 11, fontFamily: 'monospace', color: '#93c5fd', fontWeight: 600 }}>
                                {formatCadTokens(it.default_prefix)}{Number(it.nominal_value).toFixed(2)}{it.unit === 'deg' ? '°' : ''}
                              </span>
                              {cpkBadgeText && (
                                <span
                                  title="關鍵管控尺寸 (CPK / FAI)"
                                  style={{
                                    fontSize: 9,
                                    padding: '1px 5px',
                                    borderRadius: 3,
                                    background: '#2b2112',
                                    border: '1px solid #d97706',
                                    color: '#fde047',
                                    fontFamily: 'monospace',
                                    fontWeight: 700,
                                  }}
                                >
                                  {cpkBadgeText}
                                </span>
                              )}
                              <span
                                title={`標註視向：${activeViews.map((v) => CANONICAL_VIEWS.find((c) => c.id === v)?.fullLabel || v).join('、')}`}
                                style={{
                                  fontSize: 9,
                                  padding: '1px 5px',
                                  borderRadius: 3,
                                  background: '#1f2937',
                                  border: '1px solid #334155',
                                  color: '#cbd5e1',
                                  fontWeight: 600,
                                }}
                              >
                                {viewSummaryLabel}
                              </span>
                              {it.selection_reason?.badge && (
                                <span
                                  title={it.selection_reason.detail}
                                  style={{ fontSize: 9, padding: '1px 5px', borderRadius: 3, background: '#262626', border: '1px solid #404040', color: '#cbd5e1' }}
                                >
                                  {it.selection_reason.badge}
                                </span>
                              )}
                              {it.source_layer === 'USER_FACE_PICK' && (
                                <button
                                  type="button"
                                  onClick={() => handleSaveDemoRule(it)}
                                  title="記住這組面的拓樸關係，以後類似零件自動出現"
                                  style={{
                                    display: 'flex',
                                    alignItems: 'center',
                                    gap: 3,
                                    padding: '1px 5px',
                                    background: '#164e63',
                                    border: '1px solid #0891b2',
                                    borderRadius: 3,
                                    color: '#cffafe',
                                    fontSize: 9,
                                    cursor: 'pointer',
                                  }}
                                >
                                  <Save size={9} />
                                  <span>存為示範規則</span>
                                </button>
                              )}
                            </div>
                          </div>

                          <span
                            style={{
                              fontSize: 10,
                              padding: '2px 6px',
                              borderRadius: 3,
                              background: tierStyle.bg,
                              border: `1px solid ${tierStyle.border}`,
                              color: tierStyle.text,
                              fontFamily: 'monospace',
                              whiteSpace: 'nowrap',
                            }}
                            title={badgeTooltip}
                          >
                            {badgeTolText}
                          </span>

                          <button
                            type="button"
                            onClick={() =>
                              setExpandedIntentIds((prev) => {
                                const next = new Set(prev);
                                if (next.has(it.intent_id)) next.delete(it.intent_id);
                                else next.add(it.intent_id);
                                return next;
                              })
                            }
                            style={{ background: 'none', border: 'none', color: '#a3a3a3', cursor: 'pointer', padding: 2 }}
                            title="展開公差與視圖設定"
                          >
                            {isExp ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                          </button>
                        </div>

                        {isExp && (
                          <div style={{ borderTop: '1px solid #262626', paddingTop: 6, display: 'flex', flexDirection: 'column', gap: 6, fontSize: 11 }}>
                            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                              {/* Per-Feature Multi-View Direction Chips (GAP-17) */}
                              <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
                                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', fontSize: 10, color: '#a3a3a3' }}>
                                  <span>標註視向（可多選，停用視向表示此視向不可量測）</span>
                                  <span style={{ fontFamily: 'monospace', color: '#93c5fd' }}>{viewSummaryLabel}</span>
                                </div>
                                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(7, 1fr)', gap: 4 }}>
                                  {CANONICAL_VIEWS.map((v) => {
                                    const isMeasurable = availViews.includes(v.id);
                                    const isChecked = activeViews.includes(v.id);
                                    const isOnlyActive = isChecked && activeViews.length <= 1;
                                    return (
                                      <button
                                        key={v.id}
                                        type="button"
                                        disabled={!isMeasurable}
                                        onClick={() => handleToggleIntentViewChip(it, v.id)}
                                        title={
                                          !isMeasurable
                                            ? '此視向不可量測'
                                            : isOnlyActive
                                              ? `${v.fullLabel}（已選取，至少保留 1 個視向）`
                                              : `${v.fullLabel}（點擊${isChecked ? '移除' : '加入'}此視向標註）`
                                        }
                                        style={{
                                          padding: '3px 0',
                                          borderRadius: 3,
                                          border: `1px solid ${!isMeasurable
                                            ? '#262626'
                                            : isChecked
                                              ? '#2563eb'
                                              : '#404040'
                                            }`,
                                          background: !isMeasurable
                                            ? '#171717'
                                            : isChecked
                                              ? '#2563eb'
                                              : '#262626',
                                          color: !isMeasurable
                                            ? '#525252'
                                            : isChecked
                                              ? '#ffffff'
                                              : '#d4d4d4',
                                          fontSize: 10,
                                          fontWeight: isChecked ? 700 : 500,
                                          cursor: !isMeasurable ? 'not-allowed' : 'pointer',
                                          textAlign: 'center',
                                        }}
                                      >
                                        {v.shortLabel}
                                      </button>
                                    );
                                  })}
                                </div>
                              </div>

                              <label style={{ display: 'flex', flexDirection: 'column', gap: 2, color: '#a3a3a3', fontSize: 10 }}>
                                <span>配合機能 (Fit Function)</span>
                                <select
                                  value={ov.fit_function || 'AUTO'}
                                  onChange={(e) => updateOverride(it.intent_id, { fit_function: e.target.value })}
                                  style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '3px 5px' }}
                                >
                                  <option value="AUTO">自動依幾何判斷</option>
                                  {Object.entries(analysis?.fit_options || {}).map(([fk, fv]) => (
                                    <option key={fk} value={fk}>
                                      {fv}
                                    </option>
                                  ))}
                                </select>
                              </label>
                            </div>

                            {/* Inline Tolerance Editor */}
                            <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexWrap: 'wrap' }}>
                              <Sliders size={11} color="#a3a3a3" />
                              <select
                                aria-label="公差模式"
                                value={normalizeV3ToleranceMode(tolCfg?.mode)}
                                onChange={(e) => {
                                  const mode = e.target.value;
                                  if (mode === 'NONE') {
                                    updateOverride(it.intent_id, { tolerance_config: { mode: 'NONE' } });
                                  } else if (mode === 'SYMMETRIC') {
                                    updateOverride(it.intent_id, { tolerance_config: { mode: 'SYMMETRIC', dev: 0.05 } });
                                  } else if (mode === 'BILATERAL') {
                                    updateOverride(it.intent_id, { tolerance_config: { mode: 'BILATERAL', upper_dev: 0.0, lower_dev: -0.05 } });
                                  } else if (mode === 'ISO_FIT') {
                                    updateOverride(it.intent_id, { tolerance_config: { mode: 'ISO_FIT', fit_class: 'H7' } });
                                  }
                                }}
                                style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 10, padding: '3px 5px' }}
                              >
                                <option value="NONE">一般公差</option>
                                <option value="SYMMETRIC">對稱 (±)</option>
                                <option value="BILATERAL">雙邊/單邊 (+ / -)</option>
                                <option value="ISO_FIT">ISO 配合 (H7/g6)</option>
                              </select>

                              {normalizeV3ToleranceMode(tolCfg?.mode) === 'SYMMETRIC' && (
                                <input
                                  type="number"
                                  step="0.005"
                                  value={tolCfg?.dev ?? Math.abs(tolCfg?.upper_dev ?? 0.05)}
                                  onChange={(e) => updateOverride(it.intent_id, { tolerance_config: { mode: 'SYMMETRIC', dev: parseFloat(e.target.value) || 0 } })}
                                  style={{ width: 68, background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '2px 5px' }}
                                />
                              )}
                              {normalizeV3ToleranceMode(tolCfg?.mode) === 'BILATERAL' && (
                                <>
                                  <input
                                    type="number"
                                    step="0.005"
                                    value={tolCfg?.upper_dev ?? 0}
                                    onChange={(e) =>
                                      updateOverride(it.intent_id, {
                                        tolerance_config: { ...tolCfg, mode: 'BILATERAL', upper_dev: parseFloat(e.target.value) || 0 },
                                      })
                                    }
                                    title="上偏差 (mm)"
                                    style={{ width: 62, background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#86efac', fontSize: 11, padding: '2px 5px' }}
                                  />
                                  <input
                                    type="number"
                                    step="0.005"
                                    value={tolCfg?.lower_dev ?? -0.05}
                                    onChange={(e) =>
                                      updateOverride(it.intent_id, {
                                        tolerance_config: { ...tolCfg, mode: 'BILATERAL', lower_dev: parseFloat(e.target.value) || 0 },
                                      })
                                    }
                                    title="下偏差 (mm)"
                                    style={{ width: 62, background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#fca5a5', fontSize: 11, padding: '2px 5px' }}
                                  />
                                </>
                              )}
                              {normalizeV3ToleranceMode(tolCfg?.mode) === 'ISO_FIT' && (
                                <input
                                  type="text"
                                  value={tolCfg?.fit_class || 'H7'}
                                  onChange={(e) =>
                                    updateOverride(it.intent_id, {
                                      tolerance_config: { ...tolCfg, mode: 'ISO_FIT', fit_class: e.target.value.trim() },
                                    })
                                  }
                                  style={{ width: 62, background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '2px 5px' }}
                                />
                              )}
                            </div>

                            {/* Recommendation Reasoning + Reference Traceability */}
                            {rec && (
                              <div style={{ background: '#121212', border: '1px solid #262626', borderRadius: 3, padding: '6px 8px', display: 'flex', flexDirection: 'column', gap: 5 }}>
                                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, flexWrap: 'wrap', fontSize: 10 }}>
                                  <span style={{ color: tierStyle.text, fontWeight: 600 }}>
                                    {tierLabel(rec.tier_level)} · 信心 {Math.round((rec.confidence || 0) * 100)}%
                                  </span>
                                  {isGeneralConfirmed && (
                                    <span
                                      style={{
                                        fontSize: 9,
                                        padding: '1px 5px',
                                        borderRadius: 3,
                                        background: '#14291f',
                                        border: '1px solid #15803d',
                                        color: '#86efac',
                                        fontWeight: 600,
                                      }}
                                    >
                                      一般公差 (原圖確認)
                                    </span>
                                  )}
                                </div>
                                {matchedRefDrawing && (
                                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, fontSize: 10, color: '#cbd5e1', background: '#171717', border: '1px solid #262626', borderRadius: 3, padding: '3px 6px' }}>
                                    <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                      匹配原圖：<strong style={{ color: '#93c5fd', fontFamily: 'monospace' }}>{matchedRefDrawing}</strong>
                                    </span>
                                    <button
                                      type="button"
                                      onClick={() =>
                                        openRefPreviewModal({
                                          title: matchedRefDrawing,
                                          subtitle: isGeneralConfirmed
                                            ? `${it.name} · 原圖確認一般公差`
                                            : `${it.name} · 推薦公差 ${tolStr}`,
                                          url: getV3ReferenceDrawingUrl(matchedRefDrawing, { source: 'company' }),
                                        })
                                      }
                                      style={{ padding: '1px 5px', background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#93c5fd', fontSize: 9, cursor: 'pointer', flexShrink: 0 }}
                                    >
                                      原圖
                                    </button>
                                  </div>
                                )}
                                <div style={{ fontSize: 10, color: '#a3a3a3', lineHeight: 1.45 }}>{formatCadTokens(rec.reasoning)}</div>

                                {rec.alternatives && rec.alternatives.length > 0 && (
                                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                                    {rec.alternatives.slice(0, 4).map((alt, idx) => (
                                      <button
                                        key={idx}
                                        type="button"
                                        onClick={() => updateOverride(it.intent_id, { tolerance_config: alt.tolerance_config })}
                                        style={{
                                          padding: '2px 6px',
                                          background: '#262626',
                                          border: '1px solid #404040',
                                          borderRadius: 3,
                                          color: '#d4d4d4',
                                          fontSize: 10,
                                          cursor: 'pointer',
                                        }}
                                      >
                                        改用 {formatCadTokens(alt.tolerance_str)}
                                      </button>
                                    ))}
                                  </div>
                                )}

                                {rec.reference_cases && rec.reference_cases.length > 0 && (
                                  <div style={{ display: 'flex', flexDirection: 'column', gap: 3, borderTop: '1px solid #262626', paddingTop: 4 }}>
                                    <span style={{ fontSize: 10, color: '#737373' }}>歷史溯源案例：</span>
                                    {rec.reference_cases.slice(0, 3).map((rc, idx) => (
                                      <div key={idx} style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, fontSize: 10, color: '#d4d4d4' }}>
                                        <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                          {rc.drawing_ref || rc.part_name} · {rc.nominal_value}mm → <strong style={{ color: '#93c5fd' }}>{formatCadTokens(rc.tolerance_str)}</strong>
                                        </span>
                                        {rc.drawing_ref && (
                                          <button
                                            type="button"
                                            onClick={() =>
                                              openRefPreviewModal({
                                                title: rc.drawing_ref || rc.part_name,
                                                subtitle: `${rc.source} · 標稱 ${rc.nominal_value} mm · 公差 ${rc.tolerance_str}`,
                                                url: getV3ReferenceDrawingUrl(rc.drawing_ref!, { source: 'company' }),
                                              })
                                            }
                                            style={{ padding: '1px 5px', background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#93c5fd', fontSize: 9, cursor: 'pointer', flexShrink: 0 }}
                                          >
                                            原圖
                                          </button>
                                        )}
                                      </div>
                                    ))}
                                  </div>
                                )}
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

            {/* TAB 2 & TAB 3: V4 4-Tier Engineering Notes & 4-Status Derived Materials Panel (Mounted only once analysis matches active part to guarantee 0 stale-key cache misses) */}
            {currentPartAnalysis && (
              <div style={{ display: rightTab === 'dimensions' ? 'none' : 'flex', flexDirection: 'column', flex: 1 }}>
                <V4NotesAndDerivedPanel
                  key={`${modelId}:${partId}`}
                  modelId={modelId}
                  partId={partId}
                  partName={partName}
                  partFamily={currentPartAnalysis.classification?.part_family}
                  materialProcess={materialProcess}
                  referenceDrawingFile={appliedRefDrawing?.drawing_file || null}
                  similarDrawings={currentPartAnalysis.similar_drawings || []}
                  partBboxMm={currentPartAnalysis.aag_summary?.size || null}
                  selectedTolerances={selectedTolerancesForV4}
                  appliedDrawingNotes={appliedDrawingNotes}
                  onApplyDrawingNotes={setAppliedDrawingNotes}
                  onOpenDrawingPreview={openRefPreviewModal}
                  onToast={showToast}
                  activeSection={rightTab === 'derived' ? 'derived' : 'notes'}
                  onSummaryChange={setV4Summary}
                  referenceProcessCallouts={appliedProcessCallouts}
                  approvedProcessCalloutKeys={approvedProcessCalloutKeys}
                  onToggleProcessCallout={handleToggleProcessCallout}
                  onSetAllProcessCallouts={handleSetAllProcessCallouts}
                />
              </div>
            )}
          </div>

          {/* Sticky Footer Render Controls (Pinned across all 3 tabs) */}
          <div style={{ borderTop: '1px solid #262626', background: '#171717', padding: '9px 12px', display: 'flex', flexDirection: 'column', gap: 7, flexShrink: 0 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap', fontSize: 10 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', color: '#cbd5e1' }}>
                <span>
                  啟用視圖：
                  <strong style={{ color: '#93c5fd', fontFamily: 'monospace' }}>
                    {enabledViews.map((v) => VIEW_SHORT_LABELS[v] || v.toUpperCase()).join(' / ')}
                  </strong>
                </span>
                {totalIncludedNotesBadge > 0 && (
                  <span style={{ color: '#86efac', whiteSpace: 'nowrap' }}>
                    · 註記 {totalIncludedNotesBadge} 條
                  </span>
                )}
                {appliedGeneralTolTable && appliedGeneralTolTable.length > 0 && (
                  <span style={{ color: '#93c5fd', whiteSpace: 'nowrap' }}>
                    · 公差表 {appliedGeneralTolTable.length} 階
                  </span>
                )}
              </div>

              {/* Compact Dark / Light Render Theme Selector */}
              <div style={{ display: 'flex', border: '1px solid #404040', borderRadius: 3, overflow: 'hidden', flexShrink: 0 }}>
                <button
                  type="button"
                  onClick={() => setRenderTheme('dark')}
                  title="預設 CAD 深色預覽主題"
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 3,
                    padding: '2px 6px',
                    border: 'none',
                    background: renderTheme === 'dark' ? '#2563eb' : '#262626',
                    color: renderTheme === 'dark' ? '#ffffff' : '#a3a3a3',
                    fontSize: 10,
                    fontWeight: 600,
                    cursor: 'pointer',
                  }}
                >
                  <Moon size={10} />
                  <span>深色</span>
                </button>
                <button
                  type="button"
                  onClick={() => setRenderTheme('light')}
                  title="切換淺色列印預覽主題"
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 3,
                    padding: '2px 6px',
                    border: 'none',
                    borderLeft: '1px solid #404040',
                    background: renderTheme === 'light' ? '#2563eb' : '#262626',
                    color: renderTheme === 'light' ? '#ffffff' : '#a3a3a3',
                    fontSize: 10,
                    fontWeight: 600,
                    cursor: 'pointer',
                  }}
                >
                  <Sun size={10} />
                  <span>淺色</span>
                </button>
              </div>
            </div>

            <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', fontSize: 11, color: '#d4d4d4' }}>
              <label
                style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}
                title={formatSectionReason(analysis?.recommended_section_reason) || '切換是否生成剖面視圖 SECTION A-A'}
              >
                <input
                  type="checkbox"
                  checked={enabledViews.includes('section')}
                  onChange={() => handleToggleSheetView('section')}
                  style={{ accentColor: '#2563eb' }}
                />
                <span>含剖面視圖</span>
                {analysis?.recommended_section_reason && (
                  <span
                    title={formatSectionReason(analysis.recommended_section_reason)}
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      gap: 3,
                      fontSize: 9,
                      padding: '1px 5px',
                      borderRadius: 3,
                      background: analysis.recommended_include_section ? '#172554' : '#262626',
                      border: `1px solid ${analysis.recommended_include_section ? '#2563eb' : '#404040'}`,
                      color: analysis.recommended_include_section ? '#93c5fd' : '#a3a3a3',
                    }}
                  >
                    <Info size={9} />
                    <span>{analysis.recommended_include_section ? '幾何建議開啟' : '幾何建議關閉'}</span>
                  </span>
                )}
              </label>
              <label style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
                <input type="checkbox" checked={simplifiedViews} onChange={(e) => setSimplifiedViews(e.target.checked)} style={{ accentColor: '#2563eb' }} />
                <span>精簡視圖</span>
              </label>
              <label style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer', color: '#a3a3a3' }}>
                <input type="checkbox" checked={forceRerender} onChange={(e) => setForceRerender(e.target.checked)} style={{ accentColor: '#2563eb' }} />
                <span>強制重算（略過歷史快取）</span>
              </label>
            </div>
            {analysis?.recommended_section_reason && (
              <div style={{ fontSize: 10, color: '#a3a3a3', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                <span>剖面判定：{formatSectionReason(analysis.recommended_section_reason)}</span>
              </div>
            )}

            <button
              type="button"
              disabled={isRendering || selectedIntentIds.size === 0}
              onClick={handleRender}
              style={{
                width: '100%',
                padding: '9px 14px',
                background: isRendering || selectedIntentIds.size === 0 ? '#262626' : '#2563eb',
                color: isRendering || selectedIntentIds.size === 0 ? '#737373' : '#ffffff',
                border: 'none',
                borderRadius: 4,
                fontSize: 13,
                fontWeight: 600,
                cursor: isRendering || selectedIntentIds.size === 0 ? 'not-allowed' : 'pointer',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                gap: 6,
              }}
            >
              {isRendering ? <Loader2 size={15} className="animate-spin" /> : <FileOutput size={15} />}
              <span>
                {isRendering
                  ? (activeQueueJob && activeQueueJob.queue_position > 0
                    ? `排隊等待算力中（第 ${activeQueueJob.queue_position} 位 / 共 ${activeQueueJob.queue_length} 筆）...`
                    : 'V5.8 AAG 正在生成 1:1 工程圖並執行 14-Gate 稽核...')
                  : `生成 V5.8 工程圖（已選 ${selectedIntentIds.size} 項特徵）`}
              </span>
            </button>
          </div>
        </div>
      </div>

      {/* Explicit Save-to-Reference-DB Modal (Latest-Only Upsert) */}
      {saveRefModalOpen && (
        <div
          onClick={() => setSaveRefModalOpen(false)}
          style={{
            position: 'fixed',
            inset: 0,
            zIndex: 1100,
            background: 'rgba(0,0,0,0.72)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: 20,
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{
              width: 460,
              maxWidth: '100%',
              background: '#171717',
              border: '1px solid #404040',
              borderRadius: 6,
              padding: 20,
              color: '#f5f5f5',
              display: 'flex',
              flexDirection: 'column',
              gap: 12,
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 15, fontWeight: 700 }}>
                <BookmarkPlus size={17} color="#60a5fa" />
                <span>儲存此圖面納入參考資料庫</span>
              </div>
              <button
                type="button"
                onClick={() => setSaveRefModalOpen(false)}
                style={{ background: '#262626', border: '1px solid #404040', color: '#d4d4d4', borderRadius: 4, width: 28, height: 28, cursor: 'pointer', display: 'grid', placeItems: 'center' }}
              >
                <X size={14} />
              </button>
            </div>
            <div style={{ fontSize: 12, color: '#a3a3a3', lineHeight: 1.5 }}>
              零件：<strong>{partName || partId}</strong>（目前選取 {selectedIntentIds.size} 項特徵）。
              為避免資料庫無限疊加，同零件在目標資料庫中<strong>只會保留最新儲存的一版</strong>參與推薦檢索。
            </div>
            <div>
              <label style={{ display: 'block', fontSize: 12, color: '#d4d4d4', marginBottom: 6 }}>
                參考圖名稱（顯示於參考庫與相似圖面列表）
              </label>
              <input
                type="text"
                maxLength={120}
                placeholder="輸入好辨識的參考圖名稱（例如：SHAFT-2AC085010H_標準三視圖）"
                value={saveRefDisplayName}
                onChange={(e) => setSaveRefDisplayName(e.target.value)}
                style={{
                  width: '100%',
                  boxSizing: 'border-box',
                  padding: '8px 10px',
                  background: '#262626',
                  border: '1px solid #404040',
                  borderRadius: 4,
                  color: '#f5f5f5',
                  fontSize: 13,
                }}
              />
            </div>
            <div>
              <label style={{ display: 'block', fontSize: 12, color: '#d4d4d4', marginBottom: 6 }}>選擇目標資料庫</label>
              <select
                value={saveRefTargetDb}
                onChange={(e) => setSaveRefTargetDb(e.target.value as V3TargetDb)}
                style={{ width: '100%', padding: '8px 10px', background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#f5f5f5', fontSize: 13 }}
              >
                <option value="personal">個人參考資料庫（僅自己帳號參考）</option>
                <option value="customer">客戶專屬資料庫（按客戶專案分類）</option>
                {isAdmin && <option value="company">公司參考資料庫（管理員專用 · 全公司共享）</option>}
              </select>
            </div>
            {saveRefTargetDb === 'customer' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                <label style={{ fontSize: 12, color: '#d4d4d4' }}>選擇既有客戶或輸入新客戶名稱</label>
                <select
                  value={saveRefCustomerId}
                  onChange={(e) => setSaveRefCustomerId(e.target.value)}
                  style={{ width: '100%', padding: '8px 10px', background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#f5f5f5', fontSize: 13 }}
                >
                  <option value="">-- 建立新客戶 --</option>
                  {customers.map((c) => (
                    <option key={c.customer_id} value={c.customer_id}>{c.name}</option>
                  ))}
                </select>
                {!saveRefCustomerId && (
                  <input
                    type="text"
                    placeholder="輸入新客戶名稱（例如 HP / DELL / ASUS）"
                    value={saveRefNewCustomer}
                    onChange={(e) => setSaveRefNewCustomer(e.target.value)}
                    style={{ width: '100%', boxSizing: 'border-box', padding: '8px 10px', background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#f5f5f5', fontSize: 13 }}
                  />
                )}
              </div>
            )}
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 6 }}>
              <button
                type="button"
                onClick={() => setSaveRefModalOpen(false)}
                style={{ padding: '8px 14px', background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#d4d4d4', fontSize: 12, cursor: 'pointer' }}
              >
                取消
              </button>
              <button
                type="button"
                disabled={
                  isSavingRef ||
                  !saveRefDisplayName.trim() ||
                  (saveRefTargetDb === 'customer' && !saveRefCustomerId && !saveRefNewCustomer.trim())
                }
                onClick={handleConfirmSaveRef}
                style={{
                  padding: '8px 16px',
                  background: '#2563eb',
                  border: '1px solid #2563eb',
                  borderRadius: 4,
                  color: '#ffffff',
                  fontSize: 12,
                  fontWeight: 600,
                  cursor: 'pointer',
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                }}
              >
                <Save size={14} />
                <span>{isSavingRef ? '儲存中...' : '確認納入參考庫'}</span>
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Traceable Reference Original Drawing Modal (Full-Size Vector Pan & Zoom) */}
      {previewRefModal && (
        <div
          onClick={() => setPreviewRefModal(null)}
          style={{
            position: 'fixed',
            inset: 0,
            zIndex: 1000,
            background: 'rgba(0, 0, 0, 0.84)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: 20,
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{
              width: '90vw',
              height: '88vh',
              background: '#171717',
              border: '1px solid #333333',
              borderRadius: 6,
              display: 'flex',
              flexDirection: 'column',
              overflow: 'hidden',
            }}
          >
            <div style={{ padding: '10px 14px', borderBottom: '1px solid #262626', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
              <div style={{ minWidth: 0 }}>
                <div style={{ fontSize: 13, fontWeight: 600, color: '#f5f5f5', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {previewRefModal.title}
                </div>
                <div style={{ fontSize: 11, color: '#93c5fd', marginTop: 2 }}>{previewRefModal.subtitle}</div>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 3, background: '#262626', border: '1px solid #404040', borderRadius: 4, padding: '2px 4px' }}>
                  <button type="button" onClick={() => setModalZoom((z) => Math.max(0.4, +(z - 0.25).toFixed(2)))} title="縮小" style={{ background: 'none', border: 'none', color: '#d4d4d4', cursor: 'pointer', padding: '2px 4px' }}>
                    <ZoomOut size={13} />
                  </button>
                  <span style={{ fontSize: 11, color: '#e5e5e5', minWidth: 40, textAlign: 'center' }}>{Math.round(modalZoom * 100)}%</span>
                  <button type="button" onClick={() => setModalZoom((z) => Math.min(6.0, +(z + 0.25).toFixed(2)))} title="放大" style={{ background: 'none', border: 'none', color: '#d4d4d4', cursor: 'pointer', padding: '2px 4px' }}>
                    <ZoomIn size={13} />
                  </button>
                  <button type="button" onClick={() => { setModalZoom(1); setModalPan({ x: 0, y: 0 }); }} title="重置縮放" style={{ background: '#171717', border: '1px solid #404040', borderRadius: 3, color: '#d4d4d4', cursor: 'pointer', fontSize: 10, padding: '2px 6px' }}>
                    1x
                  </button>
                </div>
                {previewRefModal.altUrl && (
                  <button
                    type="button"
                    onClick={() => {
                      setModalZoom(1);
                      setModalPan({ x: 0, y: 0 });
                      setPreviewRefModal((prev) =>
                        prev && prev.altUrl
                          ? {
                            ...prev,
                            url: prev.altUrl,
                            altUrl: prev.url,
                            altLabel: prev.altLabel === '切換看公司原圖' ? '切換看個人 V3 歸檔圖' : '切換看公司原圖',
                          }
                          : prev,
                      );
                    }}
                    style={{ background: '#1e3a8a', border: '1px solid #2563eb', borderRadius: 4, color: '#dbeafe', padding: '4px 9px', cursor: 'pointer', fontSize: 11 }}
                  >
                    {previewRefModal.altLabel}
                  </button>
                )}
                <a
                  href={previewRefModal.url}
                  target="_blank"
                  rel="noreferrer"
                  style={{ background: '#2563eb', borderRadius: 4, color: '#ffffff', padding: '4px 9px', textDecoration: 'none', display: 'flex', alignItems: 'center', gap: 4, fontSize: 11, fontWeight: 600 }}
                >
                  <ExternalLink size={12} />
                  <span>新分頁開啟</span>
                </a>
                <button
                  type="button"
                  onClick={() => setPreviewRefModal(null)}
                  style={{ background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#f5f5f5', padding: '4px 8px', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4, fontSize: 11 }}
                >
                  <X size={13} />
                  <span>關閉</span>
                </button>
              </div>
            </div>
            <div
              onWheel={(e) => {
                e.preventDefault();
                const delta = e.deltaY < 0 ? 0.2 : -0.2;
                setModalZoom((z) => Math.min(6.0, Math.max(0.4, +(z + delta).toFixed(2))));
              }}
              onMouseDown={(e) => {
                setModalDragging(true);
                setModalDragStart({ x: e.clientX - modalPan.x, y: e.clientY - modalPan.y });
              }}
              onMouseMove={(e) => {
                if (!modalDragging) return;
                setModalPan({ x: e.clientX - modalDragStart.x, y: e.clientY - modalDragStart.y });
              }}
              onMouseUp={() => setModalDragging(false)}
              onMouseLeave={() => setModalDragging(false)}
              style={{
                flex: 1,
                background: '#121820',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                overflow: 'hidden',
                cursor: modalDragging ? 'grabbing' : 'grab',
                userSelect: 'none',
                padding: 12,
              }}
            >
              <img
                src={previewRefModal.url}
                alt={previewRefModal.title}
                draggable={false}
                style={{
                  width: '100%',
                  height: '100%',
                  objectFit: 'contain',
                  transform: `translate(${modalPan.x}px, ${modalPan.y}px) scale(${modalZoom})`,
                  transformOrigin: 'center center',
                }}
              />
            </div>
          </div>
        </div>
      )}

      {/* Company Official Drawing 1-Click Apply Preview & Confirm Modal */}
      {companyApplyModal && (
        <div
          onClick={() => setCompanyApplyModal(null)}
          style={{
            position: 'fixed',
            inset: 0,
            zIndex: 1000,
            background: 'rgba(0, 0, 0, 0.78)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: 20,
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{
              width: 740,
              maxWidth: '94vw',
              maxHeight: '84vh',
              background: '#171717',
              border: '1px solid #404040',
              borderRadius: 6,
              display: 'flex',
              flexDirection: 'column',
              color: '#e5e5e5',
              overflow: 'hidden',
            }}
          >
            <div style={{ padding: '12px 16px', borderBottom: '1px solid #262626', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
              <div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, fontWeight: 600, color: '#f5f5f5' }}>
                  <Copy size={14} color="#2563eb" />
                  <span>
                    套用公司發行原圖規則：{companyApplyModal.preview.part_name}
                    {companyApplyModal.preview.title_raw ? ` (${companyApplyModal.preview.title_raw})` : ''}
                  </span>
                </div>
                <div style={{ fontSize: 11, color: '#a3a3a3', marginTop: 3 }}>
                  已自動對應 <strong style={{ color: '#86efac' }}>{companyApplyModal.preview.matched_count}</strong> 項 3D 驗證特徵
                  {companyApplyModal.preview.unmatched_count > 0
                    ? ` · 另有 ${companyApplyModal.preview.unmatched_count} 項原圖尺寸未對應（可自由點面補選）`
                    : ' · 全部原圖標註已對應完成'}
                  {companyApplyModal.preview.material_process && companyApplyModal.preview.material_process !== 'UNKNOWN'
                    ? ` · 原圖製程 ${companyApplyModal.preview.material_process}`
                    : ''}
                </div>
              </div>
              <button
                type="button"
                onClick={() => setCompanyApplyModal(null)}
                style={{ background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#d4d4d4', padding: 4, cursor: 'pointer' }}
              >
                <X size={14} />
              </button>
            </div>

            <div style={{ flex: 1, overflowY: 'auto', padding: '10px 14px', display: 'flex', flexDirection: 'column', gap: 6 }}>
              {(() => {
                const modalMatched = getMatchedItemsFromPreview(companyApplyModal.preview);
                const modalRecViews = sortCanonicalViews(
                  companyApplyModal.preview.recommended_views ||
                  companyApplyModal.preview.reference_view_topology?.views ||
                  [],
                );
                const modalCallouts = normalizeProcessCallouts(companyApplyModal.preview.process_callouts);
                const modalTolRows = companyApplyModal.preview.general_tolerance_table || [];
                return (
                  <>
                    {(modalRecViews.length > 0 || modalCallouts.length > 0 || modalTolRows.length > 0) && (
                      <div
                        style={{
                          padding: '6px 9px',
                          background: '#141414',
                          border: '1px solid #262626',
                          borderRadius: 4,
                          display: 'flex',
                          alignItems: 'center',
                          gap: 8,
                          flexWrap: 'wrap',
                          fontSize: 10,
                          color: '#cbd5e1',
                        }}
                      >
                        {modalRecViews.length > 0 && (
                          <span>
                            將自動套用參考圖視角：
                            <strong style={{ color: '#93c5fd', fontFamily: 'monospace' }}>
                              {modalRecViews.map((v) => VIEW_SHORT_LABELS[v] || v.toUpperCase()).join(' / ')}
                            </strong>
                          </span>
                        )}
                        {modalTolRows.length > 0 && (
                          <span style={{ color: '#86efac' }}>· 含一般公差表 ({modalTolRows.length} 階)</span>
                        )}
                        {modalCallouts.length > 0 && (
                          <span style={{ color: Number(companyApplyModal.sourceDrawing.similarity ?? 0) >= AUTO_APPROVE_CALLOUTS_MIN_SIMILARITY ? '#86efac' : '#fde047' }}>
                            · 含局部製程標註 ({modalCallouts.length} 條，
                            {Number(companyApplyModal.sourceDrawing.similarity ?? 0) >= AUTO_APPROVE_CALLOUTS_MIN_SIMILARITY
                              ? '高相似度將預設核准並可於 Notes 分頁微調'
                              : '套用後於 Notes 分頁核准'}
                            )
                          </span>
                        )}
                      </div>
                    )}

                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', fontSize: 11, color: '#a3a3a3' }}>
                      <span>已勾選 {companyApplyModal.checkedIntentIds.size} / {modalMatched.length} 項對應特徵</span>
                      <div style={{ display: 'flex', gap: 6 }}>
                        <button
                          type="button"
                          onClick={() =>
                            setCompanyApplyModal((prev) =>
                              prev ? { ...prev, checkedIntentIds: new Set(getMatchedItemsFromPreview(prev.preview).map((m) => m.intent_id)) } : prev,
                            )
                          }
                          style={{ padding: '2px 7px', background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#d4d4d4', fontSize: 10, cursor: 'pointer' }}
                        >
                          全選
                        </button>
                        <button
                          type="button"
                          onClick={() =>
                            setCompanyApplyModal((prev) => (prev ? { ...prev, checkedIntentIds: new Set() } : prev))
                          }
                          style={{ padding: '2px 7px', background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#a3a3a3', fontSize: 10, cursor: 'pointer' }}
                        >
                          清空
                        </button>
                      </div>
                    </div>

                    {modalMatched.length === 0 ? (
                      <div style={{ padding: 16, textAlign: 'center', color: '#a3a3a3', fontSize: 12 }}>
                        此原圖與目前 3D 模型的幾何特徵差異較大，未找到自動對應項目。
                      </div>
                    ) : (
                      modalMatched.map((m) => {
                        const checked = companyApplyModal.checkedIntentIds.has(m.intent_id);
                        const cpkTag = m.cpk_symbol || m.cpk_marker || (m.is_critical_cpk ? 'CPK' : null);
                        const srcViewKey = m.source_view_type ? String(m.source_view_type).toLowerCase() : '';
                        const srcViewTag = srcViewKey ? VIEW_SHORT_LABELS[srcViewKey] || srcViewKey.toUpperCase() : null;
                        return (
                          <label
                            key={m.intent_id}
                            style={{
                              display: 'flex',
                              alignItems: 'center',
                              justifyContent: 'space-between',
                              gap: 8,
                              padding: '6px 9px',
                              background: checked ? '#172033' : '#1f1f1f',
                              border: `1px solid ${checked ? '#2563eb' : '#333333'}`,
                              borderRadius: 4,
                              cursor: 'pointer',
                              fontSize: 11,
                            }}
                          >
                            <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={() =>
                                  setCompanyApplyModal((prev) => {
                                    if (!prev) return prev;
                                    const next = new Set(prev.checkedIntentIds);
                                    if (next.has(m.intent_id)) next.delete(m.intent_id);
                                    else next.add(m.intent_id);
                                    return { ...prev, checkedIntentIds: next };
                                  })
                                }
                                style={{ accentColor: '#2563eb' }}
                              />
                              <div style={{ minWidth: 0 }}>
                                <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                                  <span style={{ fontWeight: 600, color: '#f5f5f5' }}>{formatCadTokens(m.intent_name)}</span>
                                  <span style={{ fontFamily: 'monospace', color: '#93c5fd' }}>
                                    本件 {Number((m as any).model_nominal ?? (m as any).intent_nominal ?? 0).toFixed(2)}
                                    {m.source_nominal != null ? ` ← 原圖 ${formatCadTokens(m.source_prefix)}${Number(m.source_nominal).toFixed(2)}` : ''}
                                  </span>
                                  {srcViewTag && (
                                    <span style={{ fontSize: 9, padding: '1px 4px', borderRadius: 2, background: '#1f2937', border: '1px solid #334155', color: '#cbd5e1', fontWeight: 600 }}>
                                      視向:{srcViewTag}
                                    </span>
                                  )}
                                  {cpkTag && (
                                    <span style={{ fontSize: 9, padding: '1px 4px', borderRadius: 2, background: '#2b2112', border: '1px solid #d97706', color: '#fde047', fontFamily: 'monospace', fontWeight: 700 }}>
                                      {cpkTag}
                                    </span>
                                  )}
                                </div>
                                {m.match_label && <div style={{ fontSize: 10, color: '#a3a3a3', marginTop: 1 }}>{formatCadTokens(m.match_label)}</div>}
                              </div>
                            </div>
                            <span style={{ fontFamily: 'monospace', fontSize: 10, padding: '2px 6px', borderRadius: 3, background: '#262626', border: '1px solid #404040', color: m.has_explicit_tol ? '#86efac' : '#a3a3a3', whiteSpace: 'nowrap' }}>
                              {formatCadTokens(m.tolerance_str) || formatV3Tolerance(m.tolerance_config)}
                            </span>
                          </label>
                        );
                      })
                    )}
                  </>
                );
              })()}

              {companyApplyModal.preview.unmatched_cases && companyApplyModal.preview.unmatched_cases.length > 0 && (() => {
                const modalUnmatched = companyApplyModal.preview.unmatched_cases;
                const modalUnmodeledCount = modalUnmatched.filter(
                  (u) => u.reason_code === 'UNMODELED_IN_3D',
                ).length;
                return (
                  <div style={{ marginTop: 6, borderTop: '1px solid #262626', paddingTop: 6 }}>
                    <button
                      type="button"
                      onClick={() =>
                        setCompanyApplyModal((prev) => (prev ? { ...prev, showUnmatched: !prev.showUnmatched } : prev))
                      }
                      style={{ background: 'none', border: 'none', color: modalUnmodeledCount > 0 ? '#fcd34d' : '#a3a3a3', fontSize: 11, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 5, padding: 0 }}
                    >
                      {companyApplyModal.showUnmatched ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                      <span>
                        未自動對應之原圖尺寸 ({modalUnmatched.length} 項
                        {modalUnmodeledCount > 0 ? `，含 ${modalUnmodeledCount} 項 3D 未建模圓角提示` : ''})
                      </span>
                    </button>
                    {companyApplyModal.showUnmatched && (
                      <div style={{ marginTop: 6, display: 'flex', flexDirection: 'column', gap: 4 }}>
                        {modalUnmatched.map((u, idx) => (
                          <UnmatchedCaseRow key={u.source_case_id || idx} item={u} />
                        ))}
                      </div>
                    )}
                  </div>
                );
              })()}
            </div>

            <div style={{ padding: '10px 14px', borderTop: '1px solid #262626', background: '#141414', display: 'flex', alignItems: 'center', justifyContent: 'flex-end', gap: 8 }}>
              <button
                type="button"
                onClick={() => setCompanyApplyModal(null)}
                style={{ padding: '6px 12px', background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#d4d4d4', fontSize: 11, cursor: 'pointer' }}
              >
                取消
              </button>
              <button
                type="button"
                disabled={companyApplyModal.checkedIntentIds.size === 0}
                onClick={() => confirmApplyCompanyModal('merge')}
                style={{ padding: '6px 12px', background: '#262626', border: '1px solid #2563eb', borderRadius: 4, color: '#93c5fd', fontSize: 11, fontWeight: 600, cursor: companyApplyModal.checkedIntentIds.size === 0 ? 'not-allowed' : 'pointer' }}
              >
                疊加至目前勾選 ({companyApplyModal.checkedIntentIds.size})
              </button>
              <button
                type="button"
                disabled={companyApplyModal.checkedIntentIds.size === 0}
                onClick={() => confirmApplyCompanyModal('replace')}
                style={{ padding: '6px 14px', background: '#2563eb', border: 'none', borderRadius: 4, color: '#ffffff', fontSize: 11, fontWeight: 600, cursor: companyApplyModal.checkedIntentIds.size === 0 ? 'not-allowed' : 'pointer' }}
              >
                取代目前勾選並套用 ({companyApplyModal.checkedIntentIds.size})
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Personal Tolerance Memory Drawer Modal */}
      {memoryDrawerOpen && (
        <div
          onClick={() => setMemoryDrawerOpen(false)}
          style={{
            position: 'fixed',
            inset: 0,
            zIndex: 1000,
            background: 'rgba(0, 0, 0, 0.72)',
            display: 'flex',
            justifyContent: 'flex-end',
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{
              width: 480,
              maxWidth: '92vw',
              height: '100%',
              background: '#171717',
              borderLeft: '1px solid #333333',
              display: 'flex',
              flexDirection: 'column',
            }}
          >
            <div style={{ padding: '12px 14px', borderBottom: '1px solid #262626', display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, fontWeight: 600, color: '#f5f5f5' }}>
                <UserCheck size={15} color="#2563eb" />
                <span>我的個人學習記憶庫（僅本人可見）</span>
              </div>
              <button type="button" onClick={() => setMemoryDrawerOpen(false)} style={{ background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#d4d4d4', padding: 4, cursor: 'pointer' }}>
                <X size={14} />
              </button>
            </div>
            <div style={{ flex: 1, overflowY: 'auto', padding: 12, display: 'flex', flexDirection: 'column', gap: 8 }}>
              {isLoadingCases ? (
                <div style={{ color: '#a3a3a3', fontSize: 12, padding: 16 }}>載入個人歸檔案例中...</div>
              ) : personalCases.length === 0 ? (
                <div style={{ color: '#a3a3a3', fontSize: 12, padding: 16, lineHeight: 1.6 }}>
                  目前尚未累積個人歸檔公差。生成滿意的工程圖後，點右上角「儲存納入參考庫」即可保存您的個人標註與公差規範。
                </div>
              ) : (
                personalCases.map((pc) => (
                  <div key={pc.case_id} style={{ padding: '8px 10px', background: '#202020', border: '1px solid #333333', borderRadius: 4, display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                    <div style={{ minWidth: 0 }}>
                      <div style={{ fontSize: 12, fontWeight: 600, color: '#f5f5f5' }}>
                        {pc.part_name} · {pc.measurement_role} ({pc.nominal_value} mm)
                      </div>
                      <div style={{ fontSize: 11, color: '#93c5fd', marginTop: 2 }}>
                        公差：{formatV3Tolerance(pc.tolerance_config)} · 採用 {pc.adopted_count} 次 · {pc.part_family}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => handleDeletePersonalCase(pc.case_id)}
                      title="刪除此筆記憶"
                      style={{ padding: 5, background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#fca5a5', cursor: 'pointer' }}
                    >
                      <Trash2 size={13} />
                    </button>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
