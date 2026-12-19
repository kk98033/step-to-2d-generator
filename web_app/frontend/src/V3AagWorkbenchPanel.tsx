import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  Cpu,
  Database,
  Eye,
  ExternalLink,
  FileOutput,
  Info,
  Layers,
  Loader2,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  Sliders,
  Trash2,
  UserCheck,
  X,
  ZoomIn,
  ZoomOut,
} from 'lucide-react';
import {
  analyseV3Part,
  applyV3CompanyDrawing,
  createV3Customer,
  deleteV3PersonalCase,
  formatV3Tolerance,
  normalizeV3ToleranceMode,
  getV3Customers,
  getV3FaceMesh,
  getV3ReferenceDrawingUrl,
  getV3Stats,
  listV3PersonalCases,
  measureV3Faces,
  recommendV3Tolerances,
  renderV3Drawing,
  saveV3DemonstrationRule,
  type EngineId,
  type V3AnalysisResponse,
  type V3ApplyCompanyDrawingResponse,
  type V3CustomerItem,
  type V3DimensionIntent,
  type V3FaceIndexedMesh,
  type V3PersonalCaseItem,
  type V3RenderResult,
  type V3SimilarDrawing,
  type V3StatsResponse,
  type V3ToleranceConfig,
  type V3ToleranceRecommendation,
} from './v3AagApi';
import { V3Viewport3D } from './V3Viewport3D';
import { V3DrawingViewport2D, type V3CompareReferenceOption } from './V3DrawingViewport2D';
import { V4NotesAndDerivedPanel } from './V4NotesAndDerivedPanel';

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
}

interface IntentOverride {
  view?: string;
  side?: string;
  fit_function?: string;
  tolerance_config?: V3ToleranceConfig;
}

const FILTER_TABS: ReadonlyArray<[string, string]> = [
  ['all', '全部'],
  ['selected', '已選'],
  ['shaft', '軸段'],
  ['hole', '孔群'],
  ['thickness', '厚度'],
  ['chamfer', '倒角'],
  ['angle', '角度'],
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
  const [includeSection, setIncludeSection] = useState<boolean>(false);
  const [simplifiedViews, setSimplifiedViews] = useState<boolean>(false);
  const [archiveToPersonal, setArchiveToPersonal] = useState<boolean>(true);

  const [recommendations, setRecommendations] = useState<Record<string, V3ToleranceRecommendation>>({});
  const [isRecommending, setIsRecommending] = useState(false);
  const [isApplyingDrawing, setIsApplyingDrawing] = useState(false);
  const [appliedRefDrawing, setAppliedRefDrawing] = useState<V3SimilarDrawing | null>(null);
  const [appliedDrawingNotes, setAppliedDrawingNotes] = useState<string[]>([]);
  const [similarSourceFilter, setSimilarSourceFilter] = useState<'all' | 'customer' | 'personal' | 'company'>('all');
  const [companyApplyModal, setCompanyApplyModal] = useState<{
    sourceDrawing: V3SimilarDrawing;
    preview: V3ApplyCompanyDrawingResponse;
    checkedIntentIds: Set<string>;
    showUnmatched: boolean;
  } | null>(null);

  const [isRendering, setIsRendering] = useState(false);
  const [renderResult, setRenderResult] = useState<V3RenderResult | null>(null);

  // 3D viewport state
  const [interactionMode, setInteractionMode] = useState<'feature' | 'face_pick'>('feature');
  const [categoryFilter3D, setCategoryFilter3D] = useState<string>('all');
  const [pickedFaceIds, setPickedFaceIds] = useState<string[]>([]);
  const [livePickedPreview, setLivePickedPreview] = useState<V3DimensionIntent[]>([]);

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

  const showToast = useCallback((msg: string) => {
    setStatusToast(msg);
    window.setTimeout(() => {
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

  const loadPartV3 = useCallback(async () => {
    if (!modelId || !partId) return;
    setErrorMsg(null);
    setRenderResult(null);
    setAppliedRefDrawing(null);
    setAppliedDrawingNotes([]);
    setCompanyApplyModal(null);
    setRecommendations({});
    setCustomIntents([]);
    setPickedFaceIds([]);
    setLivePickedPreview([]);
    setOverrides({});
    setIsLoadingAnalysis(true);
    setIsLoadingMesh(true);

    try {
      const res = await analyseV3Part(modelId, partId, selectedCustomerId || null);
      setAnalysis(res);
      const fam = res.classification?.part_family;
      setIncludeSection(
        typeof res.recommended_include_section === 'boolean'
          ? res.recommended_include_section
          : (fam === 'CASING_RING' || fam === 'IMPELLER_BLADE'),
      );
      const intents = res.intents || [];
      const defaultSelected = new Set<string>();
      const initOverrides: Record<string, IntentOverride> = {};
      for (const it of intents) {
        if (it.default_selected || it.habit?.auto_precheck || it.selection_reason?.auto_selected) {
          defaultSelected.add(it.intent_id);
        }
        initOverrides[it.intent_id] = {
          view: it.habit?.preferred_view || it.preferred_view,
          side: it.habit?.preferred_side || it.default_side,
          fit_function: it.inherited_fit_function || 'AUTO',
          tolerance_config: it.inherited_tolerance_config || undefined,
        };
      }
      if (defaultSelected.size === 0) {
        intents.slice(0, Math.min(12, intents.length)).forEach((i) => defaultSelected.add(i.intent_id));
      }
      setSelectedIntentIds(defaultSelected);
      setOverrides(initOverrides);
    } catch (err: any) {
      setAnalysis(null);
      setErrorMsg(extractApiError(err, 'V3 AAG 幾何分析失敗，請稍後再試。'));
    } finally {
      setIsLoadingAnalysis(false);
    }

    try {
      const m = await getV3FaceMesh(modelId, partId);
      setMesh(m);
    } catch {
      setMesh(null);
    } finally {
      setIsLoadingMesh(false);
    }
  }, [modelId, partId, selectedCustomerId]);

  useEffect(() => {
    loadPartV3();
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
    setCustomIntents((prev) => (prev.some((x) => x.intent_id === it.intent_id) ? prev : [...prev, it]));
    setSelectedIntentIds((prev) => new Set([...prev, it.intent_id]));
    setOverrides((prev) => ({
      ...prev,
      [it.intent_id]: prev[it.intent_id] || {
        view: it.preferred_view,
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
    if (sims[0]?.drawing_file) return sims[0].drawing_file;
    return sims.find((sd) => Boolean(sd.drawing_file))?.drawing_file;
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

  const handleApplySimilarDrawing = useCallback(async (sd: V3SimilarDrawing) => {
    setErrorMsg(null);
    if (sd.source_type === 'COMPANY_HISTORICAL') {
      const ref = sd.drawing_file || sd.part_name;
      if (!ref) return;
      setIsApplyingDrawing(true);
      try {
        const preview = await applyV3CompanyDrawing({
          model_id: modelId,
          part_id: partId,
          drawing_ref: ref,
          customer_id: selectedCustomerId || null,
        });
        const matchedItems = Array.isArray(preview.matched_items) ? preview.matched_items : [];
        setCompanyApplyModal({
          sourceDrawing: sd,
          preview,
          checkedIntentIds: new Set(matchedItems.map((m) => m.intent_id)),
          showUnmatched: matchedItems.length === 0,
        });
      } catch (err: any) {
        setErrorMsg(extractApiError(err, '套用公司原圖規則失敗'));
      } finally {
        setIsApplyingDrawing(false);
      }
      return;
    }

    // Personal or Customer snapshot mapping
    const availableIds = new Set(allIntents.map((i) => i.intent_id));
    const nextSelected = new Set<string>();
    const usedIds = new Set<string>();
    setOverrides((prev) => {
      const next = { ...prev };
      for (const sel of sd.selections || []) {
        let targetId: string | null = null;
        if (sel.intent_id && availableIds.has(sel.intent_id) && !usedIds.has(sel.intent_id)) {
          targetId = sel.intent_id;
        } else if (sel.measurement_role) {
          const cand = allIntents.find(
            (x) => !usedIds.has(x.intent_id) && x.measurement_role === sel.measurement_role,
          );
          if (cand) targetId = cand.intent_id;
        }
        if (targetId) {
          usedIds.add(targetId);
          nextSelected.add(targetId);
          next[targetId] = {
            ...(next[targetId] || {}),
            view: sel.view || next[targetId]?.view,
            side: sel.side || next[targetId]?.side,
            fit_function: sel.fit_function || next[targetId]?.fit_function,
            tolerance_config: sel.tolerance_config || next[targetId]?.tolerance_config,
          };
        }
      }
      return next;
    });
    if (nextSelected.size > 0) {
      setSelectedIntentIds(nextSelected);
      setAppliedRefDrawing(sd);
      showToast(`已沿用歷史歸檔「${sd.part_name}」的 ${nextSelected.size} 項標註與公差設定。`);
    } else {
      showToast('此歸檔與當前零件幾何角色差異較大，未找到可直接映射之特徵。');
    }
  }, [modelId, partId, selectedCustomerId, allIntents, showToast]);

  const confirmApplyCompanyModal = useCallback((mode: 'replace' | 'merge') => {
    if (!companyApplyModal) return;
    const { sourceDrawing, preview, checkedIntentIds } = companyApplyModal;
    const chosen = (preview.matched_items || []).filter((m) => checkedIntentIds.has(m.intent_id));
    if (chosen.length === 0) {
      setCompanyApplyModal(null);
      return;
    }

    setOverrides((prev) => {
      const next = { ...prev };
      for (const m of chosen) {
        const isRef = Boolean(m.is_reference || m.tolerance_config?.mode === 'REFERENCE');
        const hasTol = Boolean(m.has_explicit_tol && m.tolerance_config && m.tolerance_config.mode !== 'NONE');
        next[m.intent_id] = {
          ...(next[m.intent_id] || {}),
          view: m.preferred_view || next[m.intent_id]?.view,
          side: m.default_side || next[m.intent_id]?.side,
          tolerance_config: isRef
            ? { mode: 'REFERENCE' }
            : (hasTol ? m.tolerance_config : { mode: 'NONE' }),
        };
      }
      return next;
    });

    if (mode === 'replace') {
      setSelectedIntentIds(new Set(chosen.map((m) => m.intent_id)));
    } else {
      setSelectedIntentIds((prev) => new Set([...prev, ...chosen.map((m) => m.intent_id)]));
    }

    setAppliedRefDrawing(sourceDrawing);
    if (preview.material_process_ui && analysis?.material_options?.[preview.material_process_ui]) {
      setMaterialProcess(preview.material_process_ui);
    }
    setCompanyApplyModal(null);
    showToast(
      `已套用公司原圖「${preview.part_name}${preview.title_raw ? ` (${preview.title_raw})` : ''}」的 ${chosen.length} 項特徵與公差規則`
      + (preview.unmatched_count > 0 ? `（另有 ${preview.unmatched_count} 項原圖尺寸可於 3D 自由點面補選）` : ''),
    );
  }, [companyApplyModal, analysis, showToast]);

  const handleRender = useCallback(async () => {
    const selectedList = allIntents.filter((i) => selectedIntentIds.has(i.intent_id));
    if (selectedList.length === 0) {
      setErrorMsg('請至少勾選 1 個特徵再執行出圖。');
      return;
    }
    setIsRendering(true);
    setErrorMsg(null);
    try {
      const selections = selectedList.map((it) => {
        const ov = overrides[it.intent_id] || {};
        return {
          intent_id: it.intent_id,
          view: ov.view || it.preferred_view,
          side: ov.side || it.default_side,
          fit_function: ov.fit_function || 'AUTO',
          tolerance_config: ov.tolerance_config,
          intent: it.source_layer === 'USER_FACE_PICK' ? it : undefined,
        };
      });
      const res = await renderV3Drawing({
        model_id: modelId,
        part_id: partId,
        part_name: partName || partId,
        selections,
        customer_id: selectedCustomerId || null,
        material_process: materialProcess,
        drawing_notes: appliedDrawingNotes,
        include_section: includeSection,
        simplified_views: simplifiedViews,
        archive_to_personal: archiveToPersonal,
      });
      setRenderResult(res);
      if (archiveToPersonal) {
        refreshStatsAndCustomers();
        showToast(
          `出圖完成（${res.audit?.passed ? 'QA 通過' : 'QA 警示'}），已自動歸檔至個人學習記憶庫。`,
        );
      } else {
        showToast(`出圖完成（${res.audit?.passed ? 'QA 通過' : 'QA 警示'}）。`);
      }
    } catch (err: any) {
      setErrorMsg(extractApiError(err, 'V3 出圖失敗（可能系統忙碌或維護中，請稍後重試）'));
    } finally {
      setIsRendering(false);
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
    includeSection,
    simplifiedViews,
    archiveToPersonal,
    refreshStatsAndCustomers,
    showToast,
  ]);

  const handleCreateCustomer = async () => {
    const name = newCustomerName.trim();
    if (!name) return;
    try {
      const created = await createV3Customer(name);
      setCustomers((prev) => [...prev, created]);
      setSelectedCustomerId(created.customer_id);
      setNewCustomerName('');
      setCreatingCustomer(false);
      refreshStatsAndCustomers();
      showToast(`已建立客戶標籤：${created.name}`);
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

  return (
    <div style={{ display: 'flex', flex: 1, minHeight: 0, overflow: 'hidden', background: '#0f0f0f' }}>
      {/* Center 3D / 2D Viewport */}
      <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', borderRight: '1px solid #262626' }}>
        {renderResult ? (
          <V3DrawingViewport2D
            result={renderResult}
            compareOptions={compareOptions}
            onBackTo3D={() => setRenderResult(null)}
          />
        ) : (
          <V3Viewport3D
            mesh={mesh}
            intents={allIntents}
            selectedIntentIds={selectedIntentIds}
            hoveredIntentId={hoveredIntentId}
            categoryFilter={categoryFilter3D}
            interactionMode={interactionMode}
            pickedFaceIds={pickedFaceIds}
            livePickedPreview={livePickedPreview}
            isLoadingMesh={isLoadingMesh}
            onChangeMode={setInteractionMode}
            onChangeCategory={setCategoryFilter3D}
            onHoverIntent={setHoveredIntentId}
            onToggleIntent={handleToggleIntent}
            onTogglePickFace={handleTogglePickFace}
            onAddPreviewIntent={handleAddPreviewIntent}
            onConfirmMeasureFaces={handleConfirmMeasureFaces}
            onClearPickedFaces={() => { setPickedFaceIds([]); setLivePickedPreview([]); }}
          />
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
                    ['v3_aag', 'V3 AAG'],
                    ['experimental_v026', 'V2 [Archive]'],
                    ['legacy_smart', 'V1 [Archive]'],
                  ] as const
                ).map(([eid, lbl], idx) => (
                  <button
                    key={eid}
                    type="button"
                    onClick={() => onSelectEngine(eid)}
                    style={{
                      background: candidateEngine === eid ? '#2563eb' : '#262626',
                      color: candidateEngine === eid ? '#ffffff' : '#a3a3a3',
                      border: 'none',
                      borderRight: idx < 2 ? '1px solid #404040' : 'none',
                      padding: '4px 7px',
                      fontSize: 10,
                      fontWeight: 600,
                      cursor: 'pointer',
                    }}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
            ) : (
              <span style={{ fontSize: 10, padding: '3px 7px', borderRadius: 4, background: '#172554', border: '1px solid #2563eb', color: '#bfdbfe', fontWeight: 600 }}>
                V3 AAG 最新版
              </span>
            )}

            {onReanalyzeWholeModel && (
              <button
                type="button"
                onClick={onReanalyzeWholeModel}
                disabled={isSubmittingModelReanalysis}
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
                  cursor: isSubmittingModelReanalysis ? 'not-allowed' : 'pointer',
                  opacity: isSubmittingModelReanalysis ? 0.55 : 1,
                }}
              >
                <RotateCcw size={11} className={isSubmittingModelReanalysis ? 'animate-spin' : ''} />
                <span>重析</span>
              </button>
            )}

            <button
              type="button"
              onClick={loadPartV3}
              disabled={isLoadingAnalysis}
              title="重新載入此零件 V3 AAG 分析"
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                padding: '4px 6px',
                borderRadius: 4,
                border: '1px solid #404040',
                background: '#262626',
                color: '#d4d4d4',
                cursor: isLoadingAnalysis ? 'not-allowed' : 'pointer',
              }}
            >
              <RefreshCw size={11} className={isLoadingAnalysis ? 'animate-spin' : ''} />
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
          <div style={{ padding: '6px 12px', background: '#14291f', borderBottom: '1px solid #15803d', color: '#86efac', fontSize: 11, display: 'flex', alignItems: 'center', gap: 6 }}>
            <CheckCircle2 size={13} style={{ flexShrink: 0 }} />
            <span>{statusToast}</span>
          </div>
        )}

        {/* Scrollable Controller Content */}
        <div style={{ flex: 1, overflowY: 'auto', minHeight: 0, display: 'flex', flexDirection: 'column' }}>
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
                  我的學習：{stats?.personal_learning?.personal_cases_count ?? 0} 案例 · {stats?.personal_learning?.demonstration_rules_count ?? 0} 示範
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
                  {onSelectFullAssembly && (
                    <button
                      type="button"
                      onClick={onSelectFullAssembly}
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
              const custSims = allSims.filter((s) => s.source_type === 'CUSTOMER_SNAPSHOT');
              const persSims = allSims.filter((s) => s.source_type === 'PERSONAL_SNAPSHOT' || s.source_type === 'CUSTOMER_SNAPSHOT');
              const compSims = allSims.filter((s) => s.source_type === 'COMPANY_HISTORICAL');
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
                    <span style={{ fontSize: 10, color: '#737373' }}>顯示 {Math.min(4, filteredSims.length)} / {filteredSims.length}</span>
                  </div>

                  {/* 4-Source Database Filter Bar */}
                  <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }}>
                    {(
                      [
                        ['all', `全部 (${allSims.length})`],
                        ['customer', `僅此客戶 (${custSims.length})`],
                        ['personal', `個人歸檔 (${persSims.length})`],
                        ['company', `公司原圖庫 (${compSims.length})`],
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

                  {filteredSims.length === 0 ? (
                    <div style={{ fontSize: 10, color: '#a3a3a3', padding: '4px 2px' }}>
                      此資料庫來源目前尚無相似舊圖，可切換「全部」或「公司原圖庫」檢視。
                    </div>
                  ) : (
                    filteredSims.slice(0, 4).map((sd) => {
                      const isCompany = sd.source_type === 'COMPANY_HISTORICAL';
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
                              <span style={{ fontSize: 10, padding: '1px 5px', borderRadius: 3, background: isCompany ? '#1e3a8a' : '#14532d', color: isCompany ? '#bfdbfe' : '#bbf7d0', fontWeight: 600, flexShrink: 0 }}>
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
                                    subtitle: `相似度 ${Math.round(sd.similarity * 100)}% · ${sd.part_family}${sd.drawn_by ? ` · 繪圖 ${sd.drawn_by}` : ''}`,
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
                          <span style={{ fontSize: 12, fontWeight: 600, color: '#f5f5f5' }}>{it.name}</span>
                          <span style={{ fontSize: 11, fontFamily: 'monospace', color: '#93c5fd', fontWeight: 600 }}>
                            {it.default_prefix || ''}{Number(it.nominal_value).toFixed(2)}{it.unit === 'deg' ? '°' : ''}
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
                        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 6 }}>
                          <label style={{ display: 'flex', flexDirection: 'column', gap: 2, color: '#a3a3a3', fontSize: 10 }}>
                            <span>標註視圖</span>
                            <select
                              value={ov.view || it.preferred_view}
                              onChange={(e) => updateOverride(it.intent_id, { view: e.target.value })}
                              style={{ background: '#262626', border: '1px solid #404040', borderRadius: 3, color: '#f5f5f5', fontSize: 11, padding: '3px 5px' }}
                            >
                              {(it.supported_views && it.supported_views.length > 0 ? it.supported_views : [it.preferred_view]).map((v) => (
                                <option key={v} value={v}>
                                  {v.toUpperCase()}
                                </option>
                              ))}
                            </select>
                          </label>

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
                            <div style={{ fontSize: 10, color: '#a3a3a3', lineHeight: 1.45 }}>{rec.reasoning}</div>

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
                                    改用 {alt.tolerance_str}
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
                                      {rc.drawing_ref || rc.part_name} · {rc.nominal_value}mm → <strong style={{ color: '#93c5fd' }}>{rc.tolerance_str}</strong>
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

          {/* V4 4-Tier Engineering Notes & 4-Status Derived Materials Panel */}
          {analysis && (
            <V4NotesAndDerivedPanel
              key={`${modelId}:${partId}`}
              modelId={modelId}
              partId={partId}
              partName={partName}
              partFamily={analysis.classification?.part_family}
              materialProcess={materialProcess}
              referenceDrawingFile={appliedRefDrawing?.drawing_file || null}
              similarDrawings={analysis.similar_drawings || []}
              partBboxMm={analysis.aag_summary?.size || null}
              selectedTolerances={selectedTolerancesForV4}
              appliedDrawingNotes={appliedDrawingNotes}
              onApplyDrawingNotes={setAppliedDrawingNotes}
              onOpenDrawingPreview={openRefPreviewModal}
              onToast={showToast}
            />
          )}
        </div>

        {/* Sticky Footer Render Controls */}
        <div style={{ borderTop: '1px solid #262626', background: '#171717', padding: '9px 12px', display: 'flex', flexDirection: 'column', gap: 7, flexShrink: 0 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', fontSize: 11, color: '#d4d4d4' }}>
            <label
              style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}
              title={formatSectionReason(analysis?.recommended_section_reason) || '切換是否生成剖面視圖 SECTION A-A'}
            >
              <input type="checkbox" checked={includeSection} onChange={(e) => setIncludeSection(e.target.checked)} style={{ accentColor: '#2563eb' }} />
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
            <label style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer', color: '#93c5fd' }}>
              <input type="checkbox" checked={archiveToPersonal} onChange={(e) => setArchiveToPersonal(e.target.checked)} style={{ accentColor: '#2563eb' }} />
              <span>出圖並歸檔學習（記住我的選取與公差）</span>
            </label>
          </div>
          {analysis?.recommended_section_reason && (
            <div style={{ fontSize: 10, color: '#a3a3a3', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
              <span>剖面判定：{formatSectionReason(analysis.recommended_section_reason)}</span>
              {appliedDrawingNotes.length > 0 && (
                <span style={{ color: '#86efac', whiteSpace: 'nowrap' }}>
                  已附掛註記 {appliedDrawingNotes.length} 條
                </span>
              )}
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
                ? 'V3 AAG 正在生成 1:1 工程圖並執行碰撞稽核...'
                : `生成 V3 工程圖（已選 ${selectedIntentIds.size} 項特徵）`}
            </span>
          </button>
        </div>
      </div>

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
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', fontSize: 11, color: '#a3a3a3' }}>
                <span>已勾選 {companyApplyModal.checkedIntentIds.size} / {companyApplyModal.preview.matched_items.length} 項對應特徵</span>
                <div style={{ display: 'flex', gap: 6 }}>
                  <button
                    type="button"
                    onClick={() =>
                      setCompanyApplyModal((prev) =>
                        prev ? { ...prev, checkedIntentIds: new Set(prev.preview.matched_items.map((m) => m.intent_id)) } : prev,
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

              {companyApplyModal.preview.matched_items.length === 0 ? (
                <div style={{ padding: 16, textAlign: 'center', color: '#a3a3a3', fontSize: 12 }}>
                  此原圖與目前 3D 模型的幾何特徵差異較大，未找到自動對應項目。
                </div>
              ) : (
                companyApplyModal.preview.matched_items.map((m) => {
                  const checked = companyApplyModal.checkedIntentIds.has(m.intent_id);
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
                            <span style={{ fontWeight: 600, color: '#f5f5f5' }}>{m.intent_name}</span>
                            <span style={{ fontFamily: 'monospace', color: '#93c5fd' }}>
                              本件 {Number((m as any).model_nominal ?? (m as any).intent_nominal ?? 0).toFixed(2)}
                              {m.source_nominal != null ? ` ← 原圖 ${m.source_prefix || ''}${Number(m.source_nominal).toFixed(2)}` : ''}
                            </span>
                            {m.is_critical_cpk && (
                              <span style={{ fontSize: 9, padding: '1px 4px', borderRadius: 2, background: '#7c2d12', color: '#fed7aa', fontWeight: 700 }}>
                                CPK
                              </span>
                            )}
                          </div>
                          {m.match_label && <div style={{ fontSize: 10, color: '#a3a3a3', marginTop: 1 }}>{m.match_label}</div>}
                        </div>
                      </div>
                      <span style={{ fontFamily: 'monospace', fontSize: 10, padding: '2px 6px', borderRadius: 3, background: '#262626', border: '1px solid #404040', color: m.has_explicit_tol ? '#86efac' : '#a3a3a3', whiteSpace: 'nowrap' }}>
                        {m.tolerance_str || formatV3Tolerance(m.tolerance_config)}
                      </span>
                    </label>
                  );
                })
              )}

              {companyApplyModal.preview.unmatched_cases && companyApplyModal.preview.unmatched_cases.length > 0 && (
                <div style={{ marginTop: 6, borderTop: '1px solid #262626', paddingTop: 6 }}>
                  <button
                    type="button"
                    onClick={() =>
                      setCompanyApplyModal((prev) => (prev ? { ...prev, showUnmatched: !prev.showUnmatched } : prev))
                    }
                    style={{ background: 'none', border: 'none', color: '#a3a3a3', fontSize: 11, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4, padding: 0 }}
                  >
                    {companyApplyModal.showUnmatched ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                    <span>未自動對應之原圖尺寸 ({companyApplyModal.preview.unmatched_cases.length} 項)</span>
                  </button>
                  {companyApplyModal.showUnmatched && (
                    <div style={{ marginTop: 6, display: 'flex', flexDirection: 'column', gap: 4 }}>
                      {companyApplyModal.preview.unmatched_cases.slice(0, 12).map((u, idx) => (
                        <div key={idx} style={{ fontSize: 10, color: '#a3a3a3', padding: '4px 7px', background: '#141414', border: '1px solid #262626', borderRadius: 3 }}>
                          {u.source_prefix || ''}{u.source_nominal != null ? Number(u.source_nominal).toFixed(2) : ''} · {u.tolerance_str || '一般公差'} · {u.dimension_category || u.source_role}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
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
                  目前尚未累積個人歸檔公差。勾選下方「出圖並歸檔學習」並生成工程圖後，系統就會自動記住您的公差與特徵偏好。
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
