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

import math
from typing import Any, Sequence

from auto_2d_drawing.drawing_projection import project_point, view_basis

from .brep_aag import BRepAAG, Vec3, _canonical_axis, _dot, _norm, _sub, _unit
from .primitive_extractors import LogicalCylinder, extract_all_primitives
from .semantic_extractors import extract_semantics


VIEWS = ("front", "top", "right")


def _project_anchors_by_view(
    p1: Vec3,
    p2: Vec3,
    *,
    dim_type: str,
    nominal: float,
    axis_dir: Vec3 | None = None,
    center_3d: Vec3 | None = None,
    radius: float | None = None,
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
                scored_views.append((2.0 + align, view_name))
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
                    # Prefer front/right for side linear diameter; slightly below circular view unless shaft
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
                bonus = 1.5 if view_name == "front" else (1.3 if view_name == "top" else 1.1)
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
    )
    default_side = _default_side_for_view(anchors_by_view.get(preferred_view), prefer_top=prefer_top)
    checks = [
        {"name": "nominal_positive_finite", "passed": bool(math.isfinite(nominal_value) and nominal_value > 1e-4)},
        {"name": "has_true_view_projection", "passed": len(anchors_by_view) > 0},
        {"name": "face_identity_bound", "passed": len(face_ids) > 0 or measurement_role.startswith("OVERALL")},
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
    """Reuse proven radial slot/band angular detector on rotational impeller-like parts."""
    if classification.get("part_family") != "IMPELLER_BLADE":
        return []
    try:
        import sys
        from pathlib import Path
        scripts_dir = Path(__file__).resolve().parents[2] / "common/scripts"
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        from auto_2d_drawing.view_projector import ViewProjector
        from radial_band_pattern_features import (
            build_radial_band_candidate_rules,
            build_radial_band_render_tasks,
            detect_radial_pattern_bands,
        )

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
        # Resolve exact ray angles via build_radial_band_render_tasks
        task_by_id: dict[str, dict[str, Any]] = {}
        try:
            sels = [{"feature_id": r["rule_id"], "view": best_view, "side": "TOP"} for r in rules]
            tasks = build_radial_band_render_tasks(best_res, sels)
            for t in tasks or []:
                fid = str(t.get("feature_id") or t.get("rule_id") or "")
                if fid:
                    task_by_id[fid] = t
        except Exception:
            pass
        out: list[dict[str, Any]] = []
        for idx, r in enumerate(rules, start=1):
            val = float(r.get("nominal_value") or 0.0)
            if val <= 0.1:
                continue
            rid = str(r.get("rule_id") or f"radial_angle_{idx:02d}")
            t = task_by_id.get(rid) or {}
            center_2d = t.get("center") or best_res.get("center") or [0.0, 0.0]
            a0 = float(t.get("start_angle_deg") or (25.0 + idx * 55.0))
            a1 = float(t.get("end_angle_deg") or (a0 + val))
            arc_r = float(t.get("arc_radius") or t.get("radius") or (min(aag.size[0], aag.size[1]) * 0.35))
            out.append({
                "intent_id": rid,
                "rule_id": rid,
                "name": str(r.get("name") or f"徑向槽角度 {val:.2f}°"),
                "category": "angle",
                "source_layer": "LAYER_2B_RADIAL",
                "feature_family": "RADIAL_SLOT_PATTERN",
                "measurement_role": str(r.get("semantic") or "RADIAL_PATTERN_ANGLE"),
                "dim_type": "ANGULAR",
                "nominal_value": round(val, 6),
                "unit": "deg",
                "default_prefix": "",
                "label": f"{val:.2f}°",
                "face_ids": [],
                "preferred_view": best_view,
                "supported_views": [best_view],
                "default_side": "TOP",
                "anchors_by_view": {
                    best_view: {
                        "mode": "ANGULAR_RAYS",
                        "center": [float(center_2d[0]), float(center_2d[1])],
                        "angle_start_deg": a0,
                        "angle_end_deg": a1,
                        "radius": arc_r,
                    }
                },
                "display_geometry": {
                    "kind": "bbox",
                    "center": list(aag.center),
                    "size": [aag.size[0] * 0.65, aag.size[1] * 0.65, aag.size[2] * 0.3],
                },
                "priority": 86,
                "verification": {
                    "status": "AUTO_VERIFIED",
                    "checks": [{"name": "radial_band_resolved", "passed": True}],
                },
                "source_engine": "v3_aag",
                "radial_rule_payload": r,
            })
        return out
    except Exception:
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
    primitives = extract_all_primitives(graph)
    semantics = extract_semantics(graph, primitives)
    classification = semantics["classification"]

    intents: list[dict[str, Any]] = []
    covered_cyl_fids: set[str] = set()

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
        elif kind == "LINEAR_HOLE_PATTERN" and pat.get("span_distance", 0.0) > 0.2:
            p1, p2 = pat["p1"], pat["p2"]
            intents.append(_make_verified_intent(
                intent_id=f"{pid}.span",
                name=f"孔群中心距 {pat['span_distance']:.2f} mm",
                category="hole",
                source_layer="LAYER_2A_PATTERN",
                feature_family=kind,
                measurement_role="HOLE_PATTERN_PITCH",
                dim_type="LINEAR",
                nominal_value=pat["span_distance"],
                unit="mm",
                prefix="",
                face_ids=pat["face_ids"],
                p1_3d=p1,
                p2_3d=p2,
                axis_dir=_canonical_axis(_sub(p2, p1)),
                display_geometry={"kind": "linear_span", "start": list(p1), "end": list(p2), "radius": 0.45},
                priority=84,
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

    # --- Layer 2A: Parallel Planar Thickness & Span Pairs ---
    for pair in primitives["planar_pairs"][:6]:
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

    # --- Layer 2A: Chamfers & Fillets (Deduplicated by nominal value) ---
    seen_chamfers: set[tuple[int, int]] = set()
    for ch in primitives["chamfers"]:
        key = (round(ch["width"] * 20), round(ch["angle_deg"]))
        if key in seen_chamfers:
            continue
        seen_chamfers.add(key)
        if len(seen_chamfers) > 4:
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
        key = round(fl["radius"] * 20)
        if key in seen_fillets:
            continue
        seen_fillets.add(key)
        if len(seen_fillets) > 4:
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

    # --- Layer 2B: Radial Slot / Hub Pattern Angles (for impellers) ---
    intents.extend(_extract_radial_angles_optional(shape, graph, classification))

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
