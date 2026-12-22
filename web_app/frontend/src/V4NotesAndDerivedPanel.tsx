import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Box,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Download,
  Edit3,
  Eye,
  FileText,
  HelpCircle,
  Info,
  Loader2,
  Package,
  Plus,
  RefreshCw,
  Ruler,
  ShieldCheck,
  Sliders,
  Trash2,
  X,
  XCircle,
} from 'lucide-react';
import {
  downloadV4CompanionPack,
  fetchV4DerivedMaterials,
  formatCadTokens,
  generateV4EngineeringNotes,
  generateV4Parametric2DSheet,
  getV3ReferenceDrawingUrl,
  isRequestAborted,
  type V3ProcessCalloutItem,
  type V3SimilarDrawing,
  type V4DerivedMaterialItem,
  type V4DerivedMaterialStatus,
  type V4EngineeringNoteItem,
  type V4GenerateNotesResponse,
  type V4LabelTextFields,
  type V4NoteTier,
  type V4Parametric2DSheetResponse,
  type V4ParametricHoleSpec,
  type V4ParametricShapeType,
  type V4DerivedMaterialsResponse,
} from './v3AagApi';

export function getProcessCalloutKey(item: V3ProcessCalloutItem, index: number): string {
  return `${index}::${item.view_type || ''}::${item.text}`;
}

const CALLOUT_VIEW_LABELS: Record<string, string> = {
  front: '正視',
  back: '背視',
  top: '俯視',
  bottom: '仰視',
  left: '左視',
  right: '右視',
  section: '剖面',
};

export interface V4NotesAndDerivedPanelProps {
  modelId: string;
  partId: string;
  partName?: string;
  partFamily?: string;
  materialProcess: string;
  referenceDrawingFile?: string | null;
  similarDrawings?: V3SimilarDrawing[];
  partBboxMm?: [number, number, number] | null;
  selectedTolerances?: Array<Record<string, unknown>>;
  appliedDrawingNotes: string[];
  onApplyDrawingNotes: (notes: string[]) => void;
  onOpenDrawingPreview: (info: {
    title: string;
    subtitle: string;
    url: string;
  }) => void;
  onToast?: (msg: string) => void;
  activeSection?: 'notes' | 'derived' | 'both';
  onSummaryChange?: (summary: {
    includedNotes: number;
    pendingNotes: number;
    derivedCount: number;
  }) => void;
  referenceProcessCallouts?: V3ProcessCalloutItem[];
  approvedProcessCalloutKeys?: Set<string>;
  onToggleProcessCallout?: (key: string) => void;
  onSetAllProcessCallouts?: (approveAll: boolean) => void;
}

interface CustomNoteEntry {
  id: string;
  text: string;
  included: boolean;
}

interface GeneratedSheetRecord {
  response: V4Parametric2DSheetResponse;
  sourceItemName: string;
  sourceItemCode: string;
  createdAt: string;
}

interface V4NotesCacheEntry {
  notesData: V4GenerateNotesResponse;
  materialProcess: string;
  materialGrade: string;
  includedIds: Set<string>;
  confirmedIds: Set<string>;
  editedTexts: Record<string, string>;
  customNotes: CustomNoteEntry[];
  readyNotes: string[];
}

interface V4DerivedCacheEntry {
  derivedData: V4DerivedMaterialsResponse;
  generatedSheets: GeneratedSheetRecord[];
}

const V4_PANEL_CACHE_MAX_ENTRIES = 64;
const v4NotesPanelCache = new Map<string, V4NotesCacheEntry>();
const v4DerivedPanelCache = new Map<string, V4DerivedCacheEntry>();
const v4DerivedInFlight = new Map<string, Promise<V4DerivedMaterialsResponse>>();

function makeV4PanelCacheKey(
  modelId: string,
  partId: string,
  referenceDrawingFile?: string | null,
): string {
  return `${modelId}::${partId}::${referenceDrawingFile || ''}`;
}

function setBoundedCache<T>(map: Map<string, T>, key: string, value: T): void {
  if (map.has(key)) map.delete(key);
  map.set(key, value);
  while (map.size > V4_PANEL_CACHE_MAX_ENTRIES) {
    const oldest = map.keys().next().value;
    if (oldest === undefined) break;
    map.delete(oldest);
  }
}

export function clearV4PanelCache(modelId?: string, partId?: string): void {
  if (!modelId) {
    v4NotesPanelCache.clear();
    v4DerivedPanelCache.clear();
    v4DerivedInFlight.clear();
    return;
  }
  const prefix = partId ? `${modelId}::${partId}::` : `${modelId}::`;
  for (const key of Array.from(v4NotesPanelCache.keys())) {
    if (key.startsWith(prefix)) v4NotesPanelCache.delete(key);
  }
  for (const key of Array.from(v4DerivedPanelCache.keys())) {
    if (key.startsWith(prefix)) v4DerivedPanelCache.delete(key);
  }
  for (const key of Array.from(v4DerivedInFlight.keys())) {
    if (key.startsWith(prefix)) v4DerivedInFlight.delete(key);
  }
}

interface SheetFormState {
  itemId: string | null;
  shapeType: V4ParametricShapeType;
  labelOutlineKind: 'RECT' | 'CIRCLE';
  partName: string;
  lengthMm: string;
  widthMm: string;
  cornerRadiusMm: string;
  thicknessMm: string;
  thicknessTolerance: string;
  outerDiameterMm: string;
  innerDiameterMm: string;
  holes: Array<{ cx: string; cy: string; diameterMm: string }>;
  useBoltCircle: boolean;
  pcdMm: string;
  boltCount: string;
  boltHoleDiaMm: string;
  boltStartAngleDeg: string;
  material: string;
  adhesive: string;
  releaseLinerDirection: string;
  peelStrength: string;
  printInk: string;
  engineerConfirmedMarkings: boolean;
  labelPartNoText: string;
  labelBarcodeText: string;
  labelSafetyMarks: string;
  labelCustomLines: string;
}

const VERIFIED_MATERIAL_GRADE_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: '', label: '未指定（依治理規範封鎖重量推估）' },
  { value: 'PBT+30%GF', label: 'PBT+30%GF (1.52 g/cm3)' },
  { value: 'PBT+20%GF', label: 'PBT+20%GF (1.45 g/cm3)' },
  { value: 'LCP+30%GF', label: 'LCP+30%GF (1.62 g/cm3)' },
  { value: 'PA66+30%GF', label: 'PA66+30%GF (1.36 g/cm3)' },
  { value: 'PPS+40%GF', label: 'PPS+40%GF (1.65 g/cm3)' },
  { value: 'PC+ABS', label: 'PC+ABS (1.15 g/cm3)' },
  { value: 'SUS420J2', label: 'SUS420J2 (7.75 g/cm3)' },
  { value: 'SUS304', label: 'SUS304 (7.93 g/cm3)' },
  { value: 'SECC', label: 'SECC (7.85 g/cm3)' },
  { value: 'SPCC', label: 'SPCC (7.85 g/cm3)' },
  { value: 'S45C', label: 'S45C (7.85 g/cm3)' },
  { value: 'AL6061', label: 'AL6061 (2.70 g/cm3)' },
  { value: 'AL5052', label: 'AL5052 (2.68 g/cm3)' },
  { value: 'ADC12', label: 'ADC12 (2.74 g/cm3)' },
  { value: 'C1100', label: 'C1100 (8.94 g/cm3)' },
  { value: 'C3604', label: 'C3604 (8.50 g/cm3)' },
  { value: 'SINTERED_BRONZE', label: 'SINTERED_BRONZE (6.40 g/cm3)' },
];

const TIER_META: Record<
  V4NoteTier,
  {
    title: string;
    subtitle: string;
    accent: string;
    badgeBg: string;
    badgeBorder: string;
    badgeText: string;
  }
> = {
  L1: {
    title: 'L1 公司共通規範',
    subtitle: '經語料統計跨族群驗證之共通規範，預設納入',
    accent: '#16a34a',
    badgeBg: '#14291f',
    badgeBorder: '#16a34a',
    badgeText: '#86efac',
  },
  L2: {
    title: 'L2 族群驗證建議',
    subtitle: '同族群歷史支持率達標，須工程師明確確認後才寫入工程圖',
    accent: '#2563eb',
    badgeBg: '#172554',
    badgeBorder: '#2563eb',
    badgeText: '#93c5fd',
  },
  L3: {
    title: 'L3 3D 實測資訊',
    subtitle: '由 3D 幾何核心直接計算之可驗證數值（體積 / 外包絡 / 已驗證重量）',
    accent: '#2563eb',
    badgeBg: '#172033',
    badgeBorder: '#2563eb',
    badgeText: '#bfdbfe',
  },
  L4: {
    title: 'L4 待工程師確認',
    subtitle: '去敏隔離之參考圖條款與未確認規格佔位項，未確認前嚴禁寫入新圖',
    accent: '#d97706',
    badgeBg: '#2b2112',
    badgeBorder: '#d97706',
    badgeText: '#fcd34d',
  },
};

const TIER_ORDER: ReadonlyArray<V4NoteTier> = ['L1', 'L2', 'L3', 'L4'];

const STATUS_META: Record<
  V4DerivedMaterialStatus,
  {
    title: string;
    code: V4DerivedMaterialStatus;
    accent: string;
    bg: string;
    border: string;
    text: string;
  }
> = {
  CONFIRMED_APPLICABLE: {
    title: '已確認適用 (CONFIRMED_APPLICABLE)',
    code: 'CONFIRMED_APPLICABLE',
    accent: '#16a34a',
    bg: '#14291f',
    border: '#16a34a',
    text: '#86efac',
  },
  HISTORICAL_REFERENCE: {
    title: '歷史參考 (HISTORICAL_REFERENCE)',
    code: 'HISTORICAL_REFERENCE',
    accent: '#dc2626',
    bg: '#2a1717',
    border: '#dc2626',
    text: '#fca5a5',
  },
  RECOMMENDED_UNCONFIRMED: {
    title: '推薦待確認 (RECOMMENDED_UNCONFIRMED)',
    code: 'RECOMMENDED_UNCONFIRMED',
    accent: '#d97706',
    bg: '#2b2112',
    border: '#d97706',
    text: '#fcd34d',
  },
  GENERATED_VERIFIED: {
    title: '新生成已驗證 (GENERATED_VERIFIED)',
    code: 'GENERATED_VERIFIED',
    accent: '#2563eb',
    bg: '#172554',
    border: '#2563eb',
    text: '#93c5fd',
  },
};

const STATUS_ORDER: ReadonlyArray<V4DerivedMaterialStatus> = [
  'CONFIRMED_APPLICABLE',
  'GENERATED_VERIFIED',
  'RECOMMENDED_UNCONFIRMED',
  'HISTORICAL_REFERENCE',
];

const GATE_LABELS: Record<string, string> = {
  dxf_audit: 'DXF 結構稽核 (0 errors / 0 fixes)',
  units_mm_1to1: '1:1 mm 模型空間單位驗證',
  outer_contour_closed_and_dimensions: '封閉外輪廓與尺寸精度 (<= 0.01 mm)',
  holes_verified: '孔位座標與孔徑驗證 (<= 0.01 mm)',
  marking_safety_guard: '舊料號 / 條碼 / 安規標誌防洩漏守門',
};

const HISTORICAL_SAFETY_NOTICE =
  '歷史參考，不得未經確認直接沿用舊料號/條碼/安規標誌';

function extractErr(err: unknown, fallback: string): string {
  const e = err as { response?: { data?: { detail?: unknown } }; message?: string };
  const detail = e?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (detail && typeof detail === 'object') {
    const msg = (detail as { message?: string }).message;
    if (typeof msg === 'string' && msg.trim()) return msg;
  }
  return e?.message || fallback;
}

function confirmationBadgeLabel(status: string, isConfirmedOverride: boolean): {
  label: string;
  bg: string;
  border: string;
  color: string;
} {
  if (isConfirmedOverride || status === 'CONFIRMED') {
    return { label: '工程師已確認', bg: '#14291f', border: '#16a34a', color: '#86efac' };
  }
  if (status === 'AUTO_VERIFIED') {
    return { label: '系統自動驗證', bg: '#172554', border: '#2563eb', color: '#93c5fd' };
  }
  if (status === 'NEEDS_ENGINEER_CONFIRMATION') {
    return { label: '待工程師確認', bg: '#2b2112', border: '#d97706', color: '#fcd34d' };
  }
  if (status === 'PENDING_ENGINEER_REVIEW') {
    return { label: '隔離待審核', bg: '#2a1717', border: '#dc2626', color: '#fca5a5' };
  }
  return { label: status || '待確認', bg: '#262626', border: '#404040', color: '#d4d4d4' };
}

function formatMeasuredSummary(res: V4Parametric2DSheetResponse): string {
  const m = res.verification?.measured_summary || {};
  const parts: string[] = [];
  if (typeof m.outer_length_mm === 'number' && typeof m.outer_width_mm === 'number') {
    parts.push(`實測外形 ${m.outer_length_mm.toFixed(3)} x ${m.outer_width_mm.toFixed(3)} mm`);
  } else if (typeof m.outer_diameter_mm === 'number') {
    const idPart =
      typeof m.inner_diameter_mm === 'number' && m.inner_diameter_mm > 0
        ? ` / 內徑 Ø${m.inner_diameter_mm.toFixed(3)} mm`
        : '';
    parts.push(`實測外徑 Ø${m.outer_diameter_mm.toFixed(3)} mm${idPart}`);
  }
  if (typeof m.holes_count === 'number') {
    parts.push(`孔位數 ${m.holes_count}`);
  }
  const auditCheck = res.verification?.checks?.dxf_audit;
  if (auditCheck) {
    const errs = typeof auditCheck.errors === 'number' ? auditCheck.errors : 0;
    const fixes = typeof auditCheck.fixes === 'number' ? auditCheck.fixes : 0;
    parts.push(`DXF Audit: ${errs} errors / ${fixes} fixes`);
  }
  return parts.join(' · ');
}

function defaultSheetForm(item?: V4DerivedMaterialItem | null): SheetFormState {
  const hint = item?.parametric_2d_hint;
  const shapeType: V4ParametricShapeType = hint?.shape_type || 'RECTANGLE';
  const isCircleLabel =
    shapeType === 'LABEL_OUTLINE' &&
    hint?.length_mm == null &&
    hint?.outer_diameter_mm != null;

  const initialHoles: Array<{ cx: string; cy: string; diameterMm: string }> = [];
  if (Array.isArray(hint?.holes)) {
    for (const h of hint.holes) {
      if (Array.isArray(h) && h.length >= 3) {
        initialHoles.push({
          cx: String(h[0]),
          cy: String(h[1]),
          diameterMm: String(h[2]),
        });
      } else if (h && typeof h === 'object') {
        const obj = h as V4ParametricHoleSpec;
        initialHoles.push({
          cx: String(obj.cx ?? 0),
          cy: String(obj.cy ?? 0),
          diameterMm: String(obj.diameter_mm ?? 3),
        });
      }
    }
  }

  return {
    itemId: item?.item_id || null,
    shapeType,
    labelOutlineKind: isCircleLabel ? 'CIRCLE' : 'RECT',
    partName: item?.name ? `${item.name}_2D` : 'parametric_2d_sheet',
    lengthMm: hint?.length_mm != null ? String(hint.length_mm) : '40',
    widthMm: hint?.width_mm != null ? String(hint.width_mm) : '25',
    cornerRadiusMm: hint?.corner_radius_mm != null ? String(hint.corner_radius_mm) : shapeType === 'LABEL_OUTLINE' ? '1' : '0',
    thicknessMm: hint?.thickness_mm != null ? String(hint.thickness_mm) : '',
    thicknessTolerance: '',
    outerDiameterMm: hint?.outer_diameter_mm != null ? String(hint.outer_diameter_mm) : '36',
    innerDiameterMm: hint?.inner_diameter_mm != null ? String(hint.inner_diameter_mm) : '18',
    holes: initialHoles,
    useBoltCircle: false,
    pcdMm: '27',
    boltCount: '4',
    boltHoleDiaMm: '3.2',
    boltStartAngleDeg: '45',
    material: '',
    adhesive: '',
    releaseLinerDirection: '',
    peelStrength: '',
    printInk: '',
    engineerConfirmedMarkings: false,
    labelPartNoText: '',
    labelBarcodeText: '',
    labelSafetyMarks: '',
    labelCustomLines: '',
  };
}

export function V4NotesAndDerivedPanel({
  modelId,
  partId,
  partName,
  partFamily,
  materialProcess,
  referenceDrawingFile,
  similarDrawings,
  partBboxMm,
  selectedTolerances,
  appliedDrawingNotes,
  onApplyDrawingNotes,
  onOpenDrawingPreview,
  onToast,
  activeSection = 'both',
  onSummaryChange,
  referenceProcessCallouts = [],
  approvedProcessCalloutKeys,
  onToggleProcessCallout,
  onSetAllProcessCallouts,
}: V4NotesAndDerivedPanelProps) {
  const [expanded, setExpanded] = useState<boolean>(true);
  const [activeTab, setActiveTab] = useState<'notes' | 'derived'>('notes');

  const panelCacheKey = makeV4PanelCacheKey(modelId, partId, referenceDrawingFile);
  const normalizedMaterialProcess = materialProcess || 'UNSPECIFIED';
  const initialNotesHit = (() => {
    if (!modelId || !partId) return null;
    const entry = v4NotesPanelCache.get(panelCacheKey);
    return entry && entry.materialProcess === normalizedMaterialProcess ? entry : null;
  })();
  const initialDerivedHit = modelId && partId ? v4DerivedPanelCache.get(panelCacheKey) || null : null;

  // --- Tab 1: 4-Tier Notes State ---
  const [materialGrade, setMaterialGrade] = useState<string>(() => initialNotesHit?.materialGrade ?? '');
  const [notesData, setNotesData] = useState<V4GenerateNotesResponse | null>(
    () => initialNotesHit?.notesData ?? null,
  );
  const [loadingNotes, setLoadingNotes] = useState<boolean>(false);
  const [notesError, setNotesError] = useState<string | null>(null);

  const [includedIds, setIncludedIds] = useState<Set<string>>(
    () => (initialNotesHit ? new Set(initialNotesHit.includedIds) : new Set()),
  );
  const [confirmedIds, setConfirmedIds] = useState<Set<string>>(
    () => (initialNotesHit ? new Set(initialNotesHit.confirmedIds) : new Set()),
  );
  const [editedTexts, setEditedTexts] = useState<Record<string, string>>(
    () => (initialNotesHit ? { ...initialNotesHit.editedTexts } : {}),
  );
  const [editingNoteId, setEditingNoteId] = useState<string | null>(null);
  const [editingDraft, setEditingDraft] = useState<string>('');
  const [customNotes, setCustomNotes] = useState<CustomNoteEntry[]>(
    () => (initialNotesHit ? [...initialNotesHit.customNotes] : []),
  );
  const [newCustomNoteText, setNewCustomNoteText] = useState<string>('');
  const [collapsedTiers, setCollapsedTiers] = useState<Set<V4NoteTier>>(new Set());

  // --- Tab 2: Derived Materials & 2D Sheets State ---
  const [derivedData, setDerivedData] = useState<V4DerivedMaterialsResponse | null>(
    () => initialDerivedHit?.derivedData ?? null,
  );
  const [loadingDerived, setLoadingDerived] = useState<boolean>(false);
  const [derivedError, setDerivedError] = useState<string | null>(null);
  const [collapsedStatuses, setCollapsedStatuses] = useState<Set<V4DerivedMaterialStatus>>(new Set());
  const [includeHistInZip, setIncludeHistInZip] = useState<boolean>(true);
  const [downloadingPack, setDownloadingPack] = useState<boolean>(false);
  const [generatedSheets, setGeneratedSheets] = useState<GeneratedSheetRecord[]>(
    () => (initialDerivedHit ? [...initialDerivedHit.generatedSheets] : []),
  );

  // --- Parametric 2D Modal State ---
  const [sheetModalOpen, setSheetModalOpen] = useState<boolean>(false);
  const [sheetForm, setSheetForm] = useState<SheetFormState>(() => defaultSheetForm(null));
  const [sheetSourceItem, setSheetSourceItem] = useState<V4DerivedMaterialItem | null>(null);
  const [generatingSheet, setGeneratingSheet] = useState<boolean>(false);
  const [sheetGenError, setSheetGenError] = useState<string | null>(null);
  const [latestSheetResult, setLatestSheetResult] = useState<V4Parametric2DSheetResponse | null>(null);

  const similarDrawingsRef = useRef(similarDrawings);
  similarDrawingsRef.current = similarDrawings;
  const selectedTolerancesRef = useRef(selectedTolerances);
  selectedTolerancesRef.current = selectedTolerances;
  const onApplyNotesRef = useRef(onApplyDrawingNotes);
  onApplyNotesRef.current = onApplyDrawingNotes;
  const materialGradeRef = useRef(materialGrade);
  materialGradeRef.current = materialGrade;
  const notesLoadedRef = useRef(Boolean(initialNotesHit));
  const notesReqSeqRef = useRef(0);
  const derivedReqSeqRef = useRef(0);
  const notesAbortRef = useRef<AbortController | null>(null);
  const derivedAbortRef = useRef<AbortController | null>(null);
  const isMountedRef = useRef<boolean>(true);
  const activeNotesKeyRef = useRef<string>(initialNotesHit ? panelCacheKey : '');
  const activeDerivedKeyRef = useRef<string>(initialDerivedHit ? panelCacheKey : '');

  const partBboxKey = partBboxMm ? partBboxMm.join(',') : '';

  const loadNotes = useCallback(
    async (gradeOverride?: string, forceRefresh = false) => {
      if (!modelId || !partId) return;
      const key = makeV4PanelCacheKey(modelId, partId, referenceDrawingFile);
      if (!forceRefresh && gradeOverride === undefined) {
        const cached = v4NotesPanelCache.get(key);
        if (cached && cached.materialProcess === normalizedMaterialProcess) {
          notesAbortRef.current?.abort();
          notesReqSeqRef.current += 1;
          activeNotesKeyRef.current = key;
          materialGradeRef.current = cached.materialGrade;
          setMaterialGrade(cached.materialGrade);
          setNotesData(cached.notesData);
          setIncludedIds(new Set(cached.includedIds));
          setConfirmedIds(new Set(cached.confirmedIds));
          setEditedTexts({ ...cached.editedTexts });
          setEditingNoteId(null);
          setCustomNotes([...cached.customNotes]);
          setNotesError(null);
          setLoadingNotes(false);
          notesLoadedRef.current = true;
          onApplyNotesRef.current([...cached.readyNotes]);
          return;
        }
      }

      notesAbortRef.current?.abort();
      const controller = new AbortController();
      notesAbortRef.current = controller;
      const reqSeq = ++notesReqSeqRef.current;
      const gradeToUse = gradeOverride !== undefined ? gradeOverride : materialGradeRef.current;
      setLoadingNotes(true);
      setNotesError(null);
      try {
        const res = await generateV4EngineeringNotes(
          {
            model_id: modelId,
            part_id: partId,
            reference_drawing_file: referenceDrawingFile || null,
            material_process: normalizedMaterialProcess,
            material_grade: gradeToUse.trim() || null,
            part_family: partFamily || null,
            selected_tolerances: selectedTolerancesRef.current || [],
          },
          controller.signal,
        );
        if (reqSeq !== notesReqSeqRef.current || controller.signal.aborted) return;
        setNotesData(res);
        notesLoadedRef.current = true;
        activeNotesKeyRef.current = key;

        // Initialize strict governance defaults: ONLY L1 & L3 included by default; L2 & L4 strictly unconfirmed
        const initIncluded = new Set<string>();
        for (const n of res.notes || []) {
          if (n.default_include_on_drawing && (n.tier === 'L1' || n.tier === 'L3')) {
            initIncluded.add(n.note_id);
          }
        }
        setIncludedIds(initIncluded);
        setConfirmedIds(new Set());
        setEditedTexts({});
        setEditingNoteId(null);

        // Sync verified default notes (L1 + L3 only) automatically so render has clean CJK notes ready
        const safeDefaults = Array.isArray(res.default_drawing_notes)
          ? res.default_drawing_notes
          : [];
        setBoundedCache(v4NotesPanelCache, key, {
          notesData: res,
          materialProcess: normalizedMaterialProcess,
          materialGrade: gradeToUse,
          includedIds: new Set<string>(initIncluded),
          confirmedIds: new Set<string>(),
          editedTexts: {},
          customNotes: [],
          readyNotes: [...safeDefaults],
        });
        onApplyNotesRef.current(safeDefaults);
      } catch (err) {
        if (reqSeq !== notesReqSeqRef.current || isRequestAborted(err)) return;
        setNotesError(extractErr(err, '載入 V4 四層工程註記失敗'));
      } finally {
        if (reqSeq === notesReqSeqRef.current) {
          setLoadingNotes(false);
        }
      }
    },
    [modelId, partId, referenceDrawingFile, normalizedMaterialProcess, partFamily],
  );

  const loadDerived = useCallback(
    async (forceRefresh = false) => {
      if (!modelId || !partId) return;
      const key = makeV4PanelCacheKey(modelId, partId, referenceDrawingFile);
      if (!forceRefresh) {
        const cached = v4DerivedPanelCache.get(key);
        if (cached) {
          derivedAbortRef.current?.abort();
          derivedReqSeqRef.current += 1;
          activeDerivedKeyRef.current = key;
          setDerivedData(cached.derivedData);
          setGeneratedSheets([...cached.generatedSheets]);
          setDerivedError(null);
          setLoadingDerived(false);
          return;
        }
      } else {
        v4DerivedPanelCache.delete(key);
        v4DerivedInFlight.delete(key);
      }

      const reqSeq = ++derivedReqSeqRef.current;
      setLoadingDerived(true);
      setDerivedError(null);
      try {
        let pending = !forceRefresh ? v4DerivedInFlight.get(key) : undefined;
        if (!pending) {
          const compactSimilar = (similarDrawingsRef.current || [])
            .filter((s) => s.drawing_file)
            .slice(0, 4)
            .map((s) => ({
              drawing_file: s.drawing_file,
              part_name: s.part_name,
              similarity: s.similarity,
            }));
          const fetchPromise = fetchV4DerivedMaterials({
            model_id: modelId,
            part_id: partId,
            part_no: partName?.trim() || undefined,
            reference_drawing_file: referenceDrawingFile || null,
            similar_drawings: compactSimilar,
            part_family: partFamily || undefined,
            part_bbox_mm: partBboxMm || null,
          }).then((res) => {
            const existing = v4DerivedPanelCache.get(key);
            setBoundedCache(v4DerivedPanelCache, key, {
              derivedData: res,
              generatedSheets: existing ? [...existing.generatedSheets] : [],
            });
            return res;
          });
          v4DerivedInFlight.set(key, fetchPromise);
          pending = fetchPromise;
          void fetchPromise.finally(() => {
            if (v4DerivedInFlight.get(key) === fetchPromise) {
              v4DerivedInFlight.delete(key);
            }
          });
        }

        const res = await pending;
        if (!isMountedRef.current || reqSeq !== derivedReqSeqRef.current) return;
        const latestCached = v4DerivedPanelCache.get(key);
        activeDerivedKeyRef.current = key;
        setDerivedData(res);
        setGeneratedSheets(latestCached ? [...latestCached.generatedSheets] : []);
      } catch (err) {
        if (!isMountedRef.current || reqSeq !== derivedReqSeqRef.current || isRequestAborted(err)) return;
        setDerivedError(extractErr(err, '載入 V4 衍生材料與 BOM 階層失敗'));
      } finally {
        if (isMountedRef.current && reqSeq === derivedReqSeqRef.current) {
          setLoadingDerived(false);
        }
      }
    },
    [modelId, partId, partName, referenceDrawingFile, partFamily, partBboxKey],
  );

  const prevPartKeyRef = useRef<string>(initialNotesHit || initialDerivedHit ? `${modelId}:${partId}` : '');

  // Track mount lifecycle and abort notes request cleanly on unmount;
  // allow in-flight derived-materials requests to settle into v4DerivedPanelCache.
  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      notesAbortRef.current?.abort();
      derivedAbortRef.current?.abort();
    };
  }, []);

  // Restore from per-part cache synchronously on cache hit, or fetch on cache miss
  useEffect(() => {
    if (!modelId || !partId) return;
    const nextKey = `${modelId}:${partId}`;
    const isPartSwitch = prevPartKeyRef.current !== nextKey;
    prevPartKeyRef.current = nextKey;

    const cached = v4NotesPanelCache.get(panelCacheKey);
    if (cached && cached.materialProcess === normalizedMaterialProcess) {
      if (activeNotesKeyRef.current !== panelCacheKey || !notesLoadedRef.current) {
        activeNotesKeyRef.current = panelCacheKey;
        materialGradeRef.current = cached.materialGrade;
        setMaterialGrade(cached.materialGrade);
        setNotesData(cached.notesData);
        setIncludedIds(new Set(cached.includedIds));
        setConfirmedIds(new Set(cached.confirmedIds));
        setEditedTexts({ ...cached.editedTexts });
        setEditingNoteId(null);
        setCustomNotes([...cached.customNotes]);
        setNotesError(null);
        setLoadingNotes(false);
        notesLoadedRef.current = true;
      }
      onApplyNotesRef.current([...cached.readyNotes]);
      return;
    }

    if (isPartSwitch) {
      notesLoadedRef.current = false;
      activeNotesKeyRef.current = '';
      materialGradeRef.current = '';
      setMaterialGrade('');
      setNotesData(null);
      setIncludedIds(new Set());
      setConfirmedIds(new Set());
      setEditedTexts({});
      setEditingNoteId(null);
      setCustomNotes([]);
      setLatestSheetResult(null);
      onApplyNotesRef.current([]);
      loadNotes('', false);
    } else {
      loadNotes(undefined, false);
    }
  }, [modelId, partId, panelCacheKey, normalizedMaterialProcess, loadNotes]);

  useEffect(() => {
    if (!modelId || !partId) return;
    const cached = v4DerivedPanelCache.get(panelCacheKey);
    if (cached) {
      if (activeDerivedKeyRef.current !== panelCacheKey || !derivedData) {
        activeDerivedKeyRef.current = panelCacheKey;
        setDerivedData(cached.derivedData);
        setGeneratedSheets([...cached.generatedSheets]);
        setDerivedError(null);
        setLoadingDerived(false);
      }
      return;
    }
    activeDerivedKeyRef.current = '';
    setDerivedData(null);
    setGeneratedSheets([]);
    loadDerived(false);
  }, [modelId, partId, panelCacheKey, loadDerived]);

  // Compute drawing-ready notes strictly enforcing 4-tier governance
  const computedReadyNotes = useMemo(() => {
    const out: string[] = [];
    const seen = new Set<string>();
    const tierBreakdown: Record<V4NoteTier, number> = { L1: 0, L2: 0, L3: 0, L4: 0 };
    let customCount = 0;

    for (const tier of TIER_ORDER) {
      const list = notesData?.tiers?.[tier] || [];
      for (const n of list) {
        const isInc = includedIds.has(n.note_id);
        const requiresConfirm = tier === 'L2' || tier === 'L4';
        const isConf = confirmedIds.has(n.note_id) || n.confirmation_status === 'CONFIRMED';
        if (!isInc) continue;
        if (requiresConfirm && !isConf) continue;

        const txt = (editedTexts[n.note_id] ?? n.text ?? '').trim();
        if (!txt || seen.has(txt)) continue;
        seen.add(txt);
        out.push(txt);
        tierBreakdown[tier] += 1;
      }
    }

    for (const c of customNotes) {
      if (!c.included) continue;
      const txt = c.text.trim();
      if (!txt || seen.has(txt)) continue;
      seen.add(txt);
      out.push(txt);
      customCount += 1;
    }

    return { list: out, tierBreakdown, customCount };
  }, [notesData, includedIds, confirmedIds, editedTexts, customNotes]);

  // Auto-sync confirmed notes into appliedDrawingNotes & persist into cache whenever user confirms/toggles/edits
  useEffect(() => {
    if (!notesLoadedRef.current) return;
    onApplyNotesRef.current(computedReadyNotes.list);
    if (notesData && activeNotesKeyRef.current === panelCacheKey) {
      setBoundedCache(v4NotesPanelCache, panelCacheKey, {
        notesData,
        materialProcess: normalizedMaterialProcess,
        materialGrade,
        includedIds: new Set(includedIds),
        confirmedIds: new Set(confirmedIds),
        editedTexts: { ...editedTexts },
        customNotes: [...customNotes],
        readyNotes: [...computedReadyNotes.list],
      });
    }
  }, [
    panelCacheKey,
    normalizedMaterialProcess,
    notesData,
    materialGrade,
    includedIds,
    confirmedIds,
    editedTexts,
    customNotes,
    computedReadyNotes.list,
  ]);

  useEffect(() => {
    if (!derivedData || activeDerivedKeyRef.current !== panelCacheKey) return;
    setBoundedCache(v4DerivedPanelCache, panelCacheKey, {
      derivedData,
      generatedSheets: [...generatedSheets],
    });
  }, [panelCacheKey, derivedData, generatedSheets]);

  const notesDirty = useMemo(() => {
    if (editingNoteId !== null) return true;
    if (computedReadyNotes.list.length !== appliedDrawingNotes.length) return true;
    return computedReadyNotes.list.some((t, i) => t !== appliedDrawingNotes[i]);
  }, [editingNoteId, computedReadyNotes.list, appliedDrawingNotes]);

  const syncNotesNow = useCallback(
    (nextList: string[], notify?: boolean) => {
      let finalList = nextList;
      if (editingNoteId && editingDraft.trim()) {
        const trimmed = editingDraft.trim();
        setEditedTexts((prev) => ({ ...prev, [editingNoteId]: trimmed }));
        setEditingNoteId(null);
        setEditingDraft('');
        const targetNote = (notesData?.notes || []).find((n) => n.note_id === editingNoteId);
        if (targetNote) {
          const prevText = (editedTexts[editingNoteId] ?? targetNote.text ?? '').trim();
          finalList = nextList.map((item) => (item === prevText ? trimmed : item));
        }
      }
      onApplyDrawingNotes(finalList);
      if (notify && onToast) {
        onToast(`已套用 ${finalList.length} 條已確認工程註記至出圖清單。`);
      }
    },
    [editingNoteId, editingDraft, notesData, editedTexts, onApplyDrawingNotes, onToast],
  );

  const toggleNoteInclusion = (note: V4EngineeringNoteItem) => {
    const nid = note.note_id;
    const isTierRequiringConfirm = note.tier === 'L2' || note.tier === 'L4';
    const currentlyIncluded = includedIds.has(nid);

    setIncludedIds((prev) => {
      const next = new Set(prev);
      if (currentlyIncluded) next.delete(nid);
      else next.add(nid);
      return next;
    });

    if (isTierRequiringConfirm) {
      setConfirmedIds((prev) => {
        const next = new Set(prev);
        if (currentlyIncluded) next.delete(nid);
        else next.add(nid);
        return next;
      });
    }
  };

  const confirmAndIncludeNote = (note: V4EngineeringNoteItem) => {
    setConfirmedIds((prev) => new Set([...prev, note.note_id]));
    setIncludedIds((prev) => new Set([...prev, note.note_id]));
  };

  const startEditNote = (note: V4EngineeringNoteItem) => {
    setEditingNoteId(note.note_id);
    setEditingDraft(editedTexts[note.note_id] ?? note.text);
  };

  const commitEditNote = (note: V4EngineeringNoteItem) => {
    const trimmed = editingDraft.trim();
    if (trimmed) {
      setEditedTexts((prev) => ({ ...prev, [note.note_id]: trimmed }));
    }
    setEditingNoteId(null);
    setEditingDraft('');
  };

  const handleAddCustomNote = () => {
    const trimmed = newCustomNoteText.trim();
    if (!trimmed) return;
    const entry: CustomNoteEntry = {
      id: `custom_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
      text: trimmed,
      included: true,
    };
    setCustomNotes((prev) => [...prev, entry]);
    setNewCustomNoteText('');
  };

  // --- Derived Materials Grouped Strictly by 4 Statuses ---
  const groupedDerivedItems = useMemo(() => {
    const groups: Record<V4DerivedMaterialStatus, V4DerivedMaterialItem[]> = {
      CONFIRMED_APPLICABLE: [],
      HISTORICAL_REFERENCE: [],
      RECOMMENDED_UNCONFIRMED: [],
      GENERATED_VERIFIED: [],
    };
    for (const it of derivedData?.items || []) {
      const st = it.status;
      if (groups[st]) groups[st].push(it);
    }
    return groups;
  }, [derivedData]);

  const totalDerivedCount =
    (derivedData?.items?.length || 0) + generatedSheets.length;

  const pendingNotesCount = useMemo(() => {
    let pending = 0;
    for (const tier of ['L2', 'L4'] as const) {
      const list = notesData?.tiers?.[tier] || [];
      for (const n of list) {
        const isConf = confirmedIds.has(n.note_id) || n.confirmation_status === 'CONFIRMED';
        if (!isConf) pending += 1;
      }
    }
    return pending;
  }, [notesData, confirmedIds]);

  const onSummaryChangeRef = useRef(onSummaryChange);
  onSummaryChangeRef.current = onSummaryChange;

  useEffect(() => {
    if (!onSummaryChangeRef.current) return;
    onSummaryChangeRef.current({
      includedNotes: computedReadyNotes.list.length,
      pendingNotes: pendingNotesCount,
      derivedCount: totalDerivedCount,
    });
  }, [computedReadyNotes.list.length, pendingNotesCount, totalDerivedCount]);

  const isSingleSection = activeSection === 'notes' || activeSection === 'derived';
  const showNotesSection =
    activeSection === 'notes' || (activeSection === 'both' && expanded && activeTab === 'notes');
  const showDerivedSection =
    activeSection === 'derived' || (activeSection === 'both' && expanded && activeTab === 'derived');

  const approvedCalloutsCount = useMemo(() => {
    if (!approvedProcessCalloutKeys || referenceProcessCallouts.length === 0) return 0;
    return referenceProcessCallouts.filter((c, idx) =>
      approvedProcessCalloutKeys.has(getProcessCalloutKey(c, idx)),
    ).length;
  }, [referenceProcessCallouts, approvedProcessCalloutKeys]);

  const openSheetGenerator = (item: V4DerivedMaterialItem | null) => {
    setSheetSourceItem(item);
    setSheetForm(defaultSheetForm(item));
    setSheetGenError(null);
    setLatestSheetResult(null);
    setSheetModalOpen(true);
  };

  const handleGenerate2DSheet = async () => {
    setGeneratingSheet(true);
    setSheetGenError(null);
    try {
      const parsedHoles: V4ParametricHoleSpec[] = [];
      for (const h of sheetForm.holes) {
        const cx = parseFloat(h.cx);
        const cy = parseFloat(h.cy);
        const d = parseFloat(h.diameterMm);
        if (!Number.isFinite(cx) || !Number.isFinite(cy) || !Number.isFinite(d) || d <= 0) {
          throw new Error('孔位座標與孔徑必須為有效數值且孔徑大於 0');
        }
        parsedHoles.push({ cx, cy, diameter_mm: d });
      }

      const isCircular =
        sheetForm.shapeType === 'ANNULAR_RING' ||
        (sheetForm.shapeType === 'LABEL_OUTLINE' && sheetForm.labelOutlineKind === 'CIRCLE');

      const numOrNull = (raw: string): number | null => {
        const v = parseFloat(raw);
        return Number.isFinite(v) && v > 0 ? v : null;
      };

      let labelFields: V4LabelTextFields | null = null;
      if (sheetForm.shapeType === 'LABEL_OUTLINE' && sheetForm.engineerConfirmedMarkings) {
        const built: V4LabelTextFields = {};
        if (sheetForm.labelPartNoText.trim()) built.part_no_text = sheetForm.labelPartNoText.trim();
        if (sheetForm.labelBarcodeText.trim()) built.barcode_text = sheetForm.labelBarcodeText.trim();
        if (sheetForm.labelSafetyMarks.trim()) built.safety_marks = sheetForm.labelSafetyMarks.trim();
        const extraLines = sheetForm.labelCustomLines
          .split(/\r?\n/)
          .map((s) => s.trim())
          .filter(Boolean);
        if (extraLines.length > 0) built.custom_lines = extraLines;
        labelFields = built;
      }

      const boltCircle =
        sheetForm.shapeType === 'ANNULAR_RING' && sheetForm.useBoltCircle
          ? {
              pcd_mm: parseFloat(sheetForm.pcdMm) || 0,
              count: parseInt(sheetForm.boltCount, 10) || 0,
              hole_diameter_mm: parseFloat(sheetForm.boltHoleDiaMm) || 0,
              start_angle_deg: parseFloat(sheetForm.boltStartAngleDeg) || 0,
            }
          : null;

      const res = await generateV4Parametric2DSheet({
        model_id: modelId,
        item_id: sheetForm.itemId,
        shape_type: sheetForm.shapeType,
        part_name: sheetForm.partName.trim() || 'parametric_2d_sheet',
        length_mm: isCircular ? null : numOrNull(sheetForm.lengthMm),
        width_mm: isCircular ? null : numOrNull(sheetForm.widthMm),
        corner_radius_mm: isCircular ? 0 : Math.max(0, parseFloat(sheetForm.cornerRadiusMm) || 0),
        thickness_mm: numOrNull(sheetForm.thicknessMm),
        thickness_tolerance: sheetForm.thicknessTolerance.trim() || null,
        outer_diameter_mm: isCircular ? numOrNull(sheetForm.outerDiameterMm) : null,
        inner_diameter_mm:
          sheetForm.shapeType === 'ANNULAR_RING'
            ? Math.max(0, parseFloat(sheetForm.innerDiameterMm) || 0)
            : 0,
        holes: parsedHoles,
        bolt_circle_holes: boltCircle,
        material: sheetForm.material.trim() || null,
        adhesive: sheetForm.adhesive.trim() || null,
        release_liner_direction: sheetForm.releaseLinerDirection.trim() || null,
        peel_strength: sheetForm.peelStrength.trim() || null,
        print_ink: sheetForm.printInk.trim() || null,
        engineer_confirmed_markings:
          sheetForm.shapeType === 'LABEL_OUTLINE' ? sheetForm.engineerConfirmedMarkings : false,
        label_text_fields: labelFields,
        render_visuals: true,
      });

      setLatestSheetResult(res);
      if (res.passed && res.status === 'GENERATED_VERIFIED') {
        setGeneratedSheets((prev) => [
          {
            response: res,
            sourceItemName: sheetSourceItem?.name || sheetForm.partName || res.sheet_id,
            sourceItemCode: sheetSourceItem?.item_code || 'CUSTOM_2D',
            createdAt: new Date().toLocaleTimeString(),
          },
          ...prev,
        ]);
        if (onToast) {
          onToast(`參數化 2D 圖面 ${res.sheet_id} 已通過 5 道幾何與防洩漏稽核（GENERATED_VERIFIED）。`);
        }
      }
    } catch (err) {
      setSheetGenError(extractErr(err, '生成參數化 2D 圖面失敗'));
    } finally {
      setGeneratingSheet(false);
    }
  };

  const handleDownloadCompanionPack = async () => {
    setDownloadingPack(true);
    setDerivedError(null);
    try {
      const verifiedSheetIds = generatedSheets
        .filter((s) => s.response.passed && s.response.status === 'GENERATED_VERIFIED')
        .map((s) => s.response.sheet_id);

      const safeStem = (partName || partId || 'v4_companion_pack')
        .replace(/[^A-Za-z0-9._-]+/g, '_')
        .slice(0, 48);

      const blob = await downloadV4CompanionPack({
        derived_items: derivedData?.items || [],
        sheet_ids: verifiedSheetIds,
        include_historical_references: includeHistInZip,
        pack_name: `${safeStem}_derived_pack`,
      });

      const url = window.URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${safeStem}_derived_pack.zip`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.URL.revokeObjectURL(url);
      if (onToast) {
        onToast('已下載衍生圖包 ZIP（包含 BOM CSV、已驗證 2D 圖面與隔離歷史參考區）。');
      }
    } catch (err) {
      setDerivedError(extractErr(err, '打包下載衍生圖包 ZIP 失敗'));
    } finally {
      setDownloadingPack(false);
    }
  };

  const toggleTierCollapse = (tier: V4NoteTier) => {
    setCollapsedTiers((prev) => {
      const next = new Set(prev);
      if (next.has(tier)) next.delete(tier);
      else next.add(tier);
      return next;
    });
  };

  const toggleStatusCollapse = (st: V4DerivedMaterialStatus) => {
    setCollapsedStatuses((prev) => {
      const next = new Set(prev);
      if (next.has(st)) next.delete(st);
      else next.add(st);
      return next;
    });
  };

  return (
    <div
      style={{
        borderTop: isSingleSection ? 'none' : '1px solid #262626',
        background: '#141414',
        display: 'flex',
        flexDirection: 'column',
      }}
    >
      {/* Collapsible Workbench Section Header (only when activeSection === 'both') */}
      {!isSingleSection ? (
        <div
          style={{
            padding: '8px 12px',
            background: '#171717',
            borderBottom: expanded ? '1px solid #262626' : 'none',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 8,
          }}
        >
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            style={{
              background: 'none',
              border: 'none',
              padding: 0,
              color: '#f5f5f5',
              display: 'flex',
              alignItems: 'center',
              gap: 6,
              cursor: 'pointer',
              fontSize: 12,
              fontWeight: 600,
            }}
          >
            {expanded ? <ChevronDown size={14} color="#a3a3a3" /> : <ChevronRight size={14} color="#a3a3a3" />}
            <FileText size={13} color="#2563eb" />
            <span>V4 工程註記與衍生圖包</span>
          </button>

          <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexShrink: 0 }}>
            <span
              style={{
                fontSize: 10,
                padding: '2px 6px',
                borderRadius: 3,
                background: appliedDrawingNotes.length > 0 ? '#14291f' : '#262626',
                border: `1px solid ${appliedDrawingNotes.length > 0 ? '#16a34a' : '#404040'}`,
                color: appliedDrawingNotes.length > 0 ? '#86efac' : '#a3a3a3',
                fontWeight: 600,
              }}
            >
              已套用註記 {appliedDrawingNotes.length}
            </span>
            <span
              style={{
                fontSize: 10,
                padding: '2px 6px',
                borderRadius: 3,
                background: '#172554',
                border: '1px solid #2563eb',
                color: '#93c5fd',
                fontWeight: 600,
              }}
            >
              衍生料件 {totalDerivedCount}
            </span>
            <button
              type="button"
              onClick={() => {
                loadNotes(undefined, true);
                loadDerived(true);
              }}
              disabled={loadingNotes || loadingDerived}
              title="重新同步工程註記與衍生材料"
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                padding: '3px 5px',
                background: '#262626',
                border: '1px solid #404040',
                borderRadius: 3,
                color: '#d4d4d4',
                cursor: loadingNotes || loadingDerived ? 'not-allowed' : 'pointer',
              }}
            >
              <RefreshCw size={11} className={loadingNotes || loadingDerived ? 'animate-spin' : ''} />
            </button>
          </div>
        </div>
      ) : (
        <div
          style={{
            padding: '7px 12px',
            background: '#171717',
            borderBottom: '1px solid #262626',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 8,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 11, fontWeight: 600, color: '#f5f5f5' }}>
            {activeSection === 'notes' ? (
              <>
                <FileText size={13} color="#2563eb" />
                <span>四層溯源工程註記審核 (L1-L4)</span>
              </>
            ) : (
              <>
                <Package size={13} color="#2563eb" />
                <span>BOM 衍生材料與參數化 2D 圖包</span>
              </>
            )}
          </div>
          <button
            type="button"
            onClick={() => {
              if (activeSection === 'notes') loadNotes(undefined, true);
              else loadDerived(true);
            }}
            disabled={activeSection === 'notes' ? loadingNotes : loadingDerived}
            title={activeSection === 'notes' ? '重新載入工程註記' : '重新載入衍生材料'}
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 4,
              padding: '3px 7px',
              background: '#262626',
              border: '1px solid #404040',
              borderRadius: 3,
              color: '#d4d4d4',
              fontSize: 10,
              cursor: (activeSection === 'notes' ? loadingNotes : loadingDerived) ? 'not-allowed' : 'pointer',
            }}
          >
            <RefreshCw
              size={11}
              className={(activeSection === 'notes' ? loadingNotes : loadingDerived) ? 'animate-spin' : ''}
            />
            <span>同步</span>
          </button>
        </div>
      )}

      {(isSingleSection || expanded) && (
        <div style={{ display: 'flex', flexDirection: 'column' }}>
          {/* Internal Tab Bar (only in standalone 'both' mode) */}
          {!isSingleSection && (
            <div
              style={{
                display: 'grid',
                gridTemplateColumns: '1fr 1fr',
                background: '#171717',
                borderBottom: '1px solid #262626',
              }}
            >
              <button
                type="button"
                onClick={() => setActiveTab('notes')}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  gap: 6,
                  padding: '8px 10px',
                  border: 'none',
                  borderBottom: activeTab === 'notes' ? '2px solid #2563eb' : '2px solid transparent',
                  background: activeTab === 'notes' ? '#1f1f1f' : '#171717',
                  color: activeTab === 'notes' ? '#ffffff' : '#a3a3a3',
                  fontSize: 11,
                  fontWeight: 600,
                  cursor: 'pointer',
                }}
              >
                <FileText size={13} color={activeTab === 'notes' ? '#2563eb' : '#737373'} />
                <span>工程註記（四層溯源審核）</span>
              </button>
              <button
                type="button"
                onClick={() => setActiveTab('derived')}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  gap: 6,
                  padding: '8px 10px',
                  border: 'none',
                  borderBottom: activeTab === 'derived' ? '2px solid #2563eb' : '2px solid transparent',
                  background: activeTab === 'derived' ? '#1f1f1f' : '#171717',
                  color: activeTab === 'derived' ? '#ffffff' : '#a3a3a3',
                  fontSize: 11,
                  fontWeight: 600,
                  cursor: 'pointer',
                }}
              >
                <Package size={13} color={activeTab === 'derived' ? '#2563eb' : '#737373'} />
                <span>衍生材料與非 3D 關聯圖包</span>
              </button>
            </div>
          )}

          {/* ============================================================== */}
          {/* TAB 1: 4-TIER ENGINEERING NOTES EDITOR                         */}
          {/* ============================================================== */}
          {showNotesSection && (
            <div style={{ padding: '10px 12px', display: 'flex', flexDirection: 'column', gap: 9 }}>
              {/* Material Grade Selector + Reference Drawing Context */}
              <div
                style={{
                  background: '#171717',
                  border: '1px solid #262626',
                  borderRadius: 4,
                  padding: '8px 9px',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 6,
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                  <span style={{ fontSize: 10, color: '#a3a3a3', whiteSpace: 'nowrap' }}>
                    已驗證材質牌號（解鎖 L3 重量估算）：
                  </span>
                  <select
                    aria-label="材質牌號"
                    value={materialGrade}
                    onChange={(e) => {
                      const val = e.target.value;
                      setMaterialGrade(val);
                      loadNotes(val, true);
                    }}
                    style={{
                      flex: 1,
                      minWidth: 160,
                      background: '#262626',
                      border: '1px solid #404040',
                      borderRadius: 3,
                      color: '#f5f5f5',
                      fontSize: 11,
                      padding: '3px 6px',
                    }}
                  >
                    {VERIFIED_MATERIAL_GRADE_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </div>

                {/* 3D Facts & Reference Context Summary */}
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', fontSize: 10, color: '#a3a3a3' }}>
                  {notesData?.geometry_facts_3d?.volume_cm3 != null && (
                    <span>
                      3D 體積：<strong style={{ color: '#e5e5e5' }}>{Number(notesData.geometry_facts_3d.volume_cm3).toFixed(3)} cm3</strong>
                    </span>
                  )}
                  {notesData?.mass_estimate?.estimated_mass_g != null && (
                    <span>
                      已驗證預估重量：
                      <strong style={{ color: '#86efac' }}>
                        {Number(notesData.mass_estimate.estimated_mass_g).toFixed(2)} g
                      </strong>
                      {(notesData.mass_estimate.material_grade || notesData.context?.material_grade_verified)
                        ? ` (${notesData.mass_estimate.material_grade || notesData.context?.material_grade_verified})`
                        : ''}
                    </span>
                  )}
                  {referenceDrawingFile && (
                    <span style={{ padding: '1px 6px', borderRadius: 3, background: '#262626', border: '1px solid #404040', color: '#93c5fd' }}>
                      參考圖面：{referenceDrawingFile}
                    </span>
                  )}
                </div>

                {/* Multi-material assembly mass caution */}
                {(partId === '__full_assembly__' ||
                  partId === '_full_assembly' ||
                  (notesData?.context?.part_family || partFamily) === 'ASSEMBLY_MODULE') && (
                  <div
                    style={{
                      padding: '6px 8px',
                      background: '#1c1917',
                      border: '1px solid #78350f',
                      borderRadius: 3,
                      color: '#fde68a',
                      fontSize: 10,
                      display: 'flex',
                      alignItems: 'flex-start',
                      gap: 6,
                      lineHeight: 1.45,
                    }}
                  >
                    <Info size={13} color="#f59e0b" style={{ flexShrink: 0, marginTop: 1 }} />
                    <span>
                      組合件重量提醒：L3 係以「整體總體積 × 單一材質密度」估算。若此組合件由多種不同材質組成（例如塑膠框＋鐵軸＋銅件），建議改由各單一零件重量加總，或於 L4 手動填入實測總重。
                    </span>
                  </div>
                )}

                {/* Unconfirmed Material / Weight Block Governance Banner */}
                {notesData?.governance?.unconfirmed_mass_blocked && (
                  <div
                    style={{
                      padding: '6px 8px',
                      background: '#2b2112',
                      border: '1px solid #d97706',
                      borderRadius: 3,
                      color: '#fcd34d',
                      fontSize: 10,
                      display: 'flex',
                      alignItems: 'flex-start',
                      gap: 6,
                      lineHeight: 1.45,
                    }}
                  >
                    <AlertTriangle size={13} color="#d97706" style={{ flexShrink: 0, marginTop: 1 }} />
                    <span>
                      材質牌號尚未確認：系統已依治理規範封鎖重量自動估算，並於 L4 產生待確認重量佔位項。請於上方選擇已驗證材質牌號，或於 L4 確認後手動填入實際重量。
                    </span>
                  </div>
                )}
              </div>

              {/* Approved Local Process Callouts Checklist (from Applied Reference Drawing) */}
              {referenceProcessCallouts.length > 0 && (
                <div
                  style={{
                    background: '#171717',
                    border: '1px solid #262626',
                    borderLeft: '3px solid #2563eb',
                    borderRadius: 4,
                    padding: '8px 9px',
                    display: 'flex',
                    flexDirection: 'column',
                    gap: 6,
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, flexWrap: 'wrap' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      <CheckCircle2 size={13} color="#2563eb" />
                      <span style={{ fontSize: 11, fontWeight: 600, color: '#f5f5f5' }}>
                        參考原圖局部製程標註（待核准納入）
                      </span>
                      <span
                        style={{
                          fontSize: 10,
                          padding: '1px 6px',
                          borderRadius: 3,
                          background: approvedCalloutsCount > 0 ? '#14291f' : '#262626',
                          border: `1px solid ${approvedCalloutsCount > 0 ? '#16a34a' : '#404040'}`,
                          color: approvedCalloutsCount > 0 ? '#86efac' : '#a3a3a3',
                          fontWeight: 600,
                        }}
                      >
                        已核准 {approvedCalloutsCount} / {referenceProcessCallouts.length}
                      </span>
                    </div>
                    {onSetAllProcessCallouts && (
                      <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                        <button
                          type="button"
                          onClick={() => onSetAllProcessCallouts(true)}
                          style={{
                            padding: '2px 7px',
                            background: '#262626',
                            border: '1px solid #404040',
                            borderRadius: 3,
                            color: '#d4d4d4',
                            fontSize: 10,
                            cursor: 'pointer',
                          }}
                        >
                          全選核准
                        </button>
                        <button
                          type="button"
                          onClick={() => onSetAllProcessCallouts(false)}
                          style={{
                            padding: '2px 7px',
                            background: '#262626',
                            border: '1px solid #404040',
                            borderRadius: 3,
                            color: '#a3a3a3',
                            fontSize: 10,
                            cursor: 'pointer',
                          }}
                        >
                          全部取消
                        </button>
                      </div>
                    )}
                  </div>
                  <div style={{ fontSize: 10, color: '#a3a3a3', lineHeight: 1.4 }}>
                    勾選確認適用於本件之局部製程提示，出圖時將連同已核准註記傳送至繪圖核心。
                  </div>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                    {referenceProcessCallouts.map((callout, idx) => {
                      const key = getProcessCalloutKey(callout, idx);
                      const checked = Boolean(approvedProcessCalloutKeys?.has(key));
                      const viewTag = callout.view_type
                        ? CALLOUT_VIEW_LABELS[callout.view_type.toLowerCase()] || callout.view_type.toUpperCase()
                        : null;
                      return (
                        <label
                          key={key}
                          style={{
                            display: 'flex',
                            alignItems: 'flex-start',
                            gap: 7,
                            padding: '5px 7px',
                            background: checked ? '#172033' : '#1f1f1f',
                            border: `1px solid ${checked ? '#2563eb' : '#333333'}`,
                            borderRadius: 3,
                            cursor: onToggleProcessCallout ? 'pointer' : 'default',
                          }}
                        >
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={() => onToggleProcessCallout?.(key)}
                            style={{ accentColor: '#2563eb', marginTop: 2, flexShrink: 0, cursor: 'pointer' }}
                          />
                          <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', gap: 3 }}>
                            <span style={{ fontSize: 11, color: '#f5f5f5', lineHeight: 1.4, wordBreak: 'break-word' }}>
                              {formatCadTokens(callout.text)}
                            </span>
                            {(viewTag || callout.layer) && (
                              <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexWrap: 'wrap' }}>
                                {viewTag && (
                                  <span
                                    style={{
                                      fontSize: 9,
                                      padding: '1px 5px',
                                      borderRadius: 2,
                                      background: '#172554',
                                      border: '1px solid #2563eb',
                                      color: '#93c5fd',
                                      fontWeight: 600,
                                    }}
                                  >
                                    視向：{viewTag}
                                  </span>
                                )}
                                {callout.layer && (
                                  <span
                                    style={{
                                      fontSize: 9,
                                      padding: '1px 5px',
                                      borderRadius: 2,
                                      background: '#262626',
                                      border: '1px solid #404040',
                                      color: '#a3a3a3',
                                      fontFamily: 'monospace',
                                    }}
                                  >
                                    {callout.layer}
                                  </span>
                                )}
                              </div>
                            )}
                          </div>
                        </label>
                      );
                    })}
                  </div>
                </div>
              )}

              {notesError && (
                <div
                  style={{
                    padding: '6px 8px',
                    background: '#2a1717',
                    border: '1px solid #dc2626',
                    borderRadius: 3,
                    color: '#fca5a5',
                    fontSize: 11,
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                  }}
                >
                  <AlertTriangle size={13} />
                  <span>{notesError}</span>
                </div>
              )}

              {loadingNotes ? (
                <div style={{ padding: 18, display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8, color: '#a3a3a3', fontSize: 11 }}>
                  <Loader2 size={14} className="animate-spin" color="#2563eb" />
                  <span>正在生成四層溯源工程註記...</span>
                </div>
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  {TIER_ORDER.map((tier) => {
                    const meta = TIER_META[tier];
                    const items = notesData?.tiers?.[tier] || [];
                    const isCollapsed = collapsedTiers.has(tier);
                    const TierIcon =
                      tier === 'L1'
                        ? ShieldCheck
                        : tier === 'L2'
                          ? Sliders
                          : tier === 'L3'
                            ? Box
                            : AlertTriangle;

                    return (
                      <div
                        key={tier}
                        style={{
                          background: '#171717',
                          border: '1px solid #262626',
                          borderLeft: `3px solid ${meta.accent}`,
                          borderRadius: 4,
                          overflow: 'hidden',
                        }}
                      >
                        <button
                          type="button"
                          onClick={() => toggleTierCollapse(tier)}
                          style={{
                            width: '100%',
                            padding: '6px 9px',
                            background: '#1f1f1f',
                            border: 'none',
                            borderBottom: isCollapsed ? 'none' : '1px solid #262626',
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                            gap: 6,
                            cursor: 'pointer',
                            textAlign: 'left',
                          }}
                        >
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                            {isCollapsed ? <ChevronRight size={13} color="#a3a3a3" /> : <ChevronDown size={13} color="#a3a3a3" />}
                            <TierIcon size={13} color={meta.accent} />
                            <span style={{ fontSize: 11, fontWeight: 600, color: '#f5f5f5' }}>{meta.title}</span>
                          </div>
                          <span
                            style={{
                              fontSize: 10,
                              padding: '1px 6px',
                              borderRadius: 3,
                              background: meta.badgeBg,
                              border: `1px solid ${meta.badgeBorder}`,
                              color: meta.badgeText,
                              fontWeight: 600,
                              flexShrink: 0,
                            }}
                          >
                            {items.length} 條
                          </span>
                        </button>

                        {!isCollapsed && (
                          <div style={{ padding: '7px 8px', display: 'flex', flexDirection: 'column', gap: 6 }}>
                            <div style={{ fontSize: 10, color: '#737373' }}>{meta.subtitle}</div>
                            {items.length === 0 ? (
                              <div style={{ fontSize: 10, color: '#737373', padding: '4px 2px' }}>
                                此層級目前無適配項目。
                              </div>
                            ) : (
                              items.map((note) => {
                                const isIncluded = includedIds.has(note.note_id);
                                const isConfirmed =
                                  confirmedIds.has(note.note_id) || note.confirmation_status === 'CONFIRMED';
                                const needsConfirm = (tier === 'L2' || tier === 'L4') && !isConfirmed;
                                const isEditing = editingNoteId === note.note_id;
                                const currentText = editedTexts[note.note_id] ?? note.text;
                                const statusBadge = confirmationBadgeLabel(note.confirmation_status, isConfirmed);

                                return (
                                  <div
                                    key={note.note_id}
                                    style={{
                                      padding: '7px 8px',
                                      background: isIncluded && !needsConfirm ? '#1b2230' : '#1f1f1f',
                                      border: `1px solid ${isIncluded && !needsConfirm ? '#2563eb' : '#333333'}`,
                                      borderRadius: 3,
                                      display: 'flex',
                                      flexDirection: 'column',
                                      gap: 5,
                                    }}
                                  >
                                    <div style={{ display: 'flex', alignItems: 'flex-start', gap: 7 }}>
                                      <input
                                        type="checkbox"
                                        checked={isIncluded && !needsConfirm}
                                        onChange={() => toggleNoteInclusion(note)}
                                        title={
                                          needsConfirm
                                            ? '勾選即代表工程師確認並納入此條註記'
                                            : '切換是否寫入工程圖'
                                        }
                                        style={{ accentColor: '#2563eb', marginTop: 2, cursor: 'pointer', flexShrink: 0 }}
                                      />
                                      <div style={{ flex: 1, minWidth: 0 }}>
                                        {isEditing ? (
                                          <div style={{ display: 'flex', flexDirection: 'column', gap: 5 }}>
                                            <textarea
                                              rows={2}
                                              value={editingDraft}
                                              onChange={(e) => setEditingDraft(e.target.value)}
                                              style={{
                                                width: '100%',
                                                boxSizing: 'border-box',
                                                background: '#171717',
                                                border: '1px solid #2563eb',
                                                borderRadius: 3,
                                                color: '#f5f5f5',
                                                fontSize: 11,
                                                padding: '5px 7px',
                                                resize: 'vertical',
                                              }}
                                            />
                                            <div style={{ display: 'flex', gap: 5 }}>
                                              <button
                                                type="button"
                                                onClick={() => commitEditNote(note)}
                                                style={{
                                                  padding: '2px 8px',
                                                  background: '#2563eb',
                                                  border: 'none',
                                                  borderRadius: 3,
                                                  color: '#ffffff',
                                                  fontSize: 10,
                                                  fontWeight: 600,
                                                  cursor: 'pointer',
                                                }}
                                              >
                                                儲存修改
                                              </button>
                                              <button
                                                type="button"
                                                onClick={() => {
                                                  setEditingNoteId(null);
                                                  setEditingDraft('');
                                                }}
                                                style={{
                                                  padding: '2px 8px',
                                                  background: '#262626',
                                                  border: '1px solid #404040',
                                                  borderRadius: 3,
                                                  color: '#d4d4d4',
                                                  fontSize: 10,
                                                  cursor: 'pointer',
                                                }}
                                              >
                                                取消
                                              </button>
                                            </div>
                                          </div>
                                        ) : (
                                          <div style={{ fontSize: 11, color: '#f5f5f5', lineHeight: 1.45, wordBreak: 'break-word' }}>
                                            {currentText}
                                          </div>
                                        )}

                                        {/* Provenance & Governance Metadata Row */}
                                        <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexWrap: 'wrap', marginTop: 4 }}>
                                          <span
                                            style={{
                                              fontSize: 9,
                                              padding: '1px 5px',
                                              borderRadius: 2,
                                              background: statusBadge.bg,
                                              border: `1px solid ${statusBadge.border}`,
                                              color: statusBadge.color,
                                              fontWeight: 600,
                                            }}
                                          >
                                            {statusBadge.label}
                                          </span>
                                          <span
                                            style={{
                                              fontSize: 9,
                                              padding: '1px 5px',
                                              borderRadius: 2,
                                              background: '#262626',
                                              border: '1px solid #404040',
                                              color: '#cbd5e1',
                                              fontFamily: 'monospace',
                                            }}
                                          >
                                            {note.source_type}
                                          </span>
                                          {note.historical_support_rate != null && (
                                            <span
                                              style={{
                                                fontSize: 9,
                                                padding: '1px 5px',
                                                borderRadius: 2,
                                                background: '#172554',
                                                border: '1px solid #1d4ed8',
                                                color: '#93c5fd',
                                              }}
                                            >
                                              歷史支持率 {(note.historical_support_rate * 100).toFixed(1)}%
                                              {note.support_drawing_count != null && note.family_total_drawings != null
                                                ? ` (${note.support_drawing_count}/${note.family_total_drawings})`
                                                : ''}
                                            </span>
                                          )}
                                          {note.source_drawing && (
                                            <span style={{ fontSize: 9, color: '#93c5fd' }}>
                                              來源圖：{note.source_drawing}
                                            </span>
                                          )}
                                        </div>

                                        {note.applicability_condition && (
                                          <div style={{ fontSize: 10, color: '#a3a3a3', marginTop: 3, lineHeight: 1.4 }}>
                                            適用條件：{note.applicability_condition}
                                          </div>
                                        )}

                                        {note.review_reason && (
                                          <div style={{ fontSize: 10, color: '#fcd34d', marginTop: 2, lineHeight: 1.4 }}>
                                            審核提示：{note.review_reason}
                                          </div>
                                        )}
                                      </div>

                                      {/* Inline Action Buttons */}
                                      <div style={{ display: 'flex', flexDirection: 'column', gap: 4, flexShrink: 0 }}>
                                        {needsConfirm && (
                                          <button
                                            type="button"
                                            onClick={() => confirmAndIncludeNote(note)}
                                            style={{
                                              display: 'flex',
                                              alignItems: 'center',
                                              gap: 3,
                                              padding: '2px 6px',
                                              background: '#16a34a',
                                              border: 'none',
                                              borderRadius: 3,
                                              color: '#ffffff',
                                              fontSize: 10,
                                              fontWeight: 600,
                                              cursor: 'pointer',
                                            }}
                                            title="確認此條款適用本件並納入工程圖"
                                          >
                                            <Check size={10} />
                                            <span>確認納入</span>
                                          </button>
                                        )}
                                        {note.editable && !isEditing && (
                                          <button
                                            type="button"
                                            onClick={() => startEditNote(note)}
                                            style={{
                                              display: 'flex',
                                              alignItems: 'center',
                                              justifyContent: 'center',
                                              gap: 3,
                                              padding: '2px 6px',
                                              background: '#262626',
                                              border: '1px solid #404040',
                                              borderRadius: 3,
                                              color: '#d4d4d4',
                                              fontSize: 10,
                                              cursor: 'pointer',
                                            }}
                                            title="行內編輯此條註記"
                                          >
                                            <Edit3 size={10} />
                                            <span>編輯</span>
                                          </button>
                                        )}
                                      </div>
                                    </div>
                                  </div>
                                );
                              })
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}

                  {/* Custom Engineer Notes Section */}
                  <div
                    style={{
                      background: '#171717',
                      border: '1px solid #262626',
                      borderRadius: 4,
                      padding: '8px 9px',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 6,
                    }}
                  >
                    <div style={{ fontSize: 11, fontWeight: 600, color: '#e5e5e5' }}>自訂工程師註記</div>
                    {customNotes.length > 0 && (
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                        {customNotes.map((cn) => (
                          <div
                            key={cn.id}
                            style={{
                              display: 'flex',
                              alignItems: 'center',
                              gap: 6,
                              padding: '5px 7px',
                              background: '#1f1f1f',
                              border: '1px solid #333333',
                              borderRadius: 3,
                            }}
                          >
                            <input
                              type="checkbox"
                              checked={cn.included}
                              onChange={() =>
                                setCustomNotes((prev) =>
                                  prev.map((x) => (x.id === cn.id ? { ...x, included: !x.included } : x)),
                                )
                              }
                              style={{ accentColor: '#2563eb' }}
                            />
                            <input
                              type="text"
                              value={cn.text}
                              onChange={(e) =>
                                setCustomNotes((prev) =>
                                  prev.map((x) => (x.id === cn.id ? { ...x, text: e.target.value } : x)),
                                )
                              }
                              style={{
                                flex: 1,
                                minWidth: 0,
                                background: '#171717',
                                border: '1px solid #404040',
                                borderRadius: 2,
                                color: '#f5f5f5',
                                fontSize: 11,
                                padding: '3px 6px',
                              }}
                            />
                            <button
                              type="button"
                              onClick={() => setCustomNotes((prev) => prev.filter((x) => x.id !== cn.id))}
                              title="移除自訂註記"
                              style={{
                                padding: '3px 5px',
                                background: '#262626',
                                border: '1px solid #404040',
                                borderRadius: 3,
                                color: '#fca5a5',
                                cursor: 'pointer',
                              }}
                            >
                              <Trash2 size={11} />
                            </button>
                          </div>
                        ))}
                      </div>
                    )}
                    <div style={{ display: 'flex', gap: 5 }}>
                      <input
                        type="text"
                        value={newCustomNoteText}
                        onChange={(e) => setNewCustomNoteText(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') handleAddCustomNote();
                        }}
                        placeholder="新增自訂工程圖註記（例如：未標示圓角 R0.3 MAX）..."
                        style={{
                          flex: 1,
                          minWidth: 0,
                          background: '#262626',
                          border: '1px solid #404040',
                          borderRadius: 3,
                          color: '#f5f5f5',
                          fontSize: 11,
                          padding: '4px 7px',
                        }}
                      />
                      <button
                        type="button"
                        onClick={handleAddCustomNote}
                        disabled={!newCustomNoteText.trim()}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          gap: 3,
                          padding: '4px 9px',
                          background: '#262626',
                          border: '1px solid #404040',
                          borderRadius: 3,
                          color: newCustomNoteText.trim() ? '#f5f5f5' : '#737373',
                          fontSize: 11,
                          cursor: newCustomNoteText.trim() ? 'pointer' : 'not-allowed',
                        }}
                      >
                        <Plus size={12} />
                        <span>新增</span>
                      </button>
                    </div>
                  </div>

                  {/* Apply Confirmed Notes Footer */}
                  <div
                    style={{
                      padding: '8px 9px',
                      background: '#171717',
                      border: `1px solid ${notesDirty ? '#d97706' : '#262626'}`,
                      borderRadius: 4,
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 8,
                      flexWrap: 'wrap',
                    }}
                  >
                    <div style={{ fontSize: 10, color: '#a3a3a3', lineHeight: 1.4 }}>
                      <div>
                        待寫入工程圖：<strong style={{ color: '#f5f5f5' }}>{computedReadyNotes.list.length} 條</strong>
                        {' '}(L1:{computedReadyNotes.tierBreakdown.L1} · L2確認:{computedReadyNotes.tierBreakdown.L2} · L3:{computedReadyNotes.tierBreakdown.L3} · L4確認:{computedReadyNotes.tierBreakdown.L4}
                        {computedReadyNotes.customCount > 0 ? ` · 自訂:${computedReadyNotes.customCount}` : ''})
                      </div>
                      <div style={{ color: notesDirty ? '#fcd34d' : '#86efac' }}>
                        {notesDirty ? '有尚未套用至出圖清單的變更' : '已與出圖註記清單同步'}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => syncNotesNow(computedReadyNotes.list, true)}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 5,
                        padding: '6px 11px',
                        background: '#2563eb',
                        border: 'none',
                        borderRadius: 4,
                        color: '#ffffff',
                        fontSize: 11,
                        fontWeight: 600,
                        cursor: 'pointer',
                        flexShrink: 0,
                      }}
                    >
                      <CheckCircle2 size={13} />
                      <span>套用已確認註記至工程圖</span>
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}

          {/* ============================================================== */}
          {/* TAB 2: 4-STATUS DERIVED MATERIALS & PARAMETRIC 2D SHEETS       */}
          {/* ============================================================== */}
          {showDerivedSection && (
            <div style={{ padding: '10px 12px', display: 'flex', flexDirection: 'column', gap: 9 }}>
              {/* Top Governance & Action Bar */}
              <div
                style={{
                  background: '#171717',
                  border: '1px solid #262626',
                  borderRadius: 4,
                  padding: '8px 9px',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 7,
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 6 }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', fontSize: 10, color: '#d4d4d4' }}>
                    <span>
                      命中 BOM：<strong style={{ color: '#f5f5f5' }}>{derivedData?.matched_boms?.length ?? 0}</strong> 份
                    </span>
                    <span>
                      支援參數化 2D：<strong style={{ color: '#93c5fd' }}>{derivedData?.parametric_2d_eligible_count ?? 0}</strong> 項
                    </span>
                    {derivedData?.governance?.blind_holdout_isolated && (
                      <span
                        style={{
                          padding: '1px 5px',
                          borderRadius: 2,
                          background: '#14291f',
                          border: '1px solid #16a34a',
                          color: '#86efac',
                          fontWeight: 600,
                        }}
                      >
                        已隔離盲測 BOM
                      </span>
                    )}
                  </div>
                </div>

                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, flexWrap: 'wrap' }}>
                  <label style={{ display: 'flex', alignItems: 'center', gap: 4, fontSize: 10, color: '#a3a3a3', cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={includeHistInZip}
                      onChange={(e) => setIncludeHistInZip(e.target.checked)}
                      style={{ accentColor: '#2563eb' }}
                    />
                    <span>ZIP 含隔離區歷史參考 DXF</span>
                  </label>

                  <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                    <button
                      type="button"
                      onClick={() => openSheetGenerator(null)}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 4,
                        padding: '4px 8px',
                        background: '#262626',
                        border: '1px solid #404040',
                        borderRadius: 3,
                        color: '#f5f5f5',
                        fontSize: 10,
                        fontWeight: 600,
                        cursor: 'pointer',
                      }}
                    >
                      <Ruler size={11} color="#2563eb" />
                      <span>自訂參數化 2D 片材</span>
                    </button>
                    <button
                      type="button"
                      onClick={handleDownloadCompanionPack}
                      disabled={downloadingPack}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        gap: 4,
                        padding: '4px 9px',
                        background: '#2563eb',
                        border: 'none',
                        borderRadius: 3,
                        color: '#ffffff',
                        fontSize: 10,
                        fontWeight: 600,
                        cursor: downloadingPack ? 'not-allowed' : 'pointer',
                        opacity: downloadingPack ? 0.6 : 1,
                      }}
                    >
                      {downloadingPack ? <Loader2 size={11} className="animate-spin" /> : <Download size={11} />}
                      <span>打包下載衍生圖包 ZIP</span>
                    </button>
                  </div>
                </div>
              </div>

              {derivedError && (
                <div
                  style={{
                    padding: '6px 8px',
                    background: '#2a1717',
                    border: '1px solid #dc2626',
                    borderRadius: 3,
                    color: '#fca5a5',
                    fontSize: 11,
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                  }}
                >
                  <AlertTriangle size={13} />
                  <span>{derivedError}</span>
                </div>
              )}

              {loadingDerived ? (
                <div style={{ padding: 18, display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8, color: '#a3a3a3', fontSize: 11 }}>
                  <Loader2 size={14} className="animate-spin" color="#2563eb" />
                  <span>正在解析完整父子階 BOM 與四狀態衍生材料...</span>
                </div>
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  {STATUS_ORDER.map((statusKey) => {
                    const meta = STATUS_META[statusKey];
                    const items = groupedDerivedItems[statusKey] || [];
                    const isGeneratedGroup = statusKey === 'GENERATED_VERIFIED';
                    const count = isGeneratedGroup
                      ? items.length + generatedSheets.length
                      : items.length;
                    const isCollapsed = collapsedStatuses.has(statusKey);
                    const StatusIcon =
                      statusKey === 'CONFIRMED_APPLICABLE'
                        ? CheckCircle2
                        : statusKey === 'GENERATED_VERIFIED'
                          ? ShieldCheck
                          : statusKey === 'RECOMMENDED_UNCONFIRMED'
                            ? HelpCircle
                            : AlertTriangle;

                    return (
                      <div
                        key={statusKey}
                        style={{
                          background: '#171717',
                          border: '1px solid #262626',
                          borderLeft: `3px solid ${meta.accent}`,
                          borderRadius: 4,
                          overflow: 'hidden',
                        }}
                      >
                        <button
                          type="button"
                          onClick={() => toggleStatusCollapse(statusKey)}
                          style={{
                            width: '100%',
                            padding: '6px 9px',
                            background: '#1f1f1f',
                            border: 'none',
                            borderBottom: isCollapsed ? 'none' : '1px solid #262626',
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                            gap: 6,
                            cursor: 'pointer',
                            textAlign: 'left',
                          }}
                        >
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                            {isCollapsed ? <ChevronRight size={13} color="#a3a3a3" /> : <ChevronDown size={13} color="#a3a3a3" />}
                            <StatusIcon size={13} color={meta.accent} />
                            <span style={{ fontSize: 11, fontWeight: 600, color: '#f5f5f5' }}>{meta.title}</span>
                          </div>
                          <span
                            style={{
                              fontSize: 10,
                              padding: '1px 6px',
                              borderRadius: 3,
                              background: meta.bg,
                              border: `1px solid ${meta.border}`,
                              color: meta.text,
                              fontWeight: 600,
                              flexShrink: 0,
                            }}
                          >
                            {count} 項
                          </span>
                        </button>

                        {!isCollapsed && (
                          <div style={{ padding: '7px 8px', display: 'flex', flexDirection: 'column', gap: 6 }}>
                            {/* Mandatory Safety Notice on HISTORICAL_REFERENCE */}
                            {statusKey === 'HISTORICAL_REFERENCE' && (
                              <div
                                style={{
                                  padding: '6px 8px',
                                  background: '#2a1717',
                                  border: '1px solid #dc2626',
                                  borderRadius: 3,
                                  color: '#fca5a5',
                                  fontSize: 10,
                                  fontWeight: 600,
                                  display: 'flex',
                                  alignItems: 'center',
                                  gap: 6,
                                }}
                              >
                                <AlertTriangle size={13} color="#dc2626" style={{ flexShrink: 0 }} />
                                <span>{HISTORICAL_SAFETY_NOTICE}</span>
                              </div>
                            )}

                            {/* Session-Generated Verified 2D Sheets */}
                            {isGeneratedGroup && generatedSheets.length > 0 && (
                              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                                {generatedSheets.map((rec) => {
                                  const r = rec.response;
                                  const checks = Object.entries(r.verification?.checks || {});
                                  const passedCount = checks.filter(([, c]) => c.passed).length;
                                  return (
                                    <div
                                      key={r.sheet_id}
                                      style={{
                                        padding: '7px 8px',
                                        background: '#172033',
                                        border: '1px solid #2563eb',
                                        borderRadius: 3,
                                        display: 'flex',
                                        flexDirection: 'column',
                                        gap: 6,
                                      }}
                                    >
                                      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, flexWrap: 'wrap' }}>
                                        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                                          <span
                                            style={{
                                              fontSize: 9,
                                              padding: '1px 5px',
                                              borderRadius: 2,
                                              background: '#14291f',
                                              border: '1px solid #16a34a',
                                              color: '#86efac',
                                              fontWeight: 700,
                                            }}
                                          >
                                            GENERATED_VERIFIED ({passedCount}/{checks.length})
                                          </span>
                                          <span style={{ fontSize: 11, fontWeight: 600, color: '#f5f5f5' }}>
                                            {rec.sourceItemName}
                                          </span>
                                          <span style={{ fontSize: 10, fontFamily: 'monospace', color: '#93c5fd' }}>
                                            {r.sheet_id}
                                          </span>
                                        </div>
                                        <div style={{ display: 'flex', alignItems: 'center', gap: 5 }}>
                                          {r.files.svg && (
                                            <button
                                              type="button"
                                              onClick={() =>
                                                onOpenDrawingPreview({
                                                  title: `參數化 2D 圖面：${rec.sourceItemName} (${r.sheet_id})`,
                                                  subtitle: `狀態：${r.status} · 通過 ${passedCount}/${checks.length} 道稽核`,
                                                  url: r.files.svg!,
                                                })
                                              }
                                              style={{
                                                display: 'flex',
                                                alignItems: 'center',
                                                gap: 3,
                                                padding: '2px 6px',
                                                background: '#262626',
                                                border: '1px solid #404040',
                                                borderRadius: 3,
                                                color: '#d4d4d4',
                                                fontSize: 10,
                                                cursor: 'pointer',
                                              }}
                                            >
                                              <Eye size={10} />
                                              <span>放大 SVG</span>
                                            </button>
                                          )}
                                          {r.files.dxf && (
                                            <a
                                              href={r.files.dxf}
                                              download
                                              style={{
                                                display: 'flex',
                                                alignItems: 'center',
                                                gap: 3,
                                                padding: '2px 7px',
                                                background: '#2563eb',
                                                borderRadius: 3,
                                                color: '#ffffff',
                                                fontSize: 10,
                                                fontWeight: 600,
                                                textDecoration: 'none',
                                              }}
                                            >
                                              <Download size={10} />
                                              <span>下載 DXF</span>
                                            </a>
                                          )}
                                        </div>
                                      </div>

                                      {formatMeasuredSummary(r) && (
                                        <div style={{ fontSize: 10, fontFamily: 'monospace', color: '#cbd5e1', background: '#141414', border: '1px solid #262626', borderRadius: 2, padding: '3px 6px' }}>
                                          {formatMeasuredSummary(r)}
                                        </div>
                                      )}

                                      {r.files.svg && (
                                        <div
                                          style={{
                                            background: '#121820',
                                            border: '1px solid #262626',
                                            borderRadius: 3,
                                            padding: 4,
                                            maxHeight: 150,
                                            overflow: 'hidden',
                                            display: 'flex',
                                            alignItems: 'center',
                                            justifyContent: 'center',
                                          }}
                                        >
                                          <img
                                            src={r.files.svg}
                                            alt={rec.sourceItemName}
                                            style={{ maxWidth: '100%', maxHeight: 140, objectFit: 'contain' }}
                                          />
                                        </div>
                                      )}

                                      {r.unknown_parameters_requiring_confirmation?.length > 0 && (
                                        <div style={{ fontSize: 10, color: '#fcd34d', lineHeight: 1.4 }}>
                                          待工程師確認參數：{r.unknown_parameters_requiring_confirmation.join('、')}
                                        </div>
                                      )}
                                    </div>
                                  );
                                })}
                              </div>
                            )}

                            {/* Derived BOM Items */}
                            {count === 0 ? (
                              <div style={{ fontSize: 10, color: '#737373', padding: '4px 2px' }}>
                                {isGeneratedGroup
                                  ? '尚未生成新的參數化 2D 圖面，可點擊「自訂參數化 2D 片材」或下方支援項目建立。'
                                  : '此狀態目前無衍生料件。'}
                              </div>
                            ) : (
                              items.map((item) => (
                                <div
                                  key={`${item.bom_id}_${item.item_id}_${item.part_no}`}
                                  style={{
                                    padding: '7px 8px',
                                    background: '#1f1f1f',
                                    border: '1px solid #333333',
                                    borderRadius: 3,
                                    display: 'flex',
                                    flexDirection: 'column',
                                    gap: 4,
                                  }}
                                >
                                  {/* Row 1: Hierarchy Level + Item Code + Part No + Name */}
                                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, flexWrap: 'wrap' }}>
                                    <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexWrap: 'wrap', minWidth: 0 }}>
                                      <span
                                        style={{
                                          fontSize: 9,
                                          padding: '1px 5px',
                                          borderRadius: 2,
                                          background: '#262626',
                                          border: '1px solid #404040',
                                          color: '#93c5fd',
                                          fontFamily: 'monospace',
                                          fontWeight: 700,
                                        }}
                                      >
                                        L{item.level}
                                      </span>
                                      {item.item_code && (
                                        <span style={{ fontSize: 10, fontFamily: 'monospace', color: '#a3a3a3' }}>
                                          [{item.item_code}]
                                        </span>
                                      )}
                                      <span style={{ fontSize: 11, fontWeight: 600, color: '#f5f5f5' }}>
                                        {item.name || item.part_no || '未命名料件'}
                                      </span>
                                      {item.part_no && (
                                        <span style={{ fontSize: 10, fontFamily: 'monospace', color: '#cbd5e1' }}>
                                          {item.part_no}
                                        </span>
                                      )}
                                    </div>
                                    <span style={{ fontSize: 10, fontFamily: 'monospace', color: '#d4d4d4', whiteSpace: 'nowrap' }}>
                                      用量 {item.qty != null ? item.qty : item.qty_raw || '-'} {item.unit || 'pcs'}
                                    </span>
                                  </div>

                                  {/* Row 2: Full Parent-Child BOM Metadata */}
                                  <div style={{ display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap', fontSize: 10, color: '#a3a3a3' }}>
                                    {item.assembly && <span>組件：{item.assembly}</span>}
                                    {(item.parent_item_code || item.parent_part_no) && (
                                      <span>
                                        父階：{item.parent_item_code || 'ROOT'}
                                        {item.parent_part_no ? ` (${item.parent_part_no})` : ''}
                                      </span>
                                    )}
                                    <span>3D版：{item.rev3d || '-'}</span>
                                    <span>2D版：{item.rev2d || '-'}</span>
                                    {item.section_label && <span>區段：{item.section_label}</span>}
                                    {(item.substitute_group || item.is_substitute) && (
                                      <span
                                        style={{
                                          padding: '0 4px',
                                          borderRadius: 2,
                                          background: '#2b2112',
                                          border: '1px solid #d97706',
                                          color: '#fcd34d',
                                        }}
                                      >
                                        替代料群組：{item.substitute_group || item.substitute_of_code || 'SUB'}
                                      </span>
                                    )}
                                  </div>

                                  {item.spec && (
                                    <div style={{ fontSize: 10, color: '#d4d4d4', lineHeight: 1.4 }}>
                                      規格：{item.spec}
                                    </div>
                                  )}

                                  {item.evidence_basis && (
                                    <div style={{ fontSize: 10, color: '#a3a3a3', lineHeight: 1.4 }}>
                                      判定依據：{item.evidence_basis}
                                    </div>
                                  )}

                                  {item.applicability_warning && (
                                    <div style={{ fontSize: 10, color: '#fca5a5', lineHeight: 1.4 }}>
                                      警示：{item.applicability_warning}
                                    </div>
                                  )}

                                  {item.unknown_parameters_requiring_confirmation?.length > 0 && (
                                    <div style={{ fontSize: 10, color: '#fcd34d', lineHeight: 1.4 }}>
                                      待確認參數：{item.unknown_parameters_requiring_confirmation.slice(0, 4).join('、')}
                                    </div>
                                  )}

                                  {/* Row 3: Companion Drawing Preview & Parametric 2D Actions */}
                                  {(item.companion_drawings?.length > 0 || item.supports_parametric_2d) && (
                                    <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexWrap: 'wrap', marginTop: 2 }}>
                                      {(item.companion_drawings || []).map((cd) => (
                                        <button
                                          key={cd.drawing_file}
                                          type="button"
                                          onClick={() =>
                                            onOpenDrawingPreview({
                                              title: `關聯圖面預覽：${cd.drawing_file}`,
                                              subtitle: `${item.name || item.part_no} · 狀態 ${item.status}${cd.match_basis ? ` · ${cd.match_basis}` : ''}`,
                                              url: getV3ReferenceDrawingUrl(cd.drawing_file, { source: 'company' }),
                                            })
                                          }
                                          style={{
                                            display: 'flex',
                                            alignItems: 'center',
                                            gap: 3,
                                            padding: '3px 7px',
                                            background: '#262626',
                                            border: '1px solid #404040',
                                            borderRadius: 3,
                                            color: '#93c5fd',
                                            fontSize: 10,
                                            cursor: 'pointer',
                                          }}
                                        >
                                          <Eye size={10} />
                                          <span>預覽關聯圖 ({cd.drawing_file})</span>
                                        </button>
                                      ))}

                                      {item.supports_parametric_2d && (
                                        <button
                                          type="button"
                                          onClick={() => openSheetGenerator(item)}
                                          style={{
                                            display: 'flex',
                                            alignItems: 'center',
                                            gap: 4,
                                            padding: '3px 8px',
                                            background: '#2563eb',
                                            border: 'none',
                                            borderRadius: 3,
                                            color: '#ffffff',
                                            fontSize: 10,
                                            fontWeight: 600,
                                            cursor: 'pointer',
                                          }}
                                        >
                                          <Ruler size={10} />
                                          <span>生成參數化 2D 圖面</span>
                                        </button>
                                      )}
                                    </div>
                                  )}
                                </div>
                              ))
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* ================================================================== */}
      {/* INLINE PARAMETRIC 2D SHEET GENERATOR MODAL                         */}
      {/* ================================================================== */}
      {sheetModalOpen && (
        <div
          onClick={() => setSheetModalOpen(false)}
          style={{
            position: 'fixed',
            inset: 0,
            zIndex: 1010,
            background: 'rgba(0, 0, 0, 0.80)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: 18,
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{
              width: 780,
              maxWidth: '94vw',
              maxHeight: '90vh',
              background: '#171717',
              border: '1px solid #404040',
              borderRadius: 6,
              display: 'flex',
              flexDirection: 'column',
              overflow: 'hidden',
              color: '#e5e5e5',
            }}
          >
            {/* Modal Header */}
            <div
              style={{
                padding: '11px 14px',
                background: '#1f1f1f',
                borderBottom: '1px solid #262626',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 10,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                <Ruler size={15} color="#2563eb" />
                <div>
                  <div style={{ fontSize: 13, fontWeight: 600, color: '#f5f5f5' }}>
                    參數化 2D 片材與標籤外框生成器（1:1 mm + 5 道稽核）
                  </div>
                  <div style={{ fontSize: 10, color: '#a3a3a3', marginTop: 1 }}>
                    {sheetSourceItem
                      ? `來源項目：${sheetSourceItem.name} (${sheetSourceItem.spec || sheetSourceItem.part_no || '-'})`
                      : '手動建立 1:1 mm 參數化 2D DXF / SVG / PNG'}
                  </div>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setSheetModalOpen(false)}
                style={{
                  background: '#262626',
                  border: '1px solid #404040',
                  borderRadius: 4,
                  color: '#d4d4d4',
                  padding: 4,
                  cursor: 'pointer',
                }}
              >
                <X size={14} />
              </button>
            </div>

            {/* Modal Body */}
            <div style={{ flex: 1, overflowY: 'auto', padding: '12px 14px', display: 'flex', flexDirection: 'column', gap: 10 }}>
              {/* Shape Type Selector */}
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 6 }}>
                {(
                  [
                    ['RECTANGLE', 'RECTANGLE 矩形片材'],
                    ['ANNULAR_RING', 'ANNULAR_RING 環形墊圈'],
                    ['LABEL_OUTLINE', 'LABEL_OUTLINE 標籤外框'],
                  ] as const
                ).map(([st, lbl]) => (
                  <button
                    key={st}
                    type="button"
                    onClick={() => setSheetForm((prev) => ({ ...prev, shapeType: st }))}
                    style={{
                      padding: '7px 8px',
                      background: sheetForm.shapeType === st ? '#2563eb' : '#262626',
                      border: `1px solid ${sheetForm.shapeType === st ? '#2563eb' : '#404040'}`,
                      borderRadius: 4,
                      color: sheetForm.shapeType === st ? '#ffffff' : '#d4d4d4',
                      fontSize: 11,
                      fontWeight: 600,
                      cursor: 'pointer',
                    }}
                  >
                    {lbl}
                  </button>
                ))}
              </div>

              {/* Part Name & Label Outline Kind */}
              <div style={{ display: 'grid', gridTemplateColumns: sheetForm.shapeType === 'LABEL_OUTLINE' ? '2fr 1fr' : '1fr', gap: 8 }}>
                <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                  <span>圖面名稱 (part_name)</span>
                  <input
                    type="text"
                    value={sheetForm.partName}
                    onChange={(e) => setSheetForm((prev) => ({ ...prev, partName: e.target.value }))}
                    style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '5px 7px' }}
                  />
                </label>
                {sheetForm.shapeType === 'LABEL_OUTLINE' && (
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                    <span>標籤外形</span>
                    <select
                      value={sheetForm.labelOutlineKind}
                      onChange={(e) =>
                        setSheetForm((prev) => ({
                          ...prev,
                          labelOutlineKind: e.target.value === 'CIRCLE' ? 'CIRCLE' : 'RECT',
                        }))
                      }
                      style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '5px 7px' }}
                    >
                      <option value="RECT">矩形標籤 (L x W)</option>
                      <option value="CIRCLE">圓形標籤 (OD)</option>
                    </select>
                  </label>
                )}
              </div>

              {/* Geometry Dimensions */}
              {sheetForm.shapeType === 'ANNULAR_RING' ||
              (sheetForm.shapeType === 'LABEL_OUTLINE' && sheetForm.labelOutlineKind === 'CIRCLE') ? (
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: 8 }}>
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                    <span>外徑 OD (mm)</span>
                    <input
                      type="number"
                      step="0.1"
                      value={sheetForm.outerDiameterMm}
                      onChange={(e) => setSheetForm((prev) => ({ ...prev, outerDiameterMm: e.target.value }))}
                      style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '5px 7px' }}
                    />
                  </label>
                  {sheetForm.shapeType === 'ANNULAR_RING' && (
                    <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                      <span>內徑 ID (mm, 0=實心)</span>
                      <input
                        type="number"
                        step="0.1"
                        value={sheetForm.innerDiameterMm}
                        onChange={(e) => setSheetForm((prev) => ({ ...prev, innerDiameterMm: e.target.value }))}
                        style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '5px 7px' }}
                      />
                    </label>
                  )}
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                    <span>厚度 T (mm)</span>
                    <input
                      type="number"
                      step="0.05"
                      value={sheetForm.thicknessMm}
                      onChange={(e) => setSheetForm((prev) => ({ ...prev, thicknessMm: e.target.value }))}
                      placeholder="選填"
                      style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '5px 7px' }}
                    />
                  </label>
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                    <span>厚度公差</span>
                    <input
                      type="text"
                      value={sheetForm.thicknessTolerance}
                      onChange={(e) => setSheetForm((prev) => ({ ...prev, thicknessTolerance: e.target.value }))}
                      placeholder="例如 ±0.10"
                      style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '5px 7px' }}
                    />
                  </label>
                </div>
              ) : (
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(5, 1fr)', gap: 8 }}>
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                    <span>長度 L (mm)</span>
                    <input
                      type="number"
                      step="0.1"
                      value={sheetForm.lengthMm}
                      onChange={(e) => setSheetForm((prev) => ({ ...prev, lengthMm: e.target.value }))}
                      style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '5px 7px' }}
                    />
                  </label>
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                    <span>寬度 W (mm)</span>
                    <input
                      type="number"
                      step="0.1"
                      value={sheetForm.widthMm}
                      onChange={(e) => setSheetForm((prev) => ({ ...prev, widthMm: e.target.value }))}
                      style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '5px 7px' }}
                    />
                  </label>
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                    <span>圓角 R (mm)</span>
                    <input
                      type="number"
                      step="0.1"
                      value={sheetForm.cornerRadiusMm}
                      onChange={(e) => setSheetForm((prev) => ({ ...prev, cornerRadiusMm: e.target.value }))}
                      style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '5px 7px' }}
                    />
                  </label>
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                    <span>厚度 T (mm)</span>
                    <input
                      type="number"
                      step="0.05"
                      value={sheetForm.thicknessMm}
                      onChange={(e) => setSheetForm((prev) => ({ ...prev, thicknessMm: e.target.value }))}
                      placeholder="選填"
                      style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '5px 7px' }}
                    />
                  </label>
                  <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                    <span>厚度公差</span>
                    <input
                      type="text"
                      value={sheetForm.thicknessTolerance}
                      onChange={(e) => setSheetForm((prev) => ({ ...prev, thicknessTolerance: e.target.value }))}
                      placeholder="±0.10"
                      style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '5px 7px' }}
                    />
                  </label>
                </div>
              )}

              {/* Optional Bolt Circle for ANNULAR_RING */}
              {sheetForm.shapeType === 'ANNULAR_RING' && (
                <div style={{ padding: '7px 9px', background: '#1f1f1f', border: '1px solid #333333', borderRadius: 4, display: 'flex', flexDirection: 'column', gap: 6 }}>
                  <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 11, color: '#d4d4d4', cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={sheetForm.useBoltCircle}
                      onChange={(e) => setSheetForm((prev) => ({ ...prev, useBoltCircle: e.target.checked }))}
                      style={{ accentColor: '#2563eb' }}
                    />
                    <span>啟用圓周均布孔群 (PCD Bolt Circle Holes)</span>
                  </label>
                  {sheetForm.useBoltCircle && (
                    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: 6 }}>
                      <label style={{ display: 'flex', flexDirection: 'column', gap: 2, fontSize: 10, color: '#a3a3a3' }}>
                        <span>PCD (mm)</span>
                        <input
                          type="number"
                          step="0.1"
                          value={sheetForm.pcdMm}
                          onChange={(e) => setSheetForm((prev) => ({ ...prev, pcdMm: e.target.value }))}
                          style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 6px' }}
                        />
                      </label>
                      <label style={{ display: 'flex', flexDirection: 'column', gap: 2, fontSize: 10, color: '#a3a3a3' }}>
                        <span>孔數</span>
                        <input
                          type="number"
                          value={sheetForm.boltCount}
                          onChange={(e) => setSheetForm((prev) => ({ ...prev, boltCount: e.target.value }))}
                          style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 6px' }}
                        />
                      </label>
                      <label style={{ display: 'flex', flexDirection: 'column', gap: 2, fontSize: 10, color: '#a3a3a3' }}>
                        <span>孔徑 (mm)</span>
                        <input
                          type="number"
                          step="0.1"
                          value={sheetForm.boltHoleDiaMm}
                          onChange={(e) => setSheetForm((prev) => ({ ...prev, boltHoleDiaMm: e.target.value }))}
                          style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 6px' }}
                        />
                      </label>
                      <label style={{ display: 'flex', flexDirection: 'column', gap: 2, fontSize: 10, color: '#a3a3a3' }}>
                        <span>起始角 (deg)</span>
                        <input
                          type="number"
                          value={sheetForm.boltStartAngleDeg}
                          onChange={(e) => setSheetForm((prev) => ({ ...prev, boltStartAngleDeg: e.target.value }))}
                          style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 6px' }}
                        />
                      </label>
                    </div>
                  )}
                </div>
              )}

              {/* Explicit Circular Holes */}
              <div style={{ padding: '7px 9px', background: '#1f1f1f', border: '1px solid #333333', borderRadius: 4, display: 'flex', flexDirection: 'column', gap: 6 }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                  <span style={{ fontSize: 11, fontWeight: 600, color: '#e5e5e5' }}>自訂圓孔座標 (cx, cy, diameter_mm)</span>
                  <button
                    type="button"
                    onClick={() =>
                      setSheetForm((prev) => ({
                        ...prev,
                        holes: [...prev.holes, { cx: '10', cy: '10', diameterMm: '3.0' }],
                      }))
                    }
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 3,
                      padding: '2px 7px',
                      background: '#262626',
                      border: '1px solid #404040',
                      borderRadius: 3,
                      color: '#d4d4d4',
                      fontSize: 10,
                      cursor: 'pointer',
                    }}
                  >
                    <Plus size={10} />
                    <span>新增孔位</span>
                  </button>
                </div>
                {sheetForm.holes.length === 0 ? (
                  <div style={{ fontSize: 10, color: '#737373' }}>目前無額外指定孔位。</div>
                ) : (
                  sheetForm.holes.map((h, idx) => (
                    <div key={idx} style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr auto', gap: 6, alignItems: 'center' }}>
                      <input
                        type="number"
                        step="0.1"
                        value={h.cx}
                        onChange={(e) =>
                          setSheetForm((prev) => ({
                            ...prev,
                            holes: prev.holes.map((x, i) => (i === idx ? { ...x, cx: e.target.value } : x)),
                          }))
                        }
                        placeholder="cx (mm)"
                        style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 6px' }}
                      />
                      <input
                        type="number"
                        step="0.1"
                        value={h.cy}
                        onChange={(e) =>
                          setSheetForm((prev) => ({
                            ...prev,
                            holes: prev.holes.map((x, i) => (i === idx ? { ...x, cy: e.target.value } : x)),
                          }))
                        }
                        placeholder="cy (mm)"
                        style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 6px' }}
                      />
                      <input
                        type="number"
                        step="0.1"
                        value={h.diameterMm}
                        onChange={(e) =>
                          setSheetForm((prev) => ({
                            ...prev,
                            holes: prev.holes.map((x, i) => (i === idx ? { ...x, diameterMm: e.target.value } : x)),
                          }))
                        }
                        placeholder="孔徑 (mm)"
                        style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 6px' }}
                      />
                      <button
                        type="button"
                        onClick={() =>
                          setSheetForm((prev) => ({
                            ...prev,
                            holes: prev.holes.filter((_, i) => i !== idx),
                          }))
                        }
                        style={{ padding: '4px 6px', background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#fca5a5', cursor: 'pointer' }}
                      >
                        <Trash2 size={11} />
                      </button>
                    </div>
                  ))
                )}
              </div>

              {/* Material & Adhesive Specs (Optional) */}
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, 1fr)', gap: 8 }}>
                <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                  <span>基材材質 (選填)</span>
                  <input
                    type="text"
                    value={sheetForm.material}
                    onChange={(e) => setSheetForm((prev) => ({ ...prev, material: e.target.value }))}
                    placeholder="留空將自動列入待確認參數"
                    style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 7px' }}
                  />
                </label>
                <label style={{ display: 'flex', flexDirection: 'column', gap: 3, fontSize: 10, color: '#a3a3a3' }}>
                  <span>背膠型號 (選填)</span>
                  <input
                    type="text"
                    value={sheetForm.adhesive}
                    onChange={(e) => setSheetForm((prev) => ({ ...prev, adhesive: e.target.value }))}
                    placeholder="留空將自動列入待確認參數"
                    style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 7px' }}
                  />
                </label>
              </div>

              {/* Label Marking Safety Guard */}
              {sheetForm.shapeType === 'LABEL_OUTLINE' && (
                <div style={{ padding: '8px 9px', background: '#2b2112', border: '1px solid #d97706', borderRadius: 4, display: 'flex', flexDirection: 'column', gap: 6 }}>
                  <div style={{ fontSize: 10, color: '#fcd34d', lineHeight: 1.45 }}>
                    安全守門：未勾選確認前，標籤外框將強制輸出安全佔位區（[待工程師確認料號] / [待確認條碼區] / [待確認安規標誌區]），絕不沿用歷史料號或條碼。
                  </div>
                  <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 11, color: '#f5f5f5', cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={sheetForm.engineerConfirmedMarkings}
                      onChange={(e) =>
                        setSheetForm((prev) => ({ ...prev, engineerConfirmedMarkings: e.target.checked }))
                      }
                      style={{ accentColor: '#2563eb' }}
                    />
                    <span>工程師已確認本新件之標籤列印文字（手動輸入）</span>
                  </label>
                  {sheetForm.engineerConfirmedMarkings && (
                    <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 6 }}>
                      <input
                        type="text"
                        value={sheetForm.labelPartNoText}
                        onChange={(e) => setSheetForm((prev) => ({ ...prev, labelPartNoText: e.target.value }))}
                        placeholder="新件料號文字 part_no_text"
                        style={{ background: '#171717', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 7px' }}
                      />
                      <input
                        type="text"
                        value={sheetForm.labelBarcodeText}
                        onChange={(e) => setSheetForm((prev) => ({ ...prev, labelBarcodeText: e.target.value }))}
                        placeholder="條碼規格文字 barcode_text（選填）"
                        style={{ background: '#171717', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 7px' }}
                      />
                      <input
                        type="text"
                        value={sheetForm.labelSafetyMarks}
                        onChange={(e) => setSheetForm((prev) => ({ ...prev, labelSafetyMarks: e.target.value }))}
                        placeholder="已授權安規標誌 safety_marks（選填）"
                        style={{ background: '#171717', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 7px' }}
                      />
                      <input
                        type="text"
                        value={sheetForm.labelCustomLines}
                        onChange={(e) => setSheetForm((prev) => ({ ...prev, labelCustomLines: e.target.value }))}
                        placeholder="附加確認文字 custom_lines（例如 REV: R01）"
                        style={{ background: '#171717', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '4px 7px' }}
                      />
                    </div>
                  )}
                </div>
              )}

              {sheetGenError && (
                <div style={{ padding: '7px 9px', background: '#2a1717', border: '1px solid #dc2626', borderRadius: 4, color: '#fca5a5', fontSize: 11, display: 'flex', alignItems: 'center', gap: 6 }}>
                  <AlertTriangle size={13} />
                  <span>{sheetGenError}</span>
                </div>
              )}

              {/* Verification Result + Inline SVG Preview */}
              {latestSheetResult && (
                <div
                  style={{
                    padding: '10px 12px',
                    background: '#141414',
                    border: `1px solid ${latestSheetResult.passed ? '#16a34a' : '#dc2626'}`,
                    borderRadius: 4,
                    display: 'flex',
                    flexDirection: 'column',
                    gap: 8,
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      {latestSheetResult.passed ? (
                        <CheckCircle2 size={15} color="#16a34a" />
                      ) : (
                        <XCircle size={15} color="#dc2626" />
                      )}
                      <span
                        style={{
                          fontSize: 11,
                          fontWeight: 700,
                          padding: '2px 7px',
                          borderRadius: 3,
                          background: latestSheetResult.passed ? '#14291f' : '#2a1717',
                          border: `1px solid ${latestSheetResult.passed ? '#16a34a' : '#dc2626'}`,
                          color: latestSheetResult.passed ? '#86efac' : '#fca5a5',
                        }}
                      >
                        {latestSheetResult.status}
                      </span>
                      <span style={{ fontSize: 11, fontFamily: 'monospace', color: '#93c5fd' }}>
                        {latestSheetResult.sheet_id}
                      </span>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      {latestSheetResult.files.svg && (
                        <button
                          type="button"
                          onClick={() =>
                            onOpenDrawingPreview({
                              title: `參數化 2D 圖面：${sheetForm.partName} (${latestSheetResult.sheet_id})`,
                              subtitle: `稽核狀態：${latestSheetResult.status}`,
                              url: latestSheetResult.files.svg!,
                            })
                          }
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 4,
                            padding: '4px 8px',
                            background: '#262626',
                            border: '1px solid #404040',
                            borderRadius: 3,
                            color: '#d4d4d4',
                            fontSize: 10,
                            cursor: 'pointer',
                          }}
                        >
                          <Eye size={11} />
                          <span>全尺寸檢視</span>
                        </button>
                      )}
                      {latestSheetResult.files.dxf && (
                        <a
                          href={latestSheetResult.files.dxf}
                          download
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 4,
                            padding: '4px 9px',
                            background: '#2563eb',
                            borderRadius: 3,
                            color: '#ffffff',
                            fontSize: 10,
                            fontWeight: 600,
                            textDecoration: 'none',
                          }}
                        >
                          <Download size={11} />
                          <span>下載 1:1 mm DXF</span>
                        </a>
                      )}
                    </div>
                  </div>

                  {/* Measured Verification Metrics Strip */}
                  {formatMeasuredSummary(latestSheetResult) && (
                    <div
                      style={{
                        padding: '5px 8px',
                        background: '#1f1f1f',
                        border: '1px solid #333333',
                        borderRadius: 3,
                        fontSize: 10,
                        fontFamily: 'monospace',
                        color: '#cbd5e1',
                      }}
                    >
                      {formatMeasuredSummary(latestSheetResult)}
                    </div>
                  )}

                  {/* 5-Gate Verification Checklist */}
                  <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, 1fr)', gap: 5 }}>
                    {Object.entries(latestSheetResult.verification?.checks || {}).map(([gateKey, gateVal]) => (
                      <div
                        key={gateKey}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          gap: 5,
                          padding: '4px 7px',
                          background: '#1f1f1f',
                          border: `1px solid ${gateVal.passed ? '#16a34a' : '#dc2626'}`,
                          borderRadius: 3,
                          fontSize: 10,
                          color: gateVal.passed ? '#86efac' : '#fca5a5',
                        }}
                      >
                        {gateVal.passed ? <CheckCircle2 size={11} /> : <XCircle size={11} />}
                        <span>{GATE_LABELS[gateKey] || gateKey}</span>
                      </div>
                    ))}
                  </div>

                  {latestSheetResult.verification?.failures?.length > 0 && (
                    <div style={{ fontSize: 10, color: '#fca5a5', lineHeight: 1.45 }}>
                      稽核失敗項目：{latestSheetResult.verification.failures.join('；')}
                    </div>
                  )}

                  {/* Unknown Parameters Requiring Confirmation Checklist */}
                  {latestSheetResult.unknown_parameters_requiring_confirmation?.length > 0 && (
                    <div style={{ padding: '6px 8px', background: '#2b2112', border: '1px solid #d97706', borderRadius: 3 }}>
                      <div style={{ fontSize: 10, fontWeight: 600, color: '#fcd34d', marginBottom: 3 }}>
                        以下工程參數尚未指定，須工程師於發圖前確認：
                      </div>
                      <ul style={{ margin: 0, paddingLeft: 16, fontSize: 10, color: '#fde68a', lineHeight: 1.5 }}>
                        {latestSheetResult.unknown_parameters_requiring_confirmation.map((p, idx) => (
                          <li key={idx}>{p}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {/* Inline SVG Preview */}
                  {latestSheetResult.files.svg && (
                    <div
                      style={{
                        background: '#121820',
                        border: '1px solid #262626',
                        borderRadius: 4,
                        padding: 8,
                        display: 'flex',
                        justifyContent: 'center',
                      }}
                    >
                      <img
                        src={latestSheetResult.files.svg}
                        alt={sheetForm.partName}
                        style={{ maxWidth: '100%', maxHeight: 260, objectFit: 'contain' }}
                      />
                    </div>
                  )}
                </div>
              )}
            </div>

            {/* Modal Footer */}
            <div
              style={{
                padding: '10px 14px',
                background: '#1f1f1f',
                borderTop: '1px solid #262626',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'flex-end',
                gap: 8,
              }}
            >
              <button
                type="button"
                onClick={() => setSheetModalOpen(false)}
                style={{
                  padding: '6px 12px',
                  background: '#262626',
                  border: '1px solid #404040',
                  borderRadius: 4,
                  color: '#d4d4d4',
                  fontSize: 11,
                  cursor: 'pointer',
                }}
              >
                關閉
              </button>
              <button
                type="button"
                disabled={generatingSheet}
                onClick={handleGenerate2DSheet}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 5,
                  padding: '6px 14px',
                  background: '#2563eb',
                  border: 'none',
                  borderRadius: 4,
                  color: '#ffffff',
                  fontSize: 11,
                  fontWeight: 600,
                  cursor: generatingSheet ? 'not-allowed' : 'pointer',
                  opacity: generatingSheet ? 0.65 : 1,
                }}
              >
                {generatingSheet ? <Loader2 size={12} className="animate-spin" /> : <ShieldCheck size={12} />}
                <span>{generatingSheet ? '生成並稽核中...' : '生成 1:1 mm 2D 圖面並執行 5 道稽核'}</span>
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
