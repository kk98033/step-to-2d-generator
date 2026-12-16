"""Phase 2C (Upgraded): Comprehensive 1-face and 2-face interactive 3D measurement on BRepAAG.

Covers the 5 universal CAD geometric measurement atoms so engineers can measure
ANY feature on ANY company's part without writing part-specific Python rules:
  1. Single face:
     - CYLINDER -> Diameter (Ø) + Axial Length
     - TORUS -> Fillet / Groove Minor Radius (R)
     - CONE -> Chamfer Width & Angle (C × °)
     - SPHERE -> Spherical Diameter (SØ)
     - PLANE -> Major & Minor Planar Span
  2. Two faces:
     - Parallel PLANE + PLANE -> Exact perpendicular distance
     - Non-parallel PLANE + PLANE -> Exact included angle (°)
     - Coaxial CYLINDER + CYLINDER -> Radial wall thickness + Axial step/overall span
     - Parallel non-coaxial CYLINDER + CYLINDER -> Center-to-center pitch distance
     - PLANE + parallel-axis CYLINDER -> Axis-to-plane distance
     - PLANE + perpendicular-axis CYLINDER -> Axial distance from plane to cylinder end(s)
     - General fallback (any 2 distinct faces) -> Dominant orthogonal span between centers
"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Sequence

from .brep_aag import BRepAAG, Vec3, _canonical_axis, _dot, _norm, _sub, _unit
from .primitive_extractors import _axes_coaxial, _axes_parallel, _point_line_distance


def _anchor_pair_perpendicular_to_axis(center: Vec3, axis_dir: Vec3, radius: float) -> tuple[Vec3, Vec3]:
    ax = _canonical_axis(axis_dir)
    seed = (1.0, 0.0, 0.0) if abs(ax[0]) < 0.8 else (0.0, 1.0, 0.0)
    u = _unit((
        seed[1] * ax[2] - seed[2] * ax[1],
        seed[2] * ax[0] - seed[0] * ax[2],
        seed[0] * ax[1] - seed[1] * ax[0],
    ))
    p1 = (center[0] - radius * u[0], center[1] - radius * u[1], center[2] - radius * u[2])
    p2 = (center[0] + radius * u[0], center[1] + radius * u[1], center[2] + radius * u[2])
    return p1, p2


def _make_id(prefix: str, face_ids: Sequence[str], role: str) -> str:
    raw = "|".join([prefix, role] + sorted(face_ids))
    return f"pick_{prefix}_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:8]}"


def _point_on_axis(origin: Vec3, axis_dir: Vec3, t: float) -> Vec3:
    return (origin[0] + t * axis_dir[0], origin[1] + t * axis_dir[1], origin[2] + t * axis_dir[2])


def measure_faces(aag: BRepAAG, face_ids: Sequence[str]) -> list[dict[str, Any]]:
    """Generate verified measurement payloads from 1 or 2 user-picked face_ids."""
    unique_ids = list(dict.fromkeys(str(fid) for fid in face_ids if fid in aag.faces))
    if not unique_ids:
        raise ValueError("找不到指定的拓撲面 face_id")
    if len(unique_ids) > 2:
        raise ValueError("自由點面量測一次支援 1 個或 2 個面")

    results: list[dict[str, Any]] = []
    if len(unique_ids) == 1:
        f = aag.faces[unique_ids[0]]
        if f.surface_type == "CYLINDER" and f.radius is not None and f.axis_dir is not None and f.axis_origin is not None:
            diam = f.radius * 2.0
            role = "INNER_DIAMETER" if f.is_concave else "OUTER_DIAMETER"
            p1, p2 = _anchor_pair_perpendicular_to_axis(f.center, f.axis_dir, f.radius)
            results.append({
                "intent_id": _make_id("f1", [f.face_id], role),
                "source_layer": "USER_FACE_PICK",
                "feature_family": "USER_PICKED_CYLINDER",
                "measurement_role": role,
                "dim_type": "DIAMETER",
                "nominal_value": diam,
                "unit": "mm",
                "prefix": "%%c",
                "face_ids": [f.face_id],
                "axis_dir": f.axis_dir,
                "axis_origin": f.axis_origin,
                "radius": f.radius,
                "p1_3d": p1,
                "p2_3d": p2,
                "display_geometry": {
                    "kind": "cylinder_span",
                    "center": list(f.center),
                    "axis_dir": list(f.axis_dir),
                    "radius": f.radius,
                    "length": max(f.axial_length or 0.5, 0.5),
                    "is_concave": bool(f.is_concave),
                },
                "label": f"%%c{diam:.2f}",
                "name": f"點選{'內孔' if f.is_concave else '外徑'} Ø{diam:.2f}",
            })
            if f.axial_length and f.axial_length > 0.12 and f.axial_min is not None and f.axial_max is not None:
                pa = _point_on_axis(f.axis_origin, f.axis_dir, f.axial_min)
                pb = _point_on_axis(f.axis_origin, f.axis_dir, f.axial_max)
                results.append({
                    "intent_id": _make_id("f1", [f.face_id], "AXIAL_LENGTH"),
                    "source_layer": "USER_FACE_PICK",
                    "feature_family": "USER_PICKED_CYLINDER",
                    "measurement_role": "AXIAL_LENGTH",
                    "dim_type": "LINEAR",
                    "nominal_value": f.axial_length,
                    "unit": "mm",
                    "prefix": "",
                    "face_ids": [f.face_id],
                    "axis_dir": f.axis_dir,
                    "p1_3d": pa,
                    "p2_3d": pb,
                    "display_geometry": {
                        "kind": "linear_span",
                        "start": list(pa),
                        "end": list(pb),
                        "radius": max(f.radius * 0.2, 0.3),
                    },
                    "label": f"{f.axial_length:.2f}",
                    "name": f"點選圓柱軸長 {f.axial_length:.2f} mm",
                })
        elif f.surface_type == "TORUS" and f.minor_radius is not None:
            r = f.minor_radius
            results.append({
                "intent_id": _make_id("f1", [f.face_id], "FILLET_RADIUS"),
                "source_layer": "USER_FACE_PICK",
                "feature_family": "USER_PICKED_FILLET",
                "measurement_role": "FILLET_RADIUS",
                "dim_type": "RADIUS",
                "nominal_value": r,
                "unit": "mm",
                "prefix": "R",
                "face_ids": [f.face_id],
                "p1_3d": f.center,
                "p2_3d": (f.center[0] + r, f.center[1], f.center[2]),
                "display_geometry": {"kind": "bbox", "center": list(f.center), "size": list(f.size)},
                "label": f"R{r:.2f}",
                "name": f"點選圓角 R{r:.2f}",
            })
        elif f.surface_type == "SPHERE" and f.radius is not None:
            diam = f.radius * 2.0
            results.append({
                "intent_id": _make_id("f1", [f.face_id], "SPHERE_DIAMETER"),
                "source_layer": "USER_FACE_PICK",
                "feature_family": "USER_PICKED_SPHERE",
                "measurement_role": "SPHERE_DIAMETER",
                "dim_type": "RADIUS",
                "nominal_value": f.radius,
                "unit": "mm",
                "prefix": "SR",
                "face_ids": [f.face_id],
                "p1_3d": f.center,
                "p2_3d": (f.center[0] + f.radius, f.center[1], f.center[2]),
                "display_geometry": {"kind": "bbox", "center": list(f.center), "size": list(f.size)},
                "label": f"SØ{diam:.2f}",
                "name": f"點選球面 SØ{diam:.2f}",
            })
        elif f.surface_type == "CONE" and f.axial_length is not None:
            w = f.axial_length
            ang = f.semi_angle_deg or 45.0
            results.append({
                "intent_id": _make_id("f1", [f.face_id], "CHAMFER_WIDTH"),
                "source_layer": "USER_FACE_PICK",
                "feature_family": "USER_PICKED_CHAMFER",
                "measurement_role": "CHAMFER_WIDTH",
                "dim_type": "CHAMFER",
                "nominal_value": w,
                "unit": "mm",
                "prefix": "C",
                "face_ids": [f.face_id],
                "p1_3d": f.bbox_min,
                "p2_3d": f.bbox_max,
                "display_geometry": {"kind": "bbox", "center": list(f.center), "size": list(f.size)},
                "label": f"C{w:.2f} ({ang:.0f}°)",
                "name": f"點選倒角 C{w:.2f} × {ang:.0f}°",
            })
        elif f.surface_type == "PLANE":
            spans = sorted([(f.size[i], i) for i in range(3) if f.size[i] > 0.1], reverse=True)
            for idx_s, (length, axis_i) in enumerate(spans[:2]):
                p1 = list(f.center)
                p2 = list(f.center)
                p1[axis_i] = f.bbox_min[axis_i]
                p2[axis_i] = f.bbox_max[axis_i]
                ax = tuple(1.0 if k == axis_i else 0.0 for k in range(3))
                role = "PLANAR_MAJOR_SPAN" if idx_s == 0 else "PLANAR_MINOR_SPAN"
                results.append({
                    "intent_id": _make_id("f1", [f.face_id], role),
                    "source_layer": "USER_FACE_PICK",
                    "feature_family": "USER_PICKED_PLANE",
                    "measurement_role": role,
                    "dim_type": "LINEAR",
                    "nominal_value": length,
                    "unit": "mm",
                    "prefix": "",
                    "face_ids": [f.face_id],
                    "axis_dir": ax,
                    "p1_3d": tuple(p1),
                    "p2_3d": tuple(p2),
                    "display_geometry": {"kind": "linear_span", "start": p1, "end": p2, "radius": 0.4},
                    "label": f"{length:.2f}",
                    "name": f"點選平面{'長邊' if idx_s == 0 else '短邊'} {length:.2f} mm",
                })
        return results

    # 2 faces selected
    fa, fb = aag.faces[unique_ids[0]], aag.faces[unique_ids[1]]

    # Case 2.1: PLANE + PLANE
    if fa.surface_type == "PLANE" and fb.surface_type == "PLANE" and fa.outward_normal and fb.outward_normal:
        na, nb = fa.outward_normal, fb.outward_normal
        if _axes_parallel(na, nb):
            dist = abs(_dot(_sub(fa.center, fb.center), na))
            if dist > 1e-4:
                ax = _canonical_axis(na)
                mid = tuple(0.5 * (fa.center[k] + fb.center[k]) for k in range(3))
                da = (fa.plane_d or _dot(fa.center, na)) - _dot(mid, na)
                p1 = (mid[0] + da * na[0], mid[1] + da * na[1], mid[2] + da * na[2])
                db = (fb.plane_d or _dot(fb.center, nb)) - _dot(mid, nb)
                p2 = (mid[0] + db * nb[0], mid[1] + db * nb[1], mid[2] + db * nb[2])
                results.append({
                    "intent_id": _make_id("f2", [fa.face_id, fb.face_id], "PLANE_TO_PLANE_DISTANCE"),
                    "source_layer": "USER_FACE_PICK",
                    "feature_family": "USER_PICKED_PAIR",
                    "measurement_role": "PLANE_TO_PLANE_DISTANCE",
                    "dim_type": "LINEAR",
                    "nominal_value": dist,
                    "unit": "mm",
                    "prefix": "",
                    "face_ids": [fa.face_id, fb.face_id],
                    "axis_dir": ax,
                    "p1_3d": p1,
                    "p2_3d": p2,
                    "display_geometry": {"kind": "linear_span", "start": list(p1), "end": list(p2), "radius": 0.4},
                    "label": f"{dist:.2f}",
                    "name": f"雙平面間距 {dist:.2f} mm",
                })
        else:
            cos_a = max(-1.0, min(1.0, abs(_dot(na, nb))))
            angle_deg = math.degrees(math.acos(cos_a))
            if 1.0 < angle_deg < 179.0:
                results.append({
                    "intent_id": _make_id("f2", [fa.face_id, fb.face_id], "PLANE_INCLUDED_ANGLE"),
                    "source_layer": "USER_FACE_PICK",
                    "feature_family": "USER_PICKED_PAIR",
                    "measurement_role": "PLANE_INCLUDED_ANGLE",
                    "dim_type": "ANGULAR",
                    "nominal_value": angle_deg,
                    "unit": "deg",
                    "prefix": "",
                    "face_ids": [fa.face_id, fb.face_id],
                    "p1_3d": fa.center,
                    "p2_3d": fb.center,
                    "display_geometry": {"kind": "point_set", "points": [list(fa.center), list(fb.center)], "radius": 0.6},
                    "label": f"{angle_deg:.2f}°",
                    "name": f"雙平面夾角 {angle_deg:.2f}°",
                })

    # Case 2.2: CYLINDER + CYLINDER
    elif (
        fa.surface_type == "CYLINDER"
        and fb.surface_type == "CYLINDER"
        and fa.axis_dir
        and fb.axis_dir
        and fa.axis_origin
        and fb.axis_origin
    ):
        if _axes_coaxial(fa.axis_origin, fa.axis_dir, fb.axis_origin, fb.axis_dir, dist_tol=0.08):
            ax = _canonical_axis(fa.axis_dir)
            org = fa.axis_origin
            # 2.2a: Radial wall thickness (when radii differ)
            if fa.radius is not None and fb.radius is not None and abs(fa.radius - fb.radius) > 0.05:
                wall = abs(fa.radius - fb.radius)
                r_in, r_out = sorted((fa.radius, fb.radius))
                seed = (1.0, 0.0, 0.0) if abs(ax[0]) < 0.8 else (0.0, 1.0, 0.0)
                u = _unit((
                    seed[1] * ax[2] - seed[2] * ax[1],
                    seed[2] * ax[0] - seed[0] * ax[2],
                    seed[0] * ax[1] - seed[1] * ax[0],
                ))
                c = fa.center
                p1 = (c[0] + r_in * u[0], c[1] + r_in * u[1], c[2] + r_in * u[2])
                p2 = (c[0] + r_out * u[0], c[1] + r_out * u[1], c[2] + r_out * u[2])
                results.append({
                    "intent_id": _make_id("f2", [fa.face_id, fb.face_id], "RADIAL_WALL_THICKNESS"),
                    "source_layer": "USER_FACE_PICK",
                    "feature_family": "USER_PICKED_PAIR",
                    "measurement_role": "RADIAL_WALL_THICKNESS",
                    "dim_type": "LINEAR",
                    "nominal_value": wall,
                    "unit": "mm",
                    "prefix": "",
                    "face_ids": [fa.face_id, fb.face_id],
                    "axis_dir": u,
                    "p1_3d": p1,
                    "p2_3d": p2,
                    "display_geometry": {"kind": "linear_span", "start": list(p1), "end": list(p2), "radius": 0.35},
                    "label": f"{wall:.2f}",
                    "name": f"同軸壁厚/台階差 {wall:.2f} mm",
                })
            # 2.2b: Combined axial span across two coaxial cylinders (e.g. step-to-step length!)
            if fa.axial_min is not None and fa.axial_max is not None and fb.axial_min is not None and fb.axial_max is not None:
                pa0, pa1 = _point_on_axis(fa.axis_origin, fa.axis_dir, fa.axial_min), _point_on_axis(fa.axis_origin, fa.axis_dir, fa.axial_max)
                pb0, pb1 = _point_on_axis(fb.axis_origin, fb.axis_dir, fb.axial_min), _point_on_axis(fb.axis_origin, fb.axis_dir, fb.axial_max)
                ts = [_dot(_sub(p, org), ax) for p in (pa0, pa1, pb0, pb1)]
                t_lo, t_hi = min(ts), max(ts)
                span_len = t_hi - t_lo
                if span_len > 0.15:
                    q1, q2 = _point_on_axis(org, ax, t_lo), _point_on_axis(org, ax, t_hi)
                    results.append({
                        "intent_id": _make_id("f2", [fa.face_id, fb.face_id], "COAXIAL_AXIAL_SPAN"),
                        "source_layer": "USER_FACE_PICK",
                        "feature_family": "USER_PICKED_PAIR",
                        "measurement_role": "COAXIAL_AXIAL_SPAN",
                        "dim_type": "LINEAR",
                        "nominal_value": span_len,
                        "unit": "mm",
                        "prefix": "",
                        "face_ids": [fa.face_id, fb.face_id],
                        "axis_dir": ax,
                        "p1_3d": q1,
                        "p2_3d": q2,
                        "display_geometry": {"kind": "linear_span", "start": list(q1), "end": list(q2), "radius": 0.4},
                        "label": f"{span_len:.2f}",
                        "name": f"同軸雙段總跨距 {span_len:.2f} mm",
                    })
        elif _axes_parallel(fa.axis_dir, fb.axis_dir):
            ax = _canonical_axis(fa.axis_dir)
            dist = _point_line_distance(fb.center, fa.center, ax)
            if dist > 0.05:
                delta = _sub(fb.center, fa.center)
                along = _dot(delta, ax)
                p2 = (fb.center[0] - along * ax[0], fb.center[1] - along * ax[1], fb.center[2] - along * ax[2])
                results.append({
                    "intent_id": _make_id("f2", [fa.face_id, fb.face_id], "HOLE_CENTER_DISTANCE"),
                    "source_layer": "USER_FACE_PICK",
                    "feature_family": "USER_PICKED_PAIR",
                    "measurement_role": "HOLE_CENTER_DISTANCE",
                    "dim_type": "LINEAR",
                    "nominal_value": dist,
                    "unit": "mm",
                    "prefix": "",
                    "face_ids": [fa.face_id, fb.face_id],
                    "axis_dir": _canonical_axis(_sub(p2, fa.center)),
                    "p1_3d": fa.center,
                    "p2_3d": p2,
                    "display_geometry": {"kind": "linear_span", "start": list(fa.center), "end": list(p2), "radius": 0.4},
                    "label": f"{dist:.2f}",
                    "name": f"雙圓柱中心距 {dist:.2f} mm",
                })

    # Case 2.3: PLANE + CYLINDER (both parallel-axis AND perpendicular-axis!)
    elif {fa.surface_type, fb.surface_type} == {"PLANE", "CYLINDER"}:
        pln, cyl = (fa, fb) if fa.surface_type == "PLANE" else (fb, fa)
        if pln.outward_normal and cyl.axis_dir and cyl.axis_origin:
            n = pln.outward_normal
            dot_na = abs(_dot(n, cyl.axis_dir))
            if dot_na < 0.08:
                # Axis parallel to plane -> perpendicular distance from axis to plane
                dist = abs(_dot(_sub(cyl.center, pln.center), n))
                if dist > 0.05:
                    dp = (pln.plane_d or _dot(pln.center, n)) - _dot(cyl.center, n)
                    p_on_plane = (cyl.center[0] + dp * n[0], cyl.center[1] + dp * n[1], cyl.center[2] + dp * n[2])
                    results.append({
                        "intent_id": _make_id("f2", [fa.face_id, fb.face_id], "AXIS_TO_PLANE_DISTANCE"),
                        "source_layer": "USER_FACE_PICK",
                        "feature_family": "USER_PICKED_PAIR",
                        "measurement_role": "AXIS_TO_PLANE_DISTANCE",
                        "dim_type": "LINEAR",
                        "nominal_value": dist,
                        "unit": "mm",
                        "prefix": "",
                        "face_ids": [fa.face_id, fb.face_id],
                        "axis_dir": _canonical_axis(n),
                        "p1_3d": p_on_plane,
                        "p2_3d": cyl.center,
                        "display_geometry": {"kind": "linear_span", "start": list(p_on_plane), "end": list(cyl.center), "radius": 0.4},
                        "label": f"{dist:.2f}",
                        "name": f"軸心至平面距離 {dist:.2f} mm",
                    })
            elif dot_na > 0.98 and cyl.axial_min is not None and cyl.axial_max is not None:
                # Axis perpendicular to plane (e.g. end face to stepped shaft journal!)
                ax = _canonical_axis(cyl.axis_dir)
                p_plane_on_ax = _point_on_axis(
                    cyl.axis_origin,
                    ax,
                    _dot(_sub(pln.center, cyl.axis_origin), ax),
                )
                p_c0 = _point_on_axis(cyl.axis_origin, cyl.axis_dir, cyl.axial_min)
                p_c1 = _point_on_axis(cyl.axis_origin, cyl.axis_dir, cyl.axial_max)
                d0 = _norm(_sub(p_c0, p_plane_on_ax))
                d1 = _norm(_sub(p_c1, p_plane_on_ax))
                far_pt, far_d = (p_c1, d1) if d1 >= d0 else (p_c0, d0)
                if far_d > 0.1:
                    results.append({
                        "intent_id": _make_id("f2", [fa.face_id, fb.face_id], "END_FACE_TO_STEP_DISTANCE"),
                        "source_layer": "USER_FACE_PICK",
                        "feature_family": "USER_PICKED_PAIR",
                        "measurement_role": "END_FACE_TO_STEP_DISTANCE",
                        "dim_type": "LINEAR",
                        "nominal_value": far_d,
                        "unit": "mm",
                        "prefix": "",
                        "face_ids": [fa.face_id, fb.face_id],
                        "axis_dir": ax,
                        "p1_3d": p_plane_on_ax,
                        "p2_3d": far_pt,
                        "display_geometry": {"kind": "linear_span", "start": list(p_plane_on_ax), "end": list(far_pt), "radius": 0.4},
                        "label": f"{far_d:.2f}",
                        "name": f"端面至圓柱遠端距 {far_d:.2f} mm",
                    })

    # Case 2.4: General fallback for any other 2 distinct faces (dominant orthogonal coordinate distance)
    if not results:
        delta = _sub(fb.center, fa.center)
        abs_d = [(abs(delta[k]), k) for k in range(3)]
        best_val, best_axis = max(abs_d)
        if best_val > 0.15:
            p1 = list(fa.center)
            p2 = list(fa.center)
            p2[best_axis] = fb.center[best_axis]
            ax = tuple(1.0 if k == best_axis else 0.0 for k in range(3))
            axis_lbl = ("X", "Y", "Z")[best_axis]
            results.append({
                "intent_id": _make_id("f2", [fa.face_id, fb.face_id], f"FACE_SPAN_{axis_lbl}"),
                "source_layer": "USER_FACE_PICK",
                "feature_family": "USER_PICKED_PAIR",
                "measurement_role": "GENERAL_FACE_DISTANCE",
                "dim_type": "LINEAR",
                "nominal_value": best_val,
                "unit": "mm",
                "prefix": "",
                "face_ids": [fa.face_id, fb.face_id],
                "axis_dir": ax,
                "p1_3d": tuple(p1),
                "p2_3d": tuple(p2),
                "display_geometry": {"kind": "linear_span", "start": p1, "end": p2, "radius": 0.4},
                "label": f"{best_val:.2f}",
                "name": f"雙面 {axis_lbl} 軸間距 {best_val:.2f} mm",
            })

    return results
