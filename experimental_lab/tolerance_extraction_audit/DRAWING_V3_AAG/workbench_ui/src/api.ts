export interface ModelItem {
  model_id: string;
  name: string;
  filename: string;
  source: string;
  is_heldout?: boolean;
  category?: string;
  part_code?: string;
  ground_truth_drawing_file?: string;
  default_material_process?: string;
}

export interface FaceRange {
  face_id: string;
  surface_type: string;
  is_concave: boolean | null;
  radius: number | null;
  center: [number, number, number];
  start_tri: number;
  tri_count: number;
}

export interface FaceIndexedMesh {
  center: [number, number, number];
  size: [number, number, number];
  diagonal: number;
  triangle_count: number;
  positions: number[];
  normals: number[];
  face_ranges: FaceRange[];
}

export interface DimensionIntent {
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
  inherited_tolerance_config?: ToleranceConfig;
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

export interface SimilarDrawing {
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
  structural_signature?: {
    part_family?: string;
    sorted_bbox_mm?: number[];
    bbox_sorted?: number[];
    cyl_hole_count?: number;
    cyl_shaft_count?: number;
    cylinder_count?: number;
    hole_count?: number;
    solid_count?: number;
  };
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
    tolerance_config?: ToleranceConfig;
  }>;
  created_at: string;
}

export interface AnalysisResponse {
  model_id: string;
  model_name: string;
  engine_version: string;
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
  intents: DimensionIntent[];
  similar_drawings: SimilarDrawing[];
  material_options: Record<string, { label: string; general_linear_tol: number }>;
  fit_options: Record<string, string>;
}

export interface ToleranceConfig {
  mode: string;
  fit_class?: string;
  upper_dev?: number;
  lower_dev?: number;
  dev?: number;
  is_hole?: boolean;
}

export interface ToleranceAlternative {
  tolerance_config: ToleranceConfig;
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

export interface ToleranceRecommendation {
  intent_id: string;
  recommended_mode: string;
  tolerance_config: ToleranceConfig;
  tolerance_str: string;
  tier_level: string;
  decision_status: string;
  confidence: number;
  reasoning: string;
  alternatives: ToleranceAlternative[];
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
  historical_clues?: Array<{
    case_id: string;
    verification_status: string;
    part_name: string;
    drawing_ref: string;
    raw_text: string;
    nominal_value: number;
    tolerance_config: ToleranceConfig;
    tolerance_str: string;
    score: number;
    is_explicit_tolerance: boolean;
  }>;
}

export interface RenderResult {
  success: boolean;
  render_id: string;
  part_name: string;
  views: string[];
  layout_strategy?: string;
  paper_scale: number;
  paper_scale_label: string;
  urls: { dxf: string; pdf: string; png: string };
  archived?: { snapshot_id: string; archived_case_count: number };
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

export interface CustomerItem {
  customer_id: string;
  name: string;
  notes: string;
}

export interface PersonalCaseItem {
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
  tolerance_config: ToleranceConfig;
  last_used_at: string;
}

export interface CompanyDrawingMatchedItem {
  intent_id: string;
  intent_name: string;
  intent_role: string;
  intent_nominal: number;
  dim_type: string;
  prefix: string;
  pattern_count?: number;
  view: string;
  side: string;
  source_case_id: string;
  source_role: string;
  source_nominal: number;
  source_prefix: string;
  match_tier: 'TIER_A_EXACT' | 'TIER_B_NOMINAL' | 'TIER_C_ROLE_TRANSFER';
  match_label: string;
  has_explicit_tol?: boolean;
  is_reference?: boolean;
  is_critical_cpk: boolean;
  cpk_marker: string;
  evidence_tier: string;
  tolerance_config: ToleranceConfig;
  tolerance_str: string;
}

export interface CompanyDrawingApplyPreview {
  drawing_file: string;
  part_name: string;
  title_raw: string;
  part_family: string;
  material_process: string;
  material_raw: string;
  material_process_ui: string;
  drawn_by: string;
  process_callouts?: string[];
  matched_count: number;
  unmatched_count: number;
  matched_items: CompanyDrawingMatchedItem[];
  unmatched_cases: Array<{
    source_case_id: string;
    source_role: string;
    dimension_category: string;
    source_nominal: number;
    source_prefix: string;
    tolerance_str: string;
    is_critical_cpk: boolean;
    reason: string;
  }>;
}

async function reqJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || `HTTP ${res.status}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  listModels: () => reqJson<{ models: ModelItem[] }>('/api/v3/models'),
  uploadStep: async (file: File) => {
    const form = new FormData();
    form.append('file', file);
    return reqJson<ModelItem>('/api/v3/upload', { method: 'POST', body: form });
  },
  analyseModel: (modelId: string, customerId?: string | null) =>
    reqJson<AnalysisResponse>(
      `/api/v3/models/${encodeURIComponent(modelId)}/analyse${customerId ? `?customer_id=${encodeURIComponent(customerId)}` : ''}`,
    ),
  getMesh: (modelId: string) => reqJson<FaceIndexedMesh>(`/api/v3/models/${encodeURIComponent(modelId)}/mesh`),
  measureFaces: (modelId: string, faceIds: string[]) =>
    reqJson<{ intents: DimensionIntent[] }>(`/api/v3/models/${encodeURIComponent(modelId)}/measure-faces`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ face_ids: faceIds }),
    }),
  recommendTolerances: (
    modelId: string,
    payload: {
      customer_id: string | null;
      material_process: string;
      fit_functions: Record<string, string>;
      extra_intents: DimensionIntent[];
      include_company_cases: boolean;
      company_source?: 'auto' | 'v3_historical' | 'legacy';
    },
  ) =>
    reqJson<{
      tolerance_display_format: string;
      personal_case_count: number;
      company_source_used?: string;
      company_eligible_case_count: number;
      recommendations: Record<string, ToleranceRecommendation>;
    }>(`/api/v3/models/${encodeURIComponent(modelId)}/recommend-tolerances`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  applyCompanyDrawing: (
    modelId: string,
    payload: {
      drawing_ref: string;
      customer_id?: string | null;
      profile_id?: string;
    },
  ) =>
    reqJson<CompanyDrawingApplyPreview>(
      `/api/v3/models/${encodeURIComponent(modelId)}/apply-company-drawing`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    ),
  renderDrawing: (
    modelId: string,
    payload: {
      part_name?: string;
      customer_id: string | null;
      material_process: string;
      drawing_notes?: string[];
      include_section: boolean;
      simplified_views: boolean;
      archive_to_personal: boolean;
      selections: Array<Record<string, unknown>>;
    },
  ) =>
    reqJson<RenderResult>(`/api/v3/models/${encodeURIComponent(modelId)}/render`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  getProfile: () =>
    reqJson<{
      profile_id: string;
      display_name: string;
      tolerance_display_format: 'LIMITS' | 'ISO_CLASS';
      default_material_process: string;
      default_customer_id: string | null;
    }>('/api/v3/profile'),
  updateProfile: (payload: {
    tolerance_display_format?: 'LIMITS' | 'ISO_CLASS';
    default_material_process?: string;
    default_customer_id?: string | null;
  }) =>
    reqJson('/api/v3/profile', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  listCustomers: () => reqJson<{ customers: CustomerItem[] }>('/api/v3/customers'),
  createCustomer: (name: string) =>
    reqJson<CustomerItem>('/api/v3/customers', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    }),
  listPersonalCases: (customerId?: string | null) =>
    reqJson<{ cases: PersonalCaseItem[] }>(
      customerId ? `/api/v3/personal-cases?customer_id=${encodeURIComponent(customerId)}` : '/api/v3/personal-cases',
    ),
  deletePersonalCase: (caseId: string) =>
    reqJson(`/api/v3/personal-cases/${encodeURIComponent(caseId)}`, { method: 'DELETE' }),
  promoteClue: (payload: {
    customer_id: string | null;
    part_name: string;
    part_family: string;
    material_process: string;
    fit_function: string;
    measurement_role: string;
    dim_type: string;
    nominal_value: number;
    tolerance_config: ToleranceConfig;
    source_drawing: string;
  }) =>
    reqJson('/api/v3/promote-clue', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  listDemonstrationRules: (customerId?: string | null) =>
    reqJson<{ rules: Array<Record<string, any>> }>(
      customerId ? `/api/v3/demonstration-rules?customer_id=${encodeURIComponent(customerId)}` : '/api/v3/demonstration-rules',
    ),
  deleteDemonstrationRule: (ruleId: string) =>
    reqJson(`/api/v3/demonstration-rules/${encodeURIComponent(ruleId)}`, { method: 'DELETE' }),
};
