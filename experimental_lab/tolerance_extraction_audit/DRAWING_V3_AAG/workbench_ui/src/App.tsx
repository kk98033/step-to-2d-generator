import { useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  Archive,
  Box,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Database,
  Eye,
  FileCode2,
  FolderPlus,
  Layers,
  Loader2,
  Play,
  RefreshCw,
  Sliders,
  Trash2,
  Upload,
} from 'lucide-react';
import {
  api,
  type AnalysisResponse,
  type CompanyDrawingApplyPreview,
  type CustomerItem,
  type DimensionIntent,
  type FaceIndexedMesh,
  type ModelItem,
  type PersonalCaseItem,
  type RenderResult,
  type SimilarDrawing,
  type ToleranceConfig,
  type ToleranceRecommendation,
} from './api';
import { ThreeViewport } from './ThreeViewport';
import { DrawingViewport2D, type CompareReferenceOption } from './DrawingViewport2D';

interface RuleOverride {
  view: string;
  side: string;
  fit_function: string;
  tolerance_config?: ToleranceConfig;
  tolerance_str?: string;
  pattern_count?: number;
}

const VIEW_BUTTONS = [
  { id: 'front', label: '正視' },
  { id: 'top', label: '俯視' },
  { id: 'right', label: '右視' },
];

const SIDE_BUTTONS = ['TOP', 'BOTTOM', 'LEFT', 'RIGHT'];

export default function App() {
  const [models, setModels] = useState<ModelItem[]>([]);
  const [activeModelId, setActiveModelId] = useState<string | null>(null);
  const [analysis, setAnalysis] = useState<AnalysisResponse | null>(null);
  const [mesh, setMesh] = useState<FaceIndexedMesh | null>(null);
  const [pickedIntents, setPickedIntents] = useState<DimensionIntent[]>([]);
  const [loadingModel, setLoadingModel] = useState(false);

  // Selection & overrides
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [overrides, setOverrides] = useState<Record<string, RuleOverride>>({});
  const [expandedIds, setExpandedIds] = useState<Set<string>>(new Set());
  const [hoveredIntentId, setHoveredIntentId] = useState<string | null>(null);

  // 3D viewport modes
  const [interactionMode, setInteractionMode] = useState<'feature' | 'face_pick'>('feature');
  const [categoryFilter, setCategoryFilter] = useState<string>('all');
  const [pickedFaceIds, setPickedFaceIds] = useState<string[]>([]);
  const [livePickedPreview, setLivePickedPreview] = useState<DimensionIntent[]>([]);

  // Context & Personalization
  const [customers, setCustomers] = useState<CustomerItem[]>([]);
  const [customerId, setCustomerId] = useState<string>('');
  const [newCustomerName, setNewCustomerName] = useState('');
  const [materialProcess, setMaterialProcess] = useState<string>('UNSPECIFIED');
  const [displayFormat, setDisplayFormat] = useState<'LIMITS' | 'ISO_CLASS'>('LIMITS');
  const [includeCompanyCases, setIncludeCompanyCases] = useState(true);
  const [companySource, setCompanySource] = useState<'v3_historical' | 'legacy'>('v3_historical');
  const [recommendations, setRecommendations] = useState<Record<string, ToleranceRecommendation>>({});
  const [loadingTol, setLoadingTol] = useState(false);

  // Personal case drawer & Reference drawing preview modal
  const [showCasesModal, setShowCasesModal] = useState(false);
  const [personalCases, setPersonalCases] = useState<PersonalCaseItem[]>([]);
  const [refDrawingModal, setRefDrawingModal] = useState<{
    title: string;
    subtitle: string;
    url: string;
    altUrl?: string;
    altLabel?: string;
    activeLabel?: string;
  } | null>(null);
  const [showSimilarTrace, setShowSimilarTrace] = useState(false);
  const [similarSourceFilter, setSimilarSourceFilter] = useState<'all' | 'customer' | 'personal' | 'company'>('all');
  const [loadingCompanyApply, setLoadingCompanyApply] = useState(false);
  const [companyApplyModal, setCompanyApplyModal] = useState<{
    preview: CompanyDrawingApplyPreview;
    checkedIntentIds: Set<string>;
    mode: 'replace' | 'merge';
    showUnmatched: boolean;
  } | null>(null);

  // Drawing render state
  const [includeSection, setIncludeSection] = useState(false);
  const [simplifiedViews, setSimplifiedViews] = useState(false);
  const [archiveOnRender, setArchiveOnRender] = useState(true);
  const [appliedDrawingNotes, setAppliedDrawingNotes] = useState<string[]>([]);
  const [appliedCompareRef, setAppliedCompareRef] = useState<CompareReferenceOption | null>(null);
  const [rendering, setRendering] = useState(false);
  const [renderResult, setRenderResult] = useState<RenderResult | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const compareOptions = useMemo<CompareReferenceOption[]>(() => {
    const opts: CompareReferenceOption[] = [];
    const activeModel = models.find((m) => m.model_id === activeModelId);
    if (activeModel?.is_heldout) {
      opts.push({
        id: `heldout_gt_${activeModel.model_id}`,
        tabLabel: '盲測本尊原圖',
        badgeText: '盲測本尊原圖 (未匯入)',
        title: `${activeModel.part_code || activeModel.name}`,
        subtitle: `此模型刻意未匯入資料庫，供驗證系統跨型號泛用性 · 類別：${activeModel.category || 'GENERAL'}`,
        url: `/api/v3/heldout-ground-truth/${encodeURIComponent(activeModel.model_id)}`,
        isHeldoutGroundTruth: true,
      });
    }
    if (appliedCompareRef) {
      opts.push(appliedCompareRef);
    }
    const compTop = (analysis?.similar_drawings || []).find((s) => s.source_type === 'COMPANY_HISTORICAL')
      || (analysis?.similar_drawings || [])[0];
    if (compTop) {
      const refKey = compTop.drawing_file || compTop.part_name;
      const alreadyAdded = opts.some((o) => o.id === `applied_${refKey}`);
      if (!alreadyAdded) {
        const isComp = compTop.source_type === 'COMPANY_HISTORICAL';
        const qs = new URLSearchParams();
        if (compTop.render_id && !isComp) qs.set('render_id', compTop.render_id);
        qs.set('source', isComp ? 'company' : 'personal');
        opts.push({
          id: `top_sim_${refKey}`,
          tabLabel: isComp ? '系統命中原圖' : '個人相似舊圖',
          badgeText: isComp ? `Top-1 公司參考 (${Math.round(compTop.similarity * 100)}%)` : `個人範本 (${Math.round(compTop.similarity * 100)}%)`,
          title: `${compTop.part_name}${compTop.title_raw ? ` (${compTop.title_raw})` : ''}`,
          subtitle: `相似度 ${Math.round(compTop.similarity * 100)}% · 製程 ${compTop.material_process} · ${compTop.selections.length} 項標註`,
          url: `/api/v3/reference-drawing/${encodeURIComponent(compTop.part_name)}?${qs.toString()}`,
        });
      }
    }
    return opts;
  }, [models, activeModelId, appliedCompareRef, analysis]);

  const allIntents = useMemo(
    () => [...pickedIntents, ...(analysis?.intents || [])],
    [pickedIntents, analysis],
  );

  const loadBootstrap = async () => {
    try {
      const [mRes, cRes, pRes] = await Promise.all([
        api.listModels(),
        api.listCustomers(),
        api.getProfile(),
      ]);
      setModels(mRes.models);
      setCustomers(cRes.customers);
      setDisplayFormat(pRes.tolerance_display_format);
      if (pRes.default_material_process) setMaterialProcess(pRes.default_material_process);
      if (pRes.default_customer_id) setCustomerId(pRes.default_customer_id);
      if (mRes.models.length > 0 && !activeModelId) {
        selectModel(mRes.models[0].model_id);
      }
    } catch (e: any) {
      setErrorMessage(`初始化失敗：${e.message}`);
    }
  };

  useEffect(() => {
    loadBootstrap();
  }, []);

  const selectModel = async (modelId: string, overrideCustomerId?: string) => {
    setActiveModelId(modelId);
    setLoadingModel(true);
    setErrorMessage(null);
    setStatusMessage(null);
    setRenderResult(null);
    setAppliedCompareRef(null);
    setPickedIntents([]);
    setPickedFaceIds([]);
    setLivePickedPreview([]);
    setRecommendations({});
    const cidUse = overrideCustomerId !== undefined ? overrideCustomerId : customerId;
    try {
      const [an, ms] = await Promise.all([api.analyseModel(modelId, cidUse || null), api.getMesh(modelId)]);
      setAnalysis(an);
      setMesh(ms);
      // Auto-precheck intents from personal habits, learned demonstration rules, or high-priority core features
      const initSel = new Set<string>();
      const initOvr: Record<string, RuleOverride> = {};
      for (const it of an.intents) {
        if (it.default_selected) initSel.add(it.intent_id);
        initOvr[it.intent_id] = {
          view: it.preferred_view || 'front',
          side: it.default_side || 'TOP',
          fit_function: it.inherited_fit_function || 'AUTO',
          tolerance_config: it.inherited_tolerance_config,
        };
      }
      setSelectedIds(initSel);
      setOverrides(initOvr);
      // Smart defaults when switching models (auto-match part family for section & process)
      const fam = an.classification.part_family;
      setSimplifiedViews(fam === 'SHAFT');
      setIncludeSection(fam === 'CASING_RING' || fam === 'IMPELLER_BLADE');
      if (fam === 'SHAFT') setMaterialProcess('GRINDING_SHAFT');
      else if (fam === 'CASING_RING') setMaterialProcess('STAMPING_METAL');
      else if (fam === 'IMPELLER_BLADE') setMaterialProcess('INJECTION_PLASTIC');
      else if (fam === 'PLATE_HOUSING_BRACKET') setMaterialProcess('STAMPING_METAL');
      else setMaterialProcess('CNC_MACHINING');
    } catch (e: any) {
      setErrorMessage(`模型載入失敗：${e.message}`);
    } finally {
      setLoadingModel(false);
    }
  };

  const handleUpload = async (file: File | undefined) => {
    if (!file) return;
    setErrorMessage(null);
    try {
      const uploaded = await api.uploadStep(file);
      const listRes = await api.listModels();
      setModels(listRes.models);
      await selectModel(uploaded.model_id);
      setStatusMessage(`已上傳並載入 ${uploaded.filename}`);
    } catch (e: any) {
      setErrorMessage(`上傳失敗：${e.message}`);
    }
  };

  const handleCreateCustomer = async () => {
    const clean = newCustomerName.trim();
    if (!clean) return;
    try {
      const created = await api.createCustomer(clean);
      const listRes = await api.listCustomers();
      setCustomers(listRes.customers);
      setCustomerId(created.customer_id);
      setNewCustomerName('');
      if (activeModelId) {
        await selectModel(activeModelId, created.customer_id);
      }
      setStatusMessage(`已建立並切換至客戶分類：${created.name}`);
    } catch (e: any) {
      setErrorMessage(e.message);
    }
  };

  const handleChangeDisplayFormat = async (fmt: 'LIMITS' | 'ISO_CLASS') => {
    setDisplayFormat(fmt);
    try {
      await api.updateProfile({ tolerance_display_format: fmt });
      if (activeModelId && Object.keys(recommendations).length > 0) {
        await handleRecommendTolerances();
      }
    } catch {
      // ignore non-critical
    }
  };

  const handleToggleIntent = (id: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const handleTogglePickFace = (fid: string) => {
    setPickedFaceIds((prev) => {
      if (prev.includes(fid)) return prev.filter((x) => x !== fid);
      if (prev.length >= 2) return [prev[1], fid];
      return [...prev, fid];
    });
  };

  // Instant live measurement preview whenever 1 or 2 faces are picked
  useEffect(() => {
    if (!activeModelId || interactionMode !== 'face_pick' || pickedFaceIds.length === 0) {
      setLivePickedPreview([]);
      return;
    }
    let cancelled = false;
    api
      .measureFaces(activeModelId, pickedFaceIds)
      .then((res) => {
        if (!cancelled) setLivePickedPreview(res.intents || []);
      })
      .catch(() => {
        if (!cancelled) setLivePickedPreview([]);
      });
    return () => {
      cancelled = true;
    };
  }, [activeModelId, interactionMode, pickedFaceIds]);

  const handleAddPickedIntents = (items: DimensionIntent[]) => {
    if (items.length === 0) return;
    setPickedIntents((prev) => {
      const existing = new Set(prev.map((x) => x.intent_id));
      const fresh = items.filter((x) => !existing.has(x.intent_id));
      return [...fresh, ...prev];
    });
    setSelectedIds((prev) => {
      const next = new Set(prev);
      items.forEach((it) => next.add(it.intent_id));
      return next;
    });
    setOverrides((prev) => {
      const next = { ...prev };
      for (const it of items) {
        next[it.intent_id] = {
          view: it.preferred_view || 'front',
          side: it.default_side || 'TOP',
          fit_function: 'AUTO',
        };
      }
      return next;
    });
    setPickedFaceIds([]);
    setLivePickedPreview([]);
    setStatusMessage(`自由點面量測完成：新增 ${items.length} 項驗證尺寸（出圖自動記憶為示範規則）`);
  };

  const handleConfirmMeasureFaces = async () => {
    if (!activeModelId || pickedFaceIds.length === 0) return;
    setErrorMessage(null);
    if (livePickedPreview.length > 0) {
      handleAddPickedIntents(livePickedPreview);
      return;
    }
    try {
      const res = await api.measureFaces(activeModelId, pickedFaceIds);
      if (res.intents.length === 0) {
        setErrorMessage('所選面組無法形成有效量測');
        return;
      }
      handleAddPickedIntents(res.intents);
    } catch (e: any) {
      setErrorMessage(`量測失敗：${e.message}`);
    }
  };

  const handleRecommendTolerances = async (overrideSource?: 'v3_historical' | 'legacy') => {
    if (!activeModelId) return;
    const srcUse = overrideSource || companySource;
    setLoadingTol(true);
    setErrorMessage(null);
    try {
      const fitMap: Record<string, string> = {};
      for (const [id, ov] of Object.entries(overrides)) {
        if (ov.fit_function && ov.fit_function !== 'AUTO') fitMap[id] = ov.fit_function;
      }
      const res = await api.recommendTolerances(activeModelId, {
        customer_id: customerId || null,
        material_process: materialProcess,
        fit_functions: fitMap,
        extra_intents: pickedIntents,
        include_company_cases: includeCompanyCases,
        company_source: srcUse,
      });
      setRecommendations(res.recommendations);
      // Pre-attach recommended tolerance configs on Tier 1 & Tier 2 items
      setOverrides((prev) => {
        const next = { ...prev };
        for (const [id, rec] of Object.entries(res.recommendations)) {
          if (rec.tolerance_config && rec.tolerance_config.mode !== 'NONE' && rec.tier_level !== 'TIER_3_GENERAL_FALLBACK') {
            next[id] = {
              ...(next[id] || { view: 'front', side: 'TOP', fit_function: 'AUTO' }),
              tolerance_config: rec.tolerance_config,
              tolerance_str: rec.tolerance_str,
            };
          }
        }
        return next;
      });
      const dbLabel = res.company_source_used === 'v3_historical' ? 'V3 智能歷史庫' : '舊版驗證庫';
      setStatusMessage(
        `公差推薦完成（個人庫 ${res.personal_case_count} 筆 + ${dbLabel} ${res.company_eligible_case_count} 筆）`,
      );
    } catch (e: any) {
      setErrorMessage(`公差推薦失敗：${e.message}`);
    } finally {
      setLoadingTol(false);
    }
  };

  const handleApplyClone = async (sim: SimilarDrawing) => {
    if (sim.source_type === 'COMPANY_HISTORICAL') {
      if (!activeModelId) return;
      setLoadingCompanyApply(true);
      setErrorMessage(null);
      try {
        const preview = await api.applyCompanyDrawing(activeModelId, {
          drawing_ref: sim.drawing_file || sim.part_name,
          customer_id: customerId || null,
        });
        setCompanyApplyModal({
          preview,
          checkedIntentIds: new Set(preview.matched_items.map((m) => m.intent_id)),
          mode: 'replace',
          showUnmatched: preview.matched_count === 0,
        });
      } catch (e: any) {
        setErrorMessage(`公司原圖規則比對失敗：${e.message}`);
      } finally {
        setLoadingCompanyApply(false);
      }
      return;
    }

    const newSel = new Set<string>();
    const newOvr = { ...overrides };
    let matched = 0;
    for (const s of sim.selections) {
      // Match by exact intent_id or closest nominal+role
      const direct = allIntents.find((it) => it.intent_id === s.intent_id);
      if (direct) {
        newSel.add(direct.intent_id);
        newOvr[direct.intent_id] = {
          view: s.view || direct.preferred_view,
          side: s.side || direct.default_side,
          fit_function: s.fit_function || 'AUTO',
          tolerance_config: s.tolerance_config,
          tolerance_str: s.tolerance_str,
        };
        matched += 1;
      }
    }
    if (matched > 0) {
      setSelectedIds(newSel);
      setOverrides(newOvr);
      if (sim.material_process) setMaterialProcess(sim.material_process);
      if (sim.customer_id) setCustomerId(sim.customer_id);
      setStatusMessage(`已一鍵套用舊圖「${sim.part_name}」的 ${matched} 項標註與公差設定`);
    } else {
      setStatusMessage(`舊圖「${sim.part_name}」的特徵編號不同，已同步其製程與客戶設定`);
      if (sim.material_process) setMaterialProcess(sim.material_process);
      if (sim.customer_id) setCustomerId(sim.customer_id);
    }
  };

  const handleConfirmApplyCompanyDrawing = () => {
    if (!companyApplyModal) return;
    const { preview, checkedIntentIds, mode } = companyApplyModal;
    const chosen = preview.matched_items.filter((m) => checkedIntentIds.has(m.intent_id));
    if (chosen.length === 0) {
      setCompanyApplyModal(null);
      return;
    }
    const nextSel = mode === 'replace' ? new Set<string>() : new Set<string>(selectedIds);
    const nextOvr = { ...overrides };
    for (const m of chosen) {
      nextSel.add(m.intent_id);
      const isRef = Boolean(m.is_reference || m.tolerance_config?.mode === 'REFERENCE');
      const hasTol = m.tolerance_config && m.tolerance_config.mode !== 'NONE';
      nextOvr[m.intent_id] = {
        view: m.view || nextOvr[m.intent_id]?.view || 'front',
        side: m.side || nextOvr[m.intent_id]?.side || 'TOP',
        fit_function: nextOvr[m.intent_id]?.fit_function || 'AUTO',
        tolerance_config: isRef ? { mode: 'REFERENCE' } : (hasTol ? m.tolerance_config : { mode: 'NONE' }),
        tolerance_str: isRef ? '(參考)' : (hasTol ? m.tolerance_str : undefined),
        pattern_count: m.pattern_count && m.pattern_count >= 2 ? m.pattern_count : undefined,
      };
    }
    setSelectedIds(nextSel);
    setOverrides(nextOvr);
    setAppliedDrawingNotes(preview.process_callouts || []);
    const appliedRefName = preview.drawing_file || preview.part_name;
    setAppliedCompareRef({
      id: `applied_${appliedRefName}`,
      tabLabel: '已套用參考圖',
      badgeText: '已套用公司原圖',
      title: `${preview.part_name}${preview.title_raw ? ` (${preview.title_raw})` : ''}`,
      subtitle: `規則對應 ${chosen.length}/${preview.matched_count + preview.unmatched_count} 項 · 來源：公司歷史圖庫`,
      url: `/api/v3/reference-drawing/${encodeURIComponent(appliedRefName)}?source=company`,
    });
    if (preview.material_process_ui && analysis?.material_options?.[preview.material_process_ui]) {
      setMaterialProcess(preview.material_process_ui);
    }
    setCompanyApplyModal(null);
    setStatusMessage(
      `已套用力致原圖「${preview.part_name}${preview.title_raw ? ` (${preview.title_raw})` : ''}」的 ${chosen.length} 項特徵與公差規則` +
        (preview.unmatched_count > 0 ? `（另有 ${preview.unmatched_count} 項原圖尺寸可於 3D 自由點面補選）` : ''),
    );
  };

  const handleRender = async () => {
    if (!activeModelId) return;
    if (selectedIds.size === 0) {
      setErrorMessage('請至少勾選 1 個特徵尺寸再生成工程圖');
      return;
    }
    setRendering(true);
    setErrorMessage(null);
    try {
      const selections = allIntents
        .filter((it) => selectedIds.has(it.intent_id))
        .map((it) => {
          const ov = overrides[it.intent_id];
          return {
            intent_id: it.intent_id,
            intent: it.source_layer === 'USER_FACE_PICK' || it.source_layer === 'DEMONSTRATED_RULE' ? it : undefined,
            view: ov?.view || it.preferred_view,
            side: ov?.side || it.default_side,
            fit_function: ov?.fit_function || 'AUTO',
            tolerance_config: ov?.tolerance_config,
            pattern_count: ov?.pattern_count,
          };
        });
      const res = await api.renderDrawing(activeModelId, {
        customer_id: customerId || null,
        material_process: materialProcess,
        drawing_notes: appliedDrawingNotes,
        include_section: includeSection,
        simplified_views: simplifiedViews,
        archive_to_personal: archiveOnRender,
        selections,
      });
      setRenderResult(res);
      setStatusMessage(
        res.archived
          ? `出圖完成（比例 ${res.paper_scale_label}），並已歸檔 ${res.archived.archived_case_count} 筆至個人庫`
          : `出圖完成（比例 ${res.paper_scale_label}）`,
      );
    } catch (e: any) {
      setErrorMessage(`出圖失敗：${e.message}`);
    } finally {
      setRendering(false);
    }
  };

  const openPersonalCases = async () => {
    try {
      const res = await api.listPersonalCases(customerId || null);
      setPersonalCases(res.cases);
      setShowCasesModal(true);
    } catch (e: any) {
      setErrorMessage(e.message);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', width: '100vw', height: '100vh', background: '#0f0f0f' }}>
      {/* Top Engineering Header */}
      <header
        style={{
          height: 44,
          background: '#171717',
          borderBottom: '1px solid #262626',
          padding: '0 14px',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <Box size={16} color="#2563eb" />
          <span style={{ fontWeight: 600, fontSize: 13, color: '#f5f5f5' }}>STEP-to-2D V3 AAG 隔離測試工作台</span>
          <span style={{ fontSize: 11, color: '#a3a3a3', background: '#262626', padding: '2px 7px', borderRadius: 3 }}>
            1:1 mm Native · 零 Bridge · 無排隊直跑
          </span>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, fontSize: 11 }}>
          {statusMessage && <span style={{ color: '#60a5fa' }}>{statusMessage}</span>}
          {errorMessage && (
            <span style={{ color: '#f87171', display: 'flex', alignItems: 'center', gap: 4 }}>
              <AlertTriangle size={13} />
              {errorMessage}
            </span>
          )}
          <button
            type="button"
            onClick={openPersonalCases}
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 5,
              padding: '5px 9px',
              background: '#262626',
              border: '1px solid #404040',
              borderRadius: 4,
              color: '#e5e5e5',
              cursor: 'pointer',
              fontSize: 11,
            }}
          >
            <Database size={13} />
            <span>個人公差案例庫</span>
          </button>
        </div>
      </header>

      {/* Main 3-Pane CAD Workspace */}
      <div style={{ flex: 1, display: 'flex', overflow: 'hidden' }}>
        {/* Left Pane: Models + Material/Customer Context */}
        <aside
          style={{
            width: 264,
            background: '#171717',
            borderRight: '1px solid #262626',
            display: 'flex',
            flexDirection: 'column',
            overflow: 'hidden',
          }}
        >
          <div style={{ padding: 12, borderBottom: '1px solid #262626' }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 8 }}>
              <span style={{ fontSize: 12, fontWeight: 600, color: '#d4d4d4' }}>STEP 模型清單</span>
              <label
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 4,
                  padding: '3px 8px',
                  background: '#262626',
                  border: '1px solid #404040',
                  borderRadius: 3,
                  cursor: 'pointer',
                  fontSize: 11,
                  color: '#e5e5e5',
                }}
              >
                <Upload size={12} />
                <span>上傳</span>
                <input
                  type="file"
                  accept=".stp,.step"
                  style={{ display: 'none' }}
                  onChange={(e) => handleUpload(e.target.files?.[0])}
                />
              </label>
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 4, maxHeight: 205, overflowY: 'auto' }}>
              {models.map((m) => {
                const active = m.model_id === activeModelId;
                return (
                  <button
                    key={m.model_id}
                    type="button"
                    onClick={() => selectModel(m.model_id)}
                    style={{
                      textAlign: 'left',
                      padding: '7px 9px',
                      borderRadius: 4,
                      border: `1px solid ${active ? '#2563eb' : '#262626'}`,
                      background: active ? '#1e3a8a' : '#202020',
                      color: active ? '#ffffff' : '#d4d4d4',
                      cursor: 'pointer',
                      fontSize: 12,
                    }}
                  >
                    <div style={{ fontWeight: 500 }}>{m.name}</div>
                    <div style={{ fontSize: 10, color: active ? '#bfdbfe' : '#737373', marginTop: 2 }}>{m.filename}</div>
                  </button>
                );
              })}
            </div>
          </div>

          {/* Engineering Context: Material/Process + Customer Scope */}
          <div style={{ padding: 12, borderBottom: '1px solid #262626', display: 'flex', flexDirection: 'column', gap: 10 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12, fontWeight: 600, color: '#d4d4d4' }}>
              <Sliders size={13} color="#3b82f6" />
              <span>個人化公差上下文</span>
            </div>

            <div>
              <div style={{ fontSize: 11, color: '#a3a3a3', marginBottom: 4 }}>材質 / 加工製程</div>
              <select
                value={materialProcess}
                onChange={(e) => setMaterialProcess(e.target.value)}
                style={{ width: '100%', padding: '6px 8px', background: '#262626', color: '#f5f5f5', border: '1px solid #404040', borderRadius: 4, fontSize: 12 }}
              >
                {Object.entries(analysis?.material_options || { UNSPECIFIED: { label: '未指定製程' } }).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v.label}
                  </option>
                ))}
              </select>
            </div>

            <div>
              <div style={{ fontSize: 11, color: '#a3a3a3', marginBottom: 4 }}>客戶 / 專案收藏集（最優先排序）</div>
              <select
                value={customerId}
                onChange={(e) => {
                  const nextCid = e.target.value;
                  setCustomerId(nextCid);
                  if (activeModelId) selectModel(activeModelId, nextCid);
                }}
                style={{ width: '100%', padding: '6px 8px', background: '#262626', color: '#f5f5f5', border: '1px solid #404040', borderRadius: 4, fontSize: 12 }}
              >
                <option value="">個人通用（不限客戶）</option>
                {customers.map((c) => (
                  <option key={c.customer_id} value={c.customer_id}>
                    {c.name}
                  </option>
                ))}
              </select>
              <div style={{ display: 'flex', gap: 4, marginTop: 6 }}>
                <input
                  value={newCustomerName}
                  onChange={(e) => setNewCustomerName(e.target.value)}
                  placeholder="新增客戶 / 專案..."
                  style={{ flex: 1, padding: '5px 7px', background: '#111111', color: '#f5f5f5', border: '1px solid #333333', borderRadius: 4, fontSize: 11 }}
                />
                <button
                  type="button"
                  onClick={handleCreateCustomer}
                  style={{ padding: '5px 8px', background: '#262626', color: '#e5e5e5', border: '1px solid #404040', borderRadius: 4, cursor: 'pointer' }}
                  title="新增客戶"
                >
                  <FolderPlus size={13} />
                </button>
              </div>
            </div>

            <div>
              <div style={{ fontSize: 11, color: '#a3a3a3', marginBottom: 4 }}>個人公差顯示格式</div>
              <div style={{ display: 'flex', border: '1px solid #404040', borderRadius: 4, overflow: 'hidden' }}>
                {(
                  [
                    ['LIMITS', '極限值 (+0/-0.006)'],
                    ['ISO_CLASS', 'ISO 代號 (h6)'],
                  ] as const
                ).map(([fmt, lbl]) => (
                  <button
                    key={fmt}
                    type="button"
                    onClick={() => handleChangeDisplayFormat(fmt)}
                    style={{
                      flex: 1,
                      padding: '5px 6px',
                      border: 'none',
                      background: displayFormat === fmt ? '#2563eb' : '#262626',
                      color: displayFormat === fmt ? '#ffffff' : '#a3a3a3',
                      cursor: 'pointer',
                      fontSize: 11,
                    }}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
            </div>

            <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 11, color: '#d4d4d4', cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={includeCompanyCases}
                onChange={(e) => setIncludeCompanyCases(e.target.checked)}
              />
              <span>同時參考公司只讀驗證庫</span>
            </label>
          </div>

          {/* AAG Telemetry Summary */}
          {analysis && (
            <div style={{ padding: 12, fontSize: 11, color: '#a3a3a3', lineHeight: 1.7, overflowY: 'auto' }}>
              <div style={{ fontWeight: 600, color: '#d4d4d4', marginBottom: 4 }}>B-Rep AAG 拓撲摘要</div>
              <div>幾何分類：<span style={{ color: '#60a5fa' }}>{analysis.classification.part_family}</span></div>
              <div>面 / 鄰接邊：{analysis.aag_summary.face_count} Faces / {analysis.aag_summary.edge_count} Edges</div>
              <div>內孔 / 外軸：{analysis.aag_summary.cylinder_breakdown.concave_holes} / {analysis.aag_summary.cylinder_breakdown.convex_shafts}</div>
              <div>外框 (mm)：{analysis.aag_summary.size.map((v) => v.toFixed(1)).join(' × ')}</div>
              <div>提取候選：{analysis.intents.length} 項 (含自由點面 +{pickedIntents.length})</div>
            </div>
          )}
        </aside>

        {/* Center Pane: 3D AAG Viewport OR 2D Drawing Preview */}
        <main style={{ flex: 1, position: 'relative', overflow: 'hidden' }}>
          {loadingModel ? (
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', height: '100%', gap: 8, color: '#a3a3a3' }}>
              <Loader2 size={18} className="spin" />
              <span>正在建立 B-Rep AAG 拓撲圖與 3D 面網格...</span>
            </div>
          ) : renderResult ? (
            <DrawingViewport2D
              result={renderResult}
              compareOptions={compareOptions}
              onBackTo3D={() => setRenderResult(null)}
            />
          ) : (
            <ThreeViewport
              mesh={mesh}
              intents={allIntents}
              selectedIntentIds={selectedIds}
              hoveredIntentId={hoveredIntentId}
              categoryFilter={categoryFilter}
              interactionMode={interactionMode}
              pickedFaceIds={pickedFaceIds}
              livePickedPreview={livePickedPreview}
              onChangeMode={setInteractionMode}
              onChangeCategory={setCategoryFilter}
              onHoverIntent={setHoveredIntentId}
              onToggleIntent={handleToggleIntent}
              onTogglePickFace={handleTogglePickFace}
              onAddPreviewIntent={(it) => handleAddPickedIntents([it])}
              onConfirmMeasureFaces={handleConfirmMeasureFaces}
              onClearPickedFaces={() => { setPickedFaceIds([]); setLivePickedPreview([]); }}
            />
          )}
        </main>

        {/* Right Pane: Annotation & Personalized Tolerance Controller */}
        <aside
          style={{
            width: 392,
            background: '#141414',
            borderLeft: '1px solid #262626',
            display: 'flex',
            flexDirection: 'column',
            overflow: 'hidden',
          }}
        >
          {/* Controller Header */}
          <div
            style={{
              height: 44,
              background: '#171717',
              borderBottom: '1px solid #262626',
              padding: '0 12px',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, fontSize: 13 }}>
              <Layers size={15} color="#2563eb" />
              <span>V3 標註與公差控制台</span>
            </div>
            <span style={{ fontSize: 11, color: '#a3a3a3' }}>已選 {selectedIds.size} / {allIntents.length}</span>
          </div>

          {/* Clone / Trace from Similar Drawings Banner (Multi-Source DB Selector: All / Customer / Personal / Company) */}
          {analysis && analysis.similar_drawings.length > 0 && (() => {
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

            const topSim = filteredSims[0] || allSims[0];
            const buildSimUrl = (item: SimilarDrawing, forceSrc?: 'personal' | 'company') => {
              const srcParam = forceSrc || (item.source_type === 'COMPANY_HISTORICAL' ? 'company' : 'personal');
              const qs = new URLSearchParams();
              if (item.render_id && srcParam !== 'company') qs.set('render_id', item.render_id);
              qs.set('source', srcParam);
              return `/api/v3/reference-drawing/${encodeURIComponent(item.part_name)}?${qs.toString()}`;
            };
            const openSimPreview = (item: SimilarDrawing) => {
              const isCompany = item.source_type === 'COMPANY_HISTORICAL';
              const createdShort = item.created_at ? item.created_at.slice(0, 16).replace('T', ' ') : '';
              const primaryUrl = buildSimUrl(item);
              const altUrl = isCompany ? undefined : buildSimUrl(item, 'company');
              setRefDrawingModal({
                title: `${item.source_label || '相似舊圖'}：${item.part_name}${item.title_raw ? ` (${item.title_raw})` : ''}`,
                subtitle: `相似度 ${Math.round(item.similarity * 100)}% · ${item.customer_name || '個人通用'} · 製程 ${item.material_process} · ${item.selections.length} 項標註${item.drawn_by ? ` · 繪圖 ${item.drawn_by}` : ''}${createdShort ? ` · ${createdShort}` : ''}`,
                url: primaryUrl,
                activeLabel: isCompany ? '力致發行原圖' : '個人 V3 歸檔圖',
                altUrl,
                altLabel: altUrl ? '切換看力致原圖' : undefined,
              });
            };
            const srcBadgeBg = (st?: string) =>
              st === 'CUSTOMER_SNAPSHOT' ? '#1e3a8a' : st === 'PERSONAL_SNAPSHOT' ? '#14532d' : '#374151';
            const srcBadgeColor = (st?: string) =>
              st === 'CUSTOMER_SNAPSHOT' ? '#bfdbfe' : st === 'PERSONAL_SNAPSHOT' ? '#86efac' : '#e5e7eb';

            return (
              <div
                style={{
                  margin: '10px 12px 0',
                  padding: '8px 10px',
                  background: '#172554',
                  border: '1px solid #2563eb',
                  borderRadius: 4,
                  fontSize: 11,
                }}
              >
                {/* 4-Source Database Selector Bar */}
                <div style={{ display: 'flex', alignItems: 'center', gap: 4, marginBottom: 7, flexWrap: 'wrap' }}>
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
                        padding: '2px 6px',
                        fontSize: 10,
                        borderRadius: 3,
                        border: '1px solid #3b82f6',
                        background: similarSourceFilter === key ? '#2563eb' : '#0f172a',
                        color: similarSourceFilter === key ? '#ffffff' : '#93c5fd',
                        cursor: 'pointer',
                        fontWeight: similarSourceFilter === key ? 600 : 400,
                      }}
                    >
                      {lbl}
                    </button>
                  ))}
                </div>

                {filteredSims.length === 0 ? (
                  <div style={{ color: '#93c5fd', fontSize: 10, padding: '2px 0' }}>
                    此資料庫來源目前尚無相似舊圖，可切換「全部」或「公司原圖庫」檢視。
                  </div>
                ) : (
                  <>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                      <div style={{ minWidth: 0 }}>
                        <div style={{ fontWeight: 600, color: '#eff6ff', display: 'flex', alignItems: 'center', gap: 5, flexWrap: 'wrap' }}>
                          <span>相似舊圖（{Math.round(topSim.similarity * 100)}%）</span>
                          <span
                            style={{
                              fontSize: 9,
                              padding: '1px 5px',
                              borderRadius: 2,
                              background: srcBadgeBg(topSim.source_type),
                              color: srcBadgeColor(topSim.source_type),
                            }}
                          >
                            {topSim.source_label || '個人歸檔'}
                          </span>
                        </div>
                        <div style={{ color: '#bfdbfe', marginTop: 2, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {topSim.part_name}
                          {topSim.title_raw ? ` (${topSim.title_raw})` : ''} · {topSim.selections.length} 項標註
                          {topSim.cpk_count ? ` · CPK ${topSim.cpk_count}` : ''}
                        </div>
                      </div>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexShrink: 0 }}>
                        <button
                          type="button"
                          onClick={() => openSimPreview(topSim)}
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 3,
                            padding: '5px 7px',
                            background: '#1e3a8a',
                            color: '#dbeafe',
                            border: '1px solid #3b82f6',
                            borderRadius: 3,
                            cursor: 'pointer',
                            fontSize: 11,
                            whiteSpace: 'nowrap',
                          }}
                          title="檢視此相似舊圖的實際圖面"
                        >
                          <Eye size={12} />
                          <span>{topSim.source_type === 'COMPANY_HISTORICAL' ? '看原圖' : '看舊圖'}</span>
                        </button>
                        {topSim.can_apply_clone !== false && (
                          <button
                            type="button"
                            disabled={loadingCompanyApply}
                            onClick={() => handleApplyClone(topSim)}
                            style={{
                              display: 'flex',
                              alignItems: 'center',
                              gap: 4,
                              padding: '5px 8px',
                              background: '#2563eb',
                              color: '#ffffff',
                              border: 'none',
                              borderRadius: 3,
                              cursor: loadingCompanyApply ? 'wait' : 'pointer',
                              fontSize: 11,
                              fontWeight: 600,
                              whiteSpace: 'nowrap',
                              opacity: loadingCompanyApply ? 0.7 : 1,
                            }}
                          >
                            {loadingCompanyApply ? <Loader2 size={12} className="spin" /> : <Copy size={12} />}
                            <span>{topSim.source_type === 'COMPANY_HISTORICAL' ? '套用原圖規則' : '一鍵套用'}</span>
                          </button>
                        )}
                      </div>
                    </div>

                    {/* Expandable Traceability Details */}
                    <div style={{ marginTop: 6, borderTop: '1px solid #1e40af', paddingTop: 5 }}>
                      <button
                        type="button"
                        onClick={() => setShowSimilarTrace((v) => !v)}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          gap: 4,
                          background: 'none',
                          border: 'none',
                          color: '#93c5fd',
                          cursor: 'pointer',
                          padding: 0,
                          fontSize: 10,
                        }}
                      >
                        {showSimilarTrace ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                        <span>
                          {showSimilarTrace
                            ? '收合溯源明細'
                            : `展開溯源明細（此來源共 ${filteredSims.length} 筆相似舊圖）`}
                        </span>
                      </button>

                      {showSimilarTrace && (
                        <div style={{ marginTop: 6, display: 'flex', flexDirection: 'column', gap: 6, maxHeight: 260, overflowY: 'auto' }}>
                          {filteredSims.map((simItem, sIdx) => {
                            const itemSig = simItem.structural_signature;
                            const itemTime = simItem.created_at ? simItem.created_at.slice(0, 16).replace('T', ' ') : '';
                            return (
                              <div
                                key={simItem.snapshot_id}
                                style={{
                                  background: '#0f172a',
                                  border: '1px solid #1e3a8a',
                                  borderRadius: 3,
                                  padding: '6px 7px',
                                  fontSize: 10,
                                  color: '#cbd5e1',
                                }}
                              >
                                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                                  <span style={{ fontWeight: 600, color: '#f8fafc', display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }}>
                                    <span>
                                      #{sIdx + 1} {simItem.part_name}
                                      {simItem.title_raw ? ` (${simItem.title_raw})` : ''} · {Math.round(simItem.similarity * 100)}%
                                    </span>
                                    <span
                                      style={{
                                        fontSize: 9,
                                        padding: '0 4px',
                                        borderRadius: 2,
                                        background: srcBadgeBg(simItem.source_type),
                                        color: srcBadgeColor(simItem.source_type),
                                      }}
                                    >
                                      {simItem.source_label || '個人歸檔'}
                                    </span>
                                  </span>
                                  <div style={{ display: 'flex', gap: 4, flexShrink: 0 }}>
                                    <button
                                      type="button"
                                      onClick={() => openSimPreview(simItem)}
                                      style={{
                                        display: 'inline-flex',
                                        alignItems: 'center',
                                        gap: 2,
                                        padding: '2px 5px',
                                        background: '#1e293b',
                                        border: '1px solid #334155',
                                        borderRadius: 2,
                                        color: '#93c5fd',
                                        cursor: 'pointer',
                                        fontSize: 10,
                                      }}
                                    >
                                      <Eye size={10} />
                                      <span>{simItem.source_type === 'COMPANY_HISTORICAL' ? '原圖' : '舊圖'}</span>
                                    </button>
                                    {simItem.can_apply_clone !== false && sIdx > 0 && (
                                      <button
                                        type="button"
                                        onClick={() => handleApplyClone(simItem)}
                                        style={{
                                          padding: '2px 5px',
                                          background: '#2563eb',
                                          border: 'none',
                                          borderRadius: 2,
                                          color: '#ffffff',
                                          cursor: 'pointer',
                                          fontSize: 10,
                                        }}
                                      >
                                        套用
                                      </button>
                                    )}
                                  </div>
                                </div>
                                <div style={{ color: '#94a3b8', marginTop: 2 }}>
                                  {simItem.source_type === 'COMPANY_HISTORICAL'
                                    ? `力致原圖 · 製程 ${simItem.material_process}${simItem.drawn_by ? ` · 繪圖 ${simItem.drawn_by}` : ''}${simItem.verified_3d_count ? ` · 3D核實 ${simItem.verified_3d_count}` : ''}`
                                    : `歸檔：${itemTime} · 客戶：${simItem.customer_name || '個人通用'} · 製程：${simItem.material_process}`}
                                </div>
                                {itemSig && (itemSig.sorted_bbox_mm || itemSig.bbox_sorted) && (
                                  <div style={{ color: '#94a3b8', marginTop: 1 }}>
                                    結構比對：族群 {itemSig.part_family || simItem.part_family} · 外框{' '}
                                    {(itemSig.sorted_bbox_mm || itemSig.bbox_sorted)!.map((v) => Number(v).toFixed(1)).join('×')} mm
                                    {typeof itemSig.cyl_shaft_count === 'number'
                                      ? ` · 軸/孔 ${itemSig.cyl_shaft_count}/${itemSig.cyl_hole_count ?? 0}`
                                      : typeof itemSig.cylinder_count === 'number'
                                        ? ` · 圓柱 ${itemSig.cylinder_count}`
                                        : ''}
                                  </div>
                                )}
                                <div style={{ marginTop: 4, display: 'flex', flexWrap: 'wrap', gap: 3 }}>
                                  {simItem.selections.slice(0, 8).map((s, kIdx) => {
                                    const matchedIntent = allIntents.find((x) => x.intent_id === s.intent_id);
                                    const dispName = s.name || matchedIntent?.name || s.intent_id;
                                    return (
                                      <span
                                        key={kIdx}
                                        style={{
                                          padding: '1px 5px',
                                          background: '#1e293b',
                                          border: '1px solid #334155',
                                          borderRadius: 2,
                                          color: '#e2e8f0',
                                          fontSize: 9,
                                        }}
                                      >
                                        {s.is_critical_cpk ? '[CPK] ' : ''}
                                        {dispName}
                                        {s.tolerance_str ? ` (${s.tolerance_str})` : ''}
                                      </span>
                                    );
                                  })}
                                  {simItem.selections.length > 8 && (
                                    <span style={{ color: '#94a3b8', fontSize: 9 }}>
                                      +{simItem.selections.length - 8} 項
                                    </span>
                                  )}
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  </>
                )}
              </div>
            );
          })()}

          {/* Action Buttons & Drawing Options */}
          <div style={{ padding: 12, borderBottom: '1px solid #262626', display: 'flex', flexDirection: 'column', gap: 8 }}>
            <div style={{ display: 'flex', gap: 6 }}>
              <button
                type="button"
                disabled={!activeModelId || loadingTol}
                onClick={() => handleRecommendTolerances()}
                style={{
                  flex: 1,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  gap: 5,
                  padding: '8px 10px',
                  background: '#262626',
                  border: '1px solid #404040',
                  borderRadius: 4,
                  color: '#f5f5f5',
                  cursor: 'pointer',
                  fontSize: 12,
                  fontWeight: 500,
                }}
              >
                <RefreshCw size={13} />
                <span>{loadingTol ? '推薦中...' : '智慧公差推薦'}</span>
              </button>
              <button
                type="button"
                disabled={!activeModelId || rendering || selectedIds.size === 0}
                onClick={handleRender}
                style={{
                  flex: 1.2,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  gap: 5,
                  padding: '8px 10px',
                  background: '#2563eb',
                  border: 'none',
                  borderRadius: 4,
                  color: '#ffffff',
                  cursor: 'pointer',
                  fontSize: 12,
                  fontWeight: 600,
                }}
              >
                <Play size={13} />
                <span>{rendering ? '生成中...' : '生成 V3 工程圖'}</span>
              </button>
            </div>

            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, fontSize: 11, color: '#d4d4d4' }}>
              <label style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
                <input type="checkbox" checked={simplifiedViews} onChange={(e) => setSimplifiedViews(e.target.checked)} />
                <span>旋轉件精簡視圖</span>
              </label>
              <label style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
                <input type="checkbox" checked={includeSection} onChange={(e) => setIncludeSection(e.target.checked)} />
                <span>半剖視圖 (A-A)</span>
              </label>
              <label style={{ display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer', color: '#93c5fd' }}>
                <input type="checkbox" checked={archiveOnRender} onChange={(e) => setArchiveOnRender(e.target.checked)} />
                <Archive size={12} />
                <span>出圖自動歸檔個人庫</span>
              </label>
            </div>

            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6, fontSize: 11, color: '#a3a3a3', borderTop: '1px solid #262626', paddingTop: 6 }}>
              <span>歷史公差資料庫：</span>
              <div style={{ display: 'flex', gap: 4 }}>
                <button
                  type="button"
                  onClick={() => {
                    setCompanySource('v3_historical');
                    if (activeModelId && Object.keys(recommendations).length > 0) {
                      handleRecommendTolerances('v3_historical');
                    }
                  }}
                  style={{
                    padding: '2px 7px',
                    background: companySource === 'v3_historical' ? '#2563eb' : '#262626',
                    border: '1px solid #404040',
                    borderRadius: 3,
                    color: '#ffffff',
                    cursor: 'pointer',
                    fontSize: 10,
                    fontWeight: companySource === 'v3_historical' ? 600 : 400,
                  }}
                >
                  V3 智能新庫
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setCompanySource('legacy');
                    if (activeModelId && Object.keys(recommendations).length > 0) {
                      handleRecommendTolerances('legacy');
                    }
                  }}
                  style={{
                    padding: '2px 7px',
                    background: companySource === 'legacy' ? '#2563eb' : '#262626',
                    border: '1px solid #404040',
                    borderRadius: 3,
                    color: '#ffffff',
                    cursor: 'pointer',
                    fontSize: 10,
                    fontWeight: companySource === 'legacy' ? 600 : 400,
                  }}
                >
                  舊版庫 (A/B)
                </button>
              </div>
            </div>
          </div>

          {/* Scrollable Intent & Tolerance Cards */}
          <div style={{ flex: 1, overflowY: 'auto', padding: 10, display: 'flex', flexDirection: 'column', gap: 6 }}>
            {allIntents.map((it) => {
              const isSel = selectedIds.has(it.intent_id);
              const isHov = hoveredIntentId === it.intent_id;
              const isExp = expandedIds.has(it.intent_id);
              const ov = overrides[it.intent_id] || { view: it.preferred_view, side: it.default_side, fit_function: 'AUTO' };
              const rec = recommendations[it.intent_id];

              return (
                <div
                  key={it.intent_id}
                  onMouseEnter={() => setHoveredIntentId(it.intent_id)}
                  onMouseLeave={() => setHoveredIntentId(null)}
                  style={{
                    background: isHov ? '#222222' : '#1a1a1a',
                    border: `1px solid ${isHov ? '#fbbf24' : isSel ? '#2563eb' : '#262626'}`,
                    borderRadius: 4,
                    padding: '8px 10px',
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                    <label style={{ display: 'flex', alignItems: 'center', gap: 7, cursor: 'pointer', flex: 1 }}>
                      <input type="checkbox" checked={isSel} onChange={() => handleToggleIntent(it.intent_id)} />
                      <div>
                        <div style={{ fontSize: 12, fontWeight: 500, color: '#f5f5f5', display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 5 }}>
                          <span>{it.name}</span>
                          {it.source_layer === 'USER_FACE_PICK' && (
                            <span style={{ fontSize: 10, padding: '1px 5px', background: '#164e63', color: '#67e8f9', borderRadius: 2 }}>
                              自由點面
                            </span>
                          )}
                          {it.source_layer === 'DEMONSTRATED_RULE' && (
                            <>
                              <span
                                title={it.selection_reason?.detail || '示範學習規則'}
                                style={{ fontSize: 10, padding: '1px 5px', background: '#4c1d95', color: '#ddd6fe', borderRadius: 2 }}
                              >
                                示範學習 {Math.round((it.demonstration_similarity || 0.9) * 100)}%
                              </span>
                              {it.demonstration_rule_id && (
                                <button
                                  type="button"
                                  title="刪除此示範學習規則"
                                  onClick={async (e) => {
                                    e.preventDefault();
                                    e.stopPropagation();
                                    try {
                                      await api.deleteDemonstrationRule(it.demonstration_rule_id!);
                                      if (activeModelId) await selectModel(activeModelId);
                                      setStatusMessage(`已刪除示範規則：${it.name}`);
                                    } catch (err: any) {
                                      setErrorMessage(`刪除示範規則失敗：${err.message}`);
                                    }
                                  }}
                                  style={{
                                    display: 'inline-flex',
                                    alignItems: 'center',
                                    padding: '1px 4px',
                                    background: '#262626',
                                    border: '1px solid #404040',
                                    borderRadius: 2,
                                    color: '#f87171',
                                    cursor: 'pointer',
                                    fontSize: 10,
                                  }}
                                >
                                  <Trash2 size={10} />
                                </button>
                              )}
                            </>
                          )}
                          {it.source_layer !== 'DEMONSTRATED_RULE' && it.selection_reason?.auto_selected && (
                            <span
                              title={it.selection_reason.detail}
                              style={{
                                fontSize: 10,
                                padding: '1px 5px',
                                borderRadius: 2,
                                background:
                                  it.selection_reason.source === 'CUSTOMER_HABIT'
                                    ? '#1e3a8a'
                                    : it.selection_reason.source === 'PERSONAL_HABIT'
                                      ? '#14532d'
                                      : '#262626',
                                color:
                                  it.selection_reason.source === 'CUSTOMER_HABIT'
                                    ? '#bfdbfe'
                                    : it.selection_reason.source === 'PERSONAL_HABIT'
                                      ? '#86efac'
                                      : '#d4d4d4',
                                border: '1px solid #404040',
                              }}
                            >
                              {it.selection_reason.badge}
                            </span>
                          )}
                        </div>
                        <div style={{ fontSize: 10, color: '#737373', marginTop: 2 }}>
                          {it.measurement_role} · 視圖 {ov.view} / {ov.side} · {it.face_ids.length} Faces
                          {ov.tolerance_str ? (
                            <strong style={{ color: '#60a5fa', marginLeft: 6 }}>公差 {ov.tolerance_str}</strong>
                          ) : null}
                        </div>
                      </div>
                    </label>
                    <button
                      type="button"
                      onClick={() =>
                        setExpandedIds((prev) => {
                          const n = new Set(prev);
                          if (n.has(it.intent_id)) n.delete(it.intent_id);
                          else n.add(it.intent_id);
                          return n;
                        })
                      }
                      style={{ background: 'none', border: 'none', color: '#a3a3a3', cursor: 'pointer', padding: 2 }}
                    >
                      {isExp ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                    </button>
                  </div>

                  {/* Tolerance Recommendation Result & 1-Click Conflict Switcher */}
                  {rec && (
                    <div
                      style={{
                        marginTop: 6,
                        padding: '6px 8px',
                        background: '#121212',
                        border: `1px solid ${
                          rec.tier_level === 'TIER_1_CONFLICT_RANKED'
                            ? '#ca8a04'
                            : rec.tier_level.startsWith('TIER_1')
                              ? '#16a34a'
                              : '#333333'
                        }`,
                        borderRadius: 3,
                        fontSize: 11,
                      }}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                        <span style={{ color: rec.tier_level === 'TIER_1_CONFLICT_RANKED' ? '#facc15' : '#93c5fd', fontWeight: 600 }}>
                          {rec.tolerance_str || '未註公差'} ({rec.tier_level})
                        </span>
                        {rec.tolerance_config.mode !== 'NONE' && (
                          <button
                            type="button"
                            onClick={() =>
                              setOverrides((prev) => ({
                                ...prev,
                                [it.intent_id]: {
                                  ...(prev[it.intent_id] || ov),
                                  tolerance_config: rec.tolerance_config,
                                  tolerance_str: rec.tolerance_str,
                                },
                              }))
                            }
                            style={{
                              display: 'flex',
                              alignItems: 'center',
                              gap: 3,
                              padding: '2px 6px',
                              background: '#262626',
                              border: '1px solid #404040',
                              borderRadius: 3,
                              color: '#e5e5e5',
                              cursor: 'pointer',
                              fontSize: 10,
                            }}
                          >
                            <Check size={11} />
                            <span>套用</span>
                          </button>
                        )}
                      </div>
                      <div style={{ color: '#a3a3a3', marginTop: 3 }}>{rec.reasoning}</div>

                      {/* 1-Click Switchable Conflict Alternatives */}
                      {rec.alternatives.length > 1 && (
                        <div style={{ marginTop: 5, display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                          {rec.alternatives.map((alt, aIdx) => (
                            <button
                              key={aIdx}
                              type="button"
                              onClick={() =>
                                setOverrides((prev) => ({
                                  ...prev,
                                  [it.intent_id]: {
                                    ...(prev[it.intent_id] || ov),
                                    tolerance_config: alt.tolerance_config,
                                    tolerance_str: alt.tolerance_str,
                                  },
                                }))
                              }
                              style={{
                                padding: '3px 6px',
                                background: ov.tolerance_str === alt.tolerance_str ? '#2563eb' : '#262626',
                                color: '#ffffff',
                                border: '1px solid #404040',
                                borderRadius: 3,
                                cursor: 'pointer',
                                fontSize: 10,
                              }}
                            >
                              {alt.tolerance_str} · {alt.customer_name} ({alt.adopted_count}次)
                            </button>
                          ))}
                        </div>
                      )}

                      {/* Top 3 Historical Reference Cards with V3 Evidence Badges & 1-Click Original Drawing Preview */}
                      {rec.reference_cases.length > 0 && (
                        <div style={{ marginTop: 6, borderTop: '1px solid #262626', paddingTop: 5, display: 'flex', flexDirection: 'column', gap: 4 }}>
                          <div style={{ fontSize: 10, color: '#737373' }}>查找到的歷史參考圖面（點「原圖」檢視）：</div>
                          {rec.reference_cases.map((ref, rIdx) => {
                            const dref = ref.drawing_ref || ref.part_name;
                            const refUrl = `/api/v3/reference-drawing/${encodeURIComponent(dref)}${ref.render_id ? `?render_id=${encodeURIComponent(ref.render_id)}` : ''}`;
                            const evSummary = ref.evidence && ref.evidence.length > 0 ? ref.evidence.slice(0, 3).join(' · ') : '';
                            return (
                              <div
                                key={rIdx}
                                title={evSummary || ref.customer_name}
                                style={{
                                  fontSize: 10,
                                  color: '#a3a3a3',
                                  display: 'flex',
                                  flexDirection: 'column',
                                  gap: 2,
                                  background: '#171717',
                                  border: '1px solid #262626',
                                  padding: '4px 6px',
                                  borderRadius: 3,
                                }}
                              >
                                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                                  <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                    <span
                                      style={{
                                        color: ref.is_similar_drawing_match
                                          ? '#10b981'
                                          : ref.is_cross_family
                                            ? '#f59e0b'
                                            : ref.evidence_tier === 'VERIFIED_3D_AAG'
                                              ? '#22c55e'
                                              : '#93c5fd',
                                        fontWeight: 600,
                                      }}
                                    >
                                      {ref.customer_name}
                                    </span>
                                    {ref.is_critical_cpk && (
                                      <span style={{ marginLeft: 4, padding: '0 3px', background: '#1e3a8a', color: '#bfdbfe', borderRadius: 2, fontSize: 9 }}>
                                        CPK{ref.cpk_marker ? `(${ref.cpk_marker})` : ''}
                                      </span>
                                    )}
                                    {' · '}
                                    <strong style={{ color: '#e5e5e5' }}>{ref.part_name}</strong> ({ref.nominal_value.toFixed(2)} {'->'}{' '}
                                    <span style={{ color: '#60a5fa' }}>{ref.tolerance_str}</span>)
                                  </span>
                                  <button
                                    type="button"
                                    onClick={() =>
                                      setRefDrawingModal({
                                        title: `歷史參考圖面：${ref.part_name}`,
                                        subtitle: `${ref.customer_name} · 參考尺寸 ${ref.nominal_value.toFixed(2)} mm · 公差 ${ref.tolerance_str} · 相似度 ${Math.round(ref.score * 100)}%${evSummary ? ` · ${evSummary}` : ''}`,
                                        url: refUrl,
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
                                      color: '#93c5fd',
                                      cursor: 'pointer',
                                      fontSize: 10,
                                      whiteSpace: 'nowrap',
                                    }}
                                  >
                                    <Eye size={11} />
                                    <span>原圖</span>
                                  </button>
                                </div>
                                {evSummary && (
                                  <div style={{ fontSize: 9, color: '#737373', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                    判定依據：{evSummary}
                                  </div>
                                )}
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  )}

                  {/* Expanded Advanced Tuning (View / Side / Fit Function) */}
                  {isExp && (
                    <div style={{ marginTop: 8, paddingTop: 8, borderTop: '1px solid #262626', display: 'flex', flexDirection: 'column', gap: 6 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                        <span style={{ fontSize: 11, color: '#a3a3a3', width: 44 }}>視圖</span>
                        <div style={{ display: 'flex', gap: 4 }}>
                          {VIEW_BUTTONS.map((vb) => {
                            const supported = !it.supported_views || it.supported_views.includes(vb.id);
                            return (
                              <button
                                key={vb.id}
                                type="button"
                                disabled={!supported}
                                onClick={() =>
                                  setOverrides((prev) => ({
                                    ...prev,
                                    [it.intent_id]: { ...(prev[it.intent_id] || ov), view: vb.id },
                                  }))
                                }
                                style={{
                                  padding: '3px 8px',
                                  fontSize: 11,
                                  borderRadius: 3,
                                  border: `1px solid ${ov.view === vb.id ? '#2563eb' : '#404040'}`,
                                  background: ov.view === vb.id ? '#2563eb' : '#262626',
                                  color: '#ffffff',
                                  opacity: supported ? 1 : 0.35,
                                  cursor: supported ? 'pointer' : 'not-allowed',
                                }}
                              >
                                {vb.label}
                              </button>
                            );
                          })}
                        </div>
                      </div>

                      <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                        <span style={{ fontSize: 11, color: '#a3a3a3', width: 44 }}>方向</span>
                        <div style={{ display: 'flex', gap: 4 }}>
                          {SIDE_BUTTONS.map((sd) => (
                            <button
                              key={sd}
                              type="button"
                              onClick={() =>
                                setOverrides((prev) => ({
                                  ...prev,
                                  [it.intent_id]: { ...(prev[it.intent_id] || ov), side: sd },
                                }))
                              }
                              style={{
                                padding: '3px 7px',
                                fontSize: 10,
                                borderRadius: 3,
                                border: `1px solid ${ov.side === sd ? '#2563eb' : '#404040'}`,
                                background: ov.side === sd ? '#2563eb' : '#262626',
                                color: '#ffffff',
                                cursor: 'pointer',
                              }}
                            >
                              {sd}
                            </button>
                          ))}
                        </div>
                      </div>

                      <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                        <span style={{ fontSize: 11, color: '#a3a3a3', width: 44 }}>配合</span>
                        <select
                          value={ov.fit_function}
                          onChange={(e) =>
                            setOverrides((prev) => ({
                              ...prev,
                              [it.intent_id]: { ...(prev[it.intent_id] || ov), fit_function: e.target.value },
                            }))
                          }
                          style={{ flex: 1, padding: '4px 6px', background: '#262626', color: '#f5f5f5', border: '1px solid #404040', borderRadius: 3, fontSize: 11 }}
                        >
                          {Object.entries(analysis?.fit_options || { AUTO: '自動推斷' }).map(([k, v]) => (
                            <option key={k} value={k}>
                              {v}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </aside>
      </div>

      {/* Historical Reference Drawing Modal */}
      {refDrawingModal && (
        <div
          onClick={() => setRefDrawingModal(null)}
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(0,0,0,0.75)',
            zIndex: 60,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: 20,
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{
              width: '88vw',
              height: '86vh',
              background: '#171717',
              border: '1px solid #404040',
              borderRadius: 6,
              display: 'flex',
              flexDirection: 'column',
              overflow: 'hidden',
            }}
          >
            <div
              style={{
                padding: '10px 16px',
                borderBottom: '1px solid #262626',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 12,
              }}
            >
              <div>
                <div style={{ fontWeight: 600, fontSize: 13, color: '#f5f5f5' }}>{refDrawingModal.title}</div>
                <div style={{ fontSize: 11, color: '#93c5fd', marginTop: 2 }}>{refDrawingModal.subtitle}</div>
              </div>
              <div style={{ display: 'flex', gap: 8 }}>
                <a
                  href={refDrawingModal.url}
                  target="_blank"
                  rel="noreferrer"
                  style={{
                    padding: '5px 10px',
                    background: '#2563eb',
                    color: '#ffffff',
                    borderRadius: 4,
                    textDecoration: 'none',
                    fontSize: 11,
                  }}
                >
                  新分頁開啟
                </a>
                {refDrawingModal.altUrl && (
                  <button
                    type="button"
                    onClick={() =>
                      setRefDrawingModal((prev) =>
                        prev && prev.altUrl
                          ? {
                              ...prev,
                              url: prev.altUrl,
                              altUrl: prev.url,
                              activeLabel: prev.altLabel === '切換看力致原圖' ? '力致發行原圖' : '個人 V3 歸檔圖',
                              altLabel: prev.altLabel === '切換看力致原圖' ? '切換看個人 V3 歸檔圖' : '切換看力致原圖',
                            }
                          : prev,
                      )
                    }
                    style={{
                      padding: '4px 10px',
                      background: '#1e3a8a',
                      border: '1px solid #3b82f6',
                      borderRadius: 4,
                      color: '#dbeafe',
                      cursor: 'pointer',
                      fontSize: 11,
                    }}
                  >
                    {refDrawingModal.altLabel}
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setRefDrawingModal(null)}
                  style={{
                    padding: '5px 10px',
                    background: '#262626',
                    border: '1px solid #404040',
                    borderRadius: 4,
                    color: '#e5e5e5',
                    cursor: 'pointer',
                    fontSize: 11,
                  }}
                >
                  關閉
                </button>
              </div>
            </div>
            <div style={{ flex: 1, overflow: 'auto', display: 'flex', alignItems: 'center', justifyContent: 'center', background: '#111111', padding: 12 }}>
              <img
                src={refDrawingModal.url}
                alt={refDrawingModal.title}
                style={{ maxWidth: '100%', maxHeight: '100%', objectFit: 'contain', background: '#0f0f0f' }}
              />
            </div>
          </div>
        </div>
      )}

      {/* Company Official Drawing 1-Click Apply Preview & Confirm Modal */}
      {companyApplyModal && (
        <div
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(0,0,0,0.70)',
            zIndex: 55,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
          }}
        >
          <div
            style={{
              width: 760,
              maxWidth: '94vw',
              maxHeight: '84vh',
              background: '#171717',
              border: '1px solid #404040',
              borderRadius: 6,
              display: 'flex',
              flexDirection: 'column',
              color: '#e5e5e5',
            }}
          >
            {/* Header */}
            <div
              style={{
                padding: '12px 16px',
                borderBottom: '1px solid #262626',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 12,
              }}
            >
              <div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, fontSize: 13 }}>
                  <Copy size={15} color="#2563eb" />
                  <span>
                    套用力致發行原圖規則：{companyApplyModal.preview.part_name}
                    {companyApplyModal.preview.title_raw ? ` (${companyApplyModal.preview.title_raw})` : ''}
                  </span>
                </div>
                <div style={{ fontSize: 11, color: '#a3a3a3', marginTop: 3 }}>
                  已自動對應 {companyApplyModal.preview.matched_count} 項 3D 驗證特徵
                  {companyApplyModal.preview.unmatched_count > 0
                    ? ` · 另有 ${companyApplyModal.preview.unmatched_count} 項原圖尺寸未對應`
                    : ' · 全部原圖標註已對應完成'}
                  {companyApplyModal.preview.material_process !== 'UNKNOWN'
                    ? ` · 原圖製程 ${companyApplyModal.preview.material_process}`
                    : ''}
                  {companyApplyModal.preview.drawn_by ? ` · 原繪圖 ${companyApplyModal.preview.drawn_by}` : ''}
                </div>
                {companyApplyModal.preview.process_callouts && companyApplyModal.preview.process_callouts.length > 0 && (
                  <div style={{ fontSize: 10, color: '#93c5fd', marginTop: 3 }}>
                    原圖工藝註記：{companyApplyModal.preview.process_callouts.join(' · ')}
                  </div>
                )}
              </div>
              <button
                type="button"
                onClick={() => setCompanyApplyModal(null)}
                style={{
                  padding: '4px 10px',
                  background: '#262626',
                  border: '1px solid #404040',
                  borderRadius: 4,
                  color: '#e5e5e5',
                  cursor: 'pointer',
                  fontSize: 11,
                }}
              >
                取消
              </button>
            </div>

            {/* Mode bar */}
            <div
              style={{
                padding: '8px 16px',
                borderBottom: '1px solid #262626',
                background: '#141414',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                fontSize: 11,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <span style={{ color: '#a3a3a3' }}>套用模式：</span>
                {(
                  [
                    ['replace', '取代目前勾選'],
                    ['merge', '附加至目前勾選'],
                  ] as const
                ).map(([mVal, mLbl]) => (
                  <button
                    key={mVal}
                    type="button"
                    onClick={() => setCompanyApplyModal((prev) => (prev ? { ...prev, mode: mVal } : null))}
                    style={{
                      padding: '3px 8px',
                      borderRadius: 3,
                      border: '1px solid #404040',
                      background: companyApplyModal.mode === mVal ? '#2563eb' : '#262626',
                      color: companyApplyModal.mode === mVal ? '#ffffff' : '#d4d4d4',
                      cursor: 'pointer',
                      fontSize: 11,
                    }}
                  >
                    {mLbl}
                  </button>
                ))}
              </div>
              <div style={{ display: 'flex', gap: 6 }}>
                <button
                  type="button"
                  onClick={() =>
                    setCompanyApplyModal((prev) =>
                      prev
                        ? { ...prev, checkedIntentIds: new Set(prev.preview.matched_items.map((x) => x.intent_id)) }
                        : null,
                    )
                  }
                  style={{
                    padding: '2px 7px',
                    background: '#262626',
                    border: '1px solid #404040',
                    borderRadius: 3,
                    color: '#d4d4d4',
                    cursor: 'pointer',
                    fontSize: 10,
                  }}
                >
                  全選
                </button>
                <button
                  type="button"
                  onClick={() =>
                    setCompanyApplyModal((prev) => (prev ? { ...prev, checkedIntentIds: new Set() } : null))
                  }
                  style={{
                    padding: '2px 7px',
                    background: '#262626',
                    border: '1px solid #404040',
                    borderRadius: 3,
                    color: '#d4d4d4',
                    cursor: 'pointer',
                    fontSize: 10,
                  }}
                >
                  全不選
                </button>
              </div>
            </div>

            {/* Body */}
            <div style={{ flex: 1, overflowY: 'auto', padding: 12 }}>
              {companyApplyModal.preview.matched_items.length === 0 ? (
                <div style={{ padding: 20, textAlign: 'center', color: '#a3a3a3', fontSize: 12 }}>
                  此公司原圖沒有可安全自動對應至本 3D 模型的驗證特徵（請參考下方未對應明細，或透過 3D 自由點面補選）。
                </div>
              ) : (
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 11 }}>
                  <thead>
                    <tr style={{ borderBottom: '1px solid #262626', color: '#a3a3a3', textAlign: 'left' }}>
                      <th style={{ padding: 6, width: 28 }}>選</th>
                      <th style={{ padding: 6 }}>對應層級</th>
                      <th style={{ padding: 6 }}>力致原圖特徵</th>
                      <th style={{ padding: 6 }}>本 3D 模型特徵</th>
                      <th style={{ padding: 6 }}>套用公差</th>
                    </tr>
                  </thead>
                  <tbody>
                    {companyApplyModal.preview.matched_items.map((m) => {
                      const isChecked = companyApplyModal.checkedIntentIds.has(m.intent_id);
                      const tierBg =
                        m.match_tier === 'TIER_A_EXACT'
                          ? '#14532d'
                          : m.match_tier === 'TIER_B_NOMINAL'
                            ? '#1e3a8a'
                            : '#3f3f46';
                      const tierColor =
                        m.match_tier === 'TIER_A_EXACT'
                          ? '#86efac'
                          : m.match_tier === 'TIER_B_NOMINAL'
                            ? '#bfdbfe'
                            : '#e4e4e7';
                      return (
                        <tr key={m.intent_id} style={{ borderBottom: '1px solid #202020' }}>
                          <td style={{ padding: 6 }}>
                            <input
                              type="checkbox"
                              checked={isChecked}
                              onChange={() =>
                                setCompanyApplyModal((prev) => {
                                  if (!prev) return null;
                                  const next = new Set(prev.checkedIntentIds);
                                  if (next.has(m.intent_id)) next.delete(m.intent_id);
                                  else next.add(m.intent_id);
                                  return { ...prev, checkedIntentIds: next };
                                })
                              }
                            />
                          </td>
                          <td style={{ padding: 6 }}>
                            <span
                              style={{
                                display: 'inline-block',
                                padding: '1px 6px',
                                borderRadius: 2,
                                background: tierBg,
                                color: tierColor,
                                fontSize: 10,
                                fontWeight: 600,
                              }}
                            >
                              {m.match_label}
                            </span>
                            {m.is_critical_cpk && (
                              <span
                                style={{
                                  marginLeft: 4,
                                  padding: '1px 4px',
                                  borderRadius: 2,
                                  background: '#1e3a8a',
                                  color: '#bfdbfe',
                                  fontSize: 9,
                                }}
                              >
                                CPK
                              </span>
                            )}
                          </td>
                          <td style={{ padding: 6, color: '#d4d4d4' }}>
                            {m.source_role} {m.source_prefix}
                            {m.source_nominal.toFixed(2)}
                          </td>
                          <td style={{ padding: 6, color: '#f5f5f5', fontWeight: 500 }}>
                            {m.intent_name}
                          </td>
                          <td style={{ padding: 6, color: '#60a5fa', fontWeight: 600 }}>
                            {m.tolerance_str || '未註公差'}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}

              {/* Collapsible Unmatched Cases */}
              {companyApplyModal.preview.unmatched_cases.length > 0 && (
                <div style={{ marginTop: 12, borderTop: '1px solid #262626', paddingTop: 8 }}>
                  <button
                    type="button"
                    onClick={() =>
                      setCompanyApplyModal((prev) =>
                        prev ? { ...prev, showUnmatched: !prev.showUnmatched } : null,
                      )
                    }
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 4,
                      background: 'none',
                      border: 'none',
                      color: '#a3a3a3',
                      cursor: 'pointer',
                      padding: 0,
                      fontSize: 11,
                    }}
                  >
                    {companyApplyModal.showUnmatched ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                    <span>
                      原圖有標但本 3D 模型未自動對應（{companyApplyModal.preview.unmatched_cases.length} 項，必要時可用 3D 自由點面補選）
                    </span>
                  </button>
                  {companyApplyModal.showUnmatched && (
                    <div style={{ marginTop: 6, display: 'flex', flexWrap: 'wrap', gap: 5 }}>
                      {companyApplyModal.preview.unmatched_cases.map((u) => (
                        <span
                          key={u.source_case_id}
                          style={{
                            padding: '2px 7px',
                            background: '#262626',
                            border: '1px solid #333333',
                            borderRadius: 3,
                            fontSize: 10,
                            color: '#a3a3a3',
                          }}
                        >
                          {u.source_role} {u.source_prefix}
                          {u.source_nominal.toFixed(2)} {u.tolerance_str}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>

            {/* Footer */}
            <div
              style={{
                padding: '10px 16px',
                borderTop: '1px solid #262626',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'flex-end',
                gap: 8,
              }}
            >
              <button
                type="button"
                onClick={() => setCompanyApplyModal(null)}
                style={{
                  padding: '6px 12px',
                  background: '#262626',
                  border: '1px solid #404040',
                  borderRadius: 4,
                  color: '#e5e5e5',
                  cursor: 'pointer',
                  fontSize: 11,
                }}
              >
                取消
              </button>
              <button
                type="button"
                disabled={companyApplyModal.checkedIntentIds.size === 0}
                onClick={handleConfirmApplyCompanyDrawing}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 5,
                  padding: '6px 14px',
                  background: companyApplyModal.checkedIntentIds.size > 0 ? '#2563eb' : '#262626',
                  border: 'none',
                  borderRadius: 4,
                  color: '#ffffff',
                  cursor: companyApplyModal.checkedIntentIds.size > 0 ? 'pointer' : 'not-allowed',
                  fontSize: 11,
                  fontWeight: 600,
                }}
              >
                <Check size={13} />
                <span>確認套用（{companyApplyModal.checkedIntentIds.size} 項特徵與公差）</span>
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Personal GOLD Case Library Modal */}
      {showCasesModal && (
        <div
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(0,0,0,0.65)',
            zIndex: 50,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
          }}
        >
          <div style={{ width: 720, maxHeight: '80vh', background: '#171717', border: '1px solid #404040', borderRadius: 6, display: 'flex', flexDirection: 'column' }}>
            <div style={{ padding: '12px 16px', borderBottom: '1px solid #262626', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
                <FileCode2 size={15} color="#2563eb" />
                <span>個人已歸檔 GOLD 公差案例庫（共 {personalCases.length} 筆）</span>
              </div>
              <button
                type="button"
                onClick={() => setShowCasesModal(false)}
                style={{ padding: '4px 10px', background: '#262626', border: '1px solid #404040', borderRadius: 4, color: '#e5e5e5', cursor: 'pointer' }}
              >
                關閉
              </button>
            </div>
            <div style={{ flex: 1, overflowY: 'auto', padding: 12 }}>
              {personalCases.length === 0 ? (
                <div style={{ padding: 24, textAlign: 'center', color: '#737373' }}>
                  尚無個人案例。勾選「出圖自動歸檔個人庫」並生成工程圖後，採用過的公差就會自動累積在這裡。
                </div>
              ) : (
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 11 }}>
                  <thead>
                    <tr style={{ borderBottom: '1px solid #262626', color: '#a3a3a3', textAlign: 'left' }}>
                      <th style={{ padding: 6 }}>零件</th>
                      <th style={{ padding: 6 }}>製程</th>
                      <th style={{ padding: 6 }}>特徵角色</th>
                      <th style={{ padding: 6 }}>名義值</th>
                      <th style={{ padding: 6 }}>採用次數</th>
                      <th style={{ padding: 6 }}>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {personalCases.map((c) => (
                      <tr key={c.case_id} style={{ borderBottom: '1px solid #202020' }}>
                        <td style={{ padding: 6, color: '#f5f5f5' }}>{c.part_name}</td>
                        <td style={{ padding: 6 }}>{c.material_process}</td>
                        <td style={{ padding: 6 }}>{c.measurement_role}</td>
                        <td style={{ padding: 6 }}>{c.nominal_value.toFixed(2)}</td>
                        <td style={{ padding: 6, color: '#60a5fa' }}>{c.adopted_count}</td>
                        <td style={{ padding: 6 }}>
                          <button
                            type="button"
                            onClick={async () => {
                              await api.deletePersonalCase(c.case_id);
                              setPersonalCases((prev) => prev.filter((x) => x.case_id !== c.case_id));
                            }}
                            style={{ background: 'none', border: 'none', color: '#f87171', cursor: 'pointer' }}
                            title="刪除"
                          >
                            <Trash2 size={13} />
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
