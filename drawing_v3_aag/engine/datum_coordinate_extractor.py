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
from typing import Any, Sequence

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


def _axis_bbox_extents(aag: BRepAAG, axis_vec: Vec3) -> tuple[float, float]:
    vals = [
        _dot((x, y, z), axis_vec)
        for x in (aag.bbox_min[0], aag.bbox_max[0])
        for y in (aag.bbox_min[1], aag.bbox_max[1])
        for z in (aag.bbox_min[2], aag.bbox_max[2])
    ]
    return (min(vals), max(vals))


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
    """Mark tiny high-count stator/ventilation hole swarms so mounting holes take priority."""
    for pat in hole_patterns:
        cnt = int(pat.get("count") or 0)
        hd = float(pat.get("hole_diameter") or 0.0)
        if cnt < 6:
            continue
        # High-count vent rings or micro-pin holes around motor hubs
        if hd <= 4.2 or cnt >= 8:
            c3s = pat.get("centers_3d") or ()
            for st in stations:
                if st["distinct_ring_count"] >= 3 or st["max_diam"] >= 10.0:
                    continue
                if any(_norm(_sub(st["center_3d"], tuple(p))) <= 0.6 for p in c3s):
                    # Keep stations that are NOT close to a motor hub vent ring if few stations exist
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
    max_z_steps: int = 20,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Extract parallel Z-step heights (0.10–8.50 mm) from the primary flat baseplate datum."""
    span_z = float(aag.size[thin_ax_i])
    if span_z < 0.25:
        return None, []

    planes = [
        f for f in aag.faces_by_type("PLANE")
        if f.outward_normal is not None
        and abs(f.outward_normal[thin_ax_i]) >= 0.985
        and f.area >= 0.8
    ]
    if len(planes) < 2:
        return None, []

    # Cluster planar faces into distinct Z-levels (0.03 mm tolerance)
    levels: list[dict[str, Any]] = []
    for pf in sorted(planes, key=lambda f: f.center[thin_ax_i]):
        z_val = float(pf.center[thin_ax_i])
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

    # Primary flat baseplate datum = largest-area planar level along thin_ax
    datum_lvl = max(levels, key=lambda lv: lv["area"])
    datum_z = datum_lvl["z"]
    datum_fboxes = [_face_bbox_3d_list(f) for f in sorted(datum_lvl["faces"], key=lambda x: -x.area)[:12]]
    datum_bbox = _union_bboxes_3d(datum_fboxes)
    datum_fids = [f.face_id for f in sorted(datum_lvl["faces"], key=lambda x: -x.area)[:4]]
    datum_info = {
        "datum_id": "DATUM_Z",
        "axis_i": thin_ax_i,
        "z_coord": round(datum_z, 4),
        "area": round(datum_lvl["area"], 2),
        "face_ids": datum_fids,
    }

    ax_vec = tuple(1.0 if k == thin_ax_i else 0.0 for k in range(3))
    max_step = min(max(8.50, span_z * 0.96), span_z - 0.04)
    min_area_thresh = max(1.5, min(8.0, datum_lvl["area"] * 0.0012))

    raw_steps: list[dict[str, Any]] = []
    seen_dists: set[int] = set()
    for lvl in sorted(levels, key=lambda lv: -lv["area"]):
        if lvl is datum_lvl:
            continue
        if lvl["area"] < min_area_thresh:
            continue
        dz = abs(lvl["z"] - datum_z)
        if not (0.10 <= dz <= max_step):
            continue
        dk = round(dz * 100)  # 0.01 mm precision
        if dk in seen_dists:
            continue
        seen_dists.add(dk)

        rep_face = max(lvl["faces"], key=lambda f: f.area)
        p1 = list(rep_face.center)
        p2 = list(rep_face.center)
        p1[thin_ax_i] = datum_z
        p2[thin_ax_i] = lvl["z"]
        p1_t = (float(p1[0]), float(p1[1]), float(p1[2]))
        p2_t = (float(p2[0]), float(p2[1]), float(p2[2]))
        step_bbox = _union_bboxes_3d([_face_bbox_3d_list(f) for f in sorted(lvl["faces"], key=lambda x: -x.area)[:6]])
        is_int = _is_internal_feature_pair(datum_bbox, step_bbox, aag.bbox_min, aag.bbox_max, ax_vec)
        raw_steps.append({
            "role": "DATUM_Z_STEP",
            "feature_role": "DATUM_Z_STEP",
            "is_chamfer": False,
            "datum_id": "DATUM_Z",
            "from_feature": f"DATUM_BASE_Z({datum_z:.2f})",
            "to_feature": f"Z_STEP_PLANE({lvl['z']:.2f})",
            "nominal_mm": round(dz, 4),
            "distance": dz,
            "axis_i": thin_ax_i,
            "axis_dir": ax_vec,
            "p1": p1_t,
            "p2": p2_t,
            "p1_face_bbox_3d": datum_bbox,
            "p2_face_bbox_3d": step_bbox,
            "is_internal_feature": is_int,
            "face_ids": list(dict.fromkeys([rep_face.face_id] + datum_fids[:2])),
            "step_area": lvl["area"],
            "score": lvl["area"] * (1.5 if dz >= 0.4 else 0.9),
        })

    raw_steps.sort(key=lambda item: (-item["score"], item["distance"]))
    out: list[dict[str, Any]] = []
    for idx, rec in enumerate(raw_steps[:max_z_steps], start=1):
        rec["id"] = f"datum_zstep_{idx:03d}"
        rec["cold_start_opt_out"] = bool(rec["distance"] < 1.0 or idx > 4)
        out.append(rec)
    return datum_info, out


def extract_datum_coordinates(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
    hole_patterns: Sequence[dict[str, Any]],
    classification: dict[str, Any] | None = None,
    *,
    max_lateral: int = 64,
    max_z_steps: int = 20,
) -> dict[str, Any]:
    """Extract universal 3D datum-axis / datum-hole orthogonal coordinates & Z-step heights."""
    max_dim = max(aag.size)
    if max_dim < 1.0:
        return {"datum_axes": [], "z_datum": None, "coordinates": [], "z_steps": []}

    cls = classification or {}
    part_fam = str(cls.get("part_family") or "").upper()

    # Skip lateral datum grids on simple pure axisymmetric turned shafts (handled by shaft chain)
    if part_fam == "SHAFT":
        return {"datum_axes": [], "z_datum": None, "coordinates": [], "z_steps": []}

    w_ax = _choose_hole_axis(aag, cylinders, classification)
    u_ax, v_ax, w_ax = _orthonormal_plane_basis(w_ax)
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
    if mount_datum is not None and all(mount_datum is not st for _, st, _ in datum_labels):
        datum_labels.append(("DATUM_MOUNT_1", mount_datum, 205.0))

    coords: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int, int]] = set()  # (axis_tag, dist_0p02mm, role_group)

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
    ) -> None:
        axis_span = u_span if axis_tag == "U" else v_span
        if dist < 0.50 or abs(dist - axis_span) < 0.25:
            return
        rg = 0 if role == "DATUM_AXIS_SPAN" else (1 if role == "DATUM_HOLE_COORD" else 2)
        key = (axis_tag, round(dist * 50), rg)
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
            "p1_face_bbox_3d": p1_bbox,
            "p2_face_bbox_3d": p2_bbox,
            "is_internal_feature": is_int,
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
                )

    # (B) Primary Datum Axes / Primary Locating Hole <-> Every Mounting Hole / Boss / Keyhole Station
    target_stations = [st for st in stations if not st["is_vent_swarm"]]
    # Sort target stations by engineering prominence (multi-ring lugs & large bores first)
    target_stations.sort(key=lambda st: (-st["distinct_ring_count"], -st["max_concave_diam"], -st["max_diam"]))
    target_stations = target_stations[:20]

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
                )

    # (C) Primary Datum Axes / Primary Bores <-> Outer Bounding Datum Edges
    for d_lbl, d_st, d_base_score in datum_labels[:3]:
        for edge_name, bound_u in (("EDGE_U_MIN", u_min), ("EDGE_U_MAX", u_max)):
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
                score=(d_base_score - 25.0) + (20.0 if is_near else -15.0),
                cold_start_opt_out=True,
            )
        for edge_name, bound_v in (("EDGE_V_MIN", v_min), ("EDGE_V_MAX", v_max)):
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
                score=(d_base_score - 25.0) + (20.0 if is_near else -15.0),
                cold_start_opt_out=True,
            )

    coords.sort(key=lambda item: (-item["score"], item["distance"]))
    coords = coords[:max_lateral]
    for idx, rec in enumerate(coords, start=1):
        rec["id"] = f"datum_coord_{idx:03d}"

    # (D) Flat Baseplate Datum <-> Parallel Z-Step Faces along thin axis
    thin_ax_i = min(range(3), key=lambda k: aag.size[k])
    z_datum, z_steps = _extract_z_steps(aag, thin_ax_i, max_z_steps=max_z_steps)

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
    }
