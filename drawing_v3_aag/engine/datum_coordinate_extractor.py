"""V5-M3A: Universal 3D Datum-Axis / Datum-Hole Orthogonal Coordinate & Z-Step Extractor.

Pure OpenCASCADE B-Rep AAG geometry — zero hardcoded coordinates, part numbers,
or single-model assumptions.

Extracts:
  1. Primary Circular Datum Axes (DATUM_A, DATUM_B, ...) — concentric motor/bearing hubs,
     central bores, or corner-nearest locating/heatpipe bores.
  2. Datum-Axis <-> Datum-Axis orthogonal spans (e.g. twin-blower motor pitch dX / dY).
  3. Datum-Axis / Primary-Locating-Hole <-> Mounting Hole / Boss / Keyhole orthogonal coords.
  4. Datum-Axis / Primary-Bore <-> Outer Bounding Datum Edges orthogonal coords.
  5. Flat Baseplate Datum (largest planar face / Z_min) <-> Parallel Z-Step faces
     (0.10–8.50 mm thin-view step heights with explicit ``is_chamfer=False``,
     ``feature_role="DATUM_Z_STEP"``).
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from .brep_aag import BRepAAG, FaceNode, Vec3, _canonical_axis, _dot, _norm, _sub, _unit
from .primitive_extractors import (
    LogicalCylinder,
    _axes_parallel,
    _face_bbox_3d_list,
    _is_internal_feature_pair,
    _union_bboxes_3d,
)


def _snap_world_axis(v: Vec3) -> tuple[Vec3, int | None]:
    """Snap a near-world unit vector to exact cardinal X/Y/Z if within ~3 deg."""
    u = _canonical_axis(v)
    for ax_i in range(3):
        if abs(u[ax_i]) >= 0.9985:
            return (tuple(1.0 if k == ax_i else 0.0 for k in range(3)), ax_i)
    return (u, None)


def _orthonormal_plane_basis(axis_dir: Vec3) -> tuple[Vec3, Vec3, Vec3]:
    """Return canonical right-handed basis (u_ax, v_ax, w_ax) with w_ax == axis_dir."""
    w, w_idx = _snap_world_axis(axis_dir)
    if w_idx == 2:
        return ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
    if w_idx == 1:
        return ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, 1.0, 0.0))
    if w_idx == 0:
        return ((0.0, 1.0, 0.0), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0))
    seed = (1.0, 0.0, 0.0) if abs(w[0]) < 0.8 else (0.0, 1.0, 0.0)
    u = _unit((
        seed[1] * w[2] - seed[2] * w[1],
        seed[2] * w[0] - seed[0] * w[2],
        seed[0] * w[1] - seed[1] * w[0],
    ))
    v = _unit((
        w[1] * u[2] - w[2] * u[1],
        w[2] * u[0] - w[0] * u[2],
        w[0] * u[1] - w[1] * u[0],
    ))
    return (u, v, w)


def _aligned_plane_basis(
    axis_dir: Vec3,
    canonical_frame: Mapping[str, Any] | None = None,
) -> tuple[Vec3, Vec3, Vec3]:
    """Return right-handed basis (u_ax, v_ax, w_ax) aligned with canonical_frame when available."""
    w_raw = _unit(axis_dir)
    if isinstance(canonical_frame, Mapping):
        ex = canonical_frame.get("ex")
        ey = canonical_frame.get("ey")
        ez = canonical_frame.get("ez")
        if (
            isinstance(ex, (list, tuple)) and len(ex) == 3
            and isinstance(ey, (list, tuple)) and len(ey) == 3
            and isinstance(ez, (list, tuple)) and len(ez) == 3
        ):
            f_axes = [
                _unit((float(ex[0]), float(ex[1]), float(ex[2]))),
                _unit((float(ey[0]), float(ey[1]), float(ey[2]))),
                _unit((float(ez[0]), float(ez[1]), float(ez[2]))),
            ]
            best_i = max(range(3), key=lambda k: abs(_dot(f_axes[k], w_raw)))
            if abs(_dot(f_axes[best_i], w_raw)) >= 0.90:
                w = f_axes[best_i]
                if _dot(w, w_raw) < 0.0:
                    w = (-w[0], -w[1], -w[2])
                others = [f_axes[k] for k in range(3) if k != best_i]
                u = others[0]
                # Guarantee right-handedness (u x v == w)
                v = _unit((
                    w[1] * u[2] - w[2] * u[1],
                    w[2] * u[0] - w[0] * u[2],
                    w[0] * u[1] - w[1] * u[0],
                ))
                return (u, v, w)
    return _orthonormal_plane_basis(axis_dir)


def _axis_bbox_extents(aag: BRepAAG, axis_vec: Vec3) -> tuple[float, float]:
    # For cardinal axes the global AABB is exact; for rotated canonical axes project all face bboxes!
    if max(abs(axis_vec[0]), abs(axis_vec[1]), abs(axis_vec[2])) >= 0.999:
        vals = [
            _dot((x, y, z), axis_vec)
            for x in (aag.bbox_min[0], aag.bbox_max[0])
            for y in (aag.bbox_min[1], aag.bbox_max[1])
            for z in (aag.bbox_min[2], aag.bbox_max[2])
        ]
        return (min(vals), max(vals))
    lo = float("inf")
    hi = float("-inf")
    for f in aag.faces.values():
        bx0, by0, bz0 = f.bbox_min
        bx1, by1, bz1 = f.bbox_max
        # Tight projection of face AABB onto axis_vec
        c_lo = (
            (bx0 if axis_vec[0] >= 0 else bx1) * axis_vec[0]
            + (by0 if axis_vec[1] >= 0 else by1) * axis_vec[1]
            + (bz0 if axis_vec[2] >= 0 else bz1) * axis_vec[2]
        )
        c_hi = (
            (bx1 if axis_vec[0] >= 0 else bx0) * axis_vec[0]
            + (by1 if axis_vec[1] >= 0 else by0) * axis_vec[1]
            + (bz1 if axis_vec[2] >= 0 else bz0) * axis_vec[2]
        )
        if c_lo < lo:
            lo = c_lo
        if c_hi > hi:
            hi = c_hi
    if not (math.isfinite(lo) and math.isfinite(hi)):
        return (0.0, 0.0)
    return (lo, hi)


def _choose_hole_axis(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
    classification: dict[str, Any] | None = None,
) -> Vec3:
    """Pick the primary hole/datum axis dynamically from cylinder alignment or thin envelope axis."""
    cls = classification or {}
    p_ax = cls.get("primary_axis")
    if p_ax and len(p_ax) == 3:
        return _snap_world_axis((float(p_ax[0]), float(p_ax[1]), float(p_ax[2])))[0]

    # Cluster full concave holes by axis direction
    buckets: list[tuple[Vec3, float]] = []
    for c in cylinders:
        if c.total_angular_span_deg < 180.0 or c.diameter < 0.8:
            continue
        w = (2.0 if c.is_concave else 0.6) * (1.0 + min(c.diameter, 50.0) * 0.08)
        ax, _ = _snap_world_axis(c.axis_dir)
        placed = False
        for i, (bax, bw) in enumerate(buckets):
            if _axes_parallel(bax, ax, cos_tol=0.985):
                buckets[i] = (bax, bw + w)
                placed = True
                break
        if not placed:
            buckets.append((ax, w))
    if buckets:
        buckets.sort(key=lambda item: -item[1])
        return buckets[0][0]

    thin_i = min(range(3), key=lambda k: aag.size[k])
    return tuple(1.0 if k == thin_i else 0.0 for k in range(3))


def _cluster_axial_stations(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
    u_ax: Vec3,
    v_ax: Vec3,
    w_ax: Vec3,
) -> list[dict[str, Any]]:
    """Group coaxial full cylinders (across ALL solids) into unique 2D (u, v) axial stations."""
    candidates = [
        c for c in cylinders
        if c.total_angular_span_deg >= 180.0
        and c.diameter >= 0.8
        and _axes_parallel(c.axis_dir, w_ax, cos_tol=0.96)
    ]
    stations: list[dict[str, Any]] = []
    for cyl in sorted(candidates, key=lambda c: (-c.diameter, -c.axial_length)):
        u = _dot(cyl.center, u_ax)
        v = _dot(cyl.center, v_ax)
        w = _dot(cyl.center, w_ax)
        placed = False
        for st in stations:
            if math.hypot(u - st["u"], v - st["v"]) <= 0.28:
                st["cylinders"].append(cyl)
                st["diameters"].append(cyl.diameter)
                st["solid_indices"].add(cyl.solid_index)
                for fid in cyl.face_ids:
                    if fid not in st["face_ids"]:
                        st["face_ids"].append(fid)
                if cyl.is_concave:
                    st["concave_count"] += 1
                    st["max_concave_diam"] = max(st["max_concave_diam"], cyl.diameter)
                else:
                    st["convex_count"] += 1
                st["w_vals"].append(w)
                placed = True
                break
        if not placed:
            stations.append({
                "u": u,
                "v": v,
                "w_vals": [w],
                "cylinders": [cyl],
                "diameters": [cyl.diameter],
                "solid_indices": {cyl.solid_index},
                "face_ids": list(cyl.face_ids),
                "concave_count": 1 if cyl.is_concave else 0,
                "convex_count": 0 if cyl.is_concave else 1,
                "max_concave_diam": cyl.diameter if cyl.is_concave else 0.0,
            })

    out: list[dict[str, Any]] = []
    for idx, st in enumerate(stations, start=1):
        # Compute unique distinct diameters (counting coaxial rings of distinct radius)
        uniq_diams: list[float] = []
        for d in sorted(st["diameters"], reverse=True):
            if not uniq_diams or abs(d - uniq_diams[-1]) > max(0.08, d * 0.015):
                uniq_diams.append(d)
        # Recompute accurate centroid from largest 3 cylinders at this station
        top_c = sorted(st["cylinders"], key=lambda c: (-c.diameter, -c.axial_length))[:3]
        u_avg = sum(_dot(c.center, u_ax) for c in top_c) / len(top_c)
        v_avg = sum(_dot(c.center, v_ax) for c in top_c) / len(top_c)
        w_med = sorted(st["w_vals"])[len(st["w_vals"]) // 2]
        ctr_3d: Vec3 = (
            u_avg * u_ax[0] + v_avg * v_ax[0] + w_med * w_ax[0],
            u_avg * u_ax[1] + v_avg * v_ax[1] + w_med * w_ax[1],
            u_avg * u_ax[2] + v_avg * v_ax[2] + w_med * w_ax[2],
        )
        f_objs = [aag.faces[fid] for fid in st["face_ids"][:8] if fid in aag.faces]
        bbox_3d = _union_bboxes_3d([_face_bbox_3d_list(f) for f in f_objs])
        if bbox_3d is None:
            r_b = max(0.5, max(st["diameters"]) * 0.5)
            bbox_3d = [
                ctr_3d[0] - r_b, ctr_3d[1] - r_b, ctr_3d[2] - r_b,
                ctr_3d[0] + r_b, ctr_3d[1] + r_b, ctr_3d[2] + r_b,
            ]
        out.append({
            "station_id": f"ST_{idx:02d}",
            "u": u_avg,
            "v": v_avg,
            "w": w_med,
            "center_3d": ctr_3d,
            "max_diam": max(st["diameters"]),
            "min_diam": min(st["diameters"]),
            "max_concave_diam": st["max_concave_diam"],
            "distinct_ring_count": len(uniq_diams),
            "cyl_count": len(st["cylinders"]),
            "concave_count": st["concave_count"],
            "convex_count": st["convex_count"],
            "solid_indices": sorted(st["solid_indices"]),
            "face_ids": st["face_ids"][:8],
            "bbox_3d": bbox_3d,
            "is_vent_swarm": False,
        })
    return out


def _tag_vent_swarms(
    stations: list[dict[str, Any]],
    hole_patterns: Sequence[dict[str, Any]],
    datum_hubs: Sequence[dict[str, Any]],
) -> None:
    """Mark tiny high-count stator/ventilation hole swarms so mounting holes take priority.

    Only suppresses a hole pattern as a cooling-vent swarm when either a large circular motor/inlet
    hub exists (`datum_hubs`) OR the pattern has >= 10 small holes; never discards a 6-8 hole
    tapped mounting bolt grid (e.g. 6-M2*P0.4) on a flat thermal plate!
    """
    has_hub = any(h["max_diam"] >= 14.0 for h in datum_hubs)
    for pat in hole_patterns:
        cnt = int(pat.get("count") or 0)
        hd = float(pat.get("hole_diameter") or 0.0)
        if cnt < 6:
            continue
        if (not has_hub) and cnt < 10:
            continue
        # High-count vent rings or micro-pin holes around motor hubs
        if hd <= 4.2 or cnt >= 10:
            c3s = pat.get("centers_3d") or ()
            for st in stations:
                if st["distinct_ring_count"] >= 3 or st["max_diam"] >= 10.0:
                    continue
                if any(_norm(_sub(st["center_3d"], tuple(p))) <= 0.6 for p in c3s):
                    if len(stations) > 10 or hd <= 2.0:
                        st["is_vent_swarm"] = True
    # Also mark tiny micro-holes sitting inside a concentric motor hub radius (e.g. stator cooling vents)
    for hub in datum_hubs:
        hub_r = hub["max_diam"] * 0.5
        if hub_r < 12.0:
            continue
        for st in stations:
            if st is hub or st["distinct_ring_count"] >= 3:
                continue
            d_hub = math.hypot(st["u"] - hub["u"], st["v"] - hub["v"])
            if 1.0 < d_hub < hub_r * 0.65 and st["max_diam"] <= 4.5:
                st["is_vent_swarm"] = True


def _extract_z_steps(
    aag: BRepAAG,
    thin_ax_i: int,
    *,
    thin_ax_vec: Vec3 | None = None,
    max_z_steps: int = 28,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Extract parallel Z-step heights from primary flat baseplate datum & extreme outer planes."""
    ax_vec = _unit(thin_ax_vec) if thin_ax_vec is not None else tuple(1.0 if k == thin_ax_i else 0.0 for k in range(3))
    z_lo_all, z_hi_all = _axis_bbox_extents(aag, ax_vec)
    span_z = max(z_hi_all - z_lo_all, 0.0)
    if span_z < 0.25:
        return None, []

    planes = [
        f for f in aag.faces_by_type("PLANE")
        if f.outward_normal is not None
        and abs(_dot(f.outward_normal, ax_vec)) >= 0.985
        and f.area >= 0.5
    ]
    if len(planes) < 2:
        return None, []

    # Cluster planar faces into distinct Z-levels along ax_vec (0.03 mm tolerance)
    levels: list[dict[str, Any]] = []
    for pf in sorted(planes, key=lambda f: _dot(f.center, ax_vec)):
        z_val = float(_dot(pf.center, ax_vec))
        if levels and abs(z_val - levels[-1]["z"]) <= 0.03:
            lvl = levels[-1]
            tot = lvl["area"] + pf.area
            lvl["z"] = (lvl["z"] * lvl["area"] + z_val * pf.area) / max(tot, 1e-6)
            lvl["area"] = tot
            lvl["faces"].append(pf)
        else:
            levels.append({"z": z_val, "area": pf.area, "faces": [pf]})

    if len(levels) < 2:
        return None, []

    # Primary flat baseplate datum = largest-area planar level along ax_vec
    datum_lvl = max(levels, key=lambda lv: lv["area"])
    datum_z = datum_lvl["z"]
    datum_fboxes = [_face_bbox_3d_list(f) for f in sorted(datum_lvl["faces"], key=lambda x: -x.area)[:12]]
    datum_bbox = _union_bboxes_3d(datum_fboxes)
    datum_fids = [f.face_id for f in sorted(datum_lvl["faces"], key=lambda x: -x.area)[:4]]
    datum_info = {
        "datum_id": "DATUM_Z",
        "axis_i": thin_ax_i,
        "axis_dir": [round(x, 6) for x in ax_vec],
        "z_coord": round(datum_z, 4),
        "area": round(datum_lvl["area"], 2),
        "face_ids": datum_fids,
    }

    # Include opposite extreme planar levels (allowing small-area locating-tab/snap-post tips down to
    # max(1.5, min(8.0, 0.1% of datum area))), primary largest-solid extreme levels, AND top-2 secondary faces
    ref_levels: list[tuple[str, dict[str, Any], float]] = [("DATUM_Z", datum_lvl, 1.0)]
    ext_area_floor = max(1.5, min(8.0, datum_lvl["area"] * 0.001))
    for tag_ext, ext_lvl in (("DATUM_Z_MIN", levels[0]), ("DATUM_Z_MAX", levels[-1])):
        if ext_lvl is not datum_lvl and abs(ext_lvl["z"] - datum_z) >= 0.25 and ext_lvl["area"] >= ext_area_floor:
            ref_levels.append((tag_ext, ext_lvl, 0.72))

    solid_areas: dict[int, float] = {}
    for f_all in aag.faces.values():
        si = int(getattr(f_all, "solid_index", 0) or 0)
        solid_areas[si] = solid_areas.get(si, 0.0) + float(getattr(f_all, "area", 0.0) or 0.0)
    if len(solid_areas) >= 2:
        prim_si = max(solid_areas, key=lambda k: solid_areas[k])
        prim_lvls = [
            lv for lv in levels
            if any(int(getattr(pf, "solid_index", 0) or 0) == prim_si for pf in lv["faces"])
            and lv["area"] >= max(6.0, datum_lvl["area"] * 0.03)
        ]
        if prim_lvls:
            for tag_p, p_lv in (("DATUM_Z_PRIM_MIN", prim_lvls[0]), ("DATUM_Z_PRIM_MAX", prim_lvls[-1])):
                if all(p_lv is not rl for _, rl, _ in ref_levels) and abs(p_lv["z"] - datum_z) >= 0.25:
                    ref_levels.append((tag_p, p_lv, 0.85))

    major_sec_lvls = sorted(
        [lv for lv in levels if all(lv is not rl for _, rl, _ in ref_levels) and lv["area"] >= max(8.0, datum_lvl["area"] * 0.012)],
        key=lambda lv: -lv["area"],
    )[:6]
    for s_i, s_lv in enumerate(major_sec_lvls, start=1):
        ref_levels.append((f"DATUM_Z_SEC_{s_i}", s_lv, 0.65))

    max_step = min(max(12.0, span_z * 0.985), span_z - 0.02)
    min_area_thresh = max(0.8, min(3.0, datum_lvl["area"] * 0.0004))

    # V5.5 Universal Longitudinal End-Zone Awareness for Elongated Thin Parts:
    # Detect the longest principal bounding-box axis orthogonal to ax_vec so local end-bracket
    # Z-steps (rel <= 25% or >= 75%) survive alongside larger mid-body Z-steps of equal nominal!
    _orth_axes = [
        (tuple(1.0 if k == ai else 0.0 for k in range(3)), float(aag.bbox_max[ai] - aag.bbox_min[ai]))
        for ai in range(3)
        if abs(ax_vec[ai]) < 0.7
    ]
    if _orth_axes:
        long_ax_vec, long_span = max(_orth_axes, key=lambda kv: kv[1])
    else:
        long_ax_vec, long_span = (1.0, 0.0, 0.0), max(float(s) for s in (aag.size or (1.0,)))
    long_lo, long_hi = _axis_bbox_extents(aag, long_ax_vec)
    long_span = max(long_hi - long_lo, 1e-6)
    is_elongated_thin = (long_span / max(span_z, 0.5)) >= 6.0

    def _face_end_zone(fc: Any) -> int:
        if not is_elongated_thin:
            return 1
        rel_l = (_dot(fc.center, long_ax_vec) - long_lo) / long_span
        if rel_l <= 0.25:
            return 0
        if rel_l >= 0.75:
            return 2
        return 1

    raw_steps: list[dict[str, Any]] = []
    # Deduplicate per (dist_0p01mm, z_mid_bucket_3mm, end_zone_bkt) so physically DISTINCT steps of equal height
    # on opposite Z-layers OR opposite longitudinal brackets BOTH survive for spatial matching!
    seen_dists: set[tuple[int, int, int]] = set()
    part_mid_3d = (
        0.5 * (aag.bbox_min[0] + aag.bbox_max[0]),
        0.5 * (aag.bbox_min[1] + aag.bbox_max[1]),
        0.5 * (aag.bbox_min[2] + aag.bbox_max[2]),
    )
    for ref_tag, ref_lvl, ref_wt in ref_levels:
        ref_z = ref_lvl["z"]
        ref_fboxes = [_face_bbox_3d_list(f) for f in sorted(ref_lvl["faces"], key=lambda x: -x.area)[:12]]
        ref_bbox = _union_bboxes_3d(ref_fboxes)
        ref_fids = [f.face_id for f in sorted(ref_lvl["faces"], key=lambda x: -x.area)[:3]]
        for lvl in sorted(levels, key=lambda lv: -lv["area"]):
            if lvl is ref_lvl:
                continue
            if lvl["area"] < min_area_thresh:
                continue
            dz = abs(lvl["z"] - ref_z)
            if not (0.08 <= dz <= max_step):
                continue
            z_mid_bkt = int(round(0.5 * (ref_z + lvl["z"]) / 3.0))
            z_rel_mid = round((0.5 * (ref_z + lvl["z"]) - z_lo_all) / max(span_z, 1e-6), 4)

            rep_face = max(lvl["faces"], key=lambda f: f.area)
            if len(ref_lvl["faces"]) >= 3 and ref_lvl["area"] < lvl["area"]:
                ref_rep_face = min(
                    ref_lvl["faces"],
                    key=lambda f: (f.center[0] - part_mid_3d[0]) ** 2 + (f.center[1] - part_mid_3d[1]) ** 2 + (f.center[2] - part_mid_3d[2]) ** 2,
                )
            else:
                ref_rep_face = max(ref_lvl["faces"], key=lambda f: f.area)
            ref_smaller = ref_lvl["area"] < lvl["area"]
            anchor_face = ref_rep_face if ref_smaller else rep_face
            main_ez = _face_end_zone(anchor_face)

            n_ref_f = len(ref_lvl["faces"])
            n_lvl_f = len(lvl["faces"])
            if n_ref_f >= 2 and n_lvl_f >= 2:
                pat_cnt = min(n_ref_f, n_lvl_f)
            elif n_ref_f >= 2 and ref_smaller:
                pat_cnt = n_ref_f
            elif n_lvl_f >= 2 and (not ref_smaller):
                pat_cnt = n_lvl_f
            else:
                pat_cnt = 1

            step_bbox = _union_bboxes_3d([_face_bbox_3d_list(f) for f in sorted(lvl["faces"], key=lambda x: -x.area)[:6]])
            is_int = _is_internal_feature_pair(ref_bbox, step_bbox, aag.bbox_min, aag.bbox_max, ax_vec)

            def _emit_step(anc_f: Any, ez_b: int, *, local_only: bool = False) -> None:
                dk = (round(dz * 100), z_mid_bkt, ez_b)
                if dk in seen_dists:
                    return
                seen_dists.add(dk)
                z_cur = _dot(anc_f.center, ax_vec)
                d_to_ref = ref_z - z_cur
                d_to_lvl = lvl["z"] - z_cur
                p1_t = (
                    anc_f.center[0] + d_to_ref * ax_vec[0],
                    anc_f.center[1] + d_to_ref * ax_vec[1],
                    anc_f.center[2] + d_to_ref * ax_vec[2],
                )
                p2_t = (
                    anc_f.center[0] + d_to_lvl * ax_vec[0],
                    anc_f.center[1] + d_to_lvl * ax_vec[1],
                    anc_f.center[2] + d_to_lvl * ax_vec[2],
                )
                if local_only:
                    loc_bb = _face_bbox_3d_list(anc_f)
                    p1_bb_u = loc_bb if ref_smaller else ref_bbox
                    p2_bb_u = step_bbox if ref_smaller else loc_bb
                else:
                    p1_bb_u = ref_bbox
                    p2_bb_u = step_bbox
                raw_steps.append({
                    "role": "DATUM_Z_STEP",
                    "feature_role": "DATUM_Z_STEP",
                    "is_chamfer": False,
                    "datum_id": ref_tag,
                    "from_feature": f"{ref_tag}({ref_z:.2f})",
                    "to_feature": f"Z_STEP_PLANE({lvl['z']:.2f})",
                    "nominal_mm": round(dz, 4),
                    "distance": dz,
                    "axis_i": thin_ax_i,
                    "axis_dir": ax_vec,
                    "p1": p1_t,
                    "p2": p2_t,
                    "anchor_p1_3d": p1_t,
                    "anchor_p2_3d": p2_t,
                    "p1_face_bbox_3d": p1_bb_u,
                    "p2_face_bbox_3d": p2_bb_u,
                    "is_internal_feature": is_int,
                    "face_ids": list(dict.fromkeys([anc_f.face_id] + ref_fids[:2])),
                    "step_area": float(anc_f.area) if local_only else lvl["area"],
                    "pattern_count": 1 if local_only else pat_cnt,
                    "z_rel_mid": z_rel_mid,
                    "end_zone_bkt": ez_b,
                    "score": (float(anc_f.area) * 0.55 if local_only else lvl["area"]) * ref_wt * (1.5 if dz >= 0.4 else 0.9),
                })

            _emit_step(anchor_face, main_ez, local_only=False)

            if is_elongated_thin:
                cand_pool = ref_lvl["faces"] if ref_smaller else lvl["faces"]
                for ez_opt in (0, 2):
                    if ez_opt == main_ez:
                        continue
                    ez_faces = [fc for fc in cand_pool if _face_end_zone(fc) == ez_opt and float(fc.area) >= 0.8]
                    if ez_faces:
                        ez_rep = max(ez_faces, key=lambda fc: fc.area)
                        _emit_step(ez_rep, ez_opt, local_only=True)

    # Keep ALL primary datum steps first (never displaced by secondary-face steps!), then append secondary steps
    prim_steps = [r for r in raw_steps if not str(r.get("datum_id") or "").startswith("DATUM_Z_SEC")]
    sec_steps = [r for r in raw_steps if str(r.get("datum_id") or "").startswith("DATUM_Z_SEC")]
    prim_steps.sort(key=lambda item: (-item["score"], item["distance"]))
    sec_steps.sort(key=lambda item: (-item["score"], item["distance"]))
    # Guarantee every distinct (nominal, end_zone) secondary Z-step gets an entry before duplicates fill budget
    prim_d_set = {(round(float(r["distance"]) * 100), int(r.get("end_zone_bkt", 1))) for r in prim_steps[:max(max_z_steps, 96)]}
    sec_uniq: list[dict[str, Any]] = []
    sec_rest: list[dict[str, Any]] = []
    seen_sec_d: set[tuple[int, int]] = set()
    for sr in sec_steps:
        dk_s = (round(float(sr["distance"]) * 100), int(sr.get("end_zone_bkt", 1)))
        if dk_s not in prim_d_set and dk_s not in seen_sec_d:
            seen_sec_d.add(dk_s)
            sec_uniq.append(sr)
        else:
            sec_rest.append(sr)
    combined_steps = prim_steps[:max(max_z_steps, 96)] + (sec_uniq + sec_rest)[:96]
    out: list[dict[str, Any]] = []
    for idx, rec in enumerate(combined_steps, start=1):
        rec["id"] = f"datum_zstep_{idx:03d}"
        rec["cold_start_opt_out"] = bool(rec["distance"] < 1.0 or idx > 4)
        out.append(rec)
    return datum_info, out


def _extract_lateral_edge_steps(
    aag: BRepAAG,
    u_ax: Vec3,
    v_ax: Vec3,
    w_ax: Vec3,
    *,
    max_steps: int = 16,
) -> list[dict[str, Any]]:
    """Extract universal short same-direction lateral flange/wall steps (0.25..2.50 mm) along U/V.

    Captures stepped outer housing/cover walls (e.g. a 0.50 mm flange ledge parallel to a major
    side wall facing the same outward direction) that opposing-normal wall thickness pairs skip.
    Always marked ``cold_start_opt_out=True`` so zero-history drawings stay clean.
    """
    planes = [
        f for f in aag.faces_by_type("PLANE")
        if f.outward_normal is not None and f.area >= 3.5
    ]
    if len(planes) < 2:
        return []

    out: list[dict[str, Any]] = []
    seen_k: set[tuple[str, int]] = set()
    for tag, ax_v, perp_a, perp_b in (("U", u_ax, v_ax, w_ax), ("V", v_ax, u_ax, w_ax)):
        aligned = [f for f in planes if abs(_dot(f.outward_normal, ax_v)) >= 0.985]
        if len(aligned) < 2:
            continue
        lvls: list[dict[str, Any]] = []
        for pf in sorted(aligned, key=lambda f: _dot(f.center, ax_v)):
            c_v = float(_dot(pf.center, ax_v))
            if lvls and abs(c_v - lvls[-1]["c"]) <= 0.025:
                lv = lvls[-1]
                tot = lv["area"] + pf.area
                lv["c"] = (lv["c"] * lv["area"] + c_v * pf.area) / max(tot, 1e-6)
                lv["area"] = tot
                lv["faces"].append(pf)
            else:
                lvls.append({"c": c_v, "area": pf.area, "faces": [pf]})
        majors = [lv for lv in lvls if lv["area"] >= 40.0]
        if not majors:
            continue
        for mlv in sorted(majors, key=lambda lv: -lv["area"])[:8]:
            m_face = max(mlv["faces"], key=lambda f: f.area)
            m_n = m_face.outward_normal
            m_bb = _union_bboxes_3d([_face_bbox_3d_list(f) for f in mlv["faces"][:6]])
            for slv in lvls:
                if slv is mlv or slv["area"] < 4.0:
                    continue
                d_lat = abs(slv["c"] - mlv["c"])
                if not (0.25 <= d_lat <= 2.50):
                    continue
                s_face = max(slv["faces"], key=lambda f: f.area)
                if m_n is not None and s_face.outward_normal is not None:
                    if abs(_dot(m_n, s_face.outward_normal)) < 0.95:
                        continue  # Parallel lateral flange/wall step (inward or outward ledge!)
                # Verify proximity along at least one perpendicular axis so distant unrelated ledges skip
                s_pa = _dot(s_face.center, perp_a)
                m_pa = _dot(m_face.center, perp_a)
                if abs(s_pa - m_pa) > max(45.0, max(aag.size) * 0.45):
                    continue
                dk = (tag, round(d_lat * 100))
                if dk in seen_k:
                    continue
                seen_k.add(dk)
                anchor_f = s_face
                c_cur = _dot(anchor_f.center, ax_v)
                d_to_m = mlv["c"] - c_cur
                d_to_s = slv["c"] - c_cur
                p1_l = (
                    anchor_f.center[0] + d_to_m * ax_v[0],
                    anchor_f.center[1] + d_to_m * ax_v[1],
                    anchor_f.center[2] + d_to_m * ax_v[2],
                )
                p2_l = (
                    anchor_f.center[0] + d_to_s * ax_v[0],
                    anchor_f.center[1] + d_to_s * ax_v[1],
                    anchor_f.center[2] + d_to_s * ax_v[2],
                )
                s_bb = _union_bboxes_3d([_face_bbox_3d_list(f) for f in slv["faces"][:4]])
                out.append({
                    "id": f"lat_step_{len(out) + 1:03d}",
                    "role": "LATERAL_STEP_OFFSET",
                    "feature_role": "LATERAL_STEP_OFFSET",
                    "datum_id": f"LAT_WALL_{tag}",
                    "from_feature": f"WALL_{tag}({mlv['c']:.2f})",
                    "to_feature": f"LEDGE_{tag}({slv['c']:.2f})",
                    "nominal_mm": round(d_lat, 4),
                    "distance": d_lat,
                    "axis_dir": ax_v,
                    "p1": p1_l,
                    "p2": p2_l,
                    "p1_face_bbox_3d": m_bb,
                    "p2_face_bbox_3d": s_bb,
                    "is_internal_feature": True,
                    "face_ids": list(dict.fromkeys([s_face.face_id, m_face.face_id])),
                    "score": min(slv["area"], 80.0) + min(mlv["area"] * 0.05, 25.0),
                    "cold_start_opt_out": True,
                })
    out.sort(key=lambda r: (-r["score"], r["distance"]))
    return out[:max_steps]


def _extract_assembly_subbody_features(
    aag: BRepAAG,
    u_ax: Vec3,
    v_ax: Vec3,
    w_ax: Vec3,
    datum_stations: Sequence[tuple[str, dict[str, Any], float]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract universal multi-solid sub-body OBB dimensions, oblique tilts & datum-to-pad spans.

    Pure 3D solid-by-solid geometry (zero hardcoded part names or numbers):
      - Detects tilted sub-bodies (e.g. oblique fin stack tilted 2°..42° relative to baseplate),
        returning both their true OBB width/length and oblique tilt angle + auxiliary view normal.
      - Detects thin rectangular thermal/contact pads (thickness <= 1.2 mm, planar rectangular faces)
        and computes their width/length + orthogonal offsets from corner datum holes.
      - Computes datum-to-subbody extreme spans (e.g. Datum A -> pipe tip / fin stack corner).
    """
    solids_faces: dict[int, list[FaceNode]] = {}
    for f in aag.faces.values():
        solids_faces.setdefault(f.solid_index, []).append(f)
    if len(solids_faces) < 2:
        return [], []

    sub_coords: list[dict[str, Any]] = []
    oblique_bodies: list[dict[str, Any]] = []
    seen_vals: set[tuple[str, int, str]] = set()

    def _add_sub(role: str, axv: Vec3, p1: Vec3, p2: Vec3, dist: float, fids: list[str], from_f: str, to_f: str, score: float, extra_meta: dict[str, Any] | None = None) -> None:
        if dist < 1.0:
            return
        from_k = from_f if role == "DATUM_SUBBODY_OFFSET" else ""
        k = (role, round(dist * 25), from_k)
        if k in seen_vals:
            return
        seen_vals.add(k)
        rec: dict[str, Any] = {
            "role": role,
            "feature_role": role,
            "is_chamfer": False,
            "datum_id": from_f,
            "from_feature": from_f,
            "to_feature": to_f,
            "nominal_mm": round(dist, 4),
            "distance": dist,
            "axis_tag": "SUB",
            "axis_dir": axv,
            "p1": p1,
            "p2": p2,
            "anchor_p1_3d": p1,
            "anchor_p2_3d": p2,
            "p1_face_bbox_3d": None,
            "p2_face_bbox_3d": None,
            "is_internal_feature": True,
            "face_ids": fids[:6],
            "score": score,
            "cold_start_opt_out": True,
        }
        if extra_meta:
            rec.update(extra_meta)
        sub_coords.append(rec)

    for sidx, faces in sorted(solids_faces.items()):
        if len(faces) < 4:
            continue
        # Solid tight bounds in (u, v, w)
        us, vs, ws = [], [], []
        for f in faces:
            for x in (f.bbox_min[0], f.bbox_max[0]):
                for y in (f.bbox_min[1], f.bbox_max[1]):
                    for z in (f.bbox_min[2], f.bbox_max[2]):
                        us.append(_dot((x, y, z), u_ax))
                        vs.append(_dot((x, y, z), v_ax))
                        ws.append(_dot((x, y, z), w_ax))
        u0, u1 = min(us), max(us)
        v0, v1 = min(vs), max(vs)
        w0, w1 = min(ws), max(ws)
        du, dv, dw = u1 - u0, v1 - v0, w1 - w0
        if max(du, dv, dw) < 8.0:
            continue
        w_mid = 0.5 * (w0 + w1)
        fids = [f.face_id for f in sorted(faces, key=lambda x: -x.area)[:4]]

        # 1. Detect dominant in-plane planar wall orientation angle (for tilted fin stacks or rotated pads!)
        is_thin_candidate = dw <= 1.2 and len(faces) <= 24
        min_wall_area = 0.5 if is_thin_candidate else 2.0
        min_dom_area = 1.5 if is_thin_candidate else 40.0
        angle_hist: dict[int, tuple[float, Vec3]] = {}
        for f in faces:
            if f.surface_type != "PLANE" or f.outward_normal is None or f.area < min_wall_area:
                continue
            nu = _dot(f.outward_normal, u_ax)
            nv = _dot(f.outward_normal, v_ax)
            m2 = math.hypot(nu, nv)
            if m2 < 0.90:
                continue
            ang = math.degrees(math.atan2(nv, nu)) % 90.0
            if ang > 45.0:
                ang = 90.0 - ang
            bk = int(round(ang * 10.0))
            n_proj = _unit((
                (nu / m2) * u_ax[0] + (nv / m2) * v_ax[0],
                (nu / m2) * u_ax[1] + (nv / m2) * v_ax[1],
                (nu / m2) * u_ax[2] + (nv / m2) * v_ax[2],
            ))
            prev_a, prev_n = angle_hist.get(bk, (0.0, n_proj))
            angle_hist[bk] = (prev_a + f.area, prev_n if prev_a >= f.area else n_proj)

        dom_theta = 0.0
        dom_u = u_ax
        dom_v = v_ax
        if angle_hist:
            best_bk, (best_area, best_n) = max(angle_hist.items(), key=lambda kv: kv[1][0])
            dom_theta = best_bk / 10.0
            if 2.0 <= dom_theta <= 42.0 and best_area >= min_dom_area:
                dom_u = best_n
                dom_v = _unit((
                    w_ax[1] * dom_u[2] - w_ax[2] * dom_u[1],
                    w_ax[2] * dom_u[0] - w_ax[0] * dom_u[2],
                    w_ax[0] * dom_u[1] - w_ax[1] * dom_u[0],
                ))

        # Project solid faces into local (dom_u, dom_v) to measure true OBB spans!
        # Prefer exact planar side-wall positions (_dot(f.center, ax)) when opposing walls exist
        # so rotated thin rectangles (e.g. TIM/grease pads) NEVER suffer AABB-of-rotated-box inflation!
        lu_lo, lu_hi = float("inf"), float("-inf")
        lv_lo, lv_hi = float("inf"), float("-inf")
        wall_u_vals = [
            _dot(f.center, dom_u)
            for f in faces
            if f.surface_type == "PLANE" and f.outward_normal is not None and abs(_dot(f.outward_normal, dom_u)) >= 0.98
        ]
        wall_v_vals = [
            _dot(f.center, dom_v)
            for f in faces
            if f.surface_type == "PLANE" and f.outward_normal is not None and abs(_dot(f.outward_normal, dom_v)) >= 0.98
        ]
        if len(wall_u_vals) >= 2 and (max(wall_u_vals) - min(wall_u_vals)) >= 5.0:
            lu_lo, lu_hi = min(wall_u_vals), max(wall_u_vals)
        if len(wall_v_vals) >= 2 and (max(wall_v_vals) - min(wall_v_vals)) >= 5.0:
            lv_lo, lv_hi = min(wall_v_vals), max(wall_v_vals)
        need_u = not math.isfinite(lu_lo)
        need_v = not math.isfinite(lv_lo)
        if need_u or need_v:
            for f in faces:
                bx0, by0, bz0 = f.bbox_min
                bx1, by1, bz1 = f.bbox_max
                for ax_t, is_u in ((dom_u, True), (dom_v, False)):
                    if (is_u and not need_u) or ((not is_u) and not need_v):
                        continue
                    lo_f = (
                        (bx0 if ax_t[0] >= 0 else bx1) * ax_t[0]
                        + (by0 if ax_t[1] >= 0 else by1) * ax_t[1]
                        + (bz0 if ax_t[2] >= 0 else bz1) * ax_t[2]
                    )
                    hi_f = (
                        (bx1 if ax_t[0] >= 0 else bx0) * ax_t[0]
                        + (by1 if ax_t[1] >= 0 else by0) * ax_t[1]
                        + (bz1 if ax_t[2] >= 0 else bz0) * ax_t[2]
                    )
                    if is_u:
                        lu_lo = min(lu_lo, lo_f)
                        lu_hi = max(lu_hi, hi_f)
                    else:
                        lv_lo = min(lv_lo, lo_f)
                        lv_hi = max(lv_hi, hi_f)
        span_lu = max(lu_hi - lu_lo, 0.0) if math.isfinite(lu_lo) else 0.0
        span_lv = max(lv_hi - lv_lo, 0.0) if math.isfinite(lv_lo) else 0.0
        lu_mid = 0.5 * (lu_lo + lu_hi) if math.isfinite(lu_lo) else 0.0
        lv_mid = 0.5 * (lv_lo + lv_hi) if math.isfinite(lv_lo) else 0.0

        # Check if solid is a thin rectangular contact pad (e.g. thermal grease / TIM pad) or major tilted sub-body (e.g. fin stack)
        is_thin_pad = (dw <= 1.2 and min(span_lu, span_lv) >= 10.0 and len(faces) <= 18)
        is_major_oblique = (2.0 <= dom_theta <= 42.0 and dw >= 10.0 and min(span_lu, span_lv) >= 20.0)
        if is_thin_pad or is_major_oblique:
            pu1 = (
                lu_lo * dom_u[0] + lv_mid * dom_v[0] + w_mid * w_ax[0],
                lu_lo * dom_u[1] + lv_mid * dom_v[1] + w_mid * w_ax[1],
                lu_lo * dom_u[2] + lv_mid * dom_v[2] + w_mid * w_ax[2],
            )
            pu2 = (
                lu_hi * dom_u[0] + lv_mid * dom_v[0] + w_mid * w_ax[0],
                lu_hi * dom_u[1] + lv_mid * dom_v[1] + w_mid * w_ax[1],
                lu_hi * dom_u[2] + lv_mid * dom_v[2] + w_mid * w_ax[2],
            )
            pv1 = (
                lu_mid * dom_u[0] + lv_lo * dom_v[0] + w_mid * w_ax[0],
                lu_mid * dom_u[1] + lv_lo * dom_v[1] + w_mid * w_ax[1],
                lu_mid * dom_u[2] + lv_lo * dom_v[2] + w_mid * w_ax[2],
            )
            pv2 = (
                lu_mid * dom_u[0] + lv_hi * dom_v[0] + w_mid * w_ax[0],
                lu_mid * dom_u[1] + lv_hi * dom_v[1] + w_mid * w_ax[1],
                lu_mid * dom_u[2] + lv_hi * dom_v[2] + w_mid * w_ax[2],
            )
            role_tag = "SUBBODY_PAD_SPAN" if is_thin_pad else "SUBBODY_OBB_SPAN"
            _add_sub(role_tag, dom_u, pu1, pu2, span_lu, fids, f"SOLID_{sidx}_U0", f"SOLID_{sidx}_U1", 290.0)
            _add_sub(role_tag, dom_v, pv1, pv2, span_lv, fids, f"SOLID_{sidx}_V0", f"SOLID_{sidx}_V1", 290.0)

            if is_major_oblique:
                oblique_bodies.append({
                    "solid_index": sidx,
                    "tilt_angle_deg": round(dom_theta, 2),
                    "local_u": [round(x, 6) for x in dom_u],
                    "local_v": [round(x, 6) for x in dom_v],
                    "local_w": [round(x, 6) for x in w_ax],
                    "span_u": round(span_lu, 3),
                    "span_v": round(span_lv, 3),
                    "span_w": round(dw, 3),
                    "center_3d": [
                        round(lu_mid * dom_u[0] + lv_mid * dom_v[0] + w_mid * w_ax[0], 3),
                        round(lu_mid * dom_u[1] + lv_mid * dom_v[1] + w_mid * w_ax[1], 3),
                        round(lu_mid * dom_u[2] + lv_mid * dom_v[2] + w_mid * w_ax[2], 3),
                    ],
                    "face_ids": fids,
                })

        # Use exact wall coordinates for thin pad datum offsets when available (else u0/u1/v0/v1)
        pad_u0, pad_u1 = (lu_lo, lu_hi) if (is_thin_pad and dom_u is u_ax and math.isfinite(lu_lo)) else (u0, u1)
        pad_v0, pad_v1 = (lv_lo, lv_hi) if (is_thin_pad and dom_v is v_ax and math.isfinite(lv_lo)) else (v0, v1)
        if is_thin_pad and math.isfinite(lu_lo) and math.isfinite(lv_lo):
            # When pad walls align with (u_ax, v_ax) up to sign/swap, project pad corners back onto (u_ax, v_ax)
            pad_corners = [
                (
                    cu * dom_u[0] + cv * dom_v[0] + w_mid * w_ax[0],
                    cu * dom_u[1] + cv * dom_v[1] + w_mid * w_ax[1],
                    cu * dom_u[2] + cv * dom_v[2] + w_mid * w_ax[2],
                )
                for cu in (lu_lo, lu_hi)
                for cv in (lv_lo, lv_hi)
            ]
            pad_u0 = min(_dot(p, u_ax) for p in pad_corners)
            pad_u1 = max(_dot(p, u_ax) for p in pad_corners)
            pad_v0 = min(_dot(p, v_ax) for p in pad_corners)
            pad_v1 = max(_dot(p, v_ax) for p in pad_corners)

        # Orthogonal offsets from primary datum stations to thin pad edges & major oblique body extremes
        if is_thin_pad or is_major_oblique:
            for d_lbl, d_st, _ in datum_stations[:10]:
                for edge_lbl, edge_u in (("U0", pad_u0), ("U1", pad_u1)):
                    du_d = abs(edge_u - d_st["u"])
                    if 1.0 <= du_d <= 120.0:
                        p_d = d_st["center_3d"]
                        p_e = (
                            edge_u * u_ax[0] + d_st["v"] * v_ax[0] + w_mid * w_ax[0],
                            edge_u * u_ax[1] + d_st["v"] * v_ax[1] + w_mid * w_ax[1],
                            edge_u * u_ax[2] + d_st["v"] * v_ax[2] + w_mid * w_ax[2],
                        )
                        _add_sub("DATUM_SUBBODY_OFFSET", u_ax, p_d, p_e, du_d, fids + d_st["face_ids"][:2], d_lbl, f"SOLID_{sidx}_{edge_lbl}", 210.0)
                for edge_lbl, edge_v in (("V0", pad_v0), ("V1", pad_v1)):
                    dv_d = abs(edge_v - d_st["v"])
                    if 1.0 <= dv_d <= 120.0:
                        p_d = d_st["center_3d"]
                        p_e = (
                            d_st["u"] * u_ax[0] + edge_v * v_ax[0] + w_mid * w_ax[0],
                            d_st["u"] * u_ax[1] + edge_v * v_ax[1] + w_mid * w_ax[1],
                            d_st["u"] * u_ax[2] + edge_v * v_ax[2] + w_mid * w_ax[2],
                        )
                        _add_sub("DATUM_SUBBODY_OFFSET", v_ax, p_d, p_e, dv_d, fids + d_st["face_ids"][:2], d_lbl, f"SOLID_{sidx}_{edge_lbl}", 210.0)

        # 2. Datum-to-distal solid tip span along BOTH u_ax and v_ax (e.g. plate Datum A -> heatpipe crimped end 64.15!)
        # Use true face-center extremes (min/max of f.center along u_ax/v_ax) rather than rotated world-AABB
        # 8-corners so 7.5°-tilted heatpipes NEVER suffer +0.87 mm AABB inflation (exact 64.150 mm!)
        if max(du, dv) >= 80.0 and datum_stations:
            fc_u = [_dot(f.center, u_ax) for f in faces]
            fc_v = [_dot(f.center, v_ax) for f in faces]
            u0_tip, u1_tip = min(fc_u), max(fc_u)
            v0_tip, v1_tip = min(fc_v), max(fc_v)
            for d_lbl, d_st, _ in datum_stations[:8]:
                for edge_lbl, edge_u in (("TIP_U0", u0_tip), ("TIP_U1", u1_tip)):
                    du_d = abs(edge_u - d_st["u"])
                    if 10.0 <= du_d <= 150.0:
                        p_d = d_st["center_3d"]
                        p_e = (
                            edge_u * u_ax[0] + d_st["v"] * v_ax[0] + w_mid * w_ax[0],
                            edge_u * u_ax[1] + d_st["v"] * v_ax[1] + w_mid * w_ax[1],
                            edge_u * u_ax[2] + d_st["v"] * v_ax[2] + w_mid * w_ax[2],
                        )
                        _add_sub("DATUM_SUBBODY_OFFSET", u_ax, p_d, p_e, du_d, fids + d_st["face_ids"][:2], d_lbl, f"SOLID_{sidx}_{edge_lbl}", 185.0)
                for edge_lbl, edge_v in (("TIP_V0", v0_tip), ("TIP_V1", v1_tip)):
                    dv_d = abs(edge_v - d_st["v"])
                    if 10.0 <= dv_d <= 150.0:
                        p_d = d_st["center_3d"]
                        p_e = (
                            d_st["u"] * u_ax[0] + edge_v * v_ax[0] + w_mid * w_ax[0],
                            d_st["u"] * u_ax[1] + edge_v * v_ax[1] + w_mid * w_ax[1],
                            d_st["u"] * u_ax[2] + edge_v * v_ax[2] + w_mid * w_ax[2],
                        )
                        _add_sub("DATUM_SUBBODY_OFFSET", v_ax, p_d, p_e, dv_d, fids + d_st["face_ids"][:2], d_lbl, f"SOLID_{sidx}_{edge_lbl}", 185.0)

    return sub_coords, oblique_bodies


def extract_datum_coordinates(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
    hole_patterns: Sequence[dict[str, Any]],
    classification: dict[str, Any] | None = None,
    *,
    canonical_frame: Mapping[str, Any] | None = None,
    oblong_slots: Sequence[Mapping[str, Any]] = (),
    max_lateral: int = 420,
    max_z_steps: int = 48,
) -> dict[str, Any]:
    """Extract universal 3D datum-axis / datum-hole orthogonal coordinates & Z-step heights."""
    max_dim = max(aag.size)
    if max_dim < 1.0:
        return {"datum_axes": [], "z_datum": None, "coordinates": [], "z_steps": [], "lateral_steps": [], "oblique_subbodies": []}

    cls = classification or {}
    part_fam = str(cls.get("part_family") or "").upper()

    # Skip lateral datum grids on simple pure axisymmetric turned shafts (handled by shaft chain)
    if part_fam == "SHAFT":
        return {"datum_axes": [], "z_datum": None, "coordinates": [], "z_steps": [], "lateral_steps": [], "oblique_subbodies": []}

    w_ax = _choose_hole_axis(aag, cylinders, classification)
    u_ax, v_ax, w_ax = _aligned_plane_basis(w_ax, canonical_frame)
    u_min, u_max = _axis_bbox_extents(aag, u_ax)
    v_min, v_max = _axis_bbox_extents(aag, v_ax)
    u_span = max(u_max - u_min, 1e-6)
    v_span = max(v_max - v_min, 1e-6)
    min_lat_span = min(u_span, v_span)

    stations = _cluster_axial_stations(aag, cylinders, u_ax, v_ax, w_ax)

    # 1. Select Primary Circular Datum Axes purely from 3D geometry
    # Tier 1: Concentric multi-ring motor/bearing/stator hubs (>= 3 distinct rings & large OD/bore)
    hub_stations = [
        st for st in stations
        if st["distinct_ring_count"] >= 3 and st["max_diam"] >= max(8.0, min_lat_span * 0.14)
    ]
    hub_stations.sort(key=lambda st: (-st["distinct_ring_count"], -st["max_diam"], st["u"], st["v"]))

    # Tier 2: Large central circular bore / air-inlet opening
    big_bore_stations = [
        st for st in stations
        if st not in hub_stations
        and st["concave_count"] >= 1
        and st["max_concave_diam"] >= max(14.0, min_lat_span * 0.25)
    ]
    big_bore_stations.sort(key=lambda st: (-st["max_concave_diam"], -st["cyl_count"]))

    primary_datums: list[dict[str, Any]] = []
    for st in hub_stations[:2]:
        primary_datums.append(st)
    if len(primary_datums) < 2:
        for st in big_bore_stations[: (2 - len(primary_datums))]:
            primary_datums.append(st)

    # Tag vent/micro-hole swarms around motor hubs
    _tag_vent_swarms(stations, hole_patterns, primary_datums)

    # Tier 3: Corner-nearest primary bore / locating hole when no large hub/inlet exists
    # (e.g. FIN heatpipe bores, PLATE corner mounting holes, FIX bracket holes!)
    def _corner_dist(st: dict[str, Any]) -> float:
        du = min(abs(st["u"] - u_min), abs(u_max - st["u"]))
        dv = min(abs(st["v"] - v_min), abs(v_max - st["v"]))
        return math.hypot(du, dv)

    extra_corner_datums: list[dict[str, Any]] = []
    if not primary_datums and stations:
        non_vent = [st for st in stations if not st["is_vent_swarm"]] or stations
        # Prefer the largest concave bore diameter group (e.g. FIN Ø8.20 / PLATE Ø3.30 / FIX Ø6.00)
        max_cd = max((st["max_concave_diam"] for st in non_vent), default=0.0)
        if max_cd >= 1.5:
            top_grp = [st for st in non_vent if st["max_concave_diam"] >= max_cd * 0.85]
        else:
            max_d = max(st["max_diam"] for st in non_vent)
            top_grp = [st for st in non_vent if st["max_diam"] >= max_d * 0.85]
        anchor_st = min(top_grp, key=_corner_dist)
        primary_datums.append(anchor_st)
        # Also include up to 3 other extreme quadrant corners of the primary bore group (e.g. 4-corner plates/fins)
        # so historical matching can bind to whichever corner was designated Datum A on the engineering drawing!
        if len(top_grp) >= 2:
            for corner_key in (
                lambda s: (s["u"] - u_min) + (s["v"] - v_min),
                lambda s: (u_max - s["u"]) + (s["v"] - v_min),
                lambda s: (s["u"] - u_min) + (v_max - s["v"]),
                lambda s: (u_max - s["u"]) + (v_max - s["v"]),
            ):
                cand_c = min(top_grp, key=corner_key)
                if cand_c is not anchor_st and all(cand_c is not x for x in extra_corner_datums):
                    extra_corner_datums.append(cand_c)
            # For multi-solid assemblies (e.g. Fin stack + Plate), include the extreme corner bores
            # of EACH distinct solid that owns >= 3 mounting holes so Plate corner datums aren't overshadowed by Fin bores!
            by_solid_st: dict[int, list[dict[str, Any]]] = {}
            for st in non_vent:
                if st["max_concave_diam"] >= 2.0:
                    for sidx_st in st["solid_indices"]:
                        by_solid_st.setdefault(sidx_st, []).append(st)
            for _, s_list in sorted(by_solid_st.items()):
                if len(s_list) < 3:
                    continue
                s_max_d = max(s["max_concave_diam"] for s in s_list)
                s_top = [s for s in s_list if s["max_concave_diam"] >= s_max_d * 0.85]
                if len(s_top) < 3:
                    continue
                su0 = min(s["u"] for s in s_top)
                su1 = max(s["u"] for s in s_top)
                sv0 = min(s["v"] for s in s_top)
                sv1 = max(s["v"] for s in s_top)
                for corner_key in (
                    lambda s: (s["u"] - su0) + (sv1 - s["v"]),
                    lambda s: (s["u"] - su0) + (s["v"] - sv0),
                    lambda s: (su1 - s["u"]) + (sv1 - s["v"]),
                    lambda s: (su1 - s["u"]) + (s["v"] - sv0),
                ):
                    cand_p = min(s_top, key=corner_key)
                    if all(cand_p is not x for x in primary_datums) and all(cand_p is not x for x in extra_corner_datums):
                        extra_corner_datums.append(cand_p)

    # Tier 4: Primary Corner Mounting Hole Datum (for housings/covers with separate motor hubs + mounting lugs!)
    mount_datum: dict[str, Any] | None = None
    if primary_datums:
        # Look for a mounting hole pattern (2..6 holes, D >= 2.0 mm, NOT inside primary_datums)
        mount_candidates: list[dict[str, Any]] = []
        for st in stations:
            if st in primary_datums or st["is_vent_swarm"]:
                continue
            if st["concave_count"] >= 1 and 1.8 <= st["max_concave_diam"] <= max_dim * 0.16:
                mount_candidates.append(st)
        if len(mount_candidates) >= 2:
            # Prefer a multi-ring/counterbored mounting lug (e.g. 1FP3D Ø5.50/Ø3.70/Ø2.50 lug!) closest to outer corner
            max_rings_m = max(st["distinct_ring_count"] for st in mount_candidates)
            if max_rings_m >= 2:
                lug_grp = [st for st in mount_candidates if st["distinct_ring_count"] >= max_rings_m]
            else:
                lug_grp = mount_candidates
            mount_datum = min(lug_grp, key=_corner_dist)

    datum_labels: list[tuple[str, dict[str, Any], float]] = []
    for i_d, st in enumerate(primary_datums):
        lbl = f"DATUM_AXIS_{chr(ord('A') + i_d)}"
        datum_labels.append((lbl, st, 220.0 - i_d * 10.0))
    for i_c, st in enumerate(extra_corner_datums[:8], start=2):
        datum_labels.append((f"DATUM_CORNER_{i_c}", st, 214.0 - i_c * 1.0))
    if mount_datum is not None and all(mount_datum is not st for _, st, _ in datum_labels):
        datum_labels.append(("DATUM_MOUNT_1", mount_datum, 205.0))

    coords: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int, int, str]] = set()  # (axis_tag, dist_0p02mm, role_group, edge_side)

    def _emit_coord(
        axis_tag: str,
        axis_vec: Vec3,
        p1: Vec3,
        p2: Vec3,
        dist: float,
        *,
        role: str,
        datum_id: str,
        from_feat: str,
        to_feat: str,
        face_ids: list[str],
        p1_bbox: list[float] | None,
        p2_bbox: list[float] | None,
        score: float,
        cold_start_opt_out: bool = True,
        anchor_p1_3d: Vec3 | None = None,
        anchor_p2_3d: Vec3 | None = None,
    ) -> None:
        axis_span = u_span if axis_tag == "U" else v_span
        if dist < 0.35 or abs(dist - axis_span) < 0.25:
            return
        rg = 0 if role == "DATUM_AXIS_SPAN" else (1 if role == "DATUM_HOLE_COORD" else 2)
        side_tag = ""
        if role == "DATUM_EDGE_COORD":
            if "MIN" in datum_id:
                side_tag = "MIN"
            elif "MAX" in datum_id:
                side_tag = "MAX"
            elif "SHOULDER" in datum_id:
                side_tag = "SH"
        key = (axis_tag, round(dist * 50), rg, side_tag)
        if key in seen_keys:
            return
        seen_keys.add(key)
        is_int = _is_internal_feature_pair(p1_bbox, p2_bbox, aag.bbox_min, aag.bbox_max, axis_vec)
        coords.append({
            "role": role,
            "feature_role": role,
            "is_chamfer": False,
            "datum_id": datum_id,
            "from_feature": from_feat,
            "to_feature": to_feat,
            "nominal_mm": round(dist, 4),
            "distance": dist,
            "axis_tag": axis_tag,
            "axis_dir": axis_vec,
            "p1": p1,
            "p2": p2,
            "anchor_p1_3d": anchor_p1_3d or p1,
            "anchor_p2_3d": anchor_p2_3d or p2,
            "p1_face_bbox_3d": p1_bbox,
            "p2_face_bbox_3d": p2_bbox,
            "is_internal_feature": True if role in ("DATUM_AXIS_SPAN", "DATUM_HOLE_COORD") else is_int,
            "face_ids": list(dict.fromkeys(face_ids))[:8],
            "score": score,
            "cold_start_opt_out": cold_start_opt_out,
        })

    def _ortho_endpoints(
        src_u: float, src_v: float, src_w: float,
        dst_u: float, dst_v: float, dst_w: float,
        along: str,
    ) -> tuple[Vec3, Vec3, float]:
        w_use = 0.5 * (src_w + dst_w)
        if along == "U":
            p1 = (
                src_u * u_ax[0] + dst_v * v_ax[0] + w_use * w_ax[0],
                src_u * u_ax[1] + dst_v * v_ax[1] + w_use * w_ax[1],
                src_u * u_ax[2] + dst_v * v_ax[2] + w_use * w_ax[2],
            )
            p2 = (
                dst_u * u_ax[0] + dst_v * v_ax[0] + w_use * w_ax[0],
                dst_u * u_ax[1] + dst_v * v_ax[1] + w_use * w_ax[1],
                dst_u * u_ax[2] + dst_v * v_ax[2] + w_use * w_ax[2],
            )
            return p1, p2, abs(dst_u - src_u)
        p1 = (
            dst_u * u_ax[0] + src_v * v_ax[0] + w_use * w_ax[0],
            dst_u * u_ax[1] + src_v * v_ax[1] + w_use * w_ax[1],
            dst_u * u_ax[2] + src_v * v_ax[2] + w_use * w_ax[2],
        )
        p2 = (
            dst_u * u_ax[0] + dst_v * v_ax[0] + w_use * w_ax[0],
            dst_u * u_ax[1] + dst_v * v_ax[1] + w_use * w_ax[1],
            dst_u * u_ax[2] + dst_v * v_ax[2] + w_use * w_ax[2],
        )
        return p1, p2, abs(dst_v - src_v)

    # (A) Primary Datum Axis A <-> Datum Axis B orthogonal spans
    for i in range(len(primary_datums)):
        for j in range(i + 1, len(primary_datums)):
            da, db = primary_datums[i], primary_datums[j]
            la, lb = f"DATUM_AXIS_{chr(ord('A') + i)}", f"DATUM_AXIS_{chr(ord('A') + j)}"
            for tag, axv in (("U", u_ax), ("V", v_ax)):
                p1, p2, dist = _ortho_endpoints(da["u"], da["v"], da["w"], db["u"], db["v"], db["w"], tag)
                _emit_coord(
                    tag, axv, p1, p2, dist,
                    role="DATUM_AXIS_SPAN",
                    datum_id=la,
                    from_feat=la,
                    to_feat=lb,
                    face_ids=da["face_ids"][:3] + db["face_ids"][:3],
                    p1_bbox=da["bbox_3d"],
                    p2_bbox=db["bbox_3d"],
                    score=320.0 + (20.0 if dist >= 5.0 else 0.0),
                    cold_start_opt_out=False,
                    anchor_p1_3d=da["center_3d"],
                    anchor_p2_3d=db["center_3d"],
                )

    # (B) Primary Datum Axes / Primary Locating Hole <-> Every Mounting Hole / Boss / Keyhole Station
    target_stations = [st for st in stations if not st["is_vent_swarm"]]
    # Sort target stations by engineering prominence (multi-ring lugs & large bores first)
    target_stations.sort(key=lambda st: (-st["distinct_ring_count"], -st["max_concave_diam"], -st["max_diam"]))
    target_stations = target_stations[:28]

    for d_lbl, d_st, d_base_score in datum_labels:
        for tgt in target_stations:
            if tgt is d_st:
                continue
            # Avoid duplicating Datum A <-> B already emitted as DATUM_AXIS_SPAN
            if d_st in primary_datums and tgt in primary_datums:
                continue
            # Score higher for mounting lugs / bore-to-bore / closer-datum pairing
            dist_2d = math.hypot(tgt["u"] - d_st["u"], tgt["v"] - d_st["v"])
            tgt_bonus = tgt["distinct_ring_count"] * 18.0 + min(tgt["max_concave_diam"], 15.0) * 3.0
            # When 2 primary hubs exist (e.g. twin blower), slightly prefer the nearer hub for each hole
            near_bonus = 0.0
            if d_st in primary_datums and len(primary_datums) >= 2:
                nearest_d = min(math.hypot(tgt["u"] - pd["u"], tgt["v"] - pd["v"]) for pd in primary_datums)
                if abs(dist_2d - nearest_d) <= 1.0:
                    near_bonus = 25.0
            feat_lbl = f"HOLE_D{tgt['max_concave_diam'] or tgt['max_diam']:.2f}({tgt['station_id']})"
            for tag, axv in (("U", u_ax), ("V", v_ax)):
                p1, p2, dist = _ortho_endpoints(d_st["u"], d_st["v"], d_st["w"], tgt["u"], tgt["v"], tgt["w"], tag)
                _emit_coord(
                    tag, axv, p1, p2, dist,
                    role="DATUM_HOLE_COORD",
                    datum_id=d_lbl,
                    from_feat=d_lbl,
                    to_feat=feat_lbl,
                    face_ids=d_st["face_ids"][:2] + tgt["face_ids"][:3],
                    p1_bbox=d_st["bbox_3d"],
                    p2_bbox=tgt["bbox_3d"],
                    score=d_base_score + tgt_bonus + near_bonus,
                    cold_start_opt_out=True,
                    anchor_p1_3d=d_st["center_3d"],
                    anchor_p2_3d=tgt["center_3d"],
                )

    # (C) Primary Datum Axes / Primary Bores & Small-Part Mounting Holes <-> Outer Bounding Datum Edges
    # Include all non-vent hole stations up to 6 so small brackets/clips with 1-6 holes ALWAYS emit
    # orthogonal hole-to-edge locating dimensions (e.g. 4.00 / 7.00 from outer edges to Ø4.00 hole)!
    # Also resolve dominant straight outer planar perimeter walls (ignoring protruding mounting ears!)
    # so Datum-A -> main straight plate edges (e.g. 4.18 / 4.65) and recessed shoulder steps (e.g. 9.15)
    # are ALWAYS extracted cleanly on eared plates/brackets!
    def _dominant_outer_wall(ax_v: Vec3, lo_b: float, hi_b: float, want_hi: bool) -> tuple[float, list[Any]] | None:
        span_b = max(hi_b - lo_b, 1.0)
        band = 0.22 * span_b
        sgn_w = 1.0 if want_hi else -1.0
        clusters: dict[int, list[Any]] = {}
        for pf in aag.faces_by_type("PLANE"):
            if pf.outward_normal is None or pf.area < 1.5:
                continue
            if _dot(pf.outward_normal, ax_v) * sgn_w < 0.96:
                continue
            pos = _dot(pf.center, ax_v)
            if want_hi and (hi_b - pos) > band:
                continue
            if (not want_hi) and (pos - lo_b) > band:
                continue
            bk = round(pos * 20)
            clusters.setdefault(bk, []).append(pf)
        if not clusters:
            return None
        # Prefer the OUTERMOST major straight perimeter wall (total_area >= 12.0 mm²) closest to
        # the outer bound (so an outer stepped wall at v=141.12 with area 65.7 beats an inner neck
        # wall at v=131.97 with area 81.6!), falling back to largest-area cluster on tiny parts.
        major_cl = [fl for fl in clusters.values() if sum(f.area for f in fl) >= 12.0]
        if major_cl:
            best_fs = (
                max(major_cl, key=lambda fl: sum(_dot(f.center, ax_v) * f.area for f in fl) / max(sum(f.area for f in fl), 1e-6))
                if want_hi
                else min(major_cl, key=lambda fl: sum(_dot(f.center, ax_v) * f.area for f in fl) / max(sum(f.area for f in fl), 1e-6))
            )
        else:
            best_fs = max(clusters.values(), key=lambda fl: sum(f.area for f in fl))
        tot_a = sum(f.area for f in best_fs)
        pos_avg = sum(_dot(f.center, ax_v) * f.area for f in best_fs) / max(tot_a, 1e-6)
        return pos_avg, best_fs

    dom_u_lo = _dominant_outer_wall(u_ax, u_min, u_max, False)
    dom_u_hi = _dominant_outer_wall(u_ax, u_min, u_max, True)
    dom_v_lo = _dominant_outer_wall(v_ax, v_min, v_max, False)
    dom_v_hi = _dominant_outer_wall(v_ax, v_min, v_max, True)

    u_edges: list[tuple[str, float]] = [("EDGE_U_MIN", u_min), ("EDGE_U_MAX", u_max)]
    if dom_u_lo is not None and abs(dom_u_lo[0] - u_min) >= 0.45:
        u_edges.append(("DOM_WALL_U_MIN", dom_u_lo[0]))
    if dom_u_hi is not None and abs(dom_u_hi[0] - u_max) >= 0.45:
        u_edges.append(("DOM_WALL_U_MAX", dom_u_hi[0]))
    v_edges: list[tuple[str, float]] = [("EDGE_V_MIN", v_min), ("EDGE_V_MAX", v_max)]
    if dom_v_lo is not None and abs(dom_v_lo[0] - v_min) >= 0.45:
        v_edges.append(("DOM_WALL_V_MIN", dom_v_lo[0]))
    if dom_v_hi is not None and abs(dom_v_hi[0] - v_max) >= 0.45:
        v_edges.append(("DOM_WALL_V_MAX", dom_v_hi[0]))

    edge_coord_targets: list[tuple[str, dict[str, Any], float]] = list(datum_labels[:6])
    for tgt_e in target_stations[:6]:
        if len(edge_coord_targets) >= 6:
            break
        if all(tgt_e is not st_e for _, st_e, _ in edge_coord_targets):
            edge_coord_targets.append((f"HOLE_{tgt_e['station_id']}", tgt_e, 195.0))
    for d_lbl, d_st, d_base_score in edge_coord_targets:
        for edge_name, bound_u in u_edges:
            dist = abs(d_st["u"] - bound_u)
            p1, p2, _ = _ortho_endpoints(bound_u, d_st["v"], d_st["w"], d_st["u"], d_st["v"], d_st["w"], "U")
            # Prefer nearest outer edge over far opposite edge
            is_near = dist <= u_span * 0.55
            _emit_coord(
                "U", u_ax, p1, p2, dist,
                role="DATUM_EDGE_COORD",
                datum_id=edge_name,
                from_feat=edge_name,
                to_feat=d_lbl,
                face_ids=d_st["face_ids"][:3],
                p1_bbox=None,
                p2_bbox=d_st["bbox_3d"],
                score=(d_base_score - 20.0) + (22.0 if is_near else -15.0),
                cold_start_opt_out=True,
            )
        for edge_name, bound_v in v_edges:
            dist = abs(d_st["v"] - bound_v)
            p1, p2, _ = _ortho_endpoints(d_st["u"], bound_v, d_st["w"], d_st["u"], d_st["v"], d_st["w"], "V")
            is_near = dist <= v_span * 0.55
            _emit_coord(
                "V", v_ax, p1, p2, dist,
                role="DATUM_EDGE_COORD",
                datum_id=edge_name,
                from_feat=edge_name,
                to_feat=d_lbl,
                face_ids=d_st["face_ids"][:3],
                p1_bbox=None,
                p2_bbox=d_st["bbox_3d"],
                score=(d_base_score - 20.0) + (22.0 if is_near else -15.0),
                cold_start_opt_out=True,
            )

    # (C2) Same-Normal Stepped Perimeter Shoulder Spans (e.g. straight outer plate edge -> recessed
    # side-neck shoulder step 9.15 mm on eared thermal plates/brackets!)
    for tag_sh, ax_sh, dom_info, sgn_sh in (
        ("U", u_ax, dom_u_lo, -1.0),
        ("U", u_ax, dom_u_hi, 1.0),
        ("V", v_ax, dom_v_lo, -1.0),
        ("V", v_ax, dom_v_hi, 1.0),
    ):
        if dom_info is None:
            continue
        ref_pos, ref_fs = dom_info
        ref_f = max(ref_fs, key=lambda f: f.area)
        step_clusters: dict[int, list[Any]] = {}
        for pf in aag.faces_by_type("PLANE"):
            if pf.outward_normal is None or pf.area < 4.0:
                continue
            if _dot(pf.outward_normal, ax_sh) * sgn_sh < 0.96:
                continue
            pos = _dot(pf.center, ax_sh)
            # Must be recessed INWARD from the outer dominant wall by 2.0..25.0 mm
            inward_d = (ref_pos - pos) * sgn_sh
            if 2.0 <= inward_d <= 25.0:
                step_clusters.setdefault(round(pos * 20), []).append(pf)
        for st_fs in sorted(step_clusters.values(), key=lambda fl: -sum(f.area for f in fl))[:4]:
            sf = max(st_fs, key=lambda f: f.area)
            pos_s = _dot(sf.center, ax_sh)
            dist_s = abs(ref_pos - pos_s)
            su, sv, sw = _dot(sf.center, u_ax), _dot(sf.center, v_ax), _dot(sf.center, w_ax)
            if tag_sh == "U":
                p1_s, p2_s, _ = _ortho_endpoints(ref_pos, sv, sw, pos_s, sv, sw, "U")
            else:
                p1_s, p2_s, _ = _ortho_endpoints(su, ref_pos, sw, su, pos_s, sw, "V")
            _emit_coord(
                tag_sh, ax_sh, p1_s, p2_s, dist_s,
                role="DATUM_EDGE_COORD",
                datum_id=f"PERIM_SHOULDER_{tag_sh}",
                from_feat=f"DOM_WALL_{tag_sh}",
                to_feat=f"RECESS_STEP_{tag_sh}",
                face_ids=[ref_f.face_id, sf.face_id],
                p1_bbox=_face_bbox_3d_list(ref_f),
                p2_bbox=_face_bbox_3d_list(sf),
                score=192.0 + min(sum(f.area for f in st_fs) * 0.15, 20.0),
                cold_start_opt_out=True,
            )

    # (D0) Primary Datum Axis -> Oblong Slot / Locating-Tab Center Orthogonal (U, V) Coordinates
    if oblong_slots and datum_labels:
        prim_lbl, prim_st, _ = datum_labels[0]
        du0, dv0, dw0 = prim_st["u"], prim_st["v"], prim_st["w"]
        for sl_i, sl in enumerate(oblong_slots, start=1):
            sl_ax = sl.get("axis_dir")
            sl_ctr = sl.get("center")
            if not sl_ax or not sl_ctr:
                continue
            if abs(_dot(_unit(sl_ax), w_ax)) < 0.94:
                continue
            su = _dot(sl_ctr, u_ax)
            sv = _dot(sl_ctr, v_ax)
            sw = _dot(sl_ctr, w_ax)
            sl_fids = list(sl.get("face_ids") or ())[:4]
            sl_p1_bbox = prim_st.get("bbox_3d")
            sl_r = max(float(sl.get("radius") or 0.4), 0.3)
            sl_p2_bbox = [
                sl_ctr[0] - sl_r, sl_ctr[1] - sl_r, sl_ctr[2] - sl_r,
                sl_ctr[0] + sl_r, sl_ctr[1] + sl_r, sl_ctr[2] + sl_r,
            ]
            for tag_sl, ax_sl, dist_sl in (("U", u_ax, abs(su - du0)), ("V", v_ax, abs(sv - dv0))):
                if dist_sl < 2.0:
                    continue
                p1_sl, p2_sl, _ = _ortho_endpoints(du0, dv0, dw0, su, sv, sw, tag_sl)
                _emit_coord(
                    tag_sl, ax_sl, p1_sl, p2_sl, dist_sl,
                    role="DATUM_HOLE_COORD",
                    datum_id=f"{prim_lbl}_OBLONG_{sl_i:02d}_{tag_sl}",
                    from_feat=prim_lbl,
                    to_feat=f"OBLONG_{sl_i:02d}",
                    face_ids=list(prim_st["face_ids"][:2]) + sl_fids,
                    p1_bbox=sl_p1_bbox,
                    p2_bbox=sl_p2_bbox,
                    score=212.0,
                    cold_start_opt_out=True,
                    anchor_p1_3d=prim_st["center_3d"],
                    anchor_p2_3d=sl_ctr,
                )

    # (E) Multi-Solid Assembly Sub-Body Envelopes, Oblique Tilts & Pad Offsets
    sub_coords, oblique_bodies = _extract_assembly_subbody_features(aag, u_ax, v_ax, w_ax, datum_labels)
    coords.extend(sub_coords)

    coords.sort(key=lambda item: (-item["score"], item["distance"]))
    coords = coords[:max_lateral]
    for idx, rec in enumerate(coords, start=1):
        rec["id"] = f"datum_coord_{idx:03d}"

    # (D) Flat Baseplate Datum <-> Parallel Z-Step Faces along thin axis (aligned with canonical_frame)
    thin_ax_i = min(range(3), key=lambda k: aag.size[k])
    thin_ax_vec: Vec3 | None = None
    if isinstance(canonical_frame, Mapping):
        ez = canonical_frame.get("ez")
        ex = canonical_frame.get("ex")
        ey = canonical_frame.get("ey")
        cand_vecs = []
        for cv in (ex, ey, ez):
            if isinstance(cv, (list, tuple)) and len(cv) == 3:
                uv = _unit((float(cv[0]), float(cv[1]), float(cv[2])))
                lo_c, hi_c = _axis_bbox_extents(aag, uv)
                cand_vecs.append((hi_c - lo_c, uv))
        if cand_vecs:
            thin_ax_vec = min(cand_vecs, key=lambda x: x[0])[1]
    z_datum, z_steps = _extract_z_steps(aag, thin_ax_i, thin_ax_vec=thin_ax_vec, max_z_steps=max(max_z_steps, 76))
    lateral_steps = _extract_lateral_edge_steps(aag, u_ax, v_ax, w_ax)

    datum_axes_meta = [
        {
            "datum_id": lbl,
            "station_id": st["station_id"],
            "center_3d": [round(x, 4) for x in st["center_3d"]],
            "max_diameter": round(st["max_diam"], 4),
            "distinct_ring_count": st["distinct_ring_count"],
            "face_ids": list(st["face_ids"]),
        }
        for lbl, st, _ in datum_labels
    ]

    return {
        "hole_axis": [round(x, 6) for x in w_ax],
        "u_axis": [round(x, 6) for x in u_ax],
        "v_axis": [round(x, 6) for x in v_ax],
        "datum_axes": datum_axes_meta,
        "z_datum": z_datum,
        "coordinates": coords,
        "z_steps": z_steps,
        "lateral_steps": lateral_steps,
        "oblique_subbodies": oblique_bodies,
    }
