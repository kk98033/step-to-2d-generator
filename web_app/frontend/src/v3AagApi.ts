import axios from 'axios';

export type EngineId = 'v3_aag' | 'experimental_v026' | 'legacy_smart';
export type V3ReferenceSourceMode = 'COMPANY_ONLY' | 'PERSONAL_ONLY' | 'BOTH';
export type V3TargetDb = 'personal' | 'customer' | 'company';
export type V3BalloonMode = 'all_sequential' | 'cpk_only' | 'off';
export type V3BalloonColorScheme = 'dual' | 'yellow';
export type V3BalloonNumberingMode = 'dual' | 'unified';

export interface V3FaiBalloonRow {
  balloon_no: string;
  symbol: string;
  shape: 'HEX' | 'CIRCLE' | 'CAPSULE' | string;
  view: string;
  intent_id: string;
  name: string;
  nominal_value: number;
  tolerance_str: string;
  is_critical_cpk: boolean;
  category?: 'CPK' | 'FAI' | string;
  numbering_mode?: string;
}

export type V3FaiBalloonItem = V3FaiBalloonRow;

export interface V3BomBalloonRow {
  item_no: number;
  solid_index: number;
  part_name: string;
  view: string;
}

export interface V3DimensionHotspot {
  intent_id: string;
  view: string;
  name: string;
  nominal_value: number;
  balloon_symbol?: string | null;
  paper_bbox_mm: [number, number, number, number];
}

export interface V3Interactive2DEdge {
  edge_id: string;
  view: string;
  kind: 'line' | 'circle' | 'arc';
  p1_paper_mm?: [number, number];
  p2_paper_mm?: [number, number];
  p1_model_mm?: [number, number];
  p2_model_mm?: [number, number];
  length_mm?: number;
  orientation?: 'H' | 'V' | 'O' | string;
  center_paper_mm?: [number, number];
  center_model_mm?: [number, number];
  radius_paper_mm?: number;
  radius_mm?: number;
  diameter_mm?: number;
  arc_points_paper_mm?: [number, number][];
  face_ids: string[];
}

export interface V3EngineerProfile {
  profile_id: string;
  display_name: string;
  tolerance_display_format: 'LIMITS' | 'ISO_CLASS';
  default_material_process: string;
  default_customer_id: string | null;
  reference_source_mode: V3ReferenceSourceMode;
  default_render_theme: 'dark' | 'light';
  auto_load_render_history: boolean;
  updated_at?: string;
}

export interface V3ReferenceSnapshot {
  snapshot_id: string;
  profile_id: string;
  target_db: V3TargetDb;
  customer_id: string | null;
  customer_name: string;
  part_name: string;
  part_family: string;
  material_process: string;
  render_id: string;
  model_id: string;
  part_id: string;
  canonical_part_key: string;
  dimension_count: number;
  created_at: string;
}

export interface V3RenderHistoryItem {
  history_id: string;
  profile_id: string;
  model_id: string;
  part_id: string;
  part_name: string;
  render_id: string;
  engine_version: string;
  render_theme: 'dark' | 'light';
  paper_scale_label: string;
  dimension_count: number;
  gates_passed_count: number;
  gates_total: number;
  material_process: string;
  reference_drawing_file: string;
  saved_to_ref_db: string;
  saved_snapshot_id: string;
  created_at: string;
  files?: Record<string, string>;
  png_url?: string;
  svg_url?: string;
  result?: V3RenderResult;
  request_payload?: Record<string, any>;
}

export interface V3OperationTiming {
  queue_wait_ms?: number | null;
  analysis_ms?: number | null;
  retrieval_ms?: number | null;
  apply_ms?: number | null;
  render_ms?: number | null;
  total_server_ms?: number | null;
  cache_hit?: boolean | null;
}

export interface V3RenderJobStatus {
  job_id: string;
  kind?: 'analysis' | 'annotation';
  operation?: string;
  status: 'queued' | 'processing' | 'finalizing' | 'completed' | 'error';
  stage?: string;
  progress: number;
  message: string;
  error?: string | null;
  model_id?: string;
  part_id?: string;
  part_name?: string;
  engine?: string;
  queue_position: number;
  queue_length: number;
  worker_limit: number;
  cache_hit?: boolean;
  operation_id?: string;
  created_at?: string;
  started_at?: string | null;
  completed_at?: string | null;
  timing?: V3OperationTiming | null;
  result?: V3RenderResult;
}

export const V3_RENDER_QUEUE_EVENT = 'v3-render-queue-update';

let v3QueueEventSeq = 0;

export function emitV3RenderQueueStatus(job: V3RenderJobStatus | null): void {
  v3QueueEventSeq += 1;
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(V3_RENDER_QUEUE_EVENT, { detail: job }));
  }
}

function scheduleClearCompletedQueueStatus(delayMs: number): void {
  const capturedSeq = v3QueueEventSeq;
  setTimeout(() => {
    if (v3QueueEventSeq === capturedSeq) {
      emitV3RenderQueueStatus(null);
    }
  }, delayMs);
}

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
  surf_type?: string;
  area?: number;
  is_concave: boolean | null;
  radius?: number | null;
  center: [number, number, number];
  centroid?: [number, number, number];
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
  pattern_count?: number;
  label: string;
  face_ids: string[];
  preferred_view: string;
  supported_views: string[];
  available_views?: string[];
  default_views?: string[];
  default_side: string;
  display_geometry: Record<string, unknown>;
  anchors_by_view?: Record<string, any>;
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
  source_type?: 'CUSTOMER_SNAPSHOT' | 'PERSONAL_SNAPSHOT' | 'COMPANY_SAVED_SNAPSHOT' | 'COMPANY_HISTORICAL';
  source_label?: string;
  target_db?: V3TargetDb;
  is_current_customer_match?: boolean;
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
  structural_signature?: Record<string, any>;
  enabled_views?: string[];
  include_section?: boolean | null;
  drawing_notes?: string[];
  surface_zones?: V3SurfaceZoneItem[];
  general_tolerance_table?: V3GeneralToleranceRow[] | null;
  view_alignment_plan?: Record<string, any> | null;
  thermal_zone_override?: Record<string, any> | null;
  reference_drawing_file?: string | null;
  part_max_extent_mm?: number | null;
  balloon_mode?: V3BalloonMode | null;
  balloon_color_scheme?: V3BalloonColorScheme | null;
  balloon_numbering_mode?: V3BalloonNumberingMode | null;
  show_bom_balloons?: boolean | null;
  include_iso?: boolean | null;
  selections: Array<{
    intent_id: string;
    name?: string;
    measurement_role?: string;
    dim_type?: string;
    nominal_value?: number;
    nominal_ratio?: number | null;
    tolerance_str?: string;
    is_critical_cpk?: boolean;
    cpk_symbol?: string | null;
    evidence_tier?: string;
    view?: string;
    views?: string[];
    side?: string;
    pattern_count?: number;
    fit_function?: string;
    tolerance_config?: V3ToleranceConfig;
  }>;
  created_at: string;
}

export interface V3AssemblyHint {
  recommended: boolean;
  should_suggest_full_assembly?: boolean;
  similarity?: number;
  is_assembly_drawing?: boolean;
  title_raw?: string | null;
  reason: string;
  ref_drawing?: string;
  ref_height_mm?: number;
  part_height_mm?: number;
}

export interface V3SurfaceZoneItem {
  zone_id: string;
  zone_type:
    | 'PAINT_COATING'
    | 'PAINT_ASM_ZONE'
    | 'FIN_PAINT_ZONE'
    | 'BARCODE_LABEL'
    | 'HEAT_SOURCE_CONTACT'
    | 'THERMAL_GREASE'
    | 'THERMAL_PAD'
    | 'KEEP_OUT_MASK'
    | string;
  label: string;
  view_type: string;
  face_ids?: string[];
  hatch_pattern?: string;
  dxf_layer?: string;
  color_hex?: string;
  draw_callout?: boolean;
  source_tier?: string;
  confirmation_status?: string;
  enabled: boolean;
}

export interface V3HeatpipeThermalZoneSpec {
  length_mm?: number;
  p_start_3d?: [number, number, number];
  p_end_3d?: [number, number, number];
  axis_dir?: [number, number, number];
  box_half_width_mm?: number;
  label?: string;
  qin_text?: string | null;
  zone_style?: string;
  hatch_pattern?: string | null;
  position_source?: string;
  confirmation_status?: string;
}

export interface V3HeatpipeThermalZones {
  has_assembly_context?: boolean;
  zone_style?: string;
  end_roles_view?: string;
  heating_zone?: V3HeatpipeThermalZoneSpec | null;
  cooling_zone?: V3HeatpipeThermalZoneSpec | null;
  thermocouples?: Array<{
    id: string;
    zone: string;
    offset_from_tip_mm?: number;
    point_3d?: [number, number, number];
  }>;
  dead_end_label?: string | null;
  datum_end_label?: string | null;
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
  structural_signature?: Record<string, any>;
  surface_zones?: V3SurfaceZoneItem[];
  heatpipe_thermal_zones?: V3HeatpipeThermalZones | null;
  reference_source_mode?: V3ReferenceSourceMode;
  profile_preferences?: {
    reference_source_mode: V3ReferenceSourceMode;
    default_render_theme: 'dark' | 'light';
    auto_load_render_history: boolean;
  };
  recommended_include_section?: boolean;
  recommended_section_reason?: string;
  assembly_hint?: V3AssemblyHint;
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
  is_general_tolerance_confirmed?: boolean;
  matched_reference_drawing?: string;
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

export interface V3ReferenceViewTopology {
  views: string[];
  has_front?: boolean;
  has_back?: boolean;
  has_top?: boolean;
  has_bottom?: boolean;
  has_left?: boolean;
  has_right?: boolean;
  has_section?: boolean;
  is_all_faces_housing?: boolean;
  view_count?: number;
}

export interface V3GeneralToleranceRow {
  range_label: string;
  tol_label: string;
  tol_mm?: number;
}

export interface V3ProcessCalloutItem {
  text: string;
  view_type?: string;
  x?: number;
  y?: number;
  leader_tip?: number[] | null;
  rel_pos?: [number, number] | null;
  rel_tip?: [number, number] | null;
  rel_tips?: Array<[number, number]> | null;
  arrow_dir_2d?: [number, number] | null;
  layer?: string;
}

export interface V3CompanyMatchedItem {
  intent_id: string;
  intent_name: string;
  measurement_role?: string;
  dim_type?: string;
  model_nominal: number;
  source_case_id?: string;
  source_nominal?: number;
  source_prefix?: string;
  prefix?: string;
  decimal_places?: number;
  raw_text?: string;
  ref_anchor_uv?: number[] | null;
  ref_dimline_uv?: number[] | null;
  dim_companion_tag?: string | null;
  pattern_count?: number;
  source_pattern_count?: number;
  match_tier?: number;
  match_label?: string;
  preferred_view?: string;
  source_view_type?: string;
  default_side?: string;
  placement_side?: string | null;
  clock_angle_deg?: number | null;
  has_explicit_tol?: boolean;
  is_reference?: boolean;
  is_critical_cpk?: boolean;
  cpk_marker?: string;
  cpk_symbol?: string | null;
  evidence_tier?: string;
  tolerance_config?: V3ToleranceConfig;
  tolerance_str?: string;
}

export interface V3CompanyUnmatchedCase {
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
  reason_code?: string | null;
  nearest_3d_nominal?: number | null;
  hint_text?: string | null;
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
  process_callouts?: Array<string | V3ProcessCalloutItem>;
  reference_view_topology?: V3ReferenceViewTopology;
  recommended_views?: string[];
  view_alignment_plan?: Record<string, any> | null;
  general_tolerance_table?: V3GeneralToleranceRow[];
  ref_overlay_circles?: Array<Record<string, any>>;
  ref_datum_symbols?: Array<Record<string, any>>;
  surface_zones?: V3SurfaceZoneItem[];
  heatpipe_thermal_zones?: V3HeatpipeThermalZones | null;
  matched_count: number;
  unmatched_count: number;
  matched_items: V3CompanyMatchedItem[];
  matched?: V3CompanyMatchedItem[];
  unmatched_cases?: V3CompanyUnmatchedCase[];
  assembly_hint?: V3AssemblyHint | null;
}

export type V3CompanyDrawingApplyResponse = V3ApplyCompanyDrawingResponse;

export interface V3RenderResult {
  success: boolean;
  engine_id: string;
  render_id: string;
  model_id: string;
  part_id: string;
  part_name: string;
  files: {
    dxf?: string;
    dxf_modelspace?: string;
    dxf_paperspace?: string;
    svg?: string;
    svg_dark?: string;
    svg_light?: string;
    pdf?: string;
    png?: string;
    png_dark?: string;
    png_light?: string;
  };
  svg_url?: string;
  svg_dark_url?: string;
  svg_light_url?: string;
  png_url?: string;
  png_dark_url?: string;
  png_light_url?: string;
  render_theme?: 'dark' | 'light';
  views: string[];
  rendered_views?: string[];
  paper_scale: number;
  paper_scale_label?: string;
  layout_strategy?: string;
  archived?: {
    snapshot_id: string;
    archived_case_count: number;
    saved_demonstration_rules?: number;
  } | null;
  archived_snapshot_id?: string | null;
  history_id?: string | null;
  operation_id?: string | null;
  cache_hit?: boolean;
  timing?: V3OperationTiming | null;
  saved_to_ref_db?: string;
  saved_snapshot_id?: string;
  balloon_mode?: V3BalloonMode;
  balloon_color_scheme?: V3BalloonColorScheme;
  balloon_numbering_mode?: V3BalloonNumberingMode;
  show_bom_balloons?: boolean;
  include_iso?: boolean | null;
  fai_balloon_table?: V3FaiBalloonRow[];
  bom_balloon_table?: V3BomBalloonRow[];
  sheet_size_mm?: [number, number];
  dimension_hotspots?: V3DimensionHotspot[];
  interactive_2d_edges?: V3Interactive2DEdge[];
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
    gates_passed_count?: number;
    gates_total?: number;
    unanchored_extline_count?: number;
    void_leader_count?: number;
    collinear_dim_overlap_count?: number;
    dim_text_overlap_count?: number;
    orphan_detail_count?: number;
    scale_collapse_detected?: boolean;
  };
}

export type V3RenderResponse = V3RenderResult;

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

export function normalizeV3ToleranceMode(mode?: string | null): 'NONE' | 'REFERENCE' | 'ISO_FIT' | 'SYMMETRIC' | 'BILATERAL' {
  const m = String(mode || 'NONE').toUpperCase();
  if (!m || m === 'NONE') return 'NONE';
  if (m === 'REFERENCE') return 'REFERENCE';
  if (m === 'ISO_FIT' || m === 'FIT') return 'ISO_FIT';
  if (m === 'SYMMETRIC' || m === 'CUSTOM_SYMMETRIC') return 'SYMMETRIC';
  if (m === 'BILATERAL' || m === 'UNILATERAL' || m === 'CUSTOM_LIMITS' || m === 'ASYMMETRIC' || m === 'GROOVE') {
    return 'BILATERAL';
  }
  return 'NONE';
}

export function formatCadTokens(raw?: string | null): string {
  if (!raw) return '';
  return String(raw)
    .replace(/%%c/gi, 'Ø')
    .replace(/%%d/gi, '°')
    .replace(/%%p/gi, '±')
    .replace(/\\U\+2205/gi, 'Ø')
    .replace(/\\U\+00B0/gi, '°')
    .replace(/\\U\+00B1/gi, '±');
}

export function formatV3Tolerance(cfg?: V3ToleranceConfig | null): string {
  if (!cfg || !cfg.mode || cfg.mode === 'NONE') return '一般公差';
  const norm = normalizeV3ToleranceMode(cfg.mode);
  if (norm === 'REFERENCE') return '參考尺寸 ( )';
  if (norm === 'ISO_FIT') {
    const fc = formatCadTokens(cfg.fit_class || '');
    if (typeof cfg.upper_dev === 'number' && typeof cfg.lower_dev === 'number') {
      const up = `${cfg.upper_dev >= 0 ? '+' : ''}${cfg.upper_dev.toFixed(3)}`;
      const lo = `${cfg.lower_dev >= 0 ? '+' : ''}${cfg.lower_dev.toFixed(3)}`;
      return fc ? `${fc} (${up}/${lo})` : `${up} / ${lo}`;
    }
    return fc || 'ISO_FIT';
  }
  if (norm === 'SYMMETRIC') {
    const d = typeof cfg.dev === 'number' ? Math.abs(cfg.dev) : Math.abs(cfg.upper_dev ?? 0);
    return `±${d.toFixed(d > 0 && d < 0.01 ? 3 : 2)}`;
  }
  if (norm === 'BILATERAL') {
    const u = typeof cfg.upper_dev === 'number' ? cfg.upper_dev : 0;
    const l = typeof cfg.lower_dev === 'number' ? cfg.lower_dev : 0;
    const fmt = (v: number) => `${v > 0 ? '+' : ''}${v.toFixed(Math.abs(v) > 0 && Math.abs(v) < 0.01 ? 3 : 2)}`;
    return `${fmt(u)} / ${fmt(l)}`;
  }
  return formatCadTokens(cfg.mode);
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

export async function deleteV3Customer(
  customerId: string,
  deleteSnapshots = false,
): Promise<{ status: string; deleted_customer: number; deleted_snapshots: number }> {
  const res = await axios.delete(`/api/v3/customers/${encodeURIComponent(customerId)}`, {
    params: { delete_snapshots: deleteSnapshots },
  });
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

export const V3_JOB_ACTIVITY_EVENT = 'v3-job-activity';

export function notifyV3JobActivity(active: boolean): void {
  if (typeof window === 'undefined') return;
  try {
    window.dispatchEvent(new CustomEvent(V3_JOB_ACTIVITY_EVENT, { detail: { active } }));
  } catch {
    // Non-fatal browser event dispatch guard
  }
}

export function isRequestAborted(err: unknown): boolean {
  if (!err || typeof err !== 'object') return false;
  if (axios.isCancel(err)) return true;
  const e = err as { name?: string; code?: string };
  return e.name === 'CanceledError' || e.name === 'AbortError' || e.code === 'ERR_CANCELED';
}

async function withV3JobActivity<T>(run: () => Promise<T>): Promise<T> {
  notifyV3JobActivity(true);
  try {
    return await run();
  } finally {
    notifyV3JobActivity(false);
  }
}

export async function analyseV3Part(
  modelId: string,
  partId: string,
  customerId?: string | null,
  options?: { force_refresh?: boolean; signal?: AbortSignal },
): Promise<V3AnalysisResponse> {
  return withV3JobActivity(async () => {
    const body: Record<string, unknown> = {
      model_id: modelId,
      part_id: partId,
      customer_id: customerId || null,
    };
    if (options?.force_refresh) {
      body.force_refresh = true;
    }
    const res = await axios.post<V3AnalysisResponse>('/api/v3/analyse', body, {
      signal: options?.signal,
    });
    return res.data;
  });
}

export async function getV3FaceMesh(
  modelId: string,
  partId: string,
  signal?: AbortSignal,
  forceRefresh?: boolean,
): Promise<V3FaceIndexedMesh> {
  return withV3JobActivity(async () => {
    const res = await axios.get<V3FaceIndexedMesh>(
      `/api/v3/mesh/${encodeURIComponent(modelId)}/${encodeURIComponent(partId)}`,
      {
        signal,
        params: forceRefresh ? { refresh: true } : undefined,
        headers: forceRefresh ? { 'Cache-Control': 'no-cache' } : undefined,
      },
    );
    return res.data;
  });
}

export async function measureV3Faces(
  modelId: string,
  partId: string,
  faceIds: string[],
  signal?: AbortSignal,
): Promise<V3DimensionIntent[]> {
  const res = await axios.post<{ intents: V3DimensionIntent[] }>(
    '/api/v3/measure-faces',
    {
      model_id: modelId,
      part_id: partId,
      face_ids: faceIds,
    },
    { signal },
  );
  return Array.isArray(res.data?.intents) ? res.data.intents : [];
}

export async function recommendV3Tolerances(
  payload: {
    model_id: string;
    part_id: string;
    extra_intents?: V3DimensionIntent[];
    customer_id?: string | null;
    material_process?: string;
    fit_functions?: Record<string, string>;
    include_company_cases?: boolean;
    company_source?: string;
    reference_drawing_file?: string;
  },
  signal?: AbortSignal,
): Promise<V3RecommendResponse> {
  return withV3JobActivity(async () => {
    const res = await axios.post<V3RecommendResponse>('/api/v3/recommend-tolerances', payload, {
      signal,
    });
    return res.data;
  });
}

export async function applyV3CompanyDrawing(
  payload: {
    model_id: string;
    part_id: string;
    drawing_ref: string;
    customer_id?: string | null;
  },
  signal?: AbortSignal,
): Promise<V3ApplyCompanyDrawingResponse> {
  return withV3JobActivity(async () => {
    const res = await axios.post<V3ApplyCompanyDrawingResponse>(
      '/api/v3/apply-company-drawing',
      payload,
      { signal },
    );
    return res.data;
  });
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

export interface V3RenderRequest {
  model_id: string;
  part_id: string;
  part_name?: string;
  selections: Array<{
    intent_id: string;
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
    intent?: V3DimensionIntent;
  }>;
  customer_id?: string | null;
  material_process?: string;
  drawing_notes?: string[];
  include_section?: boolean;
  enabled_views?: string[];
  view_alignment_plan?: Record<string, any> | null;
  render_theme?: 'dark' | 'light';
  reference_drawing_file?: string | null;
  reference_drawing_meta?: {
    drawing_file?: string;
    similarity?: number;
    source?: string;
    title?: string;
  } | null;
  general_tolerance_table?: V3GeneralToleranceRow[] | null;
  approved_process_callouts?: Array<{
    text: string;
    view_type?: string;
    rel_pos?: [number, number] | null;
    rel_tip?: [number, number] | null;
    rel_tips?: Array<[number, number]> | null;
    arrow_dir_2d?: [number, number] | null;
    layer?: string;
  }> | null;
  surface_zone_overrides?: Array<{
    zone_id?: string;
    zone_type?: string;
    label?: string;
    view_type?: string;
    face_ids?: string[];
    enabled?: boolean;
  }> | null;
  thermal_zone_override?: {
    heating_len_mm?: number | null;
    cooling_len_mm?: number | null;
    qin_text?: string | null;
  } | null;
  show_datum_symbols?: boolean;
  show_overlay_circles?: boolean;
  balloon_mode?: V3BalloonMode;
  balloon_color_scheme?: V3BalloonColorScheme;
  balloon_numbering_mode?: V3BalloonNumberingMode;
  show_bom_balloons?: boolean;
  include_iso?: boolean | null;
  simplified_views?: boolean;
  archive_to_personal?: boolean;
  force_rerender?: boolean;
}

export async function renderV3Drawing(
  payload: V3RenderRequest,
  signal?: AbortSignal,
): Promise<V3RenderResult> {
  return withV3JobActivity(async () => {
    const res = await axios.post<V3RenderResult>('/api/v3/render', payload, { signal });
    return res.data;
  });
}

const V3_POLL_MAX_TRANSIENT_RETRIES = 12;
const V3_POLL_TRANSIENT_BACKOFF_MS = 1500;
const V3_POLL_NETWORK_RETRY_EXHAUSTED_MSG = '與伺服器連線中斷超過重試上限，請確認網路狀態後重新整理或重試。';
const V3_POLL_RESTART_404_MSG = '伺服器剛重新啟動或工作逾時清除，本次作業已中斷；原始模型資料未遺失，請點擊重新執行。';
const V3_POLL_MAINTENANCE_MSG = '系統目前進入維護模式，暫停新作業派送，請稍候再試。';

function sleepWithAbort(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(new axios.CanceledError('Request aborted'));
  }
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      clearTimeout(timer);
      reject(new axios.CanceledError('Request aborted'));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

function isMaintenanceModeError(err: any): boolean {
  return err?.response?.status === 503 && err?.response?.data?.detail?.code === 'CAD_MAINTENANCE_MODE';
}

function isTransientPollError(err: any): boolean {
  const status = err?.response?.status;
  return (
    !err?.response ||
    err?.code === 'ERR_NETWORK' ||
    err?.code === 'ECONNABORTED' ||
    status === 502 ||
    status === 503 ||
    status === 504
  );
}

async function pollV3JobWithResilience<TResult, TJob extends Omit<V3RenderJobStatus, 'result'> & { result?: TResult }>(
  initialJob: TJob,
  config: {
    getPollUrl: (jobId: string) => string;
    pollIntervalMs: number;
    defaultErrorMessage: string;
    initialCompleteClearDelayMs: number | null;
    completeClearDelayMs: number | null;
    skipInitialNotifyIfCacheHit?: boolean;
    hasResult: (job: TJob) => boolean;
    signal?: AbortSignal;
    onJobUpdate?: (job: V3RenderJobStatus) => void;
  },
): Promise<TResult> {
  const { signal } = config;
  const notify = (j: TJob | null) => {
    const asStatus = j as unknown as V3RenderJobStatus | null;
    if (asStatus) config.onJobUpdate?.(asStatus);
    emitV3RenderQueueStatus(asStatus);
  };

  const failWithFriendlyError = (currentJob: TJob, message: string): never => {
    notify({
      ...currentJob,
      status: 'error',
      error: message,
      message,
    });
    throw new Error(message);
  };

  return withV3JobActivity(async () => {
    let job: TJob = initialJob;
    if (!(config.skipInitialNotifyIfCacheHit && job.cache_hit)) {
      notify(job);
    }
    if (job.status === 'completed' && config.hasResult(job)) {
      if (config.initialCompleteClearDelayMs !== null && !(config.skipInitialNotifyIfCacheHit && job.cache_hit)) {
        scheduleClearCompletedQueueStatus(config.initialCompleteClearDelayMs);
      }
      return job.result as TResult;
    }
    if (job.status === 'error') {
      throw new Error(job.error || job.message || config.defaultErrorMessage);
    }

    let transientFailures = 0;
    let nextDelayMs = config.pollIntervalMs;

    while (true) {
      if (signal?.aborted) {
        throw new axios.CanceledError('Request aborted');
      }
      await sleepWithAbort(nextDelayMs, signal);
      if (signal?.aborted) {
        throw new axios.CanceledError('Request aborted');
      }

      try {
        const poll = await axios.get<TJob>(config.getPollUrl(job.job_id), { signal });
        transientFailures = 0;
        nextDelayMs = config.pollIntervalMs;
        job = poll.data;
        notify(job);
      } catch (err: any) {
        if (isRequestAborted(err) || signal?.aborted) {
          throw err;
        }
        if (isMaintenanceModeError(err)) {
          failWithFriendlyError(job, V3_POLL_MAINTENANCE_MSG);
        }
        if (err?.response?.status === 404) {
          failWithFriendlyError(job, V3_POLL_RESTART_404_MSG);
        }
        if (isTransientPollError(err)) {
          transientFailures += 1;
          if (transientFailures > V3_POLL_MAX_TRANSIENT_RETRIES) {
            failWithFriendlyError(job, V3_POLL_NETWORK_RETRY_EXHAUSTED_MSG);
          }
          notify({
            ...job,
            message: `與伺服器連線暫時中斷，正在自動重新連線（第 ${transientFailures}/${V3_POLL_MAX_TRANSIENT_RETRIES} 次）…`,
          });
          nextDelayMs = V3_POLL_TRANSIENT_BACKOFF_MS;
          continue;
        }
        const detail = err?.response?.data?.detail;
        const fallbackMsg =
          (typeof detail === 'string' && detail) ||
          (typeof detail?.message === 'string' && detail.message) ||
          err?.message ||
          config.defaultErrorMessage;
        failWithFriendlyError(job, fallbackMsg);
      }

      if (job.status === 'completed' && config.hasResult(job)) {
        if (config.completeClearDelayMs !== null) {
          scheduleClearCompletedQueueStatus(config.completeClearDelayMs);
        }
        return job.result as TResult;
      }
      if (job.status === 'error') {
        throw new Error(job.error || job.message || config.defaultErrorMessage);
      }
    }
  });
}

export async function pollV3RenderJobById(
  initialJob: V3RenderJobStatus,
  options?: {
    signal?: AbortSignal;
    onJobUpdate?: (job: V3RenderJobStatus) => void;
  },
): Promise<V3RenderResult> {
  return pollV3JobWithResilience<V3RenderResult, V3RenderJobStatus>(initialJob, {
    getPollUrl: (jobId) => `/api/v3/render/jobs/${encodeURIComponent(jobId)}`,
    pollIntervalMs: 750,
    defaultErrorMessage: 'V5.8 出圖失敗',
    initialCompleteClearDelayMs: 2600,
    completeClearDelayMs: 3200,
    hasResult: (job) => Boolean(job.result),
    signal: options?.signal,
    onJobUpdate: options?.onJobUpdate,
  });
}

export async function renderV3DrawingQueued(
  payload: Parameters<typeof renderV3Drawing>[0],
  options?: {
    signal?: AbortSignal;
    onJobUpdate?: (job: V3RenderJobStatus) => void;
  },
): Promise<V3RenderResult> {
  const signal = options?.signal;
  const notify = (job: V3RenderJobStatus | null) => {
    if (job) options?.onJobUpdate?.(job);
    emitV3RenderQueueStatus(job);
  };

  let job: V3RenderJobStatus;
  try {
    const res = await axios.post<V3RenderJobStatus>('/api/v3/render/jobs', payload, { signal });
    job = res.data;
  } catch (err: any) {
    if (isMaintenanceModeError(err)) {
      throw new Error(V3_POLL_MAINTENANCE_MSG);
    }
    if (err?.response?.status === 409 && err?.response?.data?.detail?.job) {
      const existingJob = err.response.data.detail.job as V3RenderJobStatus;
      notify(existingJob);
      // Same model+part already queued/processing (e.g. F5 refresh or rapid double-click) -> seamlessly attach & resume!
      if (existingJob.model_id === payload.model_id && existingJob.part_id === payload.part_id) {
        return pollV3RenderJobById(existingJob, options);
      }
      throw err;
    }
    throw err;
  }

  return pollV3RenderJobById(job, options);
}

export async function getActiveV3RenderJob(
  signal?: AbortSignal,
): Promise<{ active: boolean; job: V3RenderJobStatus | null }> {
  const res = await axios.get<{ active: boolean; job: V3RenderJobStatus | null }>('/api/v3/render/jobs/active', {
    signal,
  });
  return res.data;
}

export async function getActiveV3AnalysisJob(
  signal?: AbortSignal,
): Promise<{ active: boolean; job: V3RenderJobStatus | null }> {
  const res = await axios.get<{ active: boolean; job: V3RenderJobStatus | null }>('/api/v3/analysis/jobs/active', {
    signal,
  });
  return res.data;
}

export async function pollV3AnalysisJobById<T>(
  initialJob: Omit<V3RenderJobStatus, 'result'> & { result?: unknown },
  options?: {
    signal?: AbortSignal;
    onJobUpdate?: (job: V3RenderJobStatus) => void;
    keepQueueBadgeOnComplete?: boolean;
  },
): Promise<T> {
  return pollV3JobWithResilience<T, Omit<V3RenderJobStatus, 'result'> & { result?: T }>(
    initialJob as Omit<V3RenderJobStatus, 'result'> & { result?: T },
    {
      getPollUrl: (jobId) => `/api/v3/analysis/jobs/${encodeURIComponent(jobId)}`,
      pollIntervalMs: 450,
      defaultErrorMessage: '3D 分析或圖庫比對失敗',
      initialCompleteClearDelayMs: options?.keepQueueBadgeOnComplete ? null : 1200,
      completeClearDelayMs: options?.keepQueueBadgeOnComplete ? null : 1200,
      skipInitialNotifyIfCacheHit: true,
      hasResult: (job) => job.result !== undefined,
      signal: options?.signal,
      onJobUpdate: options?.onJobUpdate,
    },
  );
}

export async function analyseV3PartQueued(
  modelId: string,
  partId: string,
  customerId?: string | null,
  options?: {
    force_refresh?: boolean;
    part_name?: string;
    signal?: AbortSignal;
    onJobUpdate?: (job: V3RenderJobStatus) => void;
  },
): Promise<V3AnalysisResponse> {
  let job: Omit<V3RenderJobStatus, 'result'> & { result?: V3AnalysisResponse };
  try {
    const res = await axios.post<Omit<V3RenderJobStatus, 'result'> & { result?: V3AnalysisResponse }>(
      '/api/v3/analyse/jobs',
      {
        model_id: modelId,
        part_id: partId,
        part_name: options?.part_name || partId,
        customer_id: customerId || null,
        force_refresh: Boolean(options?.force_refresh),
      },
      { signal: options?.signal },
    );
    job = res.data;
  } catch (err: any) {
    if (isMaintenanceModeError(err)) {
      throw new Error(V3_POLL_MAINTENANCE_MSG);
    }
    if (err?.response?.status === 409 && err?.response?.data?.detail?.job) {
      const existingJob = err.response.data.detail.job as V3RenderJobStatus;
      options?.onJobUpdate?.(existingJob);
      emitV3RenderQueueStatus(existingJob);
      if (
        existingJob.operation === 'v3_analyse' &&
        existingJob.model_id === modelId &&
        existingJob.part_id === partId
      ) {
        return pollV3AnalysisJobById<V3AnalysisResponse>(existingJob, {
          signal: options?.signal,
          onJobUpdate: options?.onJobUpdate,
          keepQueueBadgeOnComplete: true,
        });
      }
      throw err;
    }
    throw err;
  }
  return pollV3AnalysisJobById<V3AnalysisResponse>(job, {
    signal: options?.signal,
    onJobUpdate: options?.onJobUpdate,
    keepQueueBadgeOnComplete: true,
  });
}

export async function applyV3CompanyDrawingQueued(
  payload: {
    model_id: string;
    part_id: string;
    drawing_ref: string;
    customer_id?: string | null;
    force_refresh?: boolean;
  },
  options?: {
    signal?: AbortSignal;
    onJobUpdate?: (job: V3RenderJobStatus) => void;
    keepQueueBadgeOnComplete?: boolean;
  },
): Promise<V3ApplyCompanyDrawingResponse> {
  let job: Omit<V3RenderJobStatus, 'result'> & { result?: V3ApplyCompanyDrawingResponse };
  try {
    const res = await axios.post<Omit<V3RenderJobStatus, 'result'> & { result?: V3ApplyCompanyDrawingResponse }>(
      '/api/v3/apply-company-drawing/jobs',
      payload,
      { signal: options?.signal },
    );
    job = res.data;
  } catch (err: any) {
    if (isMaintenanceModeError(err)) {
      throw new Error(V3_POLL_MAINTENANCE_MSG);
    }
    if (err?.response?.status === 409 && err?.response?.data?.detail?.job) {
      const existingJob = err.response.data.detail.job as V3RenderJobStatus;
      options?.onJobUpdate?.(existingJob);
      emitV3RenderQueueStatus(existingJob);
      if (
        existingJob.operation === 'v3_apply_company_drawing' &&
        existingJob.model_id === payload.model_id &&
        existingJob.part_id === payload.part_id
      ) {
        return pollV3AnalysisJobById<V3ApplyCompanyDrawingResponse>(existingJob, options);
      }
      throw err;
    }
    throw err;
  }
  return pollV3AnalysisJobById<V3ApplyCompanyDrawingResponse>(job, options);
}

export async function getV3EngineerProfile(): Promise<V3EngineerProfile> {
  const res = await axios.get<V3EngineerProfile>('/api/v3/profile');
  return res.data;
}

export async function updateV3EngineerProfile(
  payload: Partial<
    Pick<
      V3EngineerProfile,
      | 'display_name'
      | 'tolerance_display_format'
      | 'default_material_process'
      | 'default_customer_id'
      | 'reference_source_mode'
      | 'default_render_theme'
      | 'auto_load_render_history'
    >
  >,
): Promise<V3EngineerProfile> {
  const res = await axios.put<V3EngineerProfile>('/api/v3/profile', payload);
  return res.data;
}

export interface V3SaveReferenceRequest {
  model_id: string;
  part_id: string;
  part_name?: string;
  selections?: Array<Record<string, any>>;
  target_db: V3TargetDb;
  customer_id?: string | null;
  customer_name?: string;
  material_process?: string;
  render_id?: string;
  history_id?: string;
  enabled_views?: string[];
  include_section?: boolean;
  drawing_notes?: string[];
  surface_zones?: Array<Record<string, any>>;
  general_tolerance_table?: V3GeneralToleranceRow[] | null;
  view_alignment_plan?: Record<string, any> | null;
  thermal_zone_override?: Record<string, any> | null;
  reference_drawing_file?: string | null;
  balloon_mode?: V3BalloonMode | null;
  balloon_color_scheme?: V3BalloonColorScheme | null;
  balloon_numbering_mode?: V3BalloonNumberingMode | null;
  show_bom_balloons?: boolean | null;
  include_iso?: boolean | null;
}

export async function saveV3ToReferenceDb(payload: V3SaveReferenceRequest): Promise<{
  status: string;
  snapshot_id: string;
  target_db: V3TargetDb;
  customer_id: string | null;
  canonical_part_key: string;
  superseded_snapshots: number;
  superseded_cases: number;
  archived_case_count: number;
  saved_demonstration_rules: number;
  reference_source_mode: V3ReferenceSourceMode;
}> {
  const res = await axios.post('/api/v3/reference/save', payload);
  return res.data;
}

export async function listV3ReferenceSnapshots(params?: {
  target_db?: V3TargetDb;
  customer_id?: string;
  include_company?: boolean;
}): Promise<{ snapshots: V3ReferenceSnapshot[]; count: number }> {
  const res = await axios.get('/api/v3/reference/snapshots', { params });
  return res.data;
}

export async function deleteV3ReferenceSnapshot(snapshotId: string): Promise<{ status: string }> {
  const res = await axios.delete(`/api/v3/reference/snapshots/${encodeURIComponent(snapshotId)}`);
  return res.data;
}

export async function resetV3PersonalHabits(): Promise<{ status: string }> {
  const res = await axios.post('/api/v3/reference/reset-habits');
  return res.data;
}

export async function listV3RenderHistory(params?: {
  model_id?: string;
  part_id?: string;
  limit?: number;
}): Promise<{ items: V3RenderHistoryItem[]; count: number }> {
  const res = await axios.get('/api/v3/render-history', { params });
  return res.data;
}

export async function getLatestV3RenderHistory(
  modelId: string,
  partId: string,
  signal?: AbortSignal,
): Promise<{
  found: boolean;
  item: {
    history_id: string;
    created_at: string;
    paper_scale_label: string;
    dimension_count: number;
    saved_to_ref_db: string;
    saved_snapshot_id: string;
    result: V3RenderResult;
    request_payload: Record<string, any>;
  } | null;
}> {
  const res = await axios.get(
    `/api/v3/render-history/latest/${encodeURIComponent(modelId)}/${encodeURIComponent(partId)}`,
    { signal },
  );
  return res.data;
}

export async function getV3RenderHistoryDetail(historyId: string): Promise<V3RenderHistoryItem> {
  const res = await axios.get(`/api/v3/render-history/${encodeURIComponent(historyId)}`);
  return res.data;
}

export async function deleteV3RenderHistory(historyId: string): Promise<{ status: string }> {
  const res = await axios.delete(`/api/v3/render-history/${encodeURIComponent(historyId)}`);
  return res.data;
}

export async function batchDeleteV3RenderHistory(
  historyIds: string[],
): Promise<{ status: string; deleted_count: number }> {
  const res = await axios.post('/api/v3/render-history/batch-delete', { history_ids: historyIds });
  return res.data;
}

// ---------------------------------------------------------------------------
// V4 Lab API Types & Wrappers (/api/v4/*)
// ---------------------------------------------------------------------------

export interface V4LabInfoResponse {
  engine_edition: string;
  v5_engine_active?: boolean;
  engine_version?: string;
  audit_gates_total?: number;
  sandbox_isolated: boolean;
  db_name: string;
  db_drawings_count: number;
  bom_count: number;
  bom_non_blind_count: number;
  notes_items_count: number;
  notes_corpus_stats_available: boolean;
  capabilities: string[];
}

export type V4NoteTier = 'L1' | 'L2' | 'L3' | 'L4';

export interface V4EngineeringNoteItem {
  note_id: string;
  tier: V4NoteTier;
  tier_label: string;
  category: string;
  text: string;
  source_type: string;
  source_drawing: string | null;
  applicability_condition: string;
  historical_support_rate: number | null;
  support_drawing_count: number | null;
  family_total_drawings: number | null;
  confirmation_status: string;
  default_include_on_drawing: boolean;
  editable: boolean;
  review_reason: string | null;
}

export interface V4GenerateNotesRequest {
  model_id?: string;
  part_id?: string;
  reference_drawing_file?: string | null;
  material_process?: string;
  material_grade?: string | null;
  part_family?: string | null;
  selected_tolerances?: Array<Record<string, unknown>>;
  confirmed_note_ids?: string[];
  excluded_note_ids?: string[];
  edited_texts?: Record<string, string>;
}

export interface V4GenerateNotesResponse {
  schema_version: string;
  context: {
    part_family: string;
    material_process: string;
    material_grade_input: string | null;
    material_grade_verified: string | null;
    reference_drawing_file: string | null;
    corpus_stats_loaded: boolean;
  };
  geometry_facts_3d?: {
    bbox_size_mm?: [number, number, number] | null;
    volume_mm3?: number | null;
    volume_cm3?: number | null;
    hole_patterns?: Array<Record<string, unknown>>;
    radial_patterns?: Array<Record<string, unknown>>;
    blade_count?: number | null;
    [key: string]: unknown;
  } | null;
  mass_estimate?: {
    status?: string;
    material_grade?: string | null;
    density_g_cm3?: number | null;
    volume_cm3?: number | null;
    estimated_mass_g?: number | null;
    reason?: string;
    [key: string]: unknown;
  } | null;
  tier_counts: Record<V4NoteTier, number>;
  tiers: Record<V4NoteTier, V4EngineeringNoteItem[]>;
  notes: V4EngineeringNoteItem[];
  default_drawing_notes: string[];
  drawing_ready_notes?: string[];
  governance: {
    l1_forbidden_categories: string[];
    requires_engineer_confirmation_tiers: V4NoteTier[];
    unconfirmed_mass_blocked: boolean;
  };
}

export type V4DerivedMaterialStatus =
  | 'CONFIRMED_APPLICABLE'
  | 'HISTORICAL_REFERENCE'
  | 'RECOMMENDED_UNCONFIRMED'
  | 'GENERATED_VERIFIED';

export interface V4CompanionDrawingRef {
  drawing_file: string;
  match_basis?: string;
  rev_match?: boolean;
  part_family?: string;
  drawing_domain?: string;
  dxf_available_on_disk?: boolean;
  preview_url?: string;
}

export type V4ParametricShapeType = 'RECTANGLE' | 'ANNULAR_RING' | 'LABEL_OUTLINE';

export interface V4ParametricHoleSpec {
  cx: number;
  cy: number;
  diameter_mm: number;
}

export interface V4ParametricBoltCircleSpec {
  pcd_mm: number;
  count: number;
  hole_diameter_mm: number;
  start_angle_deg?: number;
}

export interface V4LabelTextFields {
  part_no_text?: string;
  barcode_text?: string;
  safety_marks?: string;
  custom_lines?: string[];
}

export interface V4Parametric2DHint {
  shape_type: V4ParametricShapeType;
  dimension_source?: string;
  length_mm?: number;
  width_mm?: number;
  corner_radius_mm?: number;
  thickness_mm?: number;
  outer_diameter_mm?: number;
  inner_diameter_mm?: number;
  holes?: Array<V4ParametricHoleSpec | [number, number, number]>;
  engineer_confirmed_markings?: boolean;
  label_text_fields?: V4LabelTextFields | null;
}

export interface V4DerivedMaterialItem {
  item_id: string;
  bom_id: string;
  bom_filename: string;
  bom_product_no: string;
  bom_product_code: string;
  bom_revision: string;
  level: number;
  parent_item_id: string | null;
  parent_item_code: string;
  parent_part_no: string;
  assembly: string;
  item_code: string;
  part_no: string;
  part_no_norm: string;
  rev3d: string;
  rev2d: string;
  name: string;
  spec: string;
  qty: number | null;
  qty_raw: string;
  unit: string;
  section_label: string;
  substitute_group: string;
  is_substitute: boolean;
  substitute_of_code: string;
  note: string;
  status: V4DerivedMaterialStatus;
  evidence_basis: string;
  applicability_warning: string;
  companion_drawings: V4CompanionDrawingRef[];
  supports_parametric_2d: boolean;
  parametric_2d_hint: V4Parametric2DHint | null;
  unknown_parameters_requiring_confirmation: string[];
}

export interface V4MatchedBomSummary {
  bom_id: string;
  filename?: string;
  product_no?: string;
  product_code?: string;
  revision?: string;
  match_kind?: string;
  total_items?: number;
  [key: string]: unknown;
}

export interface V4DerivedMaterialsRequest {
  model_id?: string;
  part_id?: string;
  part_no?: string;
  revision?: string;
  reference_drawing_file?: string | null;
  similar_drawings?: Array<Record<string, unknown>>;
  part_family?: string;
  present_3d_part_nos?: string[];
  part_bbox_mm?: [number, number, number] | null;
}

export interface V4DerivedMaterialsResponse {
  schema_version: string;
  query: {
    part_no: string;
    revision: string;
    reference_drawing_file: string | null;
    part_family: string;
    present_3d_part_nos: string[];
    include_blind: boolean;
  };
  matched_boms: V4MatchedBomSummary[];
  status_counts: Record<V4DerivedMaterialStatus, number>;
  parametric_2d_eligible_count: number;
  skipped_present_3d: Array<Record<string, unknown>>;
  items: V4DerivedMaterialItem[];
  governance: {
    blind_holdout_isolated: boolean;
    historical_reference_warning: string;
    unconfirmed_label_barcode_copy_blocked: boolean;
  };
}

export interface V4Parametric2DSheetRequest {
  model_id?: string;
  item_id?: string | null;
  shape_type: V4ParametricShapeType;
  part_name: string;
  length_mm?: number | null;
  width_mm?: number | null;
  corner_radius_mm?: number;
  thickness_mm?: number | null;
  thickness_tolerance?: string | null;
  outer_diameter_mm?: number | null;
  inner_diameter_mm?: number;
  holes?: V4ParametricHoleSpec[];
  bolt_circle_holes?: V4ParametricBoltCircleSpec | null;
  material?: string | null;
  adhesive?: string | null;
  release_liner_direction?: string | null;
  peel_strength?: string | null;
  print_ink?: string | null;
  notes?: string[];
  engineer_confirmed_markings?: boolean;
  label_text_fields?: V4LabelTextFields | null;
  render_visuals?: boolean;
}

export interface V4Parametric2DSheetCheck {
  passed: boolean;
  [key: string]: unknown;
}

export interface V4Parametric2DSheetResponse {
  sheet_id: string;
  item_id: string | null;
  status: 'GENERATED_VERIFIED' | 'VERIFICATION_FAILED' | string;
  passed: boolean;
  files: {
    dxf?: string;
    dxf_modelspace?: string;
    dxf_paperspace?: string;
    svg?: string;
    png?: string;
    verification_json?: string;
  };
  verification: {
    status: string;
    passed: boolean;
    dxf_path?: string;
    checks: Record<string, V4Parametric2DSheetCheck>;
    failures: string[];
    measured_summary: Record<string, unknown>;
    unknown_parameters_requiring_confirmation: string[];
  };
  unknown_parameters_requiring_confirmation: string[];
  spec_used: Record<string, unknown>;
}

export interface V4CompanionPackRequest {
  derived_items: V4DerivedMaterialItem[];
  sheet_ids: string[];
  include_historical_references?: boolean;
  pack_name?: string;
}

export async function fetchV4LabInfo(): Promise<V4LabInfoResponse> {
  const res = await axios.get<V4LabInfoResponse>('/api/v4/lab-info');
  return res.data;
}

export async function generateV4EngineeringNotes(
  payload: V4GenerateNotesRequest,
  signal?: AbortSignal,
): Promise<V4GenerateNotesResponse> {
  return withV3JobActivity(async () => {
    const res = await axios.post<V4GenerateNotesResponse>('/api/v4/generate-notes', payload, {
      signal,
    });
    return res.data;
  });
}

export async function fetchV4DerivedMaterials(
  payload: V4DerivedMaterialsRequest,
  signal?: AbortSignal,
): Promise<V4DerivedMaterialsResponse> {
  return withV3JobActivity(async () => {
    const res = await axios.post<V4DerivedMaterialsResponse>('/api/v4/derived-materials', payload, {
      signal,
    });
    return res.data;
  });
}

export async function generateV4Parametric2DSheet(
  payload: V4Parametric2DSheetRequest,
  signal?: AbortSignal,
): Promise<V4Parametric2DSheetResponse> {
  return withV3JobActivity(async () => {
    const res = await axios.post<V4Parametric2DSheetResponse>(
      '/api/v4/derived-materials/generate-2d',
      payload,
      { signal },
    );
    return res.data;
  });
}

export async function downloadV4CompanionPack(
  payload: V4CompanionPackRequest,
): Promise<Blob> {
  const res = await axios.post<Blob>('/api/v4/derived-materials/download-pack', payload, {
    responseType: 'blob',
  });
  return res.data;
}

// ---------------------------------------------------------------------------
// V5.9 End-to-End Performance Telemetry Reporting (Fire-and-Forget Safe)
// ---------------------------------------------------------------------------

export interface V3E2ETelemetryPayload {
  event_type: string;
  operation_id?: string | null;
  render_id?: string | null;
  model_id?: string | null;
  part_id?: string | null;
  cache_hit?: boolean | null;
  queue_wait_ms?: number | null;
  analysis_ms?: number | null;
  retrieval_ms?: number | null;
  apply_ms?: number | null;
  render_ms?: number | null;
  e2e_visible_ms: number;
  image_load_ms?: number | null;
  total_client_ms?: number | null;
  view_count?: number | null;
  dimension_count?: number | null;
  intent_count?: number | null;
  face_count?: number | null;
  reference_source_mode?: string | null;
  matched_drawing?: string | null;
  status?: string | null;
  error_reason?: string | null;
}

function clampClientMs(value?: number | null): number | undefined {
  if (typeof value !== 'number' || !Number.isFinite(value)) return undefined;
  return Math.round(Math.max(0, Math.min(value, 86_400_000)) * 100) / 100;
}

function clampClientInt(value?: number | null): number | undefined {
  if (typeof value !== 'number' || !Number.isFinite(value)) return undefined;
  return Math.max(0, Math.min(Math.round(value), 10_000_000));
}

/**
 * Fire-and-forget safe client-to-visible E2E telemetry beacon.
 * Never throws to UI callers; failures are silently ignored.
 */
export async function reportV3E2ETelemetry(payload: V3E2ETelemetryPayload): Promise<void> {
  try {
    const eventType = String(payload?.event_type || '').trim();
    if (!eventType) return;
    const e2eMs = clampClientMs(payload.e2e_visible_ms);
    if (e2eMs === undefined) return;

    const body: Record<string, unknown> = {
      event_type: eventType,
      e2e_visible_ms: e2eMs,
    };
    if (payload.operation_id) body.operation_id = String(payload.operation_id);
    if (payload.render_id) body.render_id = String(payload.render_id);
    if (payload.model_id) body.model_id = String(payload.model_id);
    if (payload.part_id) body.part_id = String(payload.part_id);
    if (typeof payload.cache_hit === 'boolean') body.cache_hit = payload.cache_hit;

    const msFields = [
      'queue_wait_ms',
      'analysis_ms',
      'retrieval_ms',
      'apply_ms',
      'render_ms',
      'image_load_ms',
      'total_client_ms',
    ] as const;
    for (const key of msFields) {
      const clamped = clampClientMs(payload[key]);
      if (clamped !== undefined) body[key] = clamped;
    }

    const intFields = ['view_count', 'dimension_count', 'intent_count', 'face_count'] as const;
    for (const key of intFields) {
      const clamped = clampClientInt(payload[key]);
      if (clamped !== undefined) body[key] = clamped;
    }

    if (payload.reference_source_mode) body.reference_source_mode = String(payload.reference_source_mode);
    if (payload.matched_drawing) body.matched_drawing = String(payload.matched_drawing);
    if (payload.status) body.status = String(payload.status);
    if (payload.error_reason) body.error_reason = String(payload.error_reason);

    await axios.post('/api/v3/telemetry/e2e', body, { timeout: 5000 });
  } catch {
    // Telemetry must never interrupt engineer workflow or throw to UI.
  }
}
