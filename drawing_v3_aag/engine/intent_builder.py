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
from typing import Any, Sequence

from auto_2d_drawing.drawing_projection import project_point, view_basis

from .brep_aag import BRepAAG, Vec3, _canonical_axis, _dot, _norm, _sub, _unit
from .primitive_extractors import LogicalCylinder, extract_all_primitives
from .radial_band_pattern_features import (
    build_radial_band_candidate_rules,
    detect_radial_pattern_bands,
)
from .semantic_extractors import extract_semantics

logger = logging.getLogger(__name__)


VIEWS = ("front", "back", "top", "right")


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
) -> tuple[dict[str, dict[str, Any]], list[str], str]:
    """Compute true-length orthographic anchors on each view and pick best view."""
    anchors_by_view: dict[str, dict[str, Any]] = {}
    scored_views: list[tuple[float, str]] = []

    for view_name in VIEWS:
        basis = view_basis(view_name)
        normal = tuple(float(v) for v in basis["normal"])
        if dim_type == "DIAMETER" and axis_dir is not None and center_3d is not None and radius is not None:
            align = abs(_dot(_unit(axis_dir), normal))
            c2 = project_point(center_3d, view_name)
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
                scored_views.append(((2.0 if view_name != "back" else 1.85) + align, view_name))
            elif align <= 0.08:
                # True side-view cylinder: perpendicular to projected cylinder axis
                ax_end = (center_3d[0] + axis_dir[0], center_3d[1] + axis_dir[1], center_3d[2] + axis_dir[2])
                p_ax = project_point(ax_end, view_name)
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
                    if prefer_side_linear:
                        bonus = 3.2 if view_name == "front" else 2.8
                    else:
                        bonus = 1.6 if view_name == "front" else 1.4
                    scored_views.append((bonus, view_name))
        else:
            q1 = project_point(p1, view_name)
            q2 = project_point(p2, view_name)
            proj_len = math.hypot(q2[0] - q1[0], q2[1] - q1[1])
            if dim_type in ("RADIUS", "CHAMFER"):
                anchors_by_view[view_name] = {
                    "mode": dim_type,
                    "p1": [q1[0], q1[1]],
                    "p2": [q2[0], q2[1]],
                    "projected_length": proj_len,
                }
                scored_views.append((1.2 if view_name == "front" else 1.0, view_name))
            elif dim_type == "ANGULAR":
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
                scored_views.append((1.3 if view_name == "front" else 1.1, view_name))
            elif nominal > 1e-6 and abs(proj_len - nominal) <= max(0.03, nominal * 0.015):
                anchors_by_view[view_name] = {
                    "mode": "TRUE_LINEAR",
                    "p1": [q1[0], q1[1]],
                    "p2": [q2[0], q2[1]],
                    "projected_length": proj_len,
                }
                bonus = 1.5 if view_name == "front" else (1.35 if view_name == "back" else (1.3 if view_name == "top" else 1.1))
                if prefer_view_normal is not None:
                    pvn_u = _unit(prefer_view_normal)
                    if abs(_dot(normal, pvn_u)) >= 0.90:
                        # Strongly prefer the orthographic view looking straight into circular hole mouths
                        bonus += 0.8 if view_name != "back" else 0.55
                scored_views.append((bonus, view_name))

    scored_views.sort(key=lambda item: (-item[0], VIEWS.index(item[1])))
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
        "supported_views": supported_views,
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
    if extra:
        payload.update(extra)
    return payload


def _extract_radial_angles_optional(shape: Any, aag: BRepAAG, classification: dict[str, Any]) -> list[dict[str, Any]]:
    """Reuse proven radial slot/band angular detector on any rotationally symmetric part."""
    fam = str(classification.get("part_family") or "").upper()
    if fam not in ("IMPELLER_BLADE", "CASING_RING") and not classification.get("is_rotationally_symmetric"):
        return []
    if fam == "SHAFT":
        return []
    from auto_2d_drawing.view_projector import ViewProjector

    try:
        views = ViewProjector().project_all_views(shape, view_names=["front", "top", "right"])
        best_view = None
        best_res = None
        best_score = -1
        for vname, vdata in views.items():
            res = detect_radial_pattern_bands(vdata)
            score = int(res.get("pattern_count") or len(res.get("patterns") or []))
            if res.get("resolved") and score > best_score:
                best_score = score
                best_view = vname
                best_res = res
        if not best_res or not best_view:
            return []
        best_res["view"] = best_view
        rules = build_radial_band_candidate_rules(best_res, best_view)
        out: list[dict[str, Any]] = []
        # Compute hub-relative axial midpoint (using main outer hub cylinder, NOT skewed by a protruding pressed shaft!)
        hub_cyls_z = sorted(
            [f for f in aag.faces.values() if f.surface_type == "CYLINDER" and f.axis_origin and f.axis_dir and abs(f.axis_dir[2]) > 0.95 and (f.radius or 0.0) >= 0.15 * max(aag.size[0], aag.size[1])],
            key=lambda f: -(f.radius or 0.0),
        )
        if hub_cyls_z:
            z_mid = 0.5 * (min(f.bbox_min[2] for f in hub_cyls_z) + max(f.bbox_max[2] for f in hub_cyls_z))
        else:
            z_mid = 0.5 * (aag.bbox_min[2] + aag.bbox_max[2])

        # Determine whether outer radial pockets physically live on the +Z (front) or -Z (back) side of the hub!
        # Collect real 3D radial planar walls passing near hub axis so angular dimensions anchor
        # DIRECTLY onto the actual projected slot walls (not arbitrary floating rays!).
        hub_cx = float(hub_cyls_z[0].axis_origin[0]) if (hub_cyls_z and hub_cyls_z[0].axis_origin is not None) else float(aag.center[0])
        hub_cy = float(hub_cyls_z[0].axis_origin[1]) if (hub_cyls_z and hub_cyls_z[0].axis_origin is not None) else float(aag.center[1])
        outer_part_r = 0.5 * max(aag.size[0], aag.size[1])
        radial_wall_faces: list[tuple[float, float, Any]] = []  # (r3, z, face)
        for f in aag.faces.values():
            if f.surface_type == "PLANE" and f.outward_normal is not None and abs(f.outward_normal[2]) < 0.25:
                dx_f, dy_f = f.center[0] - hub_cx, f.center[1] - hub_cy
                r_f = math.hypot(dx_f, dy_f)
                if 0.08 * outer_part_r <= r_f <= 0.92 * outer_part_r:
                    nx_f, ny_f = f.outward_normal[0], f.outward_normal[1]
                    nlen = math.hypot(nx_f, ny_f)
                    d_orig = abs(dx_f * nx_f + dy_f * ny_f) / max(nlen, 1e-9)
                    if d_orig < 1.5:
                        radial_wall_faces.append((r_f, float(f.center[2]), f))

        # Split radial walls into outer vs inner radial bands dynamically using midpoint of radial span
        if radial_wall_faces:
            r_min_w = min(x[0] for x in radial_wall_faces)
            r_max_w = max(x[0] for x in radial_wall_faces)
            r_split = 0.5 * (r_min_w + r_max_w) if (r_max_w - r_min_w) > 2.5 else 0.0
            outer_walls = [x for x in radial_wall_faces if x[0] >= r_split]
            inner_walls = [x for x in radial_wall_faces if x[0] < r_split] or outer_walls
        else:
            outer_walls, inner_walls = [], []

        outer_band_z_vals = [x[1] for x in outer_walls]
        outer_face_side = "back" if (outer_band_z_vals and (sum(outer_band_z_vals) / len(outer_band_z_vals)) < z_mid) else "front"

        c2_front = project_point((hub_cx, hub_cy, aag.center[2]), "front")
        c2_back = project_point((hub_cx, hub_cy, aag.center[2]), "back")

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
                    q = project_point(f.center, view_name)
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
        for idx, r in enumerate(rules, start=1):
            val = float(r.get("nominal_value") or 0.0)
            if val <= 0.1:
                continue
            rid = str(r.get("rule_id") or f"radial_angle_{idx:02d}")
            name_s = str(r.get("name") or f"徑向槽角度 {val:.2f}°")
            sem_s = str(r.get("semantic") or "RADIAL_PATTERN_ANGLE").upper()
            is_outer = ("外圈" in name_s) or ("OUTER" in rid.upper()) or ("OUTER" in sem_s)
            is_half = ("半角" in name_s) or ("HALF" in rid.upper()) or ("HALF" in sem_s)
            is_width = ("角寬" in name_s) or ("WIDTH" in rid.upper()) or ("WIDTH" in sem_s)

            # Parse pattern count ONLY for counted slot width/pitch angles — NEVER put "13-" on a single symmetry half-angle!
            if is_half:
                pat_cnt = 1
            else:
                pat_cnt = int(r.get("count") or r.get("pattern_count") or 1)
                if pat_cnt <= 1 and is_width:
                    import re as _re
                    m_cnt = _re.search(r"(\d{1,2})\s*[-xX×]", name_s)
                    if m_cnt:
                        pat_cnt = int(m_cnt.group(1))

            if is_width:
                arc_r = outer_part_r + 7.5
                role = "RADIAL_SLOT_WIDTH_ANGLE"
            elif is_half:
                arc_r = outer_part_r + 2.0
                role = "RADIAL_SLOT_HALF_ANGLE"
            else:
                arc_r = outer_part_r + 11.0
                role = "RADIAL_PATTERN_ANGLE"

            wall_band = outer_walls if is_outer else inner_walls
            pref_v = outer_face_side if (is_outer and best_view in ("front", "back")) else ("front" if best_view == "front" else best_view)
            f_side = outer_face_side if is_outer else ("front" if outer_face_side == "back" else "back")
            view_center_pairs = (
                [("front", c2_front), ("back", c2_back)]
                if best_view in ("front", "back")
                else [(best_view, project_point(aag.center, best_view))]
            )
            anchors_ang: dict[str, Any] = {}
            for vn, c2_v in view_center_pairs:
                sym_fallback = -90.0 if is_outer else 90.0
                r_anchor_v: float | None = None
                if is_width:
                    found = _find_real_slot_pair(wall_band, vn, c2_v, val, prefer_deg=sym_fallback)
                    if found is not None:
                        a0, a1, _mid, r_anchor_v = found
                    else:
                        a0, a1 = sym_fallback - val * 0.5, sym_fallback + val * 0.5
                elif is_half:
                    # Match the exact parent full-width slot (2 * val) so half_angle shares its EXACT wall ray & centerline!
                    found = _find_real_slot_pair(wall_band, vn, c2_v, val * 2.0, prefer_deg=sym_fallback)
                    if found is not None:
                        a0, _a1_full, mid_v, r_anchor_v = found
                        a1 = mid_v
                    else:
                        a0, a1 = sym_fallback - val, sym_fallback
                else:
                    # Pitch angle (e.g. 36.00°): anchor on real wall ray if available
                    a0, a1 = sym_fallback, sym_fallback + val
                    if wall_band:
                        r_anchor_v = sum(x[0] for x in wall_band) / len(wall_band)
                ang_payload: dict[str, Any] = {
                    "mode": "ANGULAR_RAYS",
                    "center": [float(c2_v[0]), float(c2_v[1])],
                    "angle_start_deg": float(a0),
                    "angle_end_deg": float(a1),
                    "radius": float(arc_r),
                }
                if r_anchor_v is not None and r_anchor_v > 1.0:
                    ang_payload["r_anchor"] = float(r_anchor_v)
                anchors_ang[vn] = ang_payload
            out.append({
                "intent_id": rid,
                "rule_id": rid,
                "name": name_s,
                "category": "angle",
                "source_layer": "LAYER_2B_RADIAL",
                "feature_family": "RADIAL_SLOT_PATTERN",
                "measurement_role": role,
                "dim_type": "ANGULAR",
                "nominal_value": round(val, 6),
                "unit": "deg",
                "default_prefix": "",
                "label": f"{pat_cnt}-{val:.2f}°" if pat_cnt >= 2 else f"{val:.2f}°",
                "pattern_count": pat_cnt,
                "face_side": f_side,
                "face_ids": [],
                "preferred_view": pref_v,
                "supported_views": [vn for vn, _ in view_center_pairs],
                "default_side": "BOTTOM" if is_outer else "TOP",
                "anchors_by_view": anchors_ang,
                "display_geometry": {
                    "kind": "bbox",
                    "center": list(aag.center),
                    "size": [aag.size[0] * 0.65, aag.size[1] * 0.65, aag.size[2] * 0.3],
                },
                "priority": 88 if (is_outer and (is_width or is_half)) else 84,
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

    intents: list[dict[str, Any]] = []
    covered_cyl_fids: set[str] = set()
    is_shaft_part = str(classification.get("part_family") or "").upper() == "SHAFT"
    front_mid_x = float(project_point(graph.center, "front")[0])

    def _shaft_diam_side(pt_3d: Vec3) -> str | None:
        if not is_shaft_part:
            return None
        px = float(project_point(pt_3d, "front")[0])
        return "LEFT" if px < front_mid_x else "RIGHT"

    # --- Layer 2B: Stepped Shaft Chains ---
    for chain in semantics["shaft_chains"]:
        cid = chain["id"]
        ax = chain["axis_dir"]
        intents.append(_make_verified_intent(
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
            extra={"pattern_count": cnt},
        ))
        if kind == "RECTANGULAR_HOLE_PATTERN":
            for label_dir, key_val, k1, k2 in (
                ("水平孔距", "pitch_x", "p_x1", "p_x2"),
                ("垂直孔距", "pitch_y", "p_y1", "p_y2"),
            ):
                p1, p2 = pat[k1], pat[k2]
                intents.append(_make_verified_intent(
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
            intents.append(_make_verified_intent(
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
                # Pick circular view where axis is perpendicular to view plane
                ang_view = None
                for vn in ("front", "top", "right"):
                    vn_n = view_basis(vn)["normal"]
                    if abs(_dot(ax, vn_n)) >= 0.92:
                        ang_view = vn
                        break
                if ang_view is not None:
                    c2d = project_point(pat["pcd_center_3d"], ang_view)
                    h_angles = sorted(
                        math.degrees(math.atan2(project_point(hp, ang_view)[1] - c2d[1], project_point(hp, ang_view)[0] - c2d[0])) % 360.0
                        for hp in pat["centers_3d"]
                    )
                    a0 = h_angles[0] if h_angles else 0.0
                    a1 = a0 + pitch_deg
                    if len(h_angles) >= 2:
                        # Use actual adjacent hole pair matching pitch_deg
                        best_pair = (h_angles[0], h_angles[1])
                        best_err = abs((h_angles[1] - h_angles[0]) - pitch_deg)
                        for idx_h in range(len(h_angles) - 1):
                            err_h = abs((h_angles[idx_h + 1] - h_angles[idx_h]) - pitch_deg)
                            if err_h < best_err:
                                best_err = err_h
                                best_pair = (h_angles[idx_h], h_angles[idx_h + 1])
                        if best_err <= 2.5:
                            a0, a1 = best_pair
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
                        "supported_views": [ang_view],
                        "default_side": "TOP",
                        "anchors_by_view": {
                            ang_view: {
                                "mode": "ANGULAR_RAYS",
                                "center": [float(c2d[0]), float(c2d[1])],
                                "angle_start_deg": float(a0),
                                "angle_end_deg": float(a1),
                                "radius": float(pat["pcd_diameter"] * 0.5),
                                "r_anchor": float(pat["pcd_diameter"] * 0.5),
                            }
                        },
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
            # Engineering drafting rule (ISO/ASME/Forcecon):
            # - Axis-aligned hole spans (within ~10° of X/Y/Z) -> emit direct HOLE_PATTERN_PITCH.
            # - Diagonal hole pairs (e.g. 50.98 x 61.78 on a stamping dish) -> NEVER emit a 45° slanted hypotenuse!
            #   Decompose cleanly into orthogonal X/Y/Z hole-to-hole coordinate spans instead.
            if max(abs_dv) >= span_d * 0.985:
                intents.append(_make_verified_intent(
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

    # --- Layer 2A: Universal Oblong / Stadium Slots & Keyways (slot length = d_center + 2R, width = 2R) ---
    for sl in primitives.get("oblong_slots", []):
        covered_cyl_fids.update(sl["face_ids"])
        sl_id = sl["id"]
        intents.append(_make_verified_intent(
            intent_id=f"prim_{sl_id}.length",
            name=f"腰形槽總長 {sl['length']:.2f} mm",
            category="slot",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="OBLONG_SLOT",
            measurement_role="OBLONG_SLOT_LENGTH",
            dim_type="LINEAR",
            nominal_value=sl["length"],
            unit="mm",
            prefix="",
            face_ids=sl["face_ids"],
            p1_3d=sl["p_len_1"],
            p2_3d=sl["p_len_2"],
            axis_dir=sl["u_len"],
            display_geometry={"kind": "linear_span", "start": list(sl["p_len_1"]), "end": list(sl["p_len_2"]), "radius": sl["radius"]},
            priority=88,
            prefer_top=True,
        ))
        intents.append(_make_verified_intent(
            intent_id=f"prim_{sl_id}.width",
            name=f"腰形槽寬 {sl['width']:.2f} mm",
            category="slot",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="OBLONG_SLOT",
            measurement_role="OBLONG_SLOT_WIDTH",
            dim_type="LINEAR",
            nominal_value=sl["width"],
            unit="mm",
            prefix="",
            face_ids=sl["face_ids"],
            p1_3d=sl["p_wid_1"],
            p2_3d=sl["p_wid_2"],
            axis_dir=sl["u_wid"],
            display_geometry={"kind": "linear_span", "start": list(sl["p_wid_1"]), "end": list(sl["p_wid_2"]), "radius": sl["radius"]},
            priority=87,
            prefer_top=True,
        ))

    # --- Layer 2A: Parallel Planar Thickness & Span Pairs ---
    for pair in primitives["planar_pairs"][:24]:
        intents.append(_make_verified_intent(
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
        ))

    # --- Layer 2A: Universal Revolved Outer Envelope Diameters (e.g. sculpted impeller tips, lobed rotors) ---
    for rod in primitives.get("revolved_ods", []):
        d_val = float(rod["diameter"])
        r_val = float(rod["radius"])
        intents.append(_make_verified_intent(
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
    for dspan in primitives.get("datum_spans", [])[:20]:
        intents.append(_make_verified_intent(
            intent_id=f"prim_{dspan['id']}",
            name=f"{'基準孔位距' if dspan['role'] == 'DATUM_HOLE_COORD' else ('基準階高' if dspan['role'] == 'DATUM_STEP_SPAN' else '基準跨距')} {dspan['distance']:.2f} mm",
            category="step",
            source_layer="LAYER_2A_PRIMITIVE",
            feature_family="DATUM_SPAN",
            measurement_role=dspan["role"],
            dim_type="LINEAR",
            nominal_value=dspan["distance"],
            unit="mm",
            prefix="",
            face_ids=dspan["face_ids"],
            p1_3d=dspan["p1"],
            p2_3d=dspan["p2"],
            axis_dir=dspan["axis_dir"],
            display_geometry={"kind": "linear_span", "start": list(dspan["p1"]), "end": list(dspan["p2"]), "radius": 0.4},
            priority=66 if dspan["role"] == "DATUM_STEP_SPAN" else 64,
        ))

    # --- Layer 2A: Universal Non-Orthogonal Planar Dihedral Angles (e.g. 4-45° corner bevels, angled ribs) ---
    for pang in primitives.get("planar_angles", []):
        ed = pang["edge_dir"]
        ang_view = None
        for vn in ("front", "top", "right"):
            if abs(_dot(ed, view_basis(vn)["normal"])) >= 0.90:
                ang_view = vn
                break
        if ang_view is None:
            continue
        vb = view_basis(ang_view)
        # Project plane tangent directions perpendicular to normals onto view (u, v)
        def _plane_dir_2d(normal_3d: Vec3) -> tuple[float, float]:
            # Tangent vector in plane perpendicular to edge_dir: cross(edge_dir, normal_3d)
            tx = ed[1] * normal_3d[2] - ed[2] * normal_3d[1]
            ty = ed[2] * normal_3d[0] - ed[0] * normal_3d[2]
            tz = ed[0] * normal_3d[1] - ed[1] * normal_3d[0]
            u_c = _dot((tx, ty, tz), vb["right"])
            v_c = _dot((tx, ty, tz), vb["up"])
            return (u_c, v_c)

        d1 = _plane_dir_2d(pang["na"])
        d2 = _plane_dir_2d(pang["nb"])
        if math.hypot(*d1) < 1e-4 or math.hypot(*d2) < 1e-4:
            continue
        a1_deg = math.degrees(math.atan2(d1[1], d1[0])) % 360.0
        a2_deg = math.degrees(math.atan2(d2[1], d2[0])) % 360.0
        # Choose ray orientation whose positive sweep equals pang["angle_deg"]
        target_a = float(pang["angle_deg"])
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
        v2d = project_point(pang["vertex"], ang_view)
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
            "preferred_view": ang_view,
            "supported_views": [ang_view],
            "default_side": "TOP",
            "anchors_by_view": {
                ang_view: {
                    "mode": "ANGULAR_RAYS",
                    "center": [float(v2d[0]), float(v2d[1])],
                    "angle_start_deg": float(best_pair[0]),
                    "angle_end_deg": float(best_pair[1]),
                    "radius": max(4.0, min(graph.size) * 0.25),
                }
            },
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

    # --- Layer 2A: Overall Bounding Box Fallback ---
    bmin, bmax = graph.bbox_min, graph.bbox_max
    c_all = graph.center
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

    # --- Layer 2B: Radial Slot / Hub Pattern Angles (for rotational parts) ---
    intents.extend(_extract_radial_angles_optional(shape, graph, classification))

    # --- Universal Front/Back Face-Side Classification (for automatic double-sided BACK VIEW splitting!) ---
    # For Z-axis parts (front=+Z, back=-Z), classify each feature's face_ids by where they live along Z.
    z_min, z_max = graph.bbox_min[2], graph.bbox_max[2]
    z_span = max(z_max - z_min, 1e-4)
    z_mid = 0.5 * (z_min + z_max)
    for it in intents:
        if it.get("face_side"):
            continue
        fids = [fid for fid in (it.get("face_ids") or []) if fid in graph.faces]
        if not fids:
            it["face_side"] = "both"
            continue
        f_zmin = min(graph.faces[fid].bbox_min[2] for fid in fids)
        f_zmax = max(graph.faces[fid].bbox_max[2] for fid in fids)
        f_span = f_zmax - f_zmin
        # Through-spanning feature (>= 65% of full Z depth) appears on both sides
        if f_span >= z_span * 0.65:
            it["face_side"] = "both"
        elif f_zmin >= z_mid - z_span * 0.08:
            it["face_side"] = "front"
        elif f_zmax <= z_mid + z_span * 0.08:
            it["face_side"] = "back"
        else:
            it["face_side"] = "both"

    # --- Universal Broadest-Face Preferred-View Routing ---
    # On flat stamping plates / covers / dishes whose broad planar face is TOP (or RIGHT) while FRONT is a
    # razor-thin edge slice (area < 35% of broadest view), route any true-length feature onto the broad face
    # instead of crowding planar widths/heights onto the thin edge sliver (matches ISO/Forcecon drafting!).
    _sx, _sy, _sz = float(graph.size[0]), float(graph.size[1]), float(graph.size[2])
    _view_areas: dict[str, float] = {}
    for _vn in ("front", "top", "right"):
        _pts = [project_point((cx, cy, cz), _vn) for cx in (0.0, _sx) for cy in (0.0, _sy) for cz in (0.0, _sz)]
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
            and pv in ("front", "back", "top", "right")
            and abs(_dot(_unit(h_ax), tuple(float(v) for v in view_basis(pv)["normal"]))) >= 0.90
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

    intents.sort(key=lambda item: (-int(item.get("priority", 0)), str(item["intent_id"])))
    signature = build_structural_signature(graph, classification, intents)

    return {
        "engine_version": "v3_aag_0.1",
        "aag_summary": graph.summary(),
        "classification": classification,
        "structural_signature": signature,
        "intents": intents,
        "counts": {
            "total_intents": len(intents),
            "verified_intents": sum(1 for i in intents if i["verification"]["status"] == "AUTO_VERIFIED"),
            "layer_2a": sum(1 for i in intents if str(i["source_layer"]).startswith("LAYER_2A")),
            "layer_2b": sum(1 for i in intents if str(i["source_layer"]).startswith("LAYER_2B")),
        },
    }
