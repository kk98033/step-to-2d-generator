import axios from 'axios';

export type EngineId = 'v3_aag' | 'experimental_v026' | 'legacy_smart';

export interface V3EngineInfo {
  id: EngineId;
  name: string;
  version: string;
  status: 'ACTIVE' | 'ARCHIVED';
  archived: boolean;
  is_default: boolean;
  admin_only: boolean;
  description: string;
}

export interface V3EnginesResponse {
  default_engine: EngineId;
  is_admin: boolean;
  engines: V3EngineInfo[];
}

export interface V3StatsResponse {
  engine_id: string;
  engine_version: string;
  historical_db: {
    available?: boolean;
    total_drawings?: number;
    core_drawings?: number;
    total_cases?: number;
    eligible_cases?: number;
    quarantined_drawings?: number;
  };
  personal_learning: {
    profile_id: string;
    display_name: string;
    personal_cases_count: number;
    customers_count: number;
    demonstration_rules_count: number;
  };
}

export interface V3FaceRange {
  face_id: string;
  surface_type: string;
  is_concave: boolean | null;
  radius: number | null;
  center: [number, number, number];
  start_tri: number;
  tri_count: number;
}

export interface V3FaceIndexedMesh {
  center: [number, number, number];
  size: [number, number, number];
  diagonal: number;
  triangle_count: number;
  positions: number[];
  normals: number[];
  face_ranges: V3FaceRange[];
}

export interface V3ToleranceConfig {
  mode: string;
  fit_class?: string;
  upper_dev?: number;
  lower_dev?: number;
  dev?: number;
  is_hole?: boolean;
}

export interface V3DimensionIntent {
  intent_id: string;
  rule_id: string;
  name: string;
  category: string;
  source_layer: string;
  feature_family: string;
  measurement_role: string;
  dim_type: string;
  nominal_value: number;
  unit: string;
  default_prefix: string;
  label: string;
  face_ids: string[];
  preferred_view: string;
  supported_views: string[];
  default_side: string;
  display_geometry: Record<string, unknown>;
  priority: number;
  default_selected?: boolean;
  demonstration_rule_id?: string;
  demonstration_similarity?: number;
  demonstration_source_part?: string;
  inherited_tolerance_config?: V3ToleranceConfig;
  inherited_fit_function?: string;
  habit?: {
    selected_count: number;
    shown_count: number;
    selection_rate: number;
    customer_selected_count?: number;
    customer_shown_count?: number;
    auto_precheck: boolean;
    preferred_view?: string;
    preferred_side?: string;
  } | null;
  selection_reason?: {
    auto_selected: boolean;
    score: number;
    source: string;
    badge: string;
    detail: string;
    historical_presence_rate?: number | null;
  } | null;
  verification: {
    status: string;
    checks: Array<{ name: string; passed: boolean }>;
  };
}

export interface V3SimilarDrawing {
  snapshot_id: string;
  source_type?: 'CUSTOMER_SNAPSHOT' | 'PERSONAL_SNAPSHOT' | 'COMPANY_HISTORICAL';
  source_label?: string;
  can_apply_clone?: boolean;
  part_name: string;
  drawing_file?: string;
  title_raw?: string;
  part_family: string;
  customer_id: string | null;
  customer_name?: string;
  material_process: string;
  material_raw?: string;
  drawn_by?: string;
  render_id?: string;
  cpk_count?: number;
  verified_3d_count?: number;
  similarity: number;
  selections: Array<{
    intent_id: string;
    name?: string;
    measurement_role?: string;
    nominal_value?: number;
    tolerance_str?: string;
    is_critical_cpk?: boolean;
    evidence_tier?: string;
    view?: string;
    side?: string;
    fit_function?: string;
    tolerance_config?: V3ToleranceConfig;
  }>;
  created_at: string;
}

export interface V3AnalysisResponse {
  engine_id: string;
  model_id: string;
  part_id: string;
  engine_version?: string;
  aag_summary: {
    solid_count: number;
    face_count: number;
    edge_count: number;
    size: [number, number, number];
    cylinder_breakdown: { concave_holes: number; convex_shafts: number };
    edge_concavity: Record<string, number>;
  };
  classification: {
    part_family: string;
    is_rotationally_symmetric: boolean;
    reason: string;
  };
  intents: V3DimensionIntent[];
  similar_drawings: V3SimilarDrawing[];
  material_options: Record<string, { label: string; general_linear_tol?: number }>;
  fit_options: Record<string, string>;
}

export interface V3ToleranceAlternative {
  tolerance_config: V3ToleranceConfig;
  tolerance_str: string;
  top_score: number;
  source: string;
  customer_name: string;
  part_name: string;
  drawing_ref?: string;
  render_id?: string;
  adopted_count: number;
  case_ids: string[];
}

export interface V3ToleranceRecommendation {
  intent_id: string;
  recommended_mode: string;
  tolerance_config: V3ToleranceConfig;
  tolerance_str: string;
  tier_level: string;
  decision_status: string;
  confidence: number;
  reasoning: string;
  alternatives: V3ToleranceAlternative[];
  reference_cases: Array<{
    source: string;
    part_name: string;
    drawing_ref?: string;
    render_id?: string;
    customer_name: string;
    evidence_tier?: string;
    feature_role?: string;
    part_family?: string;
    is_cross_family?: boolean;
    is_similar_drawing_match?: boolean;
    similar_drawing_score?: number;
    is_critical_cpk?: boolean;
    cpk_marker?: string;
    evidence?: string[];
    nominal_value: number;
    tolerance_str: string;
    score: number;
    adopted_count: number;
  }>;
}

export interface V3RecommendResponse {
  recommendations: Record<string, V3ToleranceRecommendation>;
  summary?: {
    total?: number;
    with_explicit_tolerance?: number;
    tier_counts?: Record<string, number>;
  };
}

export interface V3CompanyMatchedItem {
  intent_id: string;
  intent_name: string;
  measurement_role?: string;
  dim_type?: string;
  model_nominal: number;
  source_nominal?: number;
  source_prefix?: string;
  match_tier?: number;
  match_label?: string;
  preferred_view?: string;
  default_side?: string;
  has_explicit_tol?: boolean;
  is_reference?: boolean;
  is_critical_cpk?: boolean;
  cpk_marker?: string;
  evidence_tier?: string;
  tolerance_config?: V3ToleranceConfig;
  tolerance_str?: string;
}

export interface V3ApplyCompanyDrawingResponse {
  drawing_file: string;
  part_name: string;
  title_raw?: string;
  part_family?: string;
  material_process?: string;
  material_raw?: string;
  material_process_ui?: string;
  drawn_by?: string;
  process_callouts?: string[];
  matched_count: number;
  unmatched_count: number;
  matched_items: V3CompanyMatchedItem[];
  unmatched_cases?: Array<{
    source_case_id?: string;
    source_role?: string;
    dimension_category?: string;
    source_nominal?: number;
    source_prefix?: string;
    has_explicit_tol?: boolean;
    is_reference?: boolean;
    tolerance_str?: string;
    is_critical_cpk?: boolean;
    reason?: string;
  }>;
}

export interface V3RenderResult {
  success: boolean;
  engine_id: string;
  render_id: string;
  model_id: string;
  part_id: string;
  part_name: string;
  files: {
    dxf?: string;
    svg?: string;
    pdf?: string;
    png?: string;
  };
  views: string[];
  paper_scale: number;
  paper_scale_label?: string;
  layout_strategy?: string;
  archived?: {
    snapshot_id: string;
    archived_case_count: number;
    saved_demonstration_rules?: number;
  } | null;
  archived_snapshot_id?: string | null;
  audit: {
    passed: boolean;
    units_mm: boolean;
    dimension_count: number;
    audit_error_count: number;
    audit_fix_count: number;
    text_collision_pairs: string[][];
    leader_text_intersection_count: number;
    dimensions_inside_body_count: number;
    is_standard_scale: boolean;
    centerline_count: number;
    dashed_hidden_linetype: boolean;
    circle_arc_entity_count: number;
  };
}

export interface V3CustomerItem {
  customer_id: string;
  name: string;
  notes: string;
}

export interface V3PersonalCaseItem {
  case_id: string;
  customer_id: string | null;
  part_name: string;
  part_family: string;
  material_process: string;
  fit_function: string;
  measurement_role: string;
  dim_type: string;
  nominal_value: number;
  adopted_count: number;
  tolerance_config: V3ToleranceConfig;
  last_used_at: string;
}

export function formatV3Tolerance(cfg?: V3ToleranceConfig | null): string {
  if (!cfg || !cfg.mode || cfg.mode === 'NONE') return '一般公差';
  if (cfg.mode === 'REFERENCE') return '參考尺寸 ( )';
  if (cfg.mode === 'ISO_FIT') {
    const fc = cfg.fit_class || '';
    if (typeof cfg.upper_dev === 'number' && typeof cfg.lower_dev === 'number') {
      const up = `${cfg.upper_dev >= 0 ? '+' : ''}${cfg.upper_dev.toFixed(3)}`;
      const lo = `${cfg.lower_dev >= 0 ? '+' : ''}${cfg.lower_dev.toFixed(3)}`;
      return `${fc} (${up}/${lo})`;
    }
    return fc || 'ISO_FIT';
  }
  if (cfg.mode === 'SYMMETRIC') {
    const d = typeof cfg.dev === 'number' ? cfg.dev : Math.abs(cfg.upper_dev ?? 0);
    return `±${d.toFixed(d < 0.01 ? 3 : 2)}`;
  }
  if (cfg.mode === 'BILATERAL' || cfg.mode === 'UNILATERAL') {
    const u = typeof cfg.upper_dev === 'number' ? cfg.upper_dev : 0;
    const l = typeof cfg.lower_dev === 'number' ? cfg.lower_dev : 0;
    const fmt = (v: number) => `${v > 0 ? '+' : ''}${v.toFixed(Math.abs(v) > 0 && Math.abs(v) < 0.01 ? 3 : 2)}`;
    return `${fmt(u)} / ${fmt(l)}`;
  }
  return cfg.mode;
}

export function getV3ReferenceDrawingUrl(
  drawingRef: string,
  options?: { source?: 'auto' | 'personal' | 'company'; renderId?: string },
): string {
  const qs = new URLSearchParams();
  if (options?.source) qs.set('source', options.source);
  if (options?.renderId) qs.set('render_id', options.renderId);
  const query = qs.toString();
  return `/api/v3/reference-drawing/${encodeURIComponent(drawingRef)}${query ? `?${query}` : ''}`;
}

export async function getV3Engines(): Promise<V3EnginesResponse> {
  const res = await axios.get<V3EnginesResponse>('/api/v3/engines');
  return res.data;
}

export async function getV3Stats(): Promise<V3StatsResponse> {
  const res = await axios.get<V3StatsResponse>('/api/v3/stats');
  return res.data;
}

export async function getV3Customers(): Promise<V3CustomerItem[]> {
  const res = await axios.get<{ customers: V3CustomerItem[] }>('/api/v3/customers');
  return Array.isArray(res.data?.customers) ? res.data.customers : [];
}

export async function createV3Customer(name: string, notes = ''): Promise<V3CustomerItem> {
  const res = await axios.post<V3CustomerItem>('/api/v3/customers', { name, notes });
  return res.data;
}

export async function listV3PersonalCases(customerId?: string | null): Promise<V3PersonalCaseItem[]> {
  const params = customerId ? { customer_id: customerId } : undefined;
  const res = await axios.get<{ cases: V3PersonalCaseItem[] }>('/api/v3/personal-cases', { params });
  return Array.isArray(res.data?.cases) ? res.data.cases : [];
}

export async function deleteV3PersonalCase(caseId: string): Promise<void> {
  await axios.delete(`/api/v3/personal-cases/${encodeURIComponent(caseId)}`);
}

export async function analyseV3Part(
  modelId: string,
  partId: string,
  customerId?: string | null,
): Promise<V3AnalysisResponse> {
  const res = await axios.post<V3AnalysisResponse>('/api/v3/analyse', {
    model_id: modelId,
    part_id: partId,
    customer_id: customerId || null,
  });
  return res.data;
}

export async function getV3FaceMesh(modelId: string, partId: string): Promise<V3FaceIndexedMesh> {
  const res = await axios.get<V3FaceIndexedMesh>(
    `/api/v3/mesh/${encodeURIComponent(modelId)}/${encodeURIComponent(partId)}`,
  );
  return res.data;
}

export async function measureV3Faces(
  modelId: string,
  partId: string,
  faceIds: string[],
): Promise<V3DimensionIntent[]> {
  const res = await axios.post<{ intents: V3DimensionIntent[] }>('/api/v3/measure-faces', {
    model_id: modelId,
    part_id: partId,
    face_ids: faceIds,
  });
  return Array.isArray(res.data?.intents) ? res.data.intents : [];
}

export async function recommendV3Tolerances(payload: {
  model_id: string;
  part_id: string;
  extra_intents?: V3DimensionIntent[];
  customer_id?: string | null;
  material_process?: string;
  fit_functions?: Record<string, string>;
  include_company_cases?: boolean;
  company_source?: string;
}): Promise<V3RecommendResponse> {
  const res = await axios.post<V3RecommendResponse>('/api/v3/recommend-tolerances', payload);
  return res.data;
}

export async function applyV3CompanyDrawing(payload: {
  model_id: string;
  part_id: string;
  drawing_ref: string;
  customer_id?: string | null;
}): Promise<V3ApplyCompanyDrawingResponse> {
  const res = await axios.post<V3ApplyCompanyDrawingResponse>('/api/v3/apply-company-drawing', payload);
  return res.data;
}

export async function saveV3DemonstrationRule(payload: {
  model_id: string;
  part_id: string;
  face_ids: string[];
  customer_id?: string | null;
  rule_name?: string;
  measurement_role?: string;
  tolerance_config?: V3ToleranceConfig | null;
}): Promise<void> {
  await axios.post('/api/v3/demonstration-rules', payload);
}

export async function renderV3Drawing(payload: {
  model_id: string;
  part_id: string;
  part_name?: string;
  selections: Array<{
    intent_id: string;
    view?: string;
    side?: string;
    fit_function?: string;
    tolerance_config?: V3ToleranceConfig;
    intent?: V3DimensionIntent;
  }>;
  customer_id?: string | null;
  material_process?: string;
  drawing_notes?: string[];
  include_section?: boolean;
  simplified_views?: boolean;
  archive_to_personal?: boolean;
}): Promise<V3RenderResult> {
  const res = await axios.post<V3RenderResult>('/api/v3/render', payload);
  return res.data;
}
