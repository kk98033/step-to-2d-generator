"""Phase 2D: Unified native DimensionIntent builder (Zero Legacy Bridge).

Combines Layer 2A primitives, Layer 2B semantic AAG features, and optional
radial slot angles into a single deduplicated list of verified DimensionIntents.
Every intent carries:
  - exact B-Rep ``face_ids`` (shared across 3D highlight, tolerance, and 2D drawing)
  - native 3D ``display_geometry``
  - dynamic orthographic projections across front/top/right
  - automatic best ``preferred_view`` and ``default_side``
  - explicit geometric verification checks
"""

from __future__ import annotations

import logging
import math
from typing import Any, Mapping, Sequence

from .brep_aag import BRepAAG, Vec3, _canonical_axis, _dot, _norm, _sub, _unit
from .datum_coordinate_extractor import extract_datum_coordinates
from .primitive_extractors import (
    LogicalCylinder,
    _face_bbox_3d_list,
    _is_internal_feature_pair,
    _union_bboxes_3d,
    extract_all_primitives,
)
from .radial_band_pattern_features import (
    build_radial_band_candidate_rules,
    detect_radial_pattern_bands,
    enforce_physical_pattern_count,
)
from .semantic_extractors import extract_semantics
from .tube_spine_extractor import extract_tube_spine
from .view_alignment import (
    DEFAULT_CANONICAL_FRAME,
    _sample_shape_points_3d,
    canonical_view_basis_dict,
    compute_canonical_frame,
    project_point_canonical,
)

logger = logging.getLogger(__name__)


ORTHO_VIEWS = ("front", "back", "top", "bottom", "left", "right")
CANONICAL_VIEWS = ("front", "back", "top", "bottom", "left", "right", "section")
VIEWS = ORTHO_VIEWS

_OPPOSITE_VIEW: dict[str, str] = {
    "front": "back",
    "back": "front",
    "top": "bottom",
    "bottom": "top",
    "left": "right",
    "right": "left",
}


def _view_basis_6(
    view_name: str,
    canonical_frame: Mapping[str, Any] | None = None,
) -> dict[str, tuple[float, float, float]]:
    """Return right-handed ISO/CNS third-angle projection basis for all 6 canonical views.

    Delegates to ``view_alignment.canonical_view_basis_dict`` as the single source of truth
    guaranteeing ``normal x right == up`` and strict width/height alignment across views.
    """
    return canonical_view_basis_dict(canonical_frame or DEFAULT_CANONICAL_FRAME, view_name)


def _project_point_6(
    point: Sequence[float],
    view_name: str,
    canonical_frame: Mapping[str, Any] | None = None,
) -> tuple[float, float]:
    """Project a 3D world point onto any of the 6 canonical orthographic views."""
    return project_point_canonical(point, canonical_frame or DEFAULT_CANONICAL_FRAME, view_name)


def _project_bbox_3d_to_2d_span(
    bbox_3d: Sequence[float],
    view_name: str,
    canonical_frame: Mapping[str, Any] | None = None,
) -> list[float]:
    """Project the 8 corners of a 3D bbox ``[x0, y0, z0, x1, y1, z1]`` onto 2D ``[u0, v0, u1, v1]``."""
    us: list[float] = []
    vs: list[float] = []
    for x in (float(bbox_3d[0]), float(bbox_3d[3])):
        for y in (float(bbox_3d[1]), float(bbox_3d[4])):
            for z in (float(bbox_3d[2]), float(bbox_3d[5])):
                u, v = _project_point_6((x, y, z), view_name, canonical_frame)
                us.append(u)
                vs.append(v)
    return [min(us), min(vs), max(us), max(vs)]


def _rot90_ccw_anchor_2d(anchor: dict[str, Any]) -> dict[str, Any]:
    """Rotate a 2D anchor payload 90° CCW ``(x, y) -> (-y, x)`` to match horizontal section orientation."""
    out = dict(anchor)
    for k in ("center", "p1", "p2"):
        pt = out.get(k)
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            out[k] = [-float(pt[1]), float(pt[0])]
    for sk in ("p1_span_2d", "p2_span_2d"):
        sp = out.get(sk)
        if isinstance(sp, (list, tuple)) and len(sp) == 4:
            u0, v0, u1, v1 = float(sp[0]), float(sp[1]), float(sp[2]), float(sp[3])
            out[sk] = [-v1, u0, -v0, u1]
    if "angle_start_deg" in out:
        out["angle_start_deg"] = float(out["angle_start_deg"]) + 90.0
    if "angle_end_deg" in out:
        out["angle_end_deg"] = float(out["angle_end_deg"]) + 90.0
    return out


def _resolve_section_view_spec(
    classification: dict[str, Any],
    canonical_frame: Mapping[str, Any] | None = None,
) -> tuple[str, bool]:
    """Resolve the section projection view & 90° CCW rotation flag in the canonical frame."""
    p_ax = classification.get("primary_axis")
    ax_unit: Vec3 | None = None
    if p_ax and len(p_ax) == 3:
        ax_unit = _unit((float(p_ax[0]), float(p_ax[1]), float(p_ax[2])))
    sec_view = "right"
    if ax_unit is not None:
        perp_candidates: list[tuple[float, str]] = []
        for vname in ("right", "front", "top"):
            vb = _view_basis_6(vname, canonical_frame)
            vn_n = tuple(float(v) for v in vb["normal"])
            if abs(_dot(ax_unit, vn_n)) < 0.15:
                vn_up = tuple(float(v) for v in vb["up"])
                perp_candidates.append((abs(_dot(ax_unit, vn_up)), vname))
        if perp_candidates:
            perp_candidates.sort(key=lambda item: -item[0])
            sec_view = perp_candidates[0][1]
    needs_rot90 = bool(
        ax_unit is not None
        and abs(_dot(ax_unit, tuple(float(v) for v in _view_basis_6(sec_view, canonical_frame)["up"]))) < 0.70
    )
    return sec_view, needs_rot90


def _project_anchors_by_view(
    p1: Vec3,
    p2: Vec3,
    *,
    dim_type: str,
    nominal: float,
    axis_dir: Vec3 | None = None,
    center_3d: Vec3 | None = None,
    radius: float | None = None,
    prefer_side_linear: bool = False,
    prefer_view_normal: Vec3 | None = None,
    canonical_frame: Mapping[str, Any] | None = None,
    p1_face_bbox_3d: Sequence[float] | None = None,
    p2_face_bbox_3d: Sequence[float] | None = None,
    is_internal_feature: bool | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str], str]:
    """Compute true-length orthographic anchors on all 6 canonical views and pick best view."""
    anchors_by_view: dict[str, dict[str, Any]] = {}
    scored_views: list[tuple[float, str]] = []

    # Preserve primary view priority (front > top > right > back > bottom > left)
    # while unlocking all 6 true ISO third-angle canonical views.
    _circ_base = {"front": 2.00, "top": 2.00, "right": 2.00, "back": 1.85, "bottom": 1.80, "left": 1.80}
    _side_base_pref = {"front": 3.20, "top": 2.80, "right": 2.80, "back": 2.65, "bottom": 2.55, "left": 2.55}
    _side_base_norm = {"front": 1.60, "top": 1.40, "right": 1.40, "back": 1.32, "bottom": 1.25, "left": 1.25}
    _lin_base = {"front": 1.50, "back": 1.35, "top": 1.30, "right": 1.10, "bottom": 1.05, "left": 1.02}

    for view_name in ORTHO_VIEWS:
        basis = _view_basis_6(view_name, canonical_frame)
        normal = tuple(float(v) for v in basis["normal"])
        if dim_type == "DIAMETER" and axis_dir is not None and center_3d is not None and radius is not None:
            align = abs(_dot(_unit(axis_dir), normal))
            c2 = _project_point_6(center_3d, view_name, canonical_frame)
            if align >= 0.995:
                # True circular view: full-span circular diameter
                a1 = (c2[0] - radius, c2[1])
                a2 = (c2[0] + radius, c2[1])
                anchors_by_view[view_name] = {
                    "mode": "CIRCULAR_DIAMETER",
                    "center": [c2[0], c2[1]],
                    "radius": float(radius),
                    "p1": [a1[0], a1[1]],
                    "p2": [a2[0], a2[1]],
                    "projected_length": float(radius * 2.0),
                }
                scored_views.append((_circ_base[view_name] + align, view_name))
            elif align <= 0.08:
                # True side-view cylinder: perpendicular to projected cylinder axis
                ax_end = (center_3d[0] + axis_dir[0], center_3d[1] + axis_dir[1], center_3d[2] + axis_dir[2])
                p_ax = _project_point_6(ax_end, view_name, canonical_frame)
                dx, dy = p_ax[0] - c2[0], p_ax[1] - c2[1]
                ax_len = math.hypot(dx, dy)
                if ax_len > 1e-6:
                    # Perpendicular in 2D view plane
                    px, py = -dy / ax_len, dx / ax_len
                    a1 = (c2[0] - radius * px, c2[1] - radius * py)
                    a2 = (c2[0] + radius * px, c2[1] + radius * py)
                    anchors_by_view[view_name] = {
                        "mode": "SIDE_LINEAR_DIAMETER",
                        "center": [c2[0], c2[1]],
                        "radius": float(radius),
                        "p1": [a1[0], a1[1]],
                        "p2": [a2[0], a2[1]],
                        "projected_length": float(radius * 2.0),
                    }
                    # On rotational shafts (prefer_side_linear=True), draw step diameters on the side view
                    # so each segment's diameter & tolerance points unambiguously to its own axial station!
                    bonus = _side_base_pref[view_name] if prefer_side_linear else _side_base_norm[view_name]
                    scored_views.append((bonus, view_name))
        else:
            q1 = _project_point_6(p1, view_name, canonical_frame)
            q2 = _project_point_6(p2, view_name, canonical_frame)
            proj_len = math.hypot(q2[0] - q1[0], q2[1] - q1[1])
            if dim_type in ("RADIUS", "CHAMFER"):
                if nominal > 1e-6:
                    anchors_by_view[view_name] = {
                        "mode": dim_type,
                        "p1": [q1[0], q1[1]],
                        "p2": [q2[0], q2[1]],
                        "projected_length": proj_len,
                    }
                    b_rc = 1.20 if view_name == "front" else (1.00 if view_name in ("back", "top", "right") else 0.90)
                    scored_views.append((b_rc, view_name))
            elif dim_type == "ANGULAR":
                if axis_dir is not None and abs(_dot(_unit(axis_dir), normal)) < 0.90:
                    continue
                mid = (0.5 * (q1[0] + q2[0]), 0.5 * (q1[1] + q2[1]))
                base_ang = math.degrees(math.atan2(q2[1] - q1[1], q2[0] - q1[0])) if proj_len > 1e-4 else 0.0
                anchors_by_view[view_name] = {
                    "mode": "ANGULAR_RAYS",
                    "center": [mid[0], mid[1]],
                    "angle_start_deg": round(base_ang, 3),
                    "angle_end_deg": round(base_ang + float(nominal), 3),
                    "radius": max(4.0, 0.5 * proj_len),
                    "p1": [q1[0], q1[1]],
                    "p2": [q2[0], q2[1]],
                    "projected_length": proj_len,
                }
                b_ang = 1.30 if view_name == "front" else (1.10 if view_name in ("back", "top", "right") else 0.95)
                scored_views.append((b_ang, view_name))
            elif nominal > 1e-6 and abs(proj_len - nominal) <= max(0.03, nominal * 0.015):
                lin_anc: dict[str, Any] = {
                    "mode": "TRUE_LINEAR",
                    "p1": [q1[0], q1[1]],
                    "p2": [q2[0], q2[1]],
                    "projected_length": proj_len,
                }
                if p1_face_bbox_3d is not None and len(p1_face_bbox_3d) == 6:
                    lin_anc["p1_span_2d"] = _project_bbox_3d_to_2d_span(p1_face_bbox_3d, view_name, canonical_frame)
                if p2_face_bbox_3d is not None and len(p2_face_bbox_3d) == 6:
                    lin_anc["p2_span_2d"] = _project_bbox_3d_to_2d_span(p2_face_bbox_3d, view_name, canonical_frame)
                if is_internal_feature is not None:
                    lin_anc["anchor_scope"] = "LOCAL_FEATURE" if is_internal_feature else "ENVELOPE"
                anchors_by_view[view_name] = lin_anc
                bonus = _lin_base[view_name]
                if prefer_view_normal is not None:
                    pvn_u = _unit(prefer_view_normal)
                    if abs(_dot(normal, pvn_u)) >= 0.90:
                        # Strongly prefer the orthographic view looking straight into circular hole mouths
                        bonus += 0.80 if view_name in ("front", "top", "right") else 0.55
                scored_views.append((bonus, view_name))

    scored_views.sort(key=lambda item: (-item[0], ORTHO_VIEWS.index(item[1])))
    supported = [v for _, v in scored_views] or ["front"]
    preferred = supported[0]
    return anchors_by_view, supported, preferred


def _default_side_for_view(anchors: dict[str, Any] | None, *, prefer_top: bool = False) -> str:
    if not anchors:
        return "TOP" if prefer_top else "BOTTOM"
    p1 = anchors.get("p1")
    p2 = anchors.get("p2")
    if not p1 or not p2:
        return "TOP" if prefer_top else "BOTTOM"
    dx = abs(float(p2[0]) - float(p1[0]))
    dy = abs(float(p2[1]) - float(p1[1]))
    if dy > dx * 1.25:
        return "RIGHT"
    return "TOP" if prefer_top else "BOTTOM"


def _make_verified_intent(
    *,
    intent_id: str,
    name: str,
    category: str,
    source_layer: str,
    feature_family: str,
    measurement_role: str,
    dim_type: str,
    nominal_value: float,
    unit: str,
    prefix: str,
    face_ids: Sequence[str],
    p1_3d: Vec3,
    p2_3d: Vec3,
    display_geometry: dict[str, Any],
    axis_dir: Vec3 | None = None,
    center_3d: Vec3 | None = None,
    radius: float | None = None,
    priority: int = 50,
    prefer_top: bool = False,
    prefer_side_linear: bool = False,
    prefer_view_normal: Vec3 | None = None,
    side_override: str | None = None,
    extra: dict[str, Any] | None = None,
    canonical_frame: Mapping[str, Any] | None = None,
    p1_face_bbox_3d: Sequence[float] | None = None,
    p2_face_bbox_3d: Sequence[float] | None = None,
    is_internal_feature: bool | None = None,
) -> dict[str, Any]:
    anchors_by_view, supported_views, preferred_view = _project_anchors_by_view(
        p1_3d,
        p2_3d,
        dim_type=dim_type,
        nominal=nominal_value,
        axis_dir=axis_dir,
        center_3d=center_3d,
        radius=radius,
        prefer_side_linear=prefer_side_linear,
        prefer_view_normal=prefer_view_normal,
        canonical_frame=canonical_frame,
        p1_face_bbox_3d=p1_face_bbox_3d,
        p2_face_bbox_3d=p2_face_bbox_3d,
        is_internal_feature=is_internal_feature,
    )
    default_side = side_override or _default_side_for_view(anchors_by_view.get(preferred_view), prefer_top=prefer_top)
    checks = [
        {"name": "nominal_positive_finite", "passed": bool(math.isfinite(nominal_value) and nominal_value > 1e-4)},
        {"name": "has_true_view_projection", "passed": len(anchors_by_view) > 0},
        {"name": "face_identity_bound", "passed": len(face_ids) > 0 or measurement_role.startswith("OVERALL") or measurement_role == "REVOLVED_ENVELOPE_OD"},
    ]
    all_ok = all(c["passed"] for c in checks)
    payload: dict[str, Any] = {
        "intent_id": intent_id,
        "rule_id": intent_id,
        "name": name,
        "category": category,
        "source_layer": source_layer,
        "feature_family": feature_family,
        "measurement_role": measurement_role,
        "dim_type": dim_type,
        "nominal_value": round(float(nominal_value), 6),
        "unit": unit,
        "default_prefix": prefix,
        "label": f"{prefix}{nominal_value:.2f}" if unit == "mm" else f"{nominal_value:.2f}°",
        "face_ids": list(dict.fromkeys(face_ids)),
        "axis_dir": list(axis_dir) if axis_dir is not None else None,
        "center_3d": list(center_3d) if center_3d is not None else None,
        "radius": float(radius) if radius is not None else None,
        "p1_3d": [float(v) for v in p1_3d],
        "p2_3d": [float(v) for v in p2_3d],
        "preferred_view": preferred_view,
        "recommended_view": preferred_view,
        "supported_views": list(supported_views),
        "available_views": list(supported_views),
        "default_views": [preferred_view],
        "default_side": default_side,
        "anchors_by_view": anchors_by_view,
        "display_geometry": display_geometry,
        "priority": priority,
        "verification": {
            "status": "AUTO_VERIFIED" if all_ok else "REVIEW_REQUIRED",
            "checks": checks,
        },
        "source_engine": "v3_aag",
    }
    if p1_face_bbox_3d is not None and len(p1_face_bbox_3d) == 6:
        payload["p1_face_bbox_3d"] = [float(v) for v in p1_face_bbox_3d]
    if p2_face_bbox_3d is not None and len(p2_face_bbox_3d) == 6:
        payload["p2_face_bbox_3d"] = [float(v) for v in p2_face_bbox_3d]
    if is_internal_feature is not None:
        payload["is_internal_feature"] = bool(is_internal_feature)
        payload["anchor_scope"] = "LOCAL_FEATURE" if is_internal_feature else "ENVELOPE"
    if extra:
        payload.update(extra)
    return payload


def _extract_radial_angles_optional(
    shape: Any,
    aag: BRepAAG,
    classification: dict[str, Any],
    canonical_frame: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Reuse proven radial slot/band angular detector on any rotationally symmetric part."""
    fam = str(classification.get("part_family") or "").upper()
    if fam not in ("IMPELLER_BLADE", "CASING_RING") and not classification.get("is_rotationally_symmetric"):
        return []
    if fam == "SHAFT":
        return []
    from auto_2d_drawing.drawing_projection import view_basis as _raw_view_basis
    from auto_2d_drawing.view_projector import ViewProjector

    try:
        views = ViewProjector().project_all_views(shape, view_names=["front", "top", "right"])
        best_view_raw = None
        best_res = None
        best_score = -1
        for vname, vdata in views.items():
            res = detect_radial_pattern_bands(vdata)
            score = int(res.get("pattern_count") or len(res.get("patterns") or []))
            if res.get("resolved") and score > best_score:
                best_score = score
                best_view_raw = vname
                best_res = res
        if not best_res or not best_view_raw:
            return []

        # Map raw ViewProjector view onto its equivalent canonical view (e.g. Y-axis disk raw "top" -> canonical "front")
        raw_n = tuple(float(v) for v in _raw_view_basis(best_view_raw)["normal"])
        best_view = best_view_raw
        for cand_v in ("front", "top", "right"):
            cn = _view_basis_6(cand_v, canonical_frame)["normal"]
            if abs(_dot(raw_n, cn)) >= 0.92:
                best_view = cand_v
                break

        best_res["view"] = best_view
        rules = build_radial_band_candidate_rules(best_res, best_view)
        out: list[dict[str, Any]] = []
        frame_eff = canonical_frame or DEFAULT_CANONICAL_FRAME
        ez_vec = _view_basis_6("front", frame_eff)["normal"]
        ex_vec = _view_basis_6("front", frame_eff)["right"]
        ey_vec = _view_basis_6("front", frame_eff)["up"]

        # Compute hub-relative axial midpoint along canonical ez (not skewed by protruding pressed shafts)
        ext_in_plane = max(
            abs(_dot(aag.size, ex_vec)) if False else max(aag.size[0], aag.size[1], aag.size[2]),
            1.0,
        )
        hub_cyls_ax = sorted(
            [
                f for f in aag.faces.values()
                if f.surface_type == "CYLINDER"
                and f.axis_origin
                and f.axis_dir
                and abs(_dot(f.axis_dir, ez_vec)) > 0.95
                and (f.radius or 0.0) >= 0.15 * ext_in_plane
            ],
            key=lambda f: -(f.radius or 0.0),
        )
        if hub_cyls_ax:
            ax_vals_h = [
                _dot((x, y, z), ez_vec)
                for f in hub_cyls_ax
                for x in (f.bbox_min[0], f.bbox_max[0])
                for y in (f.bbox_min[1], f.bbox_max[1])
                for z in (f.bbox_min[2], f.bbox_max[2])
            ]
            ax_mid = 0.5 * (min(ax_vals_h) + max(ax_vals_h))
        else:
            ax_mid = _dot(aag.center, ez_vec)

        hub_org = (
            tuple(float(v) for v in hub_cyls_ax[0].axis_origin)
            if (hub_cyls_ax and hub_cyls_ax[0].axis_origin is not None)
            else tuple(float(v) for v in aag.center)
        )
        # Outer radius in canonical (ex, ey) plane
        c_corners = [
            (x, y, z)
            for x in (aag.bbox_min[0], aag.bbox_max[0])
            for y in (aag.bbox_min[1], aag.bbox_max[1])
            for z in (aag.bbox_min[2], aag.bbox_max[2])
        ]
        u_span = max(_dot(p, ex_vec) for p in c_corners) - min(_dot(p, ex_vec) for p in c_corners)
        v_span = max(_dot(p, ey_vec) for p in c_corners) - min(_dot(p, ey_vec) for p in c_corners)
        outer_part_r = 0.5 * max(u_span, v_span, 1.0)

        radial_wall_faces: list[tuple[float, float, Any]] = []  # (r_in_plane, axial_coord, face)
        for f in aag.faces.values():
            if f.surface_type == "PLANE" and f.outward_normal is not None and abs(_dot(f.outward_normal, ez_vec)) < 0.25:
                rel_f = _sub(f.center, hub_org)
                du_f, dv_f = _dot(rel_f, ex_vec), _dot(rel_f, ey_vec)
                r_f = math.hypot(du_f, dv_f)
                if 0.08 * outer_part_r <= r_f <= 0.92 * outer_part_r:
                    nu_f, nv_f = _dot(f.outward_normal, ex_vec), _dot(f.outward_normal, ey_vec)
                    nlen = math.hypot(nu_f, nv_f)
                    d_orig = abs(du_f * nu_f + dv_f * nv_f) / max(nlen, 1e-9)
                    if d_orig < 1.5:
                        radial_wall_faces.append((r_f, _dot(f.center, ez_vec), f))

        # Split radial walls into outer vs inner radial bands dynamically using midpoint of radial span
        if radial_wall_faces:
            r_min_w = min(x[0] for x in radial_wall_faces)
            r_max_w = max(x[0] for x in radial_wall_faces)
            r_split = 0.5 * (r_min_w + r_max_w) if (r_max_w - r_min_w) > 2.5 else 0.0
            outer_walls = [x for x in radial_wall_faces if x[0] >= r_split]
            inner_walls = [x for x in radial_wall_faces if x[0] < r_split] or outer_walls
        else:
            outer_walls, inner_walls = [], []

        outer_band_ax_vals = [x[1] for x in outer_walls]
        outer_face_side = "back" if (outer_band_ax_vals and (sum(outer_band_ax_vals) / len(outer_band_ax_vals)) < ax_mid) else "front"

        c2_front = _project_point_6(hub_org, "front", frame_eff)
        c2_back = _project_point_6(hub_org, "back", frame_eff)

        def _find_real_slot_pair(
            wall_list: list[tuple[float, float, Any]],
            view_name: str,
            c2_v: tuple[float, float],
            target_gap_deg: float,
            prefer_deg: float,
        ) -> tuple[float, float, float, float] | None:
            """Return (a0, a1, mid_deg, r_anchor) of the real 3D slot pair closest to prefer_deg (e.g. -90° 6 o'clock)."""
            if len(wall_list) < 2:
                return None
            # Group radial walls by similar radial distance (within 2.0mm) so we only pair walls on the SAME slot ring!
            rings: list[list[tuple[float, float, Any]]] = []
            for item in sorted(wall_list, key=lambda t: t[0]):
                if not rings or abs(item[0] - rings[-1][0][0]) > 2.0:
                    rings.append([item])
                else:
                    rings[-1].append(item)
            best: tuple[float, float, float, float] | None = None
            for ring in rings:
                if len(ring) < 4:
                    continue
                proj_walls: list[tuple[float, float]] = []
                for r3, _z, f in ring:
                    q = _project_point_6(f.center, view_name, frame_eff)
                    ang = math.degrees(math.atan2(q[1] - c2_v[1], q[0] - c2_v[0]))
                    proj_walls.append((ang, r3))
                proj_walls.sort(key=lambda t: t[0])
                dedup: list[tuple[float, float]] = []
                for ang, r3 in proj_walls:
                    if not dedup or abs(ang - dedup[-1][0]) > 0.6:
                        dedup.append((ang, r3))
                if len(dedup) < 2:
                    continue
                for i in range(len(dedup)):
                    a_s, r_s = dedup[i]
                    a_e, r_e = dedup[(i + 1) % len(dedup)]
                    gap = (a_e - a_s) % 360.0
                    if abs(gap - target_gap_deg) <= 1.5:
                        mid = a_s + 0.5 * gap
                        d_pref = abs(((mid - prefer_deg + 180.0) % 360.0) - 180.0)
                        cand = (d_pref, a_s, a_s + gap, 0.5 * (r_s + r_e))
                        if best is None or cand[0] < best[0]:
                            best = cand
            if best is None:
                return None
            _, a_start, a_end, r_anc = best
            return (a_start, a_end, 0.5 * (a_start + a_end), r_anc)

        # Group rules so slot_width (e.g. 13-20.00°) and slot_half (e.g. 10.00°) SHARE the exact same
        # real 3D radial slot straddling a cardinal centerline — with extension lines anchored directly on the slot walls!
        opp_best = _OPPOSITE_VIEW.get(best_view)
        for idx, r in enumerate(rules, start=1):
            val = float(r.get("nominal_value") or 0.0)
            if val <= 0.1:
                continue
            rid = str(r.get("rule_id") or f"radial_angle_{idx:02d}")
            name_s = str(r.get("name") or f"徑向槽角度 {val:.2f}°")
            sem_s = str(r.get("semantic") or "RADIAL_PATTERN_ANGLE").upper()
            ftype_s = str(r.get("feature_type") or "").upper()
            is_phase = (ftype_s == "RADIAL_BAND_PHASE_ANGLE") or ("PHASE" in sem_s) or ("PHASE" in rid.upper())
            is_harmonic = (ftype_s == "RADIAL_BAND_HARMONIC_ANGLE") or ("HARMONIC" in sem_s) or ("HARMONIC" in rid.upper())
            is_outer = (
                ("外圈" in name_s)
                or ("OUTER" in rid.upper())
                or ("OUTER" in str(r.get("pattern_role") or "").upper())
            )
            is_half = ("半角" in name_s) or ("HALF" in rid.upper()) or ("HALF" in sem_s)
            is_elem = (ftype_s == "RADIAL_SLOT_ELEMENT_ANGLE") or ("ELEMENT_ANGLE" in rid.upper()) or ("ELEMENT_ANGLE" in sem_s)
            is_width = (not is_phase) and (not is_harmonic) and (not is_elem) and (("角寬" in name_s) or ("WIDTH" in rid.upper()) or ("FULL_ANGLE" in rid.upper()) or ("GAP_ANGLE" in sem_s and not is_half))
            is_pitch = (ftype_s == "RADIAL_BAND_PITCH_ANGLE") or ("PITCH" in rid.upper()) or ("PITCH" in sem_s)

            # Parse pattern count ONLY for counted slot width/pitch/harmonic angles — NEVER put count on single half/phase angles!
            if is_half or is_phase:
                pat_cnt = 1
            else:
                pat_cnt = int(r.get("count") or r.get("pattern_count") or 1)
                if pat_cnt <= 1 and is_width:
                    import re as _re
                    m_cnt = _re.search(r"(\d{1,2})\s*[-xX×]", name_s)
                    if m_cnt:
                        pat_cnt = int(m_cnt.group(1))
                pat_cnt = enforce_physical_pattern_count(pat_cnt, val)

            if is_phase:
                arc_r = outer_part_r + 5.0
                role = "RADIAL_BAND_PHASE_ANGLE"
            elif is_harmonic:
                arc_r = outer_part_r + 15.0
                role = "RADIAL_BAND_HARMONIC_ANGLE"
            elif is_elem:
                arc_r = outer_part_r + 6.0
                role = "RADIAL_SLOT_ELEMENT_ANGLE"
            elif is_width:
                arc_r = outer_part_r + 7.5
                role = "RADIAL_SLOT_WIDTH_ANGLE"
            elif is_half:
                arc_r = outer_part_r + 2.0
                role = "RADIAL_SLOT_HALF_ANGLE"
            else:
                arc_r = outer_part_r + (13.0 if is_outer else 10.0)
                role = "RADIAL_PATTERN_ANGLE"

            wall_band = outer_walls if is_outer else inner_walls
            pref_v = outer_face_side if (is_outer and best_view in ("front", "back")) else ("front" if best_view == "front" else best_view)
            f_side = outer_face_side if is_outer else ("front" if outer_face_side == "back" else "back")
            if best_view in ("front", "back"):
                view_center_pairs = [("front", c2_front), ("back", c2_back)]
            elif opp_best:
                view_center_pairs = [
                    (best_view, _project_point_6(aag.center, best_view, frame_eff)),
                    (opp_best, _project_point_6(aag.center, opp_best, frame_eff)),
                ]
            else:
                view_center_pairs = [(best_view, _project_point_6(aag.center, best_view, frame_eff))]

            ref_r = float(r.get("reference_radius") or 0.0)
            raw_vb = _raw_view_basis(best_view_raw)
            u_raw = tuple(float(x) for x in raw_vb["right"])
            v_raw = tuple(float(x) for x in raw_vb["up"])
            raw_cand_pairs: list[tuple[float, float]] = []
            for cp in (r.get("candidate_ray_pairs") or []):
                if isinstance(cp, (list, tuple)) and len(cp) >= 2:
                    raw_cand_pairs.append((float(cp[0]), float(cp[1])))
            if not raw_cand_pairs and r.get("start_angle") is not None and r.get("end_angle") is not None:
                raw_cand_pairs.append((float(r["start_angle"]), float(r["end_angle"])))

            def _map_raw_pair_to_view(
                pa_deg: float, pb_deg: float, target_vn: str
            ) -> tuple[float, float]:
                cvb = _view_basis_6(target_vn, frame_eff)
                uc = tuple(float(x) for x in cvb["right"])
                vc = tuple(float(x) for x in cvb["up"])
                m00, m01 = _dot(u_raw, uc), _dot(v_raw, uc)
                m10, m11 = _dot(u_raw, vc), _dot(v_raw, vc)
                det = m00 * m11 - m01 * m10

                def _xf(deg: float) -> float:
                    rd = math.radians(deg)
                    cx, cy = math.cos(rd), math.sin(rd)
                    return math.degrees(math.atan2(m10 * cx + m11 * cy, m00 * cx + m01 * cy)) % 360.0

                na0 = _xf(pa_deg)
                na1 = _xf(pb_deg)
                if det < 0.0:
                    na0, na1 = na1, na0
                sw = (na1 - na0) % 360.0
                if sw > 180.0:
                    na0, na1 = na1, na0
                    sw = (na1 - na0) % 360.0
                return (round(na0, 4), round((na0 + sw) % 360.0, 4))

            anchors_ang: dict[str, Any] = {}
            for vn, c2_v in view_center_pairs:
                sym_fallback = -90.0 if is_outer else 90.0
                r_anchor_v: float | None = ref_r if ref_r > 1.0 else None
                mapped_pairs_v: list[list[float]] = []
                for pa_r, pb_r in raw_cand_pairs:
                    ma0, ma1 = _map_raw_pair_to_view(pa_r, pb_r, vn)
                    mapped_pairs_v.append([ma0, ma1])

                if is_phase or is_harmonic:
                    if mapped_pairs_v:
                        a0 = float(mapped_pairs_v[0][0])
                        sw_m = (float(mapped_pairs_v[0][1]) - a0) % 360.0
                        a1 = a0 + (sw_m if 0.1 < sw_m <= 180.0 else val)
                    else:
                        a0 = float(r.get("start_angle") if r.get("start_angle") is not None else 0.0)
                        a1 = a0 + val
                        if vn != best_view:
                            a0 = (180.0 - a1) % 360.0
                            a1 = a0 + val
                elif is_width:
                    found = _find_real_slot_pair(wall_band, vn, c2_v, val, prefer_deg=sym_fallback)
                    if found is not None:
                        a0, a1, _mid, r_anchor_v = found
                        if [round(a0 % 360.0, 4), round(a1 % 360.0, 4)] not in mapped_pairs_v:
                            mapped_pairs_v.insert(0, [round(a0 % 360.0, 4), round(a1 % 360.0, 4)])
                    elif mapped_pairs_v:
                        a0 = float(mapped_pairs_v[0][0])
                        sw_m = (float(mapped_pairs_v[0][1]) - a0) % 360.0
                        a1 = a0 + (sw_m if 0.1 < sw_m <= 180.0 else val)
                    else:
                        a0, a1 = sym_fallback - val * 0.5, sym_fallback + val * 0.5
                elif is_half:
                    # Match the exact parent full-width slot (2 * val) so half_angle shares its EXACT wall ray & centerline!
                    found = _find_real_slot_pair(wall_band, vn, c2_v, val * 2.0, prefer_deg=sym_fallback)
                    if found is not None:
                        a0, _a1_full, mid_v, r_anchor_v = found
                        a1 = mid_v
                        if [round(a0 % 360.0, 4), round(a1 % 360.0, 4)] not in mapped_pairs_v:
                            mapped_pairs_v.insert(0, [round(a0 % 360.0, 4), round(a1 % 360.0, 4)])
                    elif mapped_pairs_v:
                        a0 = float(mapped_pairs_v[0][0])
                        sw_m = (float(mapped_pairs_v[0][1]) - a0) % 360.0
                        a1 = a0 + (sw_m if 0.1 < sw_m <= 180.0 else val)
                    else:
                        a0, a1 = sym_fallback - val, sym_fallback
                else:
                    # Pitch / element angle (e.g. 12-30.00°, 10-30.00°): use real 3D slot/rib centers!
                    if mapped_pairs_v:
                        a0 = float(mapped_pairs_v[0][0])
                        sw_m = (float(mapped_pairs_v[0][1]) - a0) % 360.0
                        a1 = a0 + (sw_m if 0.1 < sw_m <= 180.0 else val)
                    else:
                        a0, a1 = sym_fallback, sym_fallback + val
                    if r_anchor_v is None and wall_band:
                        r_anchor_v = sum(x[0] for x in wall_band) / len(wall_band)
                ang_payload: dict[str, Any] = {
                    "mode": "ANGULAR_RAYS",
                    "center": [float(c2_v[0]), float(c2_v[1])],
                    "angle_start_deg": float(a0),
                    "angle_end_deg": float(a1),
                    "radius": float(arc_r),
                }
                if mapped_pairs_v:
                    ang_payload["candidate_ray_pairs"] = mapped_pairs_v
                if r_anchor_v is not None and r_anchor_v > 1.0:
                    ang_payload["r_anchor"] = float(r_anchor_v)
                anchors_ang[vn] = ang_payload

            ordered_views = [pref_v] + [vn for vn, _ in view_center_pairs if vn != pref_v]
            out.append({
                "intent_id": rid,
                "rule_id": rid,
                "name": name_s,
                "category": "angle",
                "source_layer": "LAYER_2B_RADIAL",
                "feature_family": "RADIAL_SLOT_PATTERN",
                "measurement_role": role,
                "radial_feature_type": ftype_s or ("RADIAL_BAND_PITCH_ANGLE" if is_pitch else role),
                "dim_type": "ANGULAR",
                "nominal_value": round(val, 6),
                "unit": "deg",
                "default_prefix": "",
                "label": f"{pat_cnt}-{val:.2f}°" if pat_cnt >= 2 else f"{val:.2f}°",
                "pattern_count": pat_cnt,
                "reference_radius": round(ref_r, 4) if ref_r > 0.0 else None,
                "band_index": int(r.get("band_index") or idx),
                "cold_start_opt_out": bool(r.get("cold_start_opt_out")),
                "face_side": f_side,
                "face_ids": [],
                "preferred_view": pref_v,
                "recommended_view": pref_v,
                "supported_views": ordered_views,
                "available_views": ordered_views,
                "default_views": [pref_v],
                "default_side": "RIGHT" if is_harmonic else ("BOTTOM" if is_outer else "TOP"),
                "anchors_by_view": anchors_ang,
                "display_geometry": {
                    "kind": "bbox",
                    "center": list(aag.center),
                    "size": [aag.size[0] * 0.65, aag.size[1] * 0.65, aag.size[2] * 0.3],
                },
                "priority": 88 if (is_outer and (is_width or is_half)) else (86 if is_pitch else (72 if is_harmonic else (70 if is_phase else 84))),
                "verification": {
                    "status": "AUTO_VERIFIED",
                    "checks": [{"name": "radial_band_resolved", "passed": True}],
                },
                "source_engine": "v3_aag",
                "radial_rule_payload": r,
            })
        return out
    except Exception as exc:
        logger.warning("Radial band pattern extraction failed: %s", exc)
        return []


def build_structural_signature(
    aag: BRepAAG,
    classification: dict[str, Any],
    intents: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Compact rotation-invariant structural fingerprint for Clone-from-Similar-Drawing."""
    dims_sorted = sorted(float(v) for v in aag.size)
    diameters = sorted(
        round(float(i["nominal_value"]), 2)
        for i in intents
        if i.get("dim_type") == "DIAMETER"
    )
    roles: dict[str, int] = {}
    for i in intents:
        r = str(i.get("measurement_role") or "UNKNOWN")
        roles[r] = roles.get(r, 0) + 1
    return {
        "part_family": classification.get("part_family", "GENERAL_MECHANICAL"),
        "part_subfamily": classification.get("part_subfamily", classification.get("part_family", "GENERAL_MECHANICAL")),
        "sorted_bbox_mm": [round(v, 3) for v in dims_sorted],
        "face_count": len(aag.faces),
        "cyl_hole_count": aag.summary()["cylinder_breakdown"]["concave_holes"],
        "cyl_shaft_count": aag.summary()["cylinder_breakdown"]["convex_shafts"],
        "diameters_mm": diameters[:16],
        "role_histogram": roles,
    }


def build_v3_analysis(shape: Any, aag: BRepAAG | None = None) -> dict[str, Any]:
    """Run full V3 AAG analysis and produce unified native DimensionIntents (Zero Bridge)."""
    graph = aag or BRepAAG(shape)
    primitives = extract_all_primitives(graph, shape=shape)
    semantics = extract_semantics(graph, primitives)
    classification = semantics["classification"]
    raw_canonical_frame = compute_canonical_frame(shape, graph, classification)
    _part_fam_ib = str(classification.get("part_family") or "").upper()
    _raw_kind_ib = str(raw_canonical_frame.get("orientation_kind") or "").upper()
    _is_rot_ib = (
        _part_fam_ib in ("IMPELLER_BLADE", "SHAFT", "CASING_RING")
        or _raw_kind_ib in ("ROTATIONAL_DISK", "ROTATIONAL_SHAFT")
        or bool(classification.get("is_rotationally_symmetric"))
    )
    if _is_rot_ib:
        canonical_frame = raw_canonical_frame
    else:
        try:
            from .frame_alignment_v5 import compute_orthogonal_frame_v5

            canonical_frame = compute_orthogonal_frame_v5(
                shape,
                graph,
                classification,
                base_frame=raw_canonical_frame,
            )
        except Exception:
            canonical_frame = raw_canonical_frame

    intents: list[dict[str, Any]] = []
    covered_cyl_fids: set[str] = set()
    is_shaft_part = (
        str(classification.get("part_family") or "").upper() == "SHAFT"
        or canonical_frame.get("orientation_kind") == "ROTATIONAL_SHAFT"
    )
    front_mid_x = float(_project_point_6(graph.center, "front", canonical_frame)[0])

    def _shaft_diam_side(pt_3d: Vec3) -> str | None:
        if not is_shaft_part:
            return None
        px = float(_project_point_6(pt_3d, "front", canonical_frame)[0])
        return "LEFT" if px < front_mid_x else "RIGHT"

    # --- Layer 2B: Stepped Shaft Chains ---
    for chain in semantics["shaft_chains"]:
        cid = chain["id"]
        ax = chain["axis_dir"]
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"{cid}.overall_length",
            name=f"軸總長 {chain['overall_length']:.2f} mm",
            category="shaft",
            source_layer="LAYER_2B_SHAFT",
            feature_family="SOLID_SHAFT",
            measurement_role="SHAFT_OVERALL_LENGTH",
            dim_type="LINEAR",
            nominal_value=chain["overall_length"],
            unit="mm",
            prefix="",
            face_ids=chain["face_ids"],
            p1_3d=chain["p_overall_start"],
            p2_3d=chain["p_overall_end"],
            axis_dir=ax,
            display_geometry={
                "kind": "linear_span",
                "start": list(chain["p_overall_start"]),
                "end": list(chain["p_overall_end"]),
                "radius": max(chain["max_diameter"] * 0.55, 0.5),
            },
            priority=98,
            prefer_top=True,
        ))
        for seg in chain["segments"]:
            s_idx = seg["segment_index"]
            cyl: LogicalCylinder = seg["cylinder"]
            covered_cyl_fids.update(seg["face_ids"])
            is_groove = seg["is_groove"]
            diam_role = "GROOVE_DIAMETER" if is_groove else "SHAFT_SEGMENT_DIAMETER"
            len_role = "GROOVE_WIDTH" if is_groove else "SHAFT_SEGMENT_LENGTH"
            # Diameter on shaft segment
            seed = (1.0, 0.0, 0.0) if abs(ax[0]) < 0.8 else (0.0, 1.0, 0.0)
            u = _unit((
                seed[1] * ax[2] - seed[2] * ax[1],
                seed[2] * ax[0] - seed[0] * ax[2],
                seed[0] * ax[1] - seed[1] * ax[0],
            ))
            c = cyl.center
            r = cyl.radius
            intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
                intent_id=f"{cid}.segment_{s_idx:02d}.outer_diameter",
                name=f"{'卡簧槽徑' if is_groove else '軸段外徑'} #{s_idx} Ø{seg['diameter']:.2f}",
                category="shaft",
                source_layer="LAYER_2B_SHAFT",
                feature_family="SOLID_SHAFT",
                measurement_role=diam_role,
                dim_type="DIAMETER",
                nominal_value=seg["diameter"],
                unit="mm",
                prefix="%%c",
                face_ids=seg["face_ids"],
                p1_3d=(c[0] - r * u[0], c[1] - r * u[1], c[2] - r * u[2]),
                p2_3d=(c[0] + r * u[0], c[1] + r * u[1], c[2] + r * u[2]),
                axis_dir=ax,
                center_3d=c,
                radius=r,
                display_geometry={
                    "kind": "cylinder_span",
                    "center": list(c),
                    "axis_dir": list(ax),
                    "radius": r,
                    "length": max(seg["length"], 0.3),
                    "is_concave": False,
                },
                priority=92 if not is_groove else 88,
                prefer_top=True,
                prefer_side_linear=is_shaft_part,
                side_override=_shaft_diam_side(c),
                extra={"segment_index": s_idx, "is_groove": is_groove},
            ))
            # Axial length on segment
            if seg["length"] >= 0.2:
                intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
                    intent_id=f"{cid}.segment_{s_idx:02d}.axial_length",
                    name=f"{'槽寬' if is_groove else '軸段長'} #{s_idx} {seg['length']:.2f} mm",
                    category="shaft",
                    source_layer="LAYER_2B_SHAFT",
                    feature_family="SOLID_SHAFT",
                    measurement_role=len_role,
                    dim_type="LINEAR",
                    nominal_value=seg["length"],
                    unit="mm",
                    prefix="",
                    face_ids=seg["face_ids"],
                    p1_3d=seg["p_start"],
                    p2_3d=seg["p_end"],
                    axis_dir=ax,
                    display_geometry={
                        "kind": "linear_span",
                        "start": list(seg["p_start"]),
                        "end": list(seg["p_end"]),
                        "radius": max(r * 0.4, 0.35),
                    },
                    priority=86 if seg["length"] >= 0.8 else 74,
                    prefer_top=False,
                    extra={"segment_index": s_idx, "is_groove": is_groove},
                ))
            # Datum End-Face -> Groove Far-Shoulder Locator Distance (standard shaft groove positioning)
            if is_groove and chain["overall_length"] > 2.0:
                d_to_lo = abs(seg["t_start"] - chain["t_min"])
                d_to_hi = abs(chain["t_max"] - seg["t_end"])
                if d_to_lo <= d_to_hi:
                    loc_dist = abs(seg["t_end"] - chain["t_min"])
                    loc_p1, loc_p2 = chain["p_overall_start"], seg["p_end"]
                else:
                    loc_dist = abs(chain["t_max"] - seg["t_start"])
                    loc_p1, loc_p2 = seg["p_start"], chain["p_overall_end"]
                if 0.3 <= loc_dist < chain["overall_length"] * 0.65:
                    intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
                        intent_id=f"{cid}.segment_{s_idx:02d}.groove_end_locator",
                        name=f"端面至卡簧槽定位距 #{s_idx} {loc_dist:.2f} mm",
                        category="shaft",
                        source_layer="LAYER_2B_SHAFT",
                        feature_family="SOLID_SHAFT",
                        measurement_role="GROOVE_END_LOCATOR",
                        dim_type="LINEAR",
                        nominal_value=loc_dist,
                        unit="mm",
                        prefix="",
                        face_ids=seg["face_ids"],
                        p1_3d=loc_p1,
                        p2_3d=loc_p2,
                        axis_dir=ax,
                        display_geometry={
                            "kind": "linear_span",
                            "start": list(loc_p1),
                            "end": list(loc_p2),
                            "radius": max(r * 0.45, 0.35),
                        },
                        priority=72,
                        prefer_top=False,
                        extra={"segment_index": s_idx, "is_groove": True},
                    ))

    # --- Layer 2B: Annular Composites (Casings / Hubs / Sleeves) ---
    for ann in semantics["annular_composites"]:
        aid = ann["id"]
        inner: LogicalCylinder = ann["inner_cylinder"]
        outer: LogicalCylinder = ann["outer_cylinder"]
        ax = ann["axis_dir"]
        covered_cyl_fids.update(inner.face_ids)
        covered_cyl_fids.update(outer.face_ids)
        seed = (1.0, 0.0, 0.0) if abs(ax[0]) < 0.8 else (0.0, 1.0, 0.0)
        u = _unit((
            seed[1] * ax[2] - seed[2] * ax[1],
            seed[2] * ax[0] - seed[0] * ax[2],
            seed[0] * ax[1] - seed[1] * ax[0],
        ))
        # Outer Diameter
        c = outer.center
        ro = outer.radius
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"{aid}.outer_diameter",
            name=f"環形外徑 Ø{outer.diameter:.2f}",
            category="annular",
            source_layer="LAYER_2B_ANNULAR",
            feature_family="ANNULAR_COMPOSITE",
            measurement_role="ANNULAR_OUTER_DIAMETER",
            dim_type="DIAMETER",
            nominal_value=outer.diameter,
            unit="mm",
            prefix="%%c",
            face_ids=outer.face_ids,
            p1_3d=(c[0] - ro * u[0], c[1] - ro * u[1], c[2] - ro * u[2]),
            p2_3d=(c[0] + ro * u[0], c[1] + ro * u[1], c[2] + ro * u[2]),
            axis_dir=ax,
            center_3d=c,
            radius=ro,
            display_geometry={
                "kind": "cylinder_span",
                "center": list(c),
                "axis_dir": list(ax),
                "radius": ro,
                "length": max(outer.axial_length, 0.5),
                "is_concave": False,
            },
            priority=96,
            prefer_top=True,
        ))
        # Inner Diameter
        ci = inner.center
        ri = inner.radius
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"{aid}.inner_diameter",
            name=f"環形內徑 Ø{inner.diameter:.2f}",
            category="annular",
            source_layer="LAYER_2B_ANNULAR",
            feature_family="ANNULAR_COMPOSITE",
            measurement_role="ANNULAR_INNER_DIAMETER",
            dim_type="DIAMETER",
            nominal_value=inner.diameter,
            unit="mm",
            prefix="%%c",
            face_ids=inner.face_ids,
            p1_3d=(ci[0] - ri * u[0], ci[1] - ri * u[1], ci[2] - ri * u[2]),
            p2_3d=(ci[0] + ri * u[0], ci[1] + ri * u[1], ci[2] + ri * u[2]),
            axis_dir=ax,
            center_3d=ci,
            radius=ri,
            display_geometry={
                "kind": "cylinder_span",
                "center": list(ci),
                "axis_dir": list(ax),
                "radius": ri,
                "length": max(inner.axial_length, 0.5),
                "is_concave": True,
            },
            priority=95,
            prefer_top=True,
        ))
        # Radial Wall Thickness
        p_w1 = (c[0] + ri * u[0], c[1] + ri * u[1], c[2] + ri * u[2])
        p_w2 = (c[0] + ro * u[0], c[1] + ro * u[1], c[2] + ro * u[2])
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"{aid}.wall_thickness",
            name=f"環壁厚度 {ann['wall_thickness']:.2f} mm",
            category="thickness",
            source_layer="LAYER_2B_ANNULAR",
            feature_family="ANNULAR_COMPOSITE",
            measurement_role="RADIAL_WALL_THICKNESS",
            dim_type="LINEAR",
            nominal_value=ann["wall_thickness"],
            unit="mm",
            prefix="",
            face_ids=ann["face_ids"],
            p1_3d=p_w1,
            p2_3d=p_w2,
            axis_dir=u,
            display_geometry={"kind": "linear_span", "start": list(p_w1), "end": list(p_w2), "radius": 0.4},
            priority=89,
            prefer_top=True,
        ))
        # Overall Shell Height (includes bottom flange, e.g. 14.90 mm on cup casings)
        if ann.get("overall_height", 0.0) >= 0.4 and abs(ann["overall_height"] - ann["axial_height"]) > 0.15:
            org = ann["axis_origin"]
            # Full solid axial span endpoints along axis_dir
            solid_faces = [f for f in graph.faces.values() if f.solid_index == ann["solid_index"]]
            ext_vals = [
                _dot(_sub((x, y, z), org), ax)
                for f in solid_faces
                for x in (f.bbox_min[0], f.bbox_max[0])
                for y in (f.bbox_min[1], f.bbox_max[1])
                for z in (f.bbox_min[2], f.bbox_max[2])
            ]
            t0, t1 = min(ext_vals), max(ext_vals)
            p_full_0 = (org[0] + t0 * ax[0], org[1] + t0 * ax[1], org[2] + t0 * ax[2])
            p_full_1 = (org[0] + t1 * ax[0], org[1] + t1 * ax[1], org[2] + t1 * ax[2])
            intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
                intent_id=f"{aid}.overall_height",
                name=f"殼體全高 {ann['overall_height']:.2f} mm",
                category="annular",
                source_layer="LAYER_2B_ANNULAR",
                feature_family="ANNULAR_COMPOSITE",
                measurement_role="ANNULAR_OVERALL_HEIGHT",
                dim_type="LINEAR",
                nominal_value=ann["overall_height"],
                unit="mm",
                prefix="",
                face_ids=outer.face_ids,
                p1_3d=p_full_0,
                p2_3d=p_full_1,
                axis_dir=ax,
                display_geometry={
                    "kind": "linear_span",
                    "start": list(p_full_0),
                    "end": list(p_full_1),
                    "radius": max(ro * 0.2, 0.4),
                },
                priority=94,
                prefer_top=True,
            ))
        # Axial Height (cylindrical wall segment)
        if ann["axial_height"] >= 0.4:
            intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
                intent_id=f"{aid}.axial_height",
                name=f"殼體高度 {ann['axial_height']:.2f} mm",
                category="step",
                source_layer="LAYER_2B_ANNULAR",
                feature_family="ANNULAR_COMPOSITE",
                measurement_role="ANNULAR_AXIAL_HEIGHT",
                dim_type="LINEAR",
                nominal_value=ann["axial_height"],
                unit="mm",
                prefix="",
                face_ids=outer.face_ids,
                p1_3d=ann["p_lo"],
                p2_3d=ann["p_hi"],
                axis_dir=ax,
                display_geometry={
                    "kind": "linear_span",
                    "start": list(ann["p_lo"]),
                    "end": list(ann["p_hi"]),
                    "radius": max(ro * 0.2, 0.4),
                },
                priority=91,
                prefer_top=False,
            ))

    # --- Layer 2A: Generic Hole Patterns (PCD / Rectangular / Linear) ---
    for pat in primitives["hole_patterns"]:
        pid = pat["id"]
        kind = pat["pattern_kind"]
        ax = pat["axis_dir"]
        cnt = pat["count"]
        d_hole = pat["hole_diameter"]
        c0 = pat["centers_3d"][0]
        r0 = d_hole / 2.0
        seed = (1.0, 0.0, 0.0) if abs(ax[0]) < 0.8 else (0.0, 1.0, 0.0)
        u = _unit((
            seed[1] * ax[2] - seed[2] * ax[1],
            seed[2] * ax[0] - seed[0] * ax[2],
            seed[0] * ax[1] - seed[1] * ax[0],
        ))
        # Representative hole diameter with count prefix
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"{pid}.hole_diameter",
            name=f"{cnt}×孔徑 Ø{d_hole:.2f} ({kind})",
            category="hole",
            source_layer="LAYER_2A_PATTERN",
            feature_family=kind,
            measurement_role="PATTERN_HOLE_DIAMETER",
            dim_type="DIAMETER",
            nominal_value=d_hole,
            unit="mm",
            prefix=f"{cnt}x%%c",
            face_ids=pat["face_ids"],
            p1_3d=(c0[0] - r0 * u[0], c0[1] - r0 * u[1], c0[2] - r0 * u[2]),
            p2_3d=(c0[0] + r0 * u[0], c0[1] + r0 * u[1], c0[2] + r0 * u[2]),
            axis_dir=ax,
            center_3d=c0,
            radius=r0,
            display_geometry={"kind": "point_set", "points": [list(p) for p in pat["centers_3d"]], "radius": max(r0, 0.5)},
            priority=90,
            prefer_top=True,
            extra={
                "pattern_count": cnt,
                "hole_depth_type": pat.get("hole_depth_type", "THROUGH"),
                "is_through": bool(pat.get("is_through", True)),
                "is_blind": bool(pat.get("is_blind", False)),
                "blind_depth_mm": pat.get("blind_depth_mm"),
                "metric_tap_hint": pat.get("metric_tap_hint"),
                "centers_3d": [[round(float(x), 4) for x in p] for p in pat["centers_3d"]],
            },
        ))
        if kind == "RECTANGULAR_HOLE_PATTERN":
            for label_dir, key_val, k1, k2 in (
                ("水平孔距", "pitch_x", "p_x1", "p_x2"),
                ("垂直孔距", "pitch_y", "p_y1", "p_y2"),
            ):
                p1, p2 = pat[k1], pat[k2]
                intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
                    intent_id=f"{pid}.{key_val}",
                    name=f"矩形孔群{label_dir} {pat[key_val]:.2f} mm",
                    category="hole",
                    source_layer="LAYER_2A_PATTERN",
                    feature_family=kind,
                    measurement_role="HOLE_PATTERN_PITCH",
                    dim_type="LINEAR",
                    nominal_value=pat[key_val],
                    unit="mm",
                    prefix="",
                    face_ids=pat["face_ids"],
                    p1_3d=p1,
                    p2_3d=p2,
                    axis_dir=_canonical_axis(_sub(p2, p1)),
                    display_geometry={"kind": "linear_span", "start": list(p1), "end": list(p2), "radius": 0.45},
                    priority=88,
                    prefer_view_normal=ax,
                    extra={"hole_axis_dir": [float(ax[0]), float(ax[1]), float(ax[2])]},
                ))
        elif kind == "CIRCULAR_PCD_PATTERN":
            _allow_pcd_ib = (
                _is_rot_ib
                or bool(pat.get("has_concentric_outer_flange"))
                or cnt >= 5
            )
            if not _allow_pcd_ib:
                continue
            intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
                intent_id=f"{pid}.pcd_diameter",
                name=f"圓周孔群節圓 PCD Ø{pat['pcd_diameter']:.2f}",
                category="hole",
                source_layer="LAYER_2A_PATTERN",
                feature_family=kind,
                measurement_role="HOLE_PATTERN_PCD",
                dim_type="DIAMETER",
                nominal_value=pat["pcd_diameter"],
                unit="mm",
                prefix="PCD %%c",
                face_ids=pat["face_ids"],
                p1_3d=pat["pcd_p1"],
                p2_3d=pat["pcd_p2"],
                axis_dir=ax,
                center_3d=pat["pcd_center_3d"],
                radius=pat["pcd_diameter"] / 2.0,
                display_geometry={"kind": "point_set", "points": [list(p) for p in pat["centers_3d"]], "radius": max(r0, 0.5)},
                priority=89,
            ))
            # Universal circular bolt-circle angular pitch (e.g. 3×120°, 6×60°, 9×40°)
            if cnt >= 3:
                pitch_deg = round(360.0 / cnt, 2)
                # Pick opposing circular view pair where axis is perpendicular to view plane
                ang_view = None
                for vn in ("front", "top", "right"):
                    vn_n = _view_basis_6(vn, canonical_frame)["normal"]
                    if abs(_dot(ax, vn_n)) >= 0.92:
                        ang_view = vn
                        break
                if ang_view is not None:
                    opp_v = _OPPOSITE_VIEW.get(ang_view)
                    pcd_views = [ang_view] + ([opp_v] if opp_v else [])
                    pcd_anchors: dict[str, Any] = {}
                    for vn_p in pcd_views:
                        c2d = _project_point_6(pat["pcd_center_3d"], vn_p, canonical_frame)
                        h_angles = sorted(
                            math.degrees(math.atan2(_project_point_6(hp, vn_p, canonical_frame)[1] - c2d[1], _project_point_6(hp, vn_p, canonical_frame)[0] - c2d[0])) % 360.0
                            for hp in pat["centers_3d"]
                        )
                        a0 = h_angles[0] if h_angles else 0.0
                        a1 = a0 + pitch_deg
                        if len(h_angles) >= 2:
                            best_pair = (h_angles[0], h_angles[1])
                            best_err = abs((h_angles[1] - h_angles[0]) - pitch_deg)
                            for idx_h in range(len(h_angles) - 1):
                                err_h = abs((h_angles[idx_h + 1] - h_angles[idx_h]) - pitch_deg)
                                if err_h < best_err:
                                    best_err = err_h
                                    best_pair = (h_angles[idx_h], h_angles[idx_h + 1])
                            if best_err <= 2.5:
                                a0, a1 = best_pair
                        pcd_anchors[vn_p] = {
                            "mode": "ANGULAR_RAYS",
                            "center": [float(c2d[0]), float(c2d[1])],
                            "angle_start_deg": float(a0),
                            "angle_end_deg": float(a1),
                            "radius": float(pat["pcd_diameter"] * 0.5),
                            "r_anchor": float(pat["pcd_diameter"] * 0.5),
                        }
                    intents.append({
                        "intent_id": f"{pid}.pitch_angle",
                        "rule_id": f"{pid}.pitch_angle",
                        "name": f"圓周孔群等分角 {cnt}×{pitch_deg:.2f}°",
                        "category": "angle",
                        "source_layer": "LAYER_2A_PATTERN",
                        "feature_family": kind,
                        "measurement_role": "HOLE_PATTERN_ANGLE",
                        "dim_type": "ANGULAR",
                        "nominal_value": pitch_deg,
                        "unit": "deg",
                        "default_prefix": "",
                        "label": f"{cnt}x {pitch_deg:.2f}°",
                        "pattern_count": cnt,
                        "face_ids": list(dict.fromkeys(pat["face_ids"])),
                        "preferred_view": ang_view,
                        "recommended_view": ang_view,
                        "supported_views": pcd_views,
                        "available_views": pcd_views,
                        "default_views": [ang_view],
                        "default_side": "TOP",
                        "anchors_by_view": pcd_anchors,
                        "display_geometry": {"kind": "point_set", "points": [list(p) for p in pat["centers_3d"]], "radius": max(r0, 0.5)},
                        "priority": 82,
                        "verification": {"status": "AUTO_VERIFIED", "checks": [{"name": "pcd_pitch_angle", "passed": True}]},
                        "source_engine": "v3_aag",
                    })
        elif kind == "LINEAR_HOLE_PATTERN" and pat.get("span_distance", 0.0) > 0.2:
            p1, p2 = pat["p1"], pat["p2"]
            dv = _sub(p2, p1)
            span_d = float(pat["span_distance"])
            abs_dv = (abs(dv[0]), abs(dv[1]), abs(dv[2]))
            # Engineering drafting rule (ISO/ASME/CNS):
            # - Axis-aligned hole spans (within ~10° of X/Y/Z) -> emit direct HOLE_PATTERN_PITCH.
            # - Diagonal hole pairs (e.g. 50.98 x 61.78 on a stamping dish) -> NEVER emit a 45° slanted hypotenuse!
            #   Decompose cleanly into orthogonal X/Y/Z hole-to-hole coordinate spans instead.
            if max(abs_dv) >= span_d * 0.985:
                intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
                    intent_id=f"{pid}.span",
                    name=f"孔群中心距 {span_d:.2f} mm",
                    category="hole",
                    source_layer="LAYER_2A_PATTERN",
                    feature_family=kind,
                    measurement_role="HOLE_PATTERN_PITCH",
                    dim_type="LINEAR",
                    nominal_value=span_d,
                    unit="mm",
                    prefix="",
                    face_ids=pat["face_ids"],
                    p1_3d=p1,
                    p2_3d=p2,
                    axis_dir=_canonical_axis(dv),
                    display_geometry={"kind": "linear_span", "start": list(p1), "end": list(p2), "radius": 0.45},
                    priority=84,
                    prefer_view_normal=ax,
                    extra={"hole_axis_dir": [float(ax[0]), float(ax[1]), float(ax[2])]},
                ))
            else:
                ax_labels = ("X", "Y", "Z")
                for ax_i, ax_mag in enumerate(abs_dv):
                    if ax_mag < 2.0:
                        continue
                    p2_orth = list(p1)
                    p2_orth[ax_i] = p2[ax_i]
                    p2_orth_t = (float(p2_orth[0]), float(p2_orth[1]), float(p2_orth[2]))
                    ax_vec = (1.0 if ax_i == 0 else 0.0, 1.0 if ax_i == 1 else 0.0, 1.0 if ax_i == 2 else 0.0)
                    intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
                        intent_id=f"{pid}.span_{ax_labels[ax_i].lower()}",
                        name=f"孔群 {ax_labels[ax_i]} 軸中心距 {ax_mag:.2f} mm",
                        category="hole",
                        source_layer="LAYER_2A_PATTERN",
                        feature_family=kind,
                        measurement_role="HOLE_PATTERN_PITCH",
                        dim_type="LINEAR",
                        nominal_value=float(ax_mag),
                        unit="mm",
                        prefix="",
                        face_ids=pat["face_ids"],
                        p1_3d=p1,
                        p2_3d=p2_orth_t,
                        axis_dir=ax_vec,
                        display_geometry={"kind": "linear_span", "start": list(p1), "end": list(p2_orth_t), "radius": 0.45},
                        priority=83,
                        prefer_view_normal=ax,
                        extra={"hole_axis_dir": [float(ax[0]), float(ax[1]), float(ax[2])]},
                    ))

    # --- Layer 2A: Remaining Standalone Holes / Bosses (Fallback Guarantee) ---
    standalone_count = 0
    for cyl in sorted(primitives["cylinders"], key=lambda c: (-c.diameter, -c.axial_length)):
        if any(fid in covered_cyl_fids for fid in cyl.face_ids):
            continue
        if cyl.diameter < 0.3 or cyl.axial_length < 0.15:
            continue
        standalone_count += 1
        if standalone_count > 16:
            break
        ax = cyl.axis_dir
        seed = (1.0, 0.0, 0.0) if abs(ax[0]) < 0.8 else (0.0, 1.0, 0.0)
        u = _unit((
            seed[1] * ax[2] - seed[2] * ax[1],
            seed[2] * ax[0] - seed[0] * ax[2],
            seed[0] * ax[1] - seed[1] * ax[0],
        ))
        c = cyl.center
        r = cyl.radius
        role = "HOLE_DIAMETER" if cyl.is_concave else "BOSS_DIAMETER"
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{cyl.cylinder_id}.diameter",
            name=f"{'通孔' if cyl.is_through else ('內孔' if cyl.is_concave else '圓柱凸台')} Ø{cyl.diameter:.2f}",
            category="hole" if cyl.is_concave else "shaft",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="GENERIC_CYLINDER",
            measurement_role=role,
            dim_type="DIAMETER",
            nominal_value=cyl.diameter,
            unit="mm",
            prefix="%%c",
            face_ids=cyl.face_ids,
            p1_3d=(c[0] - r * u[0], c[1] - r * u[1], c[2] - r * u[2]),
            p2_3d=(c[0] + r * u[0], c[1] + r * u[1], c[2] + r * u[2]),
            axis_dir=ax,
            center_3d=c,
            radius=r,
            display_geometry={
                "kind": "cylinder_span",
                "center": list(c),
                "axis_dir": list(ax),
                "radius": r,
                "length": max(cyl.axial_length, 0.4),
                "is_concave": cyl.is_concave,
            },
            priority=76 if cyl.is_concave else 70,
            extra={"is_through": cyl.is_through},
        ))

    # --- Layer 2A: Universal Conical / Chamfer End-Face Circular Edges (e.g. tapered shaft tips, countersink rims) ---
    for cec in primitives.get("conical_end_circles", [])[:10]:
        ax = cec["axis_dir"]
        seed = (1.0, 0.0, 0.0) if abs(ax[0]) < 0.8 else (0.0, 1.0, 0.0)
        u = _unit((
            seed[1] * ax[2] - seed[2] * ax[1],
            seed[2] * ax[0] - seed[0] * ax[2],
            seed[0] * ax[1] - seed[1] * ax[0],
        ))
        c = cec["center"]
        r = float(cec["radius"])
        d_val = float(cec["diameter"])
        is_conc = bool(cec["is_concave"])
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{cec['id']}.diameter",
            name=f"{'錐孔端徑' if is_conc else '錐面端圓徑'} Ø{d_val:.2f}",
            category="hole" if is_conc else "shaft",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="CONICAL_END_CIRCLE",
            measurement_role="CONICAL_END_HOLE_DIAMETER" if is_conc else "CONICAL_END_DIAMETER",
            dim_type="DIAMETER",
            nominal_value=d_val,
            unit="mm",
            prefix="%%c",
            face_ids=cec["face_ids"],
            p1_3d=(c[0] - r * u[0], c[1] - r * u[1], c[2] - r * u[2]),
            p2_3d=(c[0] + r * u[0], c[1] + r * u[1], c[2] + r * u[2]),
            axis_dir=ax,
            center_3d=c,
            radius=r,
            display_geometry={
                "kind": "cylinder_span",
                "center": list(c),
                "axis_dir": list(ax),
                "radius": r,
                "length": max(r * 0.25, 0.25),
                "is_concave": is_conc,
            },
            priority=70,
            prefer_side_linear=(is_shaft_part and not is_conc),
            side_override=_shaft_diam_side(c) if (is_shaft_part and not is_conc) else None,
        ))

    # --- Layer 2A: Shallow Circular Recesses / Bosses / Orbital Pitch Circles (cold_start_opt_out=True) ---
    for shc in primitives.get("shallow_circles", []):
        ax = shc["axis_dir"]
        seed = (1.0, 0.0, 0.0) if abs(ax[0]) < 0.8 else (0.0, 1.0, 0.0)
        u = _unit((
            seed[1] * ax[2] - seed[2] * ax[1],
            seed[2] * ax[0] - seed[0] * ax[2],
            seed[0] * ax[1] - seed[1] * ax[0],
        ))
        c = shc["center"]
        r = float(shc["radius"])
        d_val = float(shc["diameter"])
        is_conc = bool(shc.get("is_concave", True))
        sh_kind = str(shc.get("kind") or "SHALLOW_CYLINDER")
        lbl_zh = (
            "偏心特徵節圓徑"
            if sh_kind == "ORBITAL_RECESS_PCD"
            else ("淺圓凹槽徑" if is_conc else "淺圓凸台徑")
        )
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{shc['id']}.diameter",
            name=f"{lbl_zh} Ø{d_val:.2f}",
            category="hole" if is_conc else "shaft",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="CIRCULAR_BOSS_OR_RECESS",
            measurement_role="SHALLOW_CIRCULAR_DIAMETER",
            dim_type="DIAMETER",
            nominal_value=d_val,
            unit="mm",
            prefix="%%c",
            face_ids=shc["face_ids"],
            p1_3d=(c[0] - r * u[0], c[1] - r * u[1], c[2] - r * u[2]),
            p2_3d=(c[0] + r * u[0], c[1] + r * u[1], c[2] + r * u[2]),
            axis_dir=ax,
            center_3d=c,
            radius=r,
            display_geometry={
                "kind": "cylinder_span",
                "center": list(c),
                "axis_dir": list(ax),
                "radius": r,
                "length": max(float(shc.get("depth") or 0.15), 0.15),
                "is_concave": is_conc,
            },
            priority=62,
            extra={
                "shallow_kind": sh_kind,
                "shallow_depth": float(shc.get("depth") or 0.0),
                "cold_start_opt_out": True,
            },
        ))

    # --- Layer 2A: Universal Oblong / Stadium Slots, Keyways & Locating Tabs (L = d_c + 2R, W = 2R) ---
    for sl in primitives.get("oblong_slots", []):
        covered_cyl_fids.update(sl["face_ids"])
        if not sl.get("is_pattern_rep", True):
            continue
        sl_id = sl["id"]
        sl_cnt = int(sl.get("pattern_count") or 1)
        sl_pref = f"{sl_cnt}-" if sl_cnt >= 2 else ""
        sl_kind_zh = "腰形槽" if sl.get("is_concave", True) else "腰形凸塊/卡扣"
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{sl_id}.length",
            name=f"{sl_kind_zh}總長 {sl_pref}{sl['length']:.2f} mm",
            category="slot",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="OBLONG_SLOT",
            measurement_role="OBLONG_SLOT_LENGTH",
            dim_type="LINEAR",
            nominal_value=sl["length"],
            unit="mm",
            prefix=sl_pref,
            face_ids=sl["face_ids"],
            p1_3d=sl["p_len_1"],
            p2_3d=sl["p_len_2"],
            axis_dir=sl["u_len"],
            display_geometry={"kind": "linear_span", "start": list(sl["p_len_1"]), "end": list(sl["p_len_2"]), "radius": sl["radius"]},
            priority=88,
            prefer_top=True,
            is_internal_feature=True,
            extra={
                "pattern_count": sl_cnt,
                "cold_start_opt_out": not sl.get("is_concave", True),
            },
        ))
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{sl_id}.width",
            name=f"{sl_kind_zh}寬 {sl_pref}{sl['width']:.2f} mm",
            category="slot",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="OBLONG_SLOT",
            measurement_role="OBLONG_SLOT_WIDTH",
            dim_type="LINEAR",
            nominal_value=sl["width"],
            unit="mm",
            prefix=sl_pref,
            face_ids=sl["face_ids"],
            p1_3d=sl["p_wid_1"],
            p2_3d=sl["p_wid_2"],
            axis_dir=sl["u_wid"],
            display_geometry={"kind": "linear_span", "start": list(sl["p_wid_1"]), "end": list(sl["p_wid_2"]), "radius": sl["radius"]},
            priority=87,
            prefer_top=True,
            is_internal_feature=True,
            extra={
                "pattern_count": sl_cnt,
                "cold_start_opt_out": not sl.get("is_concave", True),
            },
        ))

    # --- Layer 2A: Parallel Planar Thickness & Span Pairs ---
    _main_pp = [p for p in primitives["planar_pairs"] if not str(p.get("role") or "").startswith("CONCAVE_NOTCH")][:44]
    _notch_pp = [p for p in primitives["planar_pairs"] if str(p.get("role") or "").startswith("CONCAVE_NOTCH")][:6]
    for pair in _main_pp + _notch_pp:
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{pair['id']}",
            name=f"{'板厚/壁厚' if pair['is_thin_wall'] else '平行面間距'} {pair['distance']:.2f} mm",
            category="thickness" if pair["is_thin_wall"] else "step",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="PLANAR_PAIR",
            measurement_role=pair["role"],
            dim_type="LINEAR",
            nominal_value=pair["distance"],
            unit="mm",
            prefix="",
            face_ids=pair["face_ids"],
            p1_3d=pair["p1"],
            p2_3d=pair["p2"],
            axis_dir=pair["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(pair["p1"]), "end": list(pair["p2"]), "radius": 0.4},
            priority=82 if pair["is_thin_wall"] else 68,
            p1_face_bbox_3d=pair.get("p1_face_bbox_3d"),
            p2_face_bbox_3d=pair.get("p2_face_bbox_3d"),
            is_internal_feature=pair.get("is_internal_feature"),
        ))

    # --- Layer 2A (V5.4): Universal Periodic Outer Blade-Tip / Tooth-Land Width ---
    for btip in primitives.get("blade_tips", [])[:4]:
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{btip['id']}",
            name=f"葉尖/齒頂厚 {btip['distance']:.2f} mm",
            category="thickness",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="BLADE_TIP",
            measurement_role="BLADE_TIP_WIDTH",
            dim_type="LINEAR",
            nominal_value=float(btip["distance"]),
            unit="mm",
            prefix="",
            face_ids=btip["face_ids"],
            p1_3d=btip["p1"],
            p2_3d=btip["p2"],
            axis_dir=btip["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(btip["p1"]), "end": list(btip["p2"]), "radius": 0.3},
            priority=80,
            p1_face_bbox_3d=btip.get("p1_face_bbox_3d"),
            p2_face_bbox_3d=btip.get("p2_face_bbox_3d"),
            is_internal_feature=False,
            extra={
                "blade_count": int(btip.get("blade_count") or 0),
                "cold_start_opt_out": True,
            },
        ))

    # --- Layer 2A: Universal Revolved Outer Envelope Diameters (e.g. sculpted impeller tips, lobed rotors) ---
    for rod in primitives.get("revolved_ods", []):
        d_val = float(rod["diameter"])
        r_val = float(rod["radius"])
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{rod['id']}.diameter",
            name=f"旋轉包絡外徑 Ø{d_val:.2f}",
            category="annular",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="REVOLVED_ENVELOPE",
            measurement_role="REVOLVED_ENVELOPE_OD",
            dim_type="DIAMETER",
            nominal_value=d_val,
            unit="mm",
            prefix="%%c",
            face_ids=[],
            p1_3d=rod["p1"],
            p2_3d=rod["p2"],
            axis_dir=rod["axis_dir"],
            center_3d=rod["center"],
            radius=r_val,
            display_geometry={
                "kind": "cylinder_span",
                "center": list(rod["center"]),
                "axis_dir": list(rod["axis_dir"]),
                "radius": r_val,
                "length": max(r_val * 0.12, 0.5),
                "is_concave": False,
            },
            priority=93,
            prefer_top=(rod.get("tag") != "bot_tip"),
            extra={"revolved_tag": rod.get("tag"), "prefer_section_linear": True},
        ))

    # --- Layer 2A: Universal Datum-to-Feature Linear Spans (sheet metal, housing steps & ribs) ---
    for dspan in primitives.get("datum_spans", [])[:30]:
        ds_role = str(dspan["role"])
        ds_label = (
            "基準孔位距"
            if ds_role == "DATUM_HOLE_COORD"
            else (
                "微階深/孔深"
                if ds_role == "COAXIAL_FINE_STEP"
                else ("基準階高" if ds_role == "DATUM_STEP_SPAN" else "基準跨距")
            )
        )
        is_opt_out = bool(dspan.get("cold_start_opt_out") or float(dspan["distance"]) < 1.50)
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{dspan['id']}",
            name=f"{ds_label} {dspan['distance']:.2f} mm",
            category="step",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="DATUM_SPAN",
            measurement_role=ds_role,
            dim_type="LINEAR",
            nominal_value=dspan["distance"],
            unit="mm",
            prefix="",
            face_ids=dspan["face_ids"],
            p1_3d=dspan["p1"],
            p2_3d=dspan["p2"],
            axis_dir=dspan["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(dspan["p1"]), "end": list(dspan["p2"]), "radius": 0.4},
            priority=66 if ds_role == "DATUM_STEP_SPAN" else (61 if is_opt_out else 64),
            extra={"cold_start_opt_out": is_opt_out} if is_opt_out else None,
            p1_face_bbox_3d=dspan.get("p1_face_bbox_3d"),
            p2_face_bbox_3d=dspan.get("p2_face_bbox_3d"),
            is_internal_feature=dspan.get("is_internal_feature"),
        ))

    # --- Layer 2A: Universal Non-Orthogonal Planar Dihedral Angles (e.g. 4-45° corner bevels, angled ribs) ---
    for pang in primitives.get("planar_angles", []):
        ed = pang["edge_dir"]
        ang_view = None
        for vn in ("front", "top", "right"):
            if abs(_dot(ed, _view_basis_6(vn, canonical_frame)["normal"])) >= 0.90:
                ang_view = vn
                break
        if ang_view is None:
            continue
        opp_v = _OPPOSITE_VIEW.get(ang_view)
        ang_views = [ang_view] + ([opp_v] if opp_v else [])
        target_a = float(pang["angle_deg"])
        dihedral_anchors: dict[str, Any] = {}
        for vn_d in ang_views:
            vb = _view_basis_6(vn_d, canonical_frame)
            # Project plane tangent directions perpendicular to normals onto view (u, v)
            def _plane_dir_2d(normal_3d: Vec3, _vb: dict[str, tuple[float, float, float]] = vb) -> tuple[float, float]:
                tx = ed[1] * normal_3d[2] - ed[2] * normal_3d[1]
                ty = ed[2] * normal_3d[0] - ed[0] * normal_3d[2]
                tz = ed[0] * normal_3d[1] - ed[1] * normal_3d[0]
                u_c = _dot((tx, ty, tz), _vb["right"])
                v_c = _dot((tx, ty, tz), _vb["up"])
                return (u_c, v_c)

            d1 = _plane_dir_2d(pang["na"])
            d2 = _plane_dir_2d(pang["nb"])
            if math.hypot(*d1) < 1e-4 or math.hypot(*d2) < 1e-4:
                continue
            a1_deg = math.degrees(math.atan2(d1[1], d1[0])) % 360.0
            a2_deg = math.degrees(math.atan2(d2[1], d2[0])) % 360.0
            best_pair = (a1_deg, a1_deg + target_a)
            best_diff = 999.0
            for s1 in (0.0, 180.0):
                for s2 in (0.0, 180.0):
                    p1a = (a1_deg + s1) % 360.0
                    p2a = (a2_deg + s2) % 360.0
                    sw = (p2a - p1a) % 360.0
                    if abs(sw - target_a) < best_diff:
                        best_diff = abs(sw - target_a)
                        best_pair = (p1a, p1a + sw)
            v2d = _project_point_6(pang["vertex"], vn_d, canonical_frame)
            dihedral_anchors[vn_d] = {
                "mode": "ANGULAR_RAYS",
                "center": [float(v2d[0]), float(v2d[1])],
                "angle_start_deg": float(best_pair[0]),
                "angle_end_deg": float(best_pair[1]),
                "radius": max(4.0, min(graph.size) * 0.25),
            }
        if not dihedral_anchors:
            continue
        valid_ang_views = [v for v in ang_views if v in dihedral_anchors]
        pcnt = int(pang.get("pattern_count") or 1)
        pref_cnt = f"{pcnt}x " if pcnt >= 2 else ""
        intents.append({
            "intent_id": f"prim_{pang['id']}",
            "rule_id": f"prim_{pang['id']}",
            "name": f"斜面夾角 {pref_cnt}{target_a:.2f}°",
            "category": "angle",
            "source_layer": "LAYER_2A_PRIMITIVE",
            "feature_family": "PLANAR_DIHEDRAL",
            "measurement_role": "PLANAR_DIHEDRAL_ANGLE",
            "dim_type": "ANGULAR",
            "nominal_value": target_a,
            "unit": "deg",
            "default_prefix": "",
            "label": f"{pref_cnt}{target_a:.2f}°",
            "pattern_count": pcnt,
            "face_ids": pang["face_ids"],
            "preferred_view": valid_ang_views[0],
            "recommended_view": valid_ang_views[0],
            "supported_views": valid_ang_views,
            "available_views": valid_ang_views,
            "default_views": [valid_ang_views[0]],
            "default_side": "TOP",
            "anchors_by_view": dihedral_anchors,
            "display_geometry": {"kind": "bbox", "center": list(pang["vertex"]), "size": [4.0, 4.0, 4.0]},
            "priority": 67,
            "verification": {"status": "AUTO_VERIFIED", "checks": [{"name": "planar_dihedral_resolved", "passed": True}]},
            "source_engine": "v3_aag",
        })

    # --- Layer 2A: Non-45° Conical Taper Axial Lengths (TRUE_LINEAR per ISO/CNS, e.g. 1.50 / 0.75 pilot noses) ---
    seen_tapers: set[int] = set()
    for tp in primitives.get("tapers", []):
        ax_len = float(tp["axial_length"])
        key = round(ax_len * 20)
        if key in seen_tapers:
            continue
        seen_tapers.add(key)
        if len(seen_tapers) > 8:
            break
        ang = float(tp["angle_deg"])
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{tp['id']}.axial_length",
            name=f"錐段軸向長 {ax_len:.2f} mm ({ang:.0f}°)",
            category="step",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="CONICAL_TAPER",
            measurement_role="TAPER_AXIAL_LENGTH",
            dim_type="LINEAR",
            nominal_value=ax_len,
            unit="mm",
            prefix="",
            face_ids=tp["face_ids"],
            p1_3d=tp["p_start"],
            p2_3d=tp["p_end"],
            axis_dir=tp["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(tp["p_start"]), "end": list(tp["p_end"]), "radius": 0.4},
            priority=74,
            prefer_top=False,
            extra={"angle_deg": ang},
        ))

    # --- Layer 2A: Chamfers & Fillets (Deduplicated by nominal value, generous candidate pool) ---
    seen_chamfers: set[tuple[int, int]] = set()
    for ch in primitives["chamfers"]:
        key = (round(ch["width"] * 25), round(ch["angle_deg"]))
        if key in seen_chamfers:
            continue
        seen_chamfers.add(key)
        if len(seen_chamfers) > 12:
            break
        w = ch["width"]
        ang = ch["angle_deg"]
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{ch['id']}",
            name=f"倒角 C{w:.2f} × {ang:.0f}°",
            category="chamfer",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="CHAMFER",
            measurement_role="CHAMFER_WIDTH",
            dim_type="CHAMFER",
            nominal_value=w,
            unit="mm",
            prefix="C",
            face_ids=ch["face_ids"],
            p1_3d=ch["center"],
            p2_3d=(ch["center"][0] + w, ch["center"][1], ch["center"][2]),
            display_geometry={"kind": "bbox", "center": list(ch["center"]), "size": list(ch["size"])},
            priority=60,
            extra={"angle_deg": ang},
        ))

    seen_fillets: set[int] = set()
    for fl in primitives["fillets"]:
        key = round(fl["radius"] * 50)
        if key in seen_fillets:
            continue
        seen_fillets.add(key)
        if len(seen_fillets) > 20:
            break
        r = fl["radius"]
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{fl['id']}",
            name=f"圓角 R{r:.2f}",
            category="fillet",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="FILLET_ROUND",
            measurement_role="FILLET_RADIUS",
            dim_type="RADIUS",
            nominal_value=r,
            unit="mm",
            prefix="R",
            face_ids=fl["face_ids"],
            p1_3d=fl["center"],
            p2_3d=(fl["center"][0] + r, fl["center"][1], fl["center"][2]),
            display_geometry={"kind": "bbox", "center": list(fl["center"]), "size": list(fl["size"])},
            priority=58,
        ))

    # --- Layer 2A: Overall Bounding Box Fallback (Frame-Aligned Orthogonal for Tilted Non-Rotational Parts!) ---
    bmin, bmax = graph.bbox_min, graph.bbox_max
    c_all = graph.center
    _ex_cf = tuple(float(v) for v in canonical_frame["ex"])
    _ey_cf = tuple(float(v) for v in canonical_frame["ey"])
    _ez_cf = tuple(float(v) for v in canonical_frame["ez"])
    _cf_world_aligned = all(
        max(abs(v[0]), abs(v[1]), abs(v[2])) >= 0.9998
        for v in (_ex_cf, _ey_cf, _ez_cf)
    )
    if _cf_world_aligned or _is_rot_ib:
        for axis_i, (tag, role) in enumerate((("W", "OVERALL_WIDTH_X"), ("H", "OVERALL_HEIGHT_Y"), ("D", "OVERALL_DEPTH_Z"))):
            span = graph.size[axis_i]
            if span <= 0.1:
                continue
            p1 = list(c_all)
            p2 = list(c_all)
            p1[axis_i] = bmin[axis_i]
            p2[axis_i] = bmax[axis_i]
            ax = tuple(1.0 if k == axis_i else 0.0 for k in range(3))
            intents.append(_make_verified_intent(
                canonical_frame=canonical_frame,
                intent_id=f"overall_{tag.lower()}",
                name=f"外形總尺寸 {tag} {span:.2f} mm",
                category="overall",
                source_layer="LAYER_2A_OVERALL",
                feature_family="OVERALL_BOUNDS",
                measurement_role=role,
                dim_type="LINEAR",
                nominal_value=span,
                unit="mm",
                prefix="",
                face_ids=[],
                p1_3d=tuple(p1),
                p2_3d=tuple(p2),
                axis_dir=ax,
                display_geometry={"kind": "linear_span", "start": p1, "end": p2, "radius": 0.4},
                priority=65,
                prefer_top=True,
            ))
    else:
        # Round-3 FIX 4: Compute analytically exact tight oriented extents strictly along the aligned
        # orthogonal (ex, ey, ez) triad via zero-copy TopLoc_Location + BRepBndLib.AddOptimal
        # (NEVER inflated world AABB corners!) so tilted CAD parts (e.g. 08_PLATE 66.80x72.20,
        # 10_NB_MODULE 187.88x108.37x135.75) emit exact 0.00° orthogonal spans in milliseconds!
        _cf_axes = (_ex_cf, _ey_cf, _ez_cf)
        _cf_los: list[float] | None = None
        _cf_his: list[float] | None = None
        if shape is not None:
            try:
                from OCC.Core.Bnd import Bnd_Box
                from OCC.Core.BRepBndLib import brepbndlib
                from OCC.Core.TopLoc import TopLoc_Location
                from OCC.Core.gp import gp_Trsf

                _trsf_cf = gp_Trsf()
                _trsf_cf.SetValues(
                    float(_ex_cf[0]), float(_ex_cf[1]), float(_ex_cf[2]), 0.0,
                    float(_ey_cf[0]), float(_ey_cf[1]), float(_ey_cf[2]), 0.0,
                    float(_ez_cf[0]), float(_ez_cf[1]), float(_ez_cf[2]), 0.0,
                )
                _moved_cf = shape.Moved(TopLoc_Location(_trsf_cf))
                _box_cf = Bnd_Box()
                brepbndlib.AddOptimal(_moved_cf, _box_cf, False, False)
                if not _box_cf.IsVoid():
                    _x0, _y0, _z0, _x1, _y1, _z1 = _box_cf.Get()
                    _cf_los = [float(_x0), float(_y0), float(_z0)]
                    _cf_his = [float(_x1), float(_y1), float(_z1)]
            except Exception:
                _cf_los = None
                _cf_his = None
        if _cf_los is None or _cf_his is None:
            _pts_cf = _sample_shape_points_3d(shape, graph)
            _cf_projs = [[_dot(p, ax_v) for p in _pts_cf] for ax_v in _cf_axes]
            _cf_los = [min(pv) for pv in _cf_projs]
            _cf_his = [max(pv) for pv in _cf_projs]
        _cf_mids = [0.5 * (lo + hi) for lo, hi in zip(_cf_los, _cf_his)]
        for axis_i, (tag, role) in enumerate((("W", "OVERALL_WIDTH_X"), ("H", "OVERALL_HEIGHT_Y"), ("D", "OVERALL_DEPTH_Z"))):
            span = float(_cf_his[axis_i] - _cf_los[axis_i])
            if span <= 0.1:
                continue
            coords_p1 = list(_cf_mids)
            coords_p2 = list(_cf_mids)
            coords_p1[axis_i] = _cf_los[axis_i]
            coords_p2[axis_i] = _cf_his[axis_i]
            p1 = (
                coords_p1[0] * _ex_cf[0] + coords_p1[1] * _ey_cf[0] + coords_p1[2] * _ez_cf[0],
                coords_p1[0] * _ex_cf[1] + coords_p1[1] * _ey_cf[1] + coords_p1[2] * _ez_cf[1],
                coords_p1[0] * _ex_cf[2] + coords_p1[1] * _ey_cf[2] + coords_p1[2] * _ez_cf[2],
            )
            p2 = (
                coords_p2[0] * _ex_cf[0] + coords_p2[1] * _ey_cf[0] + coords_p2[2] * _ez_cf[0],
                coords_p2[0] * _ex_cf[1] + coords_p2[1] * _ey_cf[1] + coords_p2[2] * _ez_cf[1],
                coords_p2[0] * _ex_cf[2] + coords_p2[1] * _ey_cf[2] + coords_p2[2] * _ez_cf[2],
            )
            ax = _canonical_axis(_cf_axes[axis_i])
            intents.append(_make_verified_intent(
                canonical_frame=canonical_frame,
                intent_id=f"overall_{tag.lower()}",
                name=f"外形總尺寸 {tag} {span:.2f} mm",
                category="overall",
                source_layer="LAYER_2A_OVERALL",
                feature_family="OVERALL_BOUNDS",
                measurement_role=role,
                dim_type="LINEAR",
                nominal_value=span,
                unit="mm",
                prefix="",
                face_ids=[],
                p1_3d=p1,
                p2_3d=p2,
                axis_dir=ax,
                display_geometry={"kind": "linear_span", "start": list(p1), "end": list(p2), "radius": 0.4},
                priority=65,
                prefer_top=True,
            ))

    # --- Layer 2A: Rectangular / Clip / Louver Slot Arrays (e.g. 8-3.20, 8-1.20, 5-2.80, 5-0.80) ---
    for sa in primitives.get("slot_arrays", []):
        sa_cnt = int(sa.get("count") or 0)
        sa_val = float(sa.get("span_mm") or 0.0)
        if sa_cnt < 2 or sa_cnt >= 10 or sa_val <= 0.2:
            continue
        sa_role = str(sa.get("role") or "SLOT_ARRAY_WIDTH")
        sa_lbl = "槽陣列寬" if sa_role == "SLOT_ARRAY_WIDTH" else "槽陣列長"
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"prim_{sa['id']}",
            name=f"{sa_lbl} {sa_cnt}-{sa_val:.2f} mm",
            category="slot",
            source_layer="LAYER_2A_PATTERN",
            feature_family="RECTANGULAR_SLOT_ARRAY",
            measurement_role=sa_role,
            dim_type="LINEAR",
            nominal_value=sa_val,
            unit="mm",
            prefix=f"{sa_cnt}-",
            face_ids=sa["face_ids"],
            p1_3d=sa["p1"],
            p2_3d=sa["p2"],
            axis_dir=sa["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(sa["p1"]), "end": list(sa["p2"]), "radius": 0.4},
            priority=82,
            p1_face_bbox_3d=sa.get("p1_face_bbox_3d"),
            p2_face_bbox_3d=sa.get("p2_face_bbox_3d"),
            is_internal_feature=True,
            extra={"pattern_count": sa_cnt, "cold_start_opt_out": True},
        ))

    # --- Layer 2A: Periodic Fin Stack Primitives (fin thickness T & fin pitch) ---
    fin_st = primitives.get("fin_stack")
    if isinstance(fin_st, dict) and int(fin_st.get("fin_count") or 0) >= 8:
        fin_t = float(fin_st["fin_thickness"])
        fin_p = float(fin_st["fin_pitch"])
        fin_n = int(fin_st["fin_count"])
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id="prim_fin_stack.thickness",
            name=f"鰭片厚度 T={fin_t:.2f} mm ({fin_n}片)",
            category="thickness",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="FIN_STACK",
            measurement_role="FIN_THICKNESS",
            dim_type="LINEAR",
            nominal_value=fin_t,
            unit="mm",
            prefix="T=",
            face_ids=fin_st["thick_face_ids"],
            p1_3d=fin_st["p_thick_1"],
            p2_3d=fin_st["p_thick_2"],
            axis_dir=fin_st["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(fin_st["p_thick_1"]), "end": list(fin_st["p_thick_2"]), "radius": 0.2},
            priority=90,
            extra={"fin_count": fin_n, "is_chamfer": False},
        ))
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id="prim_fin_stack.pitch",
            name=f"鰭片間距 {fin_p:.2f} mm ({fin_n - 1}x)",
            category="step",
            source_layer="LAYER_2A_PATTERN",
            feature_family="FIN_STACK",
            measurement_role="FIN_PITCH",
            dim_type="LINEAR",
            nominal_value=fin_p,
            unit="mm",
            prefix="",
            face_ids=fin_st["pitch_face_ids"],
            p1_3d=fin_st["p_pitch_1"],
            p2_3d=fin_st["p_pitch_2"],
            axis_dir=fin_st["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(fin_st["p_pitch_1"]), "end": list(fin_st["p_pitch_2"]), "radius": 0.35},
            priority=88,
            extra={"fin_count": fin_n, "pattern_count": fin_n - 1, "is_chamfer": False},
        ))

    # --- Layer 2A: Internal Hollow Cutout Windows & Edge U-Slot Datum Coordinates ---
    for cw in primitives.get("cutout_windows", []):
        cw_kind = str(cw.get("kind") or "INTERNAL_CUTOUT_WINDOW")
        cw_lbl = "內窗孔徑寬" if cw_kind == "INTERNAL_CUTOUT_WINDOW" else "邊緣U槽寬"
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"v5_{cw['id']}",
            name=f"{cw_lbl} {cw['distance']:.2f} mm",
            category="slot",
            source_layer="LAYER_2A_SLOT",
            feature_family="CUTOUT_WINDOW",
            measurement_role=cw_kind,
            dim_type="LINEAR",
            nominal_value=float(cw["distance"]),
            unit="mm",
            prefix="",
            face_ids=cw["face_ids"],
            p1_3d=cw["p1"],
            p2_3d=cw["p2"],
            axis_dir=cw["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(cw["p1"]), "end": list(cw["p2"]), "radius": 0.45},
            priority=86 if cw_kind == "INTERNAL_CUTOUT_WINDOW" else 82,
            p1_face_bbox_3d=cw.get("p1_face_bbox_3d"),
            p2_face_bbox_3d=cw.get("p2_face_bbox_3d"),
            is_internal_feature=True,
            extra={
                "anchor_p1_3d": [round(float(x), 4) for x in cw["p1"]],
                "anchor_p2_3d": [round(float(x), 4) for x in cw["p2"]],
                "feature_role": cw_kind,
                "wall_area": float(cw.get("wall_area") or 0.0),
                "window_score": float(cw.get("score") or 0.0),
                "is_chamfer": False,
                "cold_start_opt_out": False if cw_kind == "INTERNAL_CUTOUT_WINDOW" else True,
            },
        ))

    for us in primitives.get("u_slot_coords", []):
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"v5_{us['id']}",
            name=f"槽壁基準座標 {us['distance']:.2f} mm",
            category="datum_coord",
            source_layer="LAYER_2A_SLOT",
            feature_family="DATUM_COORDINATE",
            measurement_role="SLOT_WALL_DATUM_COORD",
            dim_type="LINEAR",
            nominal_value=float(us["distance"]),
            unit="mm",
            prefix="",
            face_ids=us["face_ids"],
            p1_3d=us["p1"],
            p2_3d=us["p2"],
            axis_dir=us["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(us["p1"]), "end": list(us["p2"]), "radius": 0.4},
            priority=76,
            p2_face_bbox_3d=us.get("p2_face_bbox_3d"),
            is_internal_feature=True,
            extra={
                "anchor_p1_3d": [round(float(x), 4) for x in us["p1"]],
                "anchor_p2_3d": [round(float(x), 4) for x in us["p2"]],
                "feature_role": "SLOT_WALL_DATUM_COORD",
                "is_chamfer": False,
                "cold_start_opt_out": True,
            },
        ))

    # --- Layer 2B (V5-M3A): Universal 3D Datum-Axis / Datum-Hole Orthogonal Coordinates & Z-Steps ---
    datum_coord_data = extract_datum_coordinates(
        graph,
        primitives["cylinders"],
        primitives["hole_patterns"],
        classification=classification,
        canonical_frame=canonical_frame,
        oblong_slots=primitives.get("oblong_slots", ()),
    )
    hole_ax_dc = datum_coord_data.get("hole_axis")
    pref_hole_nrm = (
        (float(hole_ax_dc[0]), float(hole_ax_dc[1]), float(hole_ax_dc[2]))
        if (hole_ax_dc and len(hole_ax_dc) == 3)
        else None
    )
    for dc in datum_coord_data.get("coordinates", []):
        dc_role = str(dc["role"])
        dc_lbl = (
            "基準軸間距"
            if dc_role == "DATUM_AXIS_SPAN"
            else ("基準孔座標" if dc_role == "DATUM_HOLE_COORD" else ("子零件尺寸" if dc_role.startswith("SUBBODY") else "基準邊距"))
        )
        ap1 = dc.get("anchor_p1_3d") or dc["p1"]
        ap2 = dc.get("anchor_p2_3d") or dc["p2"]
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"v5_{dc['id']}",
            name=f"{dc_lbl} {dc['nominal_mm']:.2f} mm ({dc['from_feature']}->{dc['to_feature']})",
            category="datum_coord",
            source_layer="LAYER_2B_DATUM",
            feature_family="DATUM_COORDINATE",
            measurement_role=dc_role,
            dim_type="LINEAR",
            nominal_value=dc["distance"],
            unit="mm",
            prefix="",
            face_ids=dc["face_ids"],
            p1_3d=dc["p1"],
            p2_3d=dc["p2"],
            axis_dir=dc["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(dc["p1"]), "end": list(dc["p2"]), "radius": 0.4},
            priority=86 if dc_role == "DATUM_AXIS_SPAN" else (78 if dc_role.startswith("SUBBODY") else (74 if dc_role == "DATUM_HOLE_COORD" else 69)),
            prefer_view_normal=pref_hole_nrm,
            p1_face_bbox_3d=dc.get("p1_face_bbox_3d"),
            p2_face_bbox_3d=dc.get("p2_face_bbox_3d"),
            is_internal_feature=dc.get("is_internal_feature"),
            extra={
                "datum_id": dc["datum_id"],
                "from_feature": dc["from_feature"],
                "to_feature": dc["to_feature"],
                "feature_role": dc["feature_role"],
                "nominal_mm": dc["nominal_mm"],
                "anchor_p1_3d": [round(float(x), 4) for x in ap1],
                "anchor_p2_3d": [round(float(x), 4) for x in ap2],
                "is_chamfer": False,
                "cold_start_opt_out": bool(dc.get("cold_start_opt_out", True)),
            },
        ))

    # Emit oblique sub-body tilt angle intents (e.g. 7.48° tilted fin stack relative to baseplate)
    for ob_i, ob in enumerate(datum_coord_data.get("oblique_subbodies", []), start=1):
        c_ob = tuple(float(v) for v in ob["center_3d"])
        lu_ob = tuple(float(v) for v in ob["local_u"])
        lw_ob = tuple(float(v) for v in ob["local_w"])
        p2_ob = (c_ob[0] + lu_ob[0] * 15.0, c_ob[1] + lu_ob[1] * 15.0, c_ob[2] + lu_ob[2] * 15.0)
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"v5_oblique_subbody_ang_{ob_i:02d}",
            name=f"子零件偏轉角 {ob['tilt_angle_deg']:.2f}°",
            category="angle",
            source_layer="LAYER_2B_DATUM",
            feature_family="OBLIQUE_SUBBODY",
            measurement_role="OBLIQUE_SUBBODY_ANGLE",
            dim_type="ANGULAR",
            nominal_value=float(ob["tilt_angle_deg"]),
            unit="deg",
            prefix="",
            face_ids=ob.get("face_ids", []),
            p1_3d=c_ob,
            p2_3d=p2_ob,
            axis_dir=lw_ob,
            display_geometry={"kind": "bbox", "center": list(c_ob), "size": [10.0, 10.0, 10.0], "radius": 5.0},
            priority=76,
            extra={
                "nominal_mm": float(ob["tilt_angle_deg"]),
                "is_chamfer": False,
                "cold_start_opt_out": True,
            },
        ))

    for zs in datum_coord_data.get("z_steps", []):
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"v5_{zs['id']}",
            name=f"基準Z階高 {zs['nominal_mm']:.2f} mm",
            category="step",
            source_layer="LAYER_2B_DATUM",
            feature_family="DATUM_Z_STEP",
            measurement_role="DATUM_Z_STEP",
            dim_type="LINEAR",
            nominal_value=zs["distance"],
            unit="mm",
            prefix="",
            face_ids=zs["face_ids"],
            p1_3d=zs["p1"],
            p2_3d=zs["p2"],
            axis_dir=zs["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(zs["p1"]), "end": list(zs["p2"]), "radius": 0.35},
            priority=72 if zs["distance"] >= 0.4 else 63,
            p1_face_bbox_3d=zs.get("p1_face_bbox_3d"),
            p2_face_bbox_3d=zs.get("p2_face_bbox_3d"),
            is_internal_feature=zs.get("is_internal_feature"),
            extra={
                "datum_id": zs["datum_id"],
                "from_feature": zs["from_feature"],
                "to_feature": zs["to_feature"],
                "feature_role": "DATUM_Z_STEP",
                "pattern_count": int(zs.get("pattern_count") or 1),
                "z_rel_mid": float(zs.get("z_rel_mid", 0.5)),
                "end_zone_bkt": int(zs.get("end_zone_bkt", 1)),
                "nominal_mm": zs["nominal_mm"],
                "is_chamfer": False,
                "cold_start_opt_out": bool(zs.get("cold_start_opt_out", True)),
            },
        ))

    for ls in datum_coord_data.get("lateral_steps", []):
        intents.append(_make_verified_intent(
            canonical_frame=canonical_frame,
            intent_id=f"v5_{ls['id']}",
            name=f"側牆階差 {ls['nominal_mm']:.2f} mm",
            category="step",
            source_layer="LAYER_2B_DATUM",
            feature_family="LATERAL_STEP_OFFSET",
            measurement_role="LATERAL_STEP_OFFSET",
            dim_type="LINEAR",
            nominal_value=float(ls["distance"]),
            unit="mm",
            prefix="",
            face_ids=ls["face_ids"],
            p1_3d=ls["p1"],
            p2_3d=ls["p2"],
            axis_dir=ls["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(ls["p1"]), "end": list(ls["p2"]), "radius": 0.3},
            priority=66,
            p1_face_bbox_3d=ls.get("p1_face_bbox_3d"),
            p2_face_bbox_3d=ls.get("p2_face_bbox_3d"),
            is_internal_feature=True,
            extra={
                "datum_id": ls["datum_id"],
                "from_feature": ls["from_feature"],
                "to_feature": ls["to_feature"],
                "feature_role": "LATERAL_STEP_OFFSET",
                "nominal_mm": ls["nominal_mm"],
                "is_chamfer": False,
                "cold_start_opt_out": True,
            },
        ))

    # --- Layer 2B (V5-M3A): Universal 3D Swept Tube / Heatpipe Centerline Spine ---
    tube_spine_data: dict[str, Any] | None = None
    fam_u = str(classification.get("part_family") or "").upper()
    if fam_u == "HEATPIPE_TUBE":
        tube_spine_data = extract_tube_spine(graph, primitives["cylinders"], canonical_frame=canonical_frame)
        spine_poly = tube_spine_data.get("spine_polyline_3d") or []
        for tf in tube_spine_data.get("features", []):
            tf_dt = str(tf["dim_type"])
            tf_role = str(tf["role"])
            tf_val = float(tf["nominal_mm"])
            tf_prefix = "%%c" if tf_dt == "DIAMETER" else ("R" if tf_dt == "RADIUS" else "")
            tf_unit = "deg" if tf_dt == "ANGULAR" else "mm"
            tf_cat = (
                "angle" if tf_dt == "ANGULAR"
                else ("fillet" if tf_dt == "RADIUS" else ("shaft" if tf_dt == "DIAMETER" else "tube_spine"))
            )
            role_zh = {
                "TUBE_OUTER_DIAMETER": "管外徑",
                "TUBE_SEGMENT_LENGTH": "管直段長",
                "TUBE_FLAT_THICKNESS": "壓扁厚度",
                "TUBE_FLAT_WIDTH": "壓扁寬度",
                "TUBE_FLAT_LENGTH": "壓扁段長",
                "TUBE_FLAT_PAD_LENGTH": "壓扁平面長",
                "TUBE_BEND_RADIUS": "彎管半徑",
                "TUBE_BEND_ANGLE": "彎管角度",
                "TUBE_STEP_OFFSET": "管中心偏置",
                "TUBE_CENTERLINE_SPAN": "中心線交點長",
                "TUBE_DEAD_END_TAPER": "縮尾無效端長",
            }.get(tf_role, "管路特徵")
            tf_extra: dict[str, Any] = {
                "nominal_mm": tf_val,
                "is_chamfer": False,
                "from_feature": tf.get("from_feature"),
                "to_feature": tf.get("to_feature"),
                "spine_polyline_3d": spine_poly,
                "cold_start_opt_out": bool(tf.get("cold_start_opt_out", False)),
            }
            if tf.get("vertex_3d") is not None:
                tf_extra["vertex_3d"] = [round(float(x), 4) for x in tf["vertex_3d"]]
            if tf.get("t_in") is not None:
                tf_extra["t_in"] = [round(float(x), 6) for x in tf["t_in"]]
            if tf.get("t_out") is not None:
                tf_extra["t_out"] = [round(float(x), 6) for x in tf["t_out"]]
            if tf.get("projected_angles"):
                tf_extra["projected_angles"] = dict(tf["projected_angles"])
            if tf.get("anchor_p1_3d") is not None:
                tf_extra["anchor_p1_3d"] = [round(float(x), 4) for x in tf["anchor_p1_3d"]]
            if tf.get("anchor_p2_3d") is not None:
                tf_extra["anchor_p2_3d"] = [round(float(x), 4) for x in tf["anchor_p2_3d"]]
            it_tube = _make_verified_intent(
                canonical_frame=canonical_frame,
                intent_id=f"v5_{tf['id']}",
                name=f"{role_zh} {tf_val:.2f}{'°' if tf_unit == 'deg' else ' mm'}",
                category=tf_cat,
                source_layer="LAYER_2B_TUBE_SPINE",
                feature_family="TUBE_SPINE",
                measurement_role=tf_role,
                dim_type=tf_dt,
                nominal_value=tf_val,
                unit=tf_unit,
                prefix=tf_prefix,
                face_ids=tf["face_ids"],
                p1_3d=tf["p1"],
                p2_3d=tf["p2"],
                axis_dir=tf.get("axis_dir"),
                center_3d=tf.get("center_3d"),
                radius=tf.get("radius"),
                display_geometry={
                    "kind": "linear_span" if tf_dt == "LINEAR" else "bbox",
                    "start": list(tf["p1"]),
                    "end": list(tf["p2"]),
                    "center": list(tf.get("center_3d") or tf["p1"]),
                    "size": [4.0, 4.0, 4.0],
                    "radius": float(tf.get("radius") or 0.5),
                },
                priority=int(tf.get("priority") or 84),
                extra=tf_extra,
            )
            # Ensure oblique 3D tube segments/angles still get a clean best-projection anchor
            if not it_tube.get("anchors_by_view"):
                best_v = "front"
                best_proj = -1.0
                for vn_t in ("front", "top", "right"):
                    q1t = _project_point_6(tf["p1"], vn_t, canonical_frame)
                    q2t = _project_point_6(tf["p2"], vn_t, canonical_frame)
                    pl = math.hypot(q2t[0] - q1t[0], q2t[1] - q1t[1])
                    if pl > best_proj:
                        best_proj = pl
                        best_v = vn_t
                q1b = _project_point_6(tf["p1"], best_v, canonical_frame)
                q2b = _project_point_6(tf["p2"], best_v, canonical_frame)
                if tf_dt == "ANGULAR":
                    mid_b = (0.5 * (q1b[0] + q2b[0]), 0.5 * (q1b[1] + q2b[1]))
                    base_a = math.degrees(math.atan2(q2b[1] - q1b[1], q2b[0] - q1b[0])) if best_proj > 1e-4 else 0.0
                    it_tube["anchors_by_view"][best_v] = {
                        "mode": "ANGULAR_RAYS",
                        "center": [float(q1b[0]), float(q1b[1])],
                        "angle_start_deg": round(base_a, 3),
                        "angle_end_deg": round(base_a + tf_val, 3),
                        "radius": max(6.0, 0.5 * best_proj),
                        "p1": [float(q1b[0]), float(q1b[1])],
                        "p2": [float(q2b[0]), float(q2b[1])],
                    }
                elif tf_dt == "DIAMETER":
                    r_use = float(tf.get("radius") or (0.5 * tf_val))
                    c2b = _project_point_6(tf.get("center_3d") or tf["p1"], best_v, canonical_frame)
                    it_tube["anchors_by_view"][best_v] = {
                        "mode": "SIDE_LINEAR_DIAMETER",
                        "center": [float(c2b[0]), float(c2b[1])],
                        "radius": r_use,
                        "p1": [float(c2b[0] - r_use), float(c2b[1])],
                        "p2": [float(c2b[0] + r_use), float(c2b[1])],
                        "projected_length": 2.0 * r_use,
                    }
                else:
                    it_tube["anchors_by_view"][best_v] = {
                        "mode": "TRUE_LINEAR",
                        "p1": [float(q1b[0]), float(q1b[1])],
                        "p2": [float(q2b[0]), float(q2b[1])],
                        "projected_length": best_proj,
                        "is_oblique_tube_leg": True,
                    }
                it_tube["preferred_view"] = best_v
                it_tube["supported_views"] = [best_v]
                it_tube["verification"]["checks"][1]["passed"] = True
                if all(c["passed"] for c in it_tube["verification"]["checks"]):
                    it_tube["verification"]["status"] = "AUTO_VERIFIED"
            intents.append(it_tube)

    # --- Layer 2B: Radial Slot / Hub Pattern Angles (for rotational parts) ---
    intents.extend(_extract_radial_angles_optional(shape, graph, classification, canonical_frame))

    # --- Universal Front/Back Face-Side Classification (for automatic double-sided BACK VIEW splitting!) ---
    # Classify each feature's face_ids along canonical +ez (front) vs -ez (back) universally for X/Y/Z parts.
    _ez_n = _view_basis_6("front", canonical_frame)["normal"]
    _part_ez_vals = [
        _dot((x, y, z), _ez_n)
        for x in (graph.bbox_min[0], graph.bbox_max[0])
        for y in (graph.bbox_min[1], graph.bbox_max[1])
        for z in (graph.bbox_min[2], graph.bbox_max[2])
    ]
    z_min, z_max = min(_part_ez_vals), max(_part_ez_vals)
    z_span = max(z_max - z_min, 1e-4)
    z_mid = 0.5 * (z_min + z_max)
    for it in intents:
        if it.get("face_side"):
            continue
        fids = [fid for fid in (it.get("face_ids") or []) if fid in graph.faces]
        if not fids:
            it["face_side"] = "both"
            continue
        f_ez_vals = [
            _dot((x, y, z), _ez_n)
            for fid in fids
            for x in (graph.faces[fid].bbox_min[0], graph.faces[fid].bbox_max[0])
            for y in (graph.faces[fid].bbox_min[1], graph.faces[fid].bbox_max[1])
            for z in (graph.faces[fid].bbox_min[2], graph.faces[fid].bbox_max[2])
        ]
        f_zmin = min(f_ez_vals)
        f_zmax = max(f_ez_vals)
        f_span = f_zmax - f_zmin
        # Through-spanning feature (>= 65% of full depth along ez) appears on both sides
        if f_span >= z_span * 0.65:
            it["face_side"] = "both"
        elif f_zmin >= z_mid - z_span * 0.08:
            it["face_side"] = "front"
        elif f_zmax <= z_mid + z_span * 0.08:
            it["face_side"] = "back"
        else:
            it["face_side"] = "both"

    # --- Universal Broadest-Face Preferred-View Routing ---
    # Route any true-length feature onto the broad face instead of a razor-thin edge slice.
    _b0, _b1 = graph.bbox_min, graph.bbox_max
    _view_areas: dict[str, float] = {}
    for _vn in ("front", "top", "right"):
        _pts = [
            _project_point_6((cx, cy, cz), _vn, canonical_frame)
            for cx in (_b0[0], _b1[0])
            for cy in (_b0[1], _b1[1])
            for cz in (_b0[2], _b1[2])
        ]
        _vw = max(max(p[0] for p in _pts) - min(p[0] for p in _pts), 1e-6)
        _vh = max(max(p[1] for p in _pts) - min(p[1] for p in _pts), 1e-6)
        _view_areas[_vn] = _vw * _vh
    _broad_view = max(_view_areas, key=lambda k: _view_areas[k])
    _max_area = _view_areas[_broad_view]
    for it in intents:
        pv = str(it.get("preferred_view") or "front").lower()
        ancs = it.get("anchors_by_view") or {}
        # Protect hole-axis-bound HOLE_PATTERN_PITCH from being overridden onto a side-on view
        h_ax = it.get("hole_axis_dir")
        if (
            str(it.get("measurement_role") or "").upper() == "HOLE_PATTERN_PITCH"
            and h_ax
            and len(h_ax) == 3
            and pv in ORTHO_VIEWS
            and abs(_dot(_unit(h_ax), tuple(float(v) for v in _view_basis_6(pv, canonical_frame)["normal"]))) >= 0.90
        ):
            continue
        if (
            pv in _view_areas
            and pv != _broad_view
            and _view_areas[pv] < _max_area * 0.35
            and _broad_view in ancs
        ):
            it["preferred_view"] = _broad_view
            if _broad_view in (it.get("supported_views") or []):
                it["supported_views"] = [_broad_view] + [v for v in it["supported_views"] if v != _broad_view]
            it["default_side"] = _default_side_for_view(
                ancs[_broad_view],
                prefer_top=(str(it.get("measurement_role") or "").startswith("OVERALL_")),
            )

    # --- H2-1: Auto-attach 3D feature face bboxes & anchor_scope to remaining LINEAR intents with face_ids ---
    for it in intents:
        if str(it.get("dim_type") or "").upper() != "LINEAR":
            continue
        mr_u = str(it.get("measurement_role") or "").upper()
        if mr_u.startswith("OVERALL_") or mr_u == "SHAFT_OVERALL_LENGTH":
            continue
        if it.get("p1_face_bbox_3d") is not None or it.get("p2_face_bbox_3d") is not None:
            continue
        fids = it.get("face_ids") or ()
        f_objs = [graph.faces[fid] for fid in fids if fid in graph.faces]
        if not f_objs:
            continue
        u_bbox = _union_bboxes_3d([_face_bbox_3d_list(fo) for fo in f_objs])
        if u_bbox is None:
            continue
        ax_i = it.get("axis_dir")
        ax_vec = _unit((float(ax_i[0]), float(ax_i[1]), float(ax_i[2]))) if (ax_i and len(ax_i) == 3) else (0.0, 0.0, 1.0)
        is_int = _is_internal_feature_pair(u_bbox, u_bbox, graph.bbox_min, graph.bbox_max, ax_vec)
        it["p1_face_bbox_3d"] = list(u_bbox)
        it["p2_face_bbox_3d"] = list(u_bbox)
        it["is_internal_feature"] = is_int
        it["anchor_scope"] = "LOCAL_FEATURE" if is_int else "ENVELOPE"
        ancs_e = it.get("anchors_by_view") or {}
        for vn_e, anc_e in ancs_e.items():
            if vn_e in ORTHO_VIEWS and isinstance(anc_e, dict) and str(anc_e.get("mode") or "") == "TRUE_LINEAR":
                sp2d = _project_bbox_3d_to_2d_span(u_bbox, vn_e, canonical_frame)
                anc_e["p1_span_2d"] = list(sp2d)
                anc_e["p2_span_2d"] = list(sp2d)
                anc_e["anchor_scope"] = "LOCAL_FEATURE" if is_int else "ENVELOPE"

    # --- GAP-17: Complete 6-Face + Section Anchors & Canonical View Metadata ---
    sec_view, sec_rot90 = _resolve_section_view_spec(classification, canonical_frame)
    for it in intents:
        ancs = it.get("anchors_by_view")
        if not isinstance(ancs, dict):
            ancs = {}
            it["anchors_by_view"] = ancs
        dt_u = str(it.get("dim_type") or "LINEAR").upper()
        if "section" not in ancs and sec_view in ancs:
            src_anc = ancs[sec_view]
            src_mode = str(src_anc.get("mode") or "").upper()
            # Only expose "section" when the feature is geometrically measurable in the section plane
            section_legal = (
                (dt_u == "DIAMETER" and src_mode == "SIDE_LINEAR_DIAMETER")
                or (dt_u == "LINEAR" and src_mode == "TRUE_LINEAR")
                or (dt_u in ("RADIUS", "CHAMFER"))
            )
            if section_legal:
                sec_anc = _rot90_ccw_anchor_2d(src_anc) if sec_rot90 else dict(src_anc)
                sec_anc["section_source_view"] = sec_view
                sec_anc["rotate_90_ccw"] = sec_rot90
                ancs["section"] = sec_anc

        pv = str(it.get("preferred_view") or "front").lower()
        if pv not in ancs and ancs:
            pv = next(iter(ancs.keys()))
            it["preferred_view"] = pv

        # Preserve preference ordering: preferred_view first, then remaining valid ortho views, then section
        ordered_avail: list[str] = []
        for cand_v in [pv] + list(it.get("supported_views") or []) + list(CANONICAL_VIEWS):
            if cand_v in ancs and cand_v not in ordered_avail:
                ordered_avail.append(cand_v)
        if not ordered_avail:
            ordered_avail = [pv]
        it["recommended_view"] = pv
        it["available_views"] = ordered_avail
        it["supported_views"] = list(ordered_avail)
        it["default_views"] = [pv]

    intents.sort(key=lambda item: (-int(item.get("priority", 0)), str(item["intent_id"])))
    signature = build_structural_signature(graph, classification, intents)

    result_payload: dict[str, Any] = {
        "engine_version": "v3_aag_0.1",
        "aag_summary": graph.summary(),
        "classification": classification,
        "canonical_frame": canonical_frame,
        "structural_signature": signature,
        "datum_coordinates": {
            "datum_axes": datum_coord_data.get("datum_axes", []),
            "z_datum": datum_coord_data.get("z_datum"),
            "coordinate_count": len(datum_coord_data.get("coordinates", [])),
            "z_step_count": len(datum_coord_data.get("z_steps", [])),
            "oblique_subbodies": datum_coord_data.get("oblique_subbodies", []),
        },
        "intents": intents,
        "counts": {
            "total_intents": len(intents),
            "verified_intents": sum(1 for i in intents if i["verification"]["status"] == "AUTO_VERIFIED"),
            "layer_2a": sum(1 for i in intents if str(i["source_layer"]).startswith("LAYER_2A")),
            "layer_2b": sum(1 for i in intents if str(i["source_layer"]).startswith("LAYER_2B")),
        },
    }
    if tube_spine_data is not None:
        result_payload["tube_spine"] = {
            "segment_count": len(tube_spine_data.get("segments", [])),
            "bend_count": len(tube_spine_data.get("bends", [])),
            "flattened_count": len(tube_spine_data.get("flattened_sections", [])),
            "segments": tube_spine_data.get("segments", []),
            "bends": tube_spine_data.get("bends", []),
            "end_roles": tube_spine_data.get("end_roles", {}),
            "spine_polyline_3d": tube_spine_data.get("spine_polyline_3d", []),
        }
    return result_payload
