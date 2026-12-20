"""V5-M3A: Universal 3D Swept Tube / Heatpipe Centerline Spine Extractor.

Pure OpenCASCADE B-Rep AAG geometry — zero hardcoded coordinates or part numbers.

Reconstructs the continuous 3D centerline spine of any bent/flattened cylindrical
tube or heatpipe from B-Rep faces and extracts:
  - Round tube outer diameter(s) (TUBE_OUTER_DIAMETER)
  - Straight cylindrical leg lengths & end-cap-to-bend-tangent lengths (TUBE_SEGMENT_LENGTH)
  - Flattened oval/stadium section thickness (TUBE_FLAT_THICKNESS), width (TUBE_FLAT_WIDTH),
    flat pad length & total flattened straight leg length (TUBE_FLAT_LENGTH)
  - Toroidal analytical bend radii & tangent-to-tangent BSpline bend radii (TUBE_BEND_RADIUS)
  - Consecutive 3D & orthographic projected centerline bend angles (TUBE_BEND_ANGLE)
  - Out-of-plane centerline step offsets between leg centerlines (TUBE_STEP_OFFSET)
  - Ordered 3D ``spine_polyline_3d`` for downstream V5-M5 alignment & centerline rendering.
"""

from __future__ import annotations

import math
from typing import Any, Sequence

from .brep_aag import BRepAAG, FaceNode, Vec3, _canonical_axis, _dot, _norm, _sub, _unit
from .primitive_extractors import LogicalCylinder, _axes_parallel, _point_line_distance


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _add_scaled(p: Vec3, d: Vec3, s: float) -> Vec3:
    return (p[0] + s * d[0], p[1] + s * d[1], p[2] + s * d[2])


def _closest_line_pair(
    p1: Vec3,
    d1: Vec3,
    p2: Vec3,
    d2: Vec3,
) -> tuple[float, float, Vec3, Vec3, float] | None:
    """Return (s, t, q1, q2, skew_dist) of closest points between two 3D lines."""
    u1, u2 = _unit(d1), _unit(d2)
    r = _sub(p1, p2)
    b = _dot(u1, u2)
    denom = 1.0 - b * b
    if abs(denom) < 1e-6:
        return None
    c = _dot(u1, r)
    f = _dot(u2, r)
    s = (b * f - c) / denom
    t = (f - b * c) / denom
    q1 = _add_scaled(p1, u1, s)
    q2 = _add_scaled(p2, u2, t)
    return (s, t, q1, q2, _norm(_sub(q1, q2)))


def _angle_2d_deg(a: tuple[float, float], b: tuple[float, float]) -> float | None:
    na = math.hypot(a[0], a[1])
    nb = math.hypot(b[0], b[1])
    if na < 0.25 or nb < 0.25:
        return None
    cos_v = max(-1.0, min(1.0, (a[0] * b[0] + a[1] * b[1]) / (na * nb)))
    return math.degrees(math.acos(cos_v))


def _extract_round_tube_segments(aag: BRepAAG) -> list[dict[str, Any]]:
    """Group coaxial convex cylindrical tube faces (span >= 175 deg) into straight round legs."""
    raw = [
        f for f in aag.faces_by_type("CYLINDER")
        if f.is_concave is False
        and f.radius is not None
        and f.axis_origin is not None
        and f.axis_dir is not None
        and f.axial_min is not None
        and f.axial_max is not None
        and 1.0 <= float(f.radius) <= 20.0
        and float(f.axial_length or 0.0) >= max(4.0, float(f.radius) * 1.4)
    ]
    groups: list[list[FaceNode]] = []
    for f in raw:
        placed = False
        for grp in groups:
            ref = grp[0]
            if ref.solid_index != f.solid_index:
                continue
            if abs(float(ref.radius or 0.0) - float(f.radius or 0.0)) > max(0.08, float(ref.radius or 0.0) * 0.03):
                continue
            if not _axes_parallel(ref.axis_dir, f.axis_dir, cos_tol=0.996):
                continue
            if _point_line_distance(f.axis_origin, ref.axis_origin, _canonical_axis(ref.axis_dir)) > max(0.20, float(ref.radius or 0.0) * 0.08):
                continue
            grp.append(f)
            placed = True
            break
        if not placed:
            groups.append([f])

    planes = [
        f for f in aag.faces_by_type("PLANE")
        if f.outward_normal is not None and f.area >= 1.5
    ]

    segments: list[dict[str, Any]] = []
    for grp in groups:
        ang_sum = sum(float(f.angular_span_deg or 0.0) for f in grp)
        if ang_sum < 175.0:
            continue
        ref = grp[0]
        ax = _canonical_axis(ref.axis_dir)
        org = ref.axis_origin
        r = sum(float(f.radius or 0.0) for f in grp) / len(grp)
        ts: list[float] = []
        for g in grp:
            p_lo = _add_scaled(g.axis_origin, g.axis_dir, float(g.axial_min or 0.0))
            p_hi = _add_scaled(g.axis_origin, g.axis_dir, float(g.axial_max or 0.0))
            ts.append(_dot(_sub(p_lo, org), ax))
            ts.append(_dot(_sub(p_hi, org), ax))
        t_min, t_max = min(ts), max(ts)
        raw_len = t_max - t_min
        if raw_len < max(5.0, r * 2.0):
            continue

        p_lo_3d = _add_scaled(org, ax, t_min)
        p_hi_3d = _add_scaled(org, ax, t_max)

        # Check for perpendicular end-cap plane near either cylinder tip (e.g. pinched/crimped copper tip)
        cap_lo_t = t_min
        cap_hi_t = t_max
        has_cap_lo = False
        has_cap_hi = False
        cap_fids: list[str] = []
        for pf in planes:
            if pf.solid_index != ref.solid_index or pf.outward_normal is None:
                continue
            if abs(_dot(pf.outward_normal, ax)) < 0.96:
                continue
            if _point_line_distance(pf.center, org, ax) > r * 1.5:
                continue
            pt_t = _dot(_sub(pf.center, org), ax)
            if 0.0 <= (t_min - pt_t) <= max(4.0, r * 1.5):
                cap_lo_t = min(cap_lo_t, pt_t)
                has_cap_lo = True
                cap_fids.append(pf.face_id)
            elif 0.0 <= (pt_t - t_max) <= max(4.0, r * 1.5):
                cap_hi_t = max(cap_hi_t, pt_t)
                has_cap_hi = True
                cap_fids.append(pf.face_id)

        p_start = _add_scaled(org, ax, cap_lo_t)
        p_end = _add_scaled(org, ax, cap_hi_t)
        total_len = cap_hi_t - cap_lo_t
        segments.append({
            "kind": "ROUND_TUBE",
            "solid_index": ref.solid_index,
            "axis_dir": ax,
            "p_start": p_start,
            "p_end": p_end,
            "p_raw_start": p_lo_3d,
            "p_raw_end": p_hi_3d,
            "length": total_len,
            "raw_cyl_length": raw_len,
            "diameter": 2.0 * r,
            "radius": r,
            "has_cap_start": has_cap_lo,
            "has_cap_end": has_cap_hi,
            "face_ids": list(dict.fromkeys([f.face_id for f in grp] + cap_fids)),
        })
    return segments


def _extract_flattened_tube_segments(aag: BRepAAG) -> list[dict[str, Any]]:
    """Detect flattened oval/stadium heatpipe legs (opposing flat faces + side walls / shoulder fillets)."""
    planes = [
        f for f in aag.faces_by_type("PLANE")
        if f.outward_normal is not None and f.plane_d is not None and f.area >= 12.0
    ]
    planes.sort(key=lambda f: -f.area)
    cyls = [
        f for f in aag.faces_by_type("CYLINDER")
        if f.is_concave is False
        and f.radius is not None
        and f.axis_dir is not None
        and f.axis_origin is not None
        and float(f.axial_length or 0.0) >= 8.0
    ]

    used_planes: set[str] = set()
    flat_segs: list[dict[str, Any]] = []

    for i in range(len(planes)):
        fa = planes[i]
        if fa.face_id in used_planes:
            continue
        na = fa.outward_normal
        assert na is not None
        for j in range(i + 1, len(planes)):
            fb = planes[j]
            if fb.face_id in used_planes or fb.solid_index != fa.solid_index:
                continue
            nb = fb.outward_normal
            assert nb is not None
            if _dot(na, nb) > -0.992:
                continue
            thick = _dot(_sub(fa.center, fb.center), na)
            if not (1.0 <= thick <= 18.0):
                continue
            # Require similar area & strong lateral overlap
            if min(fa.area, fb.area) < max(fa.area, fb.area) * 0.45:
                continue
            ov_ok = True
            for k in range(3):
                if abs(na[k]) > 0.9:
                    continue
                lo = max(fa.bbox_min[k], fb.bbox_min[k])
                hi = min(fa.bbox_max[k], fb.bbox_max[k])
                sp = min(fa.size[k], fb.size[k])
                if sp > 0.5 and (hi - lo) < sp * 0.50:
                    ov_ok = False
                    break
            if not ov_ok:
                continue

            n_flat = _canonical_axis(na)
            flat_mid: Vec3 = (
                0.5 * (fa.center[0] + fb.center[0]),
                0.5 * (fa.center[1] + fb.center[1]),
                0.5 * (fa.center[2] + fb.center[2]),
            )

            # Find opposing side-wall plane pair perpendicular to n_flat
            side_planes = [
                pf for pf in aag.faces_by_type("PLANE")
                if pf.solid_index == fa.solid_index
                and pf.outward_normal is not None
                and pf.area >= 4.0
                and abs(_dot(pf.outward_normal, n_flat)) < 0.08
                and abs(_dot(_sub(pf.center, flat_mid), n_flat)) <= thick * 0.65
            ]
            best_side_pair: tuple[FaceNode, FaceNode, float] | None = None
            for si in range(len(side_planes)):
                for sj in range(si + 1, len(side_planes)):
                    sa, sb = side_planes[si], side_planes[sj]
                    if _dot(sa.outward_normal, sb.outward_normal) > -0.992:
                        continue
                    w_val = _dot(_sub(sa.center, sb.center), sa.outward_normal)
                    if not (thick * 0.95 <= w_val <= thick * 4.0):
                        continue
                    score_sp = min(sa.area, sb.area)
                    if best_side_pair is None or score_sp > min(best_side_pair[0].area, best_side_pair[1].area):
                        best_side_pair = (sa, sb, w_val)

            # Find parallel shoulder cylinders along this flattened leg
            n_side: Vec3 | None = None
            flat_width: float | None = None
            d_long: Vec3 | None = None
            side_mid = flat_mid
            shoulder_cyls: list[FaceNode] = []
            extra_fids: list[str] = [fa.face_id, fb.face_id]

            if best_side_pair is not None:
                sa, sb, w_val = best_side_pair
                n_side = _canonical_axis(sa.outward_normal)
                flat_width = w_val
                d_long = _canonical_axis(_cross(n_flat, n_side))
                side_mid = (
                    0.5 * (sa.center[0] + sb.center[0]),
                    0.5 * (sa.center[1] + sb.center[1]),
                    0.5 * (sa.center[2] + sb.center[2]),
                )
                # Project side_mid onto flat midplane along n_flat
                off_n = _dot(_sub(flat_mid, side_mid), n_flat)
                side_mid = _add_scaled(side_mid, n_flat, off_n)
                extra_fids.extend([sa.face_id, sb.face_id])

            for cf in cyls:
                if cf.solid_index != fa.solid_index:
                    continue
                if abs(_dot(cf.axis_dir, n_flat)) > 0.08:
                    continue
                if float(cf.radius or 0.0) > thick * 0.70:
                    continue
                if abs(_dot(_sub(cf.center, flat_mid), n_flat)) > thick * 0.70:
                    continue
                if d_long is None or _axes_parallel(cf.axis_dir, d_long, cos_tol=0.985):
                    shoulder_cyls.append(cf)

            if d_long is None and shoulder_cyls:
                dom_sh = max(shoulder_cyls, key=lambda c: float(c.axial_length or 0.0))
                d_long = _canonical_axis(dom_sh.axis_dir)
                n_side = _canonical_axis(_cross(n_flat, d_long))
                # Estimate width from lateral span of shoulder cylinders
                s_vals = [_dot(_sub(c.axis_origin, flat_mid), n_side) for c in shoulder_cyls]
                r_sh = float(dom_sh.radius or 0.0)
                if s_vals:
                    flat_width = (max(s_vals) - min(s_vals)) + 2.0 * r_sh
                    s_mid_off = 0.5 * (min(s_vals) + max(s_vals))
                    side_mid = _add_scaled(flat_mid, n_side, s_mid_off)

            if d_long is None or n_side is None or flat_width is None:
                continue

            # Measure shoulder cylinder axial extent & flat pad axial extent along d_long
            sh_ts: list[float] = []
            for cf in shoulder_cyls:
                p0 = _add_scaled(cf.axis_origin, cf.axis_dir, float(cf.axial_min or 0.0))
                p1 = _add_scaled(cf.axis_origin, cf.axis_dir, float(cf.axial_max or 0.0))
                sh_ts.append(_dot(_sub(p0, side_mid), d_long))
                sh_ts.append(_dot(_sub(p1, side_mid), d_long))
                extra_fids.append(cf.face_id)

            # Exact flat-pad extent from the 2 flat plane bounding boxes projected onto d_long
            pad_ts: list[float] = []
            for pf in (fa, fb):
                for x in (pf.bbox_min[0], pf.bbox_max[0]):
                    for y in (pf.bbox_min[1], pf.bbox_max[1]):
                        for z in (pf.bbox_min[2], pf.bbox_max[2]):
                            pad_ts.append(_dot(_sub((x, y, z), side_mid), d_long))
            t_sh_min = min(sh_ts) if sh_ts else min(pad_ts)
            t_sh_max = max(sh_ts) if sh_ts else max(pad_ts)
            shoulder_len = max(0.0, t_sh_max - t_sh_min)
            # Compute actual pad length along d_long from face area / effective pad width
            # (more accurate than diagonal-inflated world bbox projection for tilted flat faces!)
            pad_proj_len = max(0.0, max(pad_ts) - min(pad_ts))
            if best_side_pair is not None:
                side_pad_len = max(
                    _norm(_sub((best_side_pair[0].bbox_max[0], best_side_pair[0].bbox_max[1], 0.0),
                               (best_side_pair[0].bbox_min[0], best_side_pair[0].bbox_min[1], 0.0))),
                    shoulder_len,
                )
            else:
                side_pad_len = shoulder_len

            # Check for perpendicular end-cap plane beyond either end of the flattened section
            t_cap_min, t_cap_max = t_sh_min, t_sh_max
            has_cap_lo, has_cap_hi = False, False
            for pf in aag.faces_by_type("PLANE"):
                if pf.solid_index != fa.solid_index or pf.outward_normal is None:
                    continue
                if abs(_dot(pf.outward_normal, d_long)) < 0.96:
                    continue
                if abs(_dot(_sub(pf.center, side_mid), n_flat)) > thick * 0.75:
                    continue
                if abs(_dot(_sub(pf.center, side_mid), n_side)) > flat_width * 0.90:
                    continue
                t_c = _dot(_sub(pf.center, side_mid), d_long)
                if 0.0 <= (t_sh_min - t_c) <= 18.0:
                    t_cap_min = min(t_cap_min, t_c)
                    has_cap_lo = True
                    extra_fids.append(pf.face_id)
                elif 0.0 <= (t_c - t_sh_max) <= 18.0:
                    t_cap_max = max(t_cap_max, t_c)
                    has_cap_hi = True
                    extra_fids.append(pf.face_id)

            # Use longest consistent straight flattened span (start of flat shoulder -> end cap!)
            t_start = min(t_cap_min, t_sh_min)
            t_end = max(t_cap_max, t_sh_max)
            total_flat_len = t_end - t_start
            if total_flat_len < 8.0:
                continue

            used_planes.add(fa.face_id)
            used_planes.add(fb.face_id)
            if best_side_pair is not None:
                used_planes.add(best_side_pair[0].face_id)
                used_planes.add(best_side_pair[1].face_id)
            p_start = _add_scaled(side_mid, d_long, t_start)
            p_end = _add_scaled(side_mid, d_long, t_end)
            # Midpoint anchor pairs for thickness & width dimensions
            p_mid = _add_scaled(side_mid, d_long, 0.5 * (t_sh_min + t_sh_max))
            p_thick_1 = _add_scaled(p_mid, n_flat, -0.5 * thick)
            p_thick_2 = _add_scaled(p_mid, n_flat, +0.5 * thick)
            p_wid_1 = _add_scaled(p_mid, n_side, -0.5 * flat_width)
            p_wid_2 = _add_scaled(p_mid, n_side, +0.5 * flat_width)

            flat_segs.append({
                "kind": "FLATTENED_TUBE",
                "solid_index": fa.solid_index,
                "axis_dir": d_long,
                "n_flat": n_flat,
                "n_side": n_side,
                "p_start": p_start,
                "p_end": p_end,
                "length": total_flat_len,
                "shoulder_length": side_pad_len,
                "pad_length": pad_proj_len,
                "thickness": thick,
                "width": flat_width,
                "p_thick_1": p_thick_1,
                "p_thick_2": p_thick_2,
                "p_wid_1": p_wid_1,
                "p_wid_2": p_wid_2,
                "has_cap_start": has_cap_lo,
                "has_cap_end": has_cap_hi,
                "face_ids": list(dict.fromkeys(extra_fids)),
            })
            break

    return flat_segs


def _order_tube_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order straight tube segments into a continuous end-to-end 3D centerline chain."""
    if len(segments) <= 1:
        return list(segments)

    # Start at an end-capped segment (prefer longest round leg with an end cap)
    start_idx = 0
    best_score = -1e9
    for idx, seg in enumerate(segments):
        has_cap = seg.get("has_cap_start") or seg.get("has_cap_end")
        sc = (1000.0 if has_cap else 0.0) + (200.0 if seg["kind"] == "ROUND_TUBE" else 0.0) + seg["length"]
        if sc > best_score:
            best_score = sc
            start_idx = idx

    def _flip_seg(seg: dict[str, Any]) -> dict[str, Any]:
        s2 = dict(seg)
        s2["p_start"], s2["p_end"] = seg["p_end"], seg["p_start"]
        if "p_raw_start" in seg:
            s2["p_raw_start"], s2["p_raw_end"] = seg["p_raw_end"], seg["p_raw_start"]
        s2["has_cap_start"], s2["has_cap_end"] = seg.get("has_cap_end", False), seg.get("has_cap_start", False)
        ax = seg["axis_dir"]
        s2["axis_dir"] = (-ax[0], -ax[1], -ax[2])
        return s2

    first = dict(segments[start_idx])
    # Orient first segment so its capped end is p_start (or its free end is farthest from other segments)
    if first.get("has_cap_end") and not first.get("has_cap_start"):
        first = _flip_seg(first)
    elif not first.get("has_cap_start") and len(segments) >= 2:
        others = [s for k, s in enumerate(segments) if k != start_idx]
        d_start = min(min(_norm(_sub(first["p_start"], o["p_start"])), _norm(_sub(first["p_start"], o["p_end"]))) for o in others)
        d_end = min(min(_norm(_sub(first["p_end"], o["p_start"])), _norm(_sub(first["p_end"], o["p_end"]))) for o in others)
        if d_start < d_end:
            first = _flip_seg(first)
    else:
        # Ensure axis_dir points strictly from p_start -> p_end
        first["axis_dir"] = _unit(_sub(first["p_end"], first["p_start"]))

    ordered: list[dict[str, Any]] = [first]
    used: set[int] = {start_idx}

    while len(used) < len(segments):
        cur_end = ordered[-1]["p_end"]
        best_next = -1
        best_flip = False
        best_d = float("inf")
        for idx, seg in enumerate(segments):
            if idx in used:
                continue
            d_s = _norm(_sub(cur_end, seg["p_start"]))
            d_e = _norm(_sub(cur_end, seg["p_end"]))
            if d_s < best_d:
                best_d = d_s
                best_next = idx
                best_flip = False
            if d_e < best_d:
                best_d = d_e
                best_next = idx
                best_flip = True
        if best_next < 0:
            break
        nxt = _flip_seg(segments[best_next]) if best_flip else dict(segments[best_next])
        nxt["axis_dir"] = _unit(_sub(nxt["p_end"], nxt["p_start"]))
        ordered.append(nxt)
        used.add(best_next)

    return ordered


def extract_tube_spine(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder] | None = None,
) -> dict[str, Any]:
    """Reconstruct 3D tube/heatpipe centerline spine and extract all bend/section/offset features."""
    round_segs = _extract_round_tube_segments(aag)
    flat_segs = _extract_flattened_tube_segments(aag)
    all_segs = _order_tube_segments(round_segs + flat_segs)

    if not all_segs:
        return {
            "segments": [],
            "bends": [],
            "flattened_sections": [],
            "step_offsets": [],
            "spine_polyline_3d": [],
            "features": [],
        }

    # Nominal tube radius (for filtering analytical torus bends vs tiny tip fillets)
    tube_radii = [seg["radius"] for seg in round_segs]
    if not tube_radii and flat_segs:
        tube_radii = [0.5 * seg["thickness"] for seg in flat_segs]
    ref_r = sum(tube_radii) / len(tube_radii) if tube_radii else 4.0

    # Gather analytical B-Rep TORUS bend faces matching tube cross-section
    torus_bends: list[dict[str, Any]] = []
    for tf in aag.faces_by_type("TORUS"):
        if tf.is_concave is True:
            continue
        r_maj = float(tf.radius or 0.0)
        r_min = float(tf.minor_radius or 0.0)
        if r_min < 1.0 or r_maj <= r_min * 1.15:
            continue
        if abs(r_min - ref_r) > max(0.5, ref_r * 0.45):
            continue
        placed = False
        for tb in torus_bends:
            if (
                abs(tb["major_radius"] - r_maj) <= 0.15
                and _norm(_sub(tb["center"], tf.axis_origin or tf.center)) <= 1.0
            ):
                tb["face_ids"].append(tf.face_id)
                placed = True
                break
        if not placed:
            torus_bends.append({
                "major_radius": r_maj,
                "minor_radius": r_min,
                "center": tf.axis_origin or tf.center,
                "axis_dir": tf.axis_dir or (0.0, 0.0, 1.0),
                "sample_pt": tf.center,
                "face_ids": [tf.face_id],
            })

    bends: list[dict[str, Any]] = []
    spine_pts: list[list[float]] = []

    for idx, seg in enumerate(all_segs):
        seg["segment_index"] = idx + 1
        spine_pts.append([round(v, 4) for v in seg["p_start"]])
        spine_pts.append([round(v, 4) for v in seg["p_end"]])

        if idx + 1 >= len(all_segs):
            continue
        nxt = all_segs[idx + 1]
        t_cur = _unit(seg["axis_dir"])
        t_nxt = _unit(nxt["axis_dir"])
        cos_defl = max(-1.0, min(1.0, _dot(t_cur, t_nxt)))
        defl_deg = math.degrees(math.acos(cos_defl))
        if defl_deg < 3.0 or defl_deg > 175.0:
            continue
        interior_deg = 180.0 - defl_deg

        # Closest approach / theoretical bend intersection vertex
        cl = _closest_line_pair(seg["p_end"], t_cur, nxt["p_start"], t_nxt)
        bend_vertex: Vec3 = (
            0.5 * (seg["p_end"][0] + nxt["p_start"][0]),
            0.5 * (seg["p_end"][1] + nxt["p_start"][1]),
            0.5 * (seg["p_end"][2] + nxt["p_start"][2]),
        )
        bend_normal = _unit(_cross(t_cur, t_nxt))
        skew_dist = 0.0
        fitted_r: float | None = None
        if cl is not None:
            s_val, t_val, q1, q2, skew_dist = cl
            v_cand = (0.5 * (q1[0] + q2[0]), 0.5 * (q1[1] + q2[1]), 0.5 * (q1[2] + q2[2]))
            if abs(s_val) <= aag.diagonal * 0.65 and abs(t_val) <= aag.diagonal * 0.65:
                bend_vertex = v_cand
                # Symmetric tangent-to-tangent circular arc fit (BSpline bends!)
                if s_val > 1.0 and t_val < -1.0 and skew_dist <= 2.5:
                    ta, tb_l = abs(s_val), abs(t_val)
                    if 0.55 <= (ta / max(tb_l, 1e-6)) <= 1.85:
                        t_avg = 0.5 * (ta + tb_l)
                        half_rad = math.radians(defl_deg * 0.5)
                        if math.tan(half_rad) > 0.05:
                            r_est = t_avg / math.tan(half_rad)
                            if ref_r * 1.1 <= r_est <= aag.diagonal * 0.6:
                                fitted_r = r_est

        # Check if an analytical TORUS face sits at this bend
        matched_torus: dict[str, Any] | None = None
        bend_mid = (
            0.5 * (seg["p_end"][0] + nxt["p_start"][0]),
            0.5 * (seg["p_end"][1] + nxt["p_start"][1]),
            0.5 * (seg["p_end"][2] + nxt["p_start"][2]),
        )
        for tb in torus_bends:
            if _norm(_sub(tb["sample_pt"], bend_mid)) <= max(tb["major_radius"] * 1.6, 25.0):
                matched_torus = tb
                break

        bend_r = matched_torus["major_radius"] if matched_torus is not None else fitted_r
        bend_r_source = "TORUS_ANALYTICAL" if matched_torus is not None else ("BSPLINE_TANGENT_FIT" if fitted_r is not None else None)
        bend_fids = list(dict.fromkeys(
            (matched_torus["face_ids"] if matched_torus is not None else [])
            + seg["face_ids"][:2]
            + nxt["face_ids"][:2]
        ))

        # Compute orthographic projected bend angles in canonical world planes (XZ, XY, YZ)
        proj_angles: dict[str, float] = {}
        plane_defs = {
            "XZ": ((0, 2), (0.0, 1.0, 0.0)),
            "XY": ((0, 1), (0.0, 0.0, 1.0)),
            "YZ": ((1, 2), (1.0, 0.0, 0.0)),
        }
        for pname, ((i0, i1), _) in plane_defs.items():
            a_p = _angle_2d_deg((-t_cur[i0], -t_cur[i1]), (t_nxt[i0], t_nxt[i1]))
            if a_p is not None and 5.0 <= a_p <= 179.6:
                proj_angles[pname] = round(a_p, 2)

        bends.append({
            "bend_index": len(bends) + 1,
            "from_segment": idx + 1,
            "to_segment": idx + 2,
            "vertex_3d": bend_vertex,
            "bend_mid_3d": bend_mid,
            "bend_normal": bend_normal,
            "t_in": t_cur,
            "t_out": t_nxt,
            "interior_angle_deg": round(interior_deg, 2),
            "deflection_deg": round(defl_deg, 2),
            "projected_angles": proj_angles,
            "bend_radius": round(bend_r, 3) if bend_r is not None else None,
            "bend_radius_source": bend_r_source,
            "skew_offset": round(skew_dist, 4),
            "torus_center": matched_torus["center"] if matched_torus is not None else bend_vertex,
            "face_ids": bend_fids,
        })

    # Secondary-plane slight-kink / tilt angles of oblique tube legs vs world orthogonal planes
    # (captures e.g. 177.04° / 177.1° top-view bend angle of an oblique bridge leg!)
    tilt_angles: list[dict[str, Any]] = []
    for seg in all_segs:
        t = _unit(seg["axis_dir"])
        for pname, ((i0, i1), pnrm) in (
            ("XY", ((0, 1), (0.0, 0.0, 1.0))),
            ("XZ", ((0, 2), (0.0, 1.0, 0.0))),
            ("YZ", ((1, 2), (1.0, 0.0, 0.0))),
        ):
            m2 = math.hypot(t[i0], t[i1])
            if m2 < 0.60:
                continue
            for ref_v in ((1.0, 0.0), (0.0, 1.0)):
                a = _angle_2d_deg((t[i0], t[i1]), ref_v)
                if a is None:
                    continue
                supp = 180.0 - a if a < 90.0 else a
                if 168.0 <= supp <= 179.4:
                    tilt_angles.append({
                        "segment_index": seg["segment_index"],
                        "plane": pname,
                        "plane_normal": pnrm,
                        "angle_deg": round(supp, 2),
                        "vertex_3d": seg["p_start"],
                        "p2_3d": seg["p_end"],
                        "face_ids": seg["face_ids"][:4],
                    })
                    break

    # Out-of-plane / transverse centerline step offsets between tube legs
    step_offsets: list[dict[str, Any]] = []
    seen_offs: set[int] = set()
    # 1. Transverse offset between flattened section centerline plane and other round leg centerlines
    ordered_flat_segs = [seg for seg in all_segs if seg["kind"] == "FLATTENED_TUBE"]
    for fseg in ordered_flat_segs:
        n_s = _unit(fseg["n_side"])
        for oseg in all_segs:
            if oseg is fseg:
                continue
            # Perpendicular distance from oseg start centerline to fseg centerline along fseg's transverse side normal
            rel = _sub(oseg["p_start"], fseg["p_end"])
            d_perp = abs(_dot(rel, n_s))
            if 0.50 <= d_perp <= aag.diagonal * 0.45:
                k = round(d_perp * 20)
                if k not in seen_offs:
                    seen_offs.add(k)
                    p1 = oseg["p_start"]
                    signed = _dot(_sub(fseg["p_end"], p1), n_s)
                    p2 = _add_scaled(p1, n_s, signed)
                    step_offsets.append({
                        "kind": "TRANSVERSE_CENTERLINE_OFFSET",
                        "offset_mm": round(d_perp, 4),
                        "axis_dir": n_s,
                        "p1": p1,
                        "p2": p2,
                        "from_feature": f"TUBE_SEG_{oseg['segment_index']}",
                        "to_feature": f"TUBE_FLAT_SEG_{fseg['segment_index']}",
                        "face_ids": list(dict.fromkeys(oseg["face_ids"][:2] + fseg["face_ids"][:2])),
                    })
    # 2. Out-of-plane offset from primary bend plane to distal segment end
    if bends and len(all_segs) >= 3:
        b0 = bends[0]
        bn = _unit(b0["bend_normal"])
        ref_pt = all_segs[0]["p_start"]
        end_pt = all_segs[-1]["p_end"]
        d_oop = abs(_dot(_sub(end_pt, ref_pt), bn))
        if 0.50 <= d_oop <= aag.diagonal * 0.45:
            k = round(d_oop * 20)
            if k not in seen_offs:
                seen_offs.add(k)
                signed = _dot(_sub(end_pt, ref_pt), bn)
                step_offsets.append({
                    "kind": "OUT_OF_PLANE_STEP",
                    "offset_mm": round(d_oop, 4),
                    "axis_dir": bn,
                    "p1": ref_pt,
                    "p2": _add_scaled(ref_pt, bn, signed),
                    "from_feature": "TUBE_BEND_PLANE_1",
                    "to_feature": f"TUBE_SEG_{all_segs[-1]['segment_index']}_END",
                    "face_ids": list(dict.fromkeys(all_segs[0]["face_ids"][:2] + all_segs[-1]["face_ids"][:2])),
                })

    # Assemble clean flat list of dimension-ready feature records
    features: list[dict[str, Any]] = []

    # Tube outer diameters (deduplicated)
    seen_diams: set[int] = set()
    for seg in all_segs:
        if seg["kind"] != "ROUND_TUBE":
            continue
        dk = round(seg["diameter"] * 20)
        if dk not in seen_diams:
            seen_diams.add(dk)
            mid = (
                0.5 * (seg["p_start"][0] + seg["p_end"][0]),
                0.5 * (seg["p_start"][1] + seg["p_end"][1]),
                0.5 * (seg["p_start"][2] + seg["p_end"][2]),
            )
            features.append({
                "id": f"tube_od_{len(seen_diams):02d}",
                "role": "TUBE_OUTER_DIAMETER",
                "dim_type": "DIAMETER",
                "nominal_mm": round(seg["diameter"], 4),
                "radius": seg["radius"],
                "center_3d": mid,
                "axis_dir": seg["axis_dir"],
                "p1": seg["p_start"],
                "p2": seg["p_end"],
                "face_ids": seg["face_ids"],
                "priority": 94,
            })

    # Straight segment lengths (round legs & flattened legs)
    for seg in all_segs:
        sidx = seg["segment_index"]
        if seg["kind"] == "ROUND_TUBE":
            features.append({
                "id": f"tube_seg_{sidx:02d}_len",
                "role": "TUBE_SEGMENT_LENGTH",
                "dim_type": "LINEAR",
                "nominal_mm": round(seg["length"], 4),
                "axis_dir": seg["axis_dir"],
                "p1": seg["p_start"],
                "p2": seg["p_end"],
                "face_ids": seg["face_ids"],
                "priority": 88,
            })
        elif seg["kind"] == "FLATTENED_TUBE":
            features.append({
                "id": f"tube_flat_{sidx:02d}_thick",
                "role": "TUBE_FLAT_THICKNESS",
                "dim_type": "LINEAR",
                "nominal_mm": round(seg["thickness"], 4),
                "axis_dir": seg["n_flat"],
                "p1": seg["p_thick_1"],
                "p2": seg["p_thick_2"],
                "face_ids": seg["face_ids"][:2],
                "priority": 92,
            })
            features.append({
                "id": f"tube_flat_{sidx:02d}_width",
                "role": "TUBE_FLAT_WIDTH",
                "dim_type": "LINEAR",
                "nominal_mm": round(seg["width"], 4),
                "axis_dir": seg["n_side"],
                "p1": seg["p_wid_1"],
                "p2": seg["p_wid_2"],
                "face_ids": seg["face_ids"][:4],
                "priority": 91,
            })
            features.append({
                "id": f"tube_flat_{sidx:02d}_len",
                "role": "TUBE_FLAT_LENGTH",
                "dim_type": "LINEAR",
                "nominal_mm": round(seg["length"], 4),
                "axis_dir": seg["axis_dir"],
                "p1": seg["p_start"],
                "p2": seg["p_end"],
                "face_ids": seg["face_ids"],
                "priority": 90,
            })
            if abs(seg["shoulder_length"] - seg["length"]) >= 2.0 and seg["shoulder_length"] >= 8.0:
                p_sh_end = _add_scaled(seg["p_start"], seg["axis_dir"], seg["shoulder_length"])
                features.append({
                    "id": f"tube_flat_{sidx:02d}_pad_len",
                    "role": "TUBE_FLAT_PAD_LENGTH",
                    "dim_type": "LINEAR",
                    "nominal_mm": round(seg["shoulder_length"], 4),
                    "axis_dir": seg["axis_dir"],
                    "p1": seg["p_start"],
                    "p2": p_sh_end,
                    "face_ids": seg["face_ids"],
                    "priority": 82,
                    "cold_start_opt_out": True,
                })

    # Bend radii & bend angles
    for b in bends:
        bidx = b["bend_index"]
        if b["bend_radius"] is not None:
            r_b = float(b["bend_radius"])
            features.append({
                "id": f"tube_bend_{bidx:02d}_radius",
                "role": "TUBE_BEND_RADIUS",
                "dim_type": "RADIUS",
                "nominal_mm": round(r_b, 4),
                "radius": r_b,
                "axis_dir": b["bend_normal"],
                "p1": b["bend_mid_3d"],
                "p2": b["torus_center"],
                "center_3d": b["torus_center"],
                "face_ids": b["face_ids"],
                "priority": 89,
            })
        # Pick primary bend angle (prefer clean orthographic projected angle if within 2 deg of 3D angle)
        ang_3d = float(b["interior_angle_deg"])
        best_ang = ang_3d
        best_nrm = b["bend_normal"]
        for pname, pval in b["projected_angles"].items():
            if abs(pval - ang_3d) <= 2.5:
                best_ang = pval
                best_nrm = {"XZ": (0.0, 1.0, 0.0), "XY": (0.0, 0.0, 1.0), "YZ": (1.0, 0.0, 0.0)}[pname]
                break
        features.append({
            "id": f"tube_bend_{bidx:02d}_angle",
            "role": "TUBE_BEND_ANGLE",
            "dim_type": "ANGULAR",
            "nominal_mm": round(best_ang, 2),
            "axis_dir": best_nrm,
            "p1": b["vertex_3d"],
            "p2": b["bend_mid_3d"],
            "vertex_3d": b["vertex_3d"],
            "t_in": b["t_in"],
            "t_out": b["t_out"],
            "face_ids": b["face_ids"],
            "priority": 87,
        })

    # Secondary-plane slight-kink tilt angles
    seen_tilts: set[int] = set()
    for ti, ta in enumerate(tilt_angles, start=1):
        tk = round(ta["angle_deg"] * 5)
        if tk in seen_tilts:
            continue
        seen_tilts.add(tk)
        features.append({
            "id": f"tube_tilt_{ti:02d}_angle",
            "role": "TUBE_BEND_ANGLE",
            "dim_type": "ANGULAR",
            "nominal_mm": ta["angle_deg"],
            "axis_dir": ta["plane_normal"],
            "p1": ta["vertex_3d"],
            "p2": ta["p2_3d"],
            "vertex_3d": ta["vertex_3d"],
            "face_ids": ta["face_ids"],
            "priority": 78,
            "cold_start_opt_out": True,
        })

    # Out-of-plane / transverse centerline step offsets
    for oi, off in enumerate(step_offsets, start=1):
        features.append({
            "id": f"tube_offset_{oi:02d}",
            "role": "TUBE_STEP_OFFSET",
            "dim_type": "LINEAR",
            "nominal_mm": off["offset_mm"],
            "axis_dir": off["axis_dir"],
            "p1": off["p1"],
            "p2": off["p2"],
            "from_feature": off["from_feature"],
            "to_feature": off["to_feature"],
            "face_ids": off["face_ids"],
            "priority": 84,
        })

    return {
        "segments": all_segs,
        "bends": bends,
        "flattened_sections": flat_segs,
        "step_offsets": step_offsets,
        "spine_polyline_3d": spine_pts,
        "features": features,
    }
