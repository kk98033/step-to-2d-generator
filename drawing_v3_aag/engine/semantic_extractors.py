"""Phase 2B: Semantic mechanical feature assembly via AAG subgraph queries.

Assembles higher-level engineering features (stepped shafts, annular ring walls,
counterbored holes, radial hub slot patterns) strictly from AAG topology and
Layer 2A logical primitives — zero hardcoded coordinates or part names.
"""

from __future__ import annotations

import math
from typing import Any, Sequence

from .brep_aag import BRepAAG, Vec3, _canonical_axis, _dot, _norm, _sub
from .primitive_extractors import LogicalCylinder, _axes_coaxial


def _axial_overlap(a: LogicalCylinder, b: LogicalCylinder, org: Vec3, ax: Vec3) -> float:
    pa0, pa1 = a.endpoint_3d(a.axial_min), a.endpoint_3d(a.axial_max)
    pb0, pb1 = b.endpoint_3d(b.axial_min), b.endpoint_3d(b.axial_max)
    ta0, ta1 = sorted((_dot(_sub(pa0, org), ax), _dot(_sub(pa1, org), ax)))
    tb0, tb1 = sorted((_dot(_sub(pb0, org), ax), _dot(_sub(pb1, org), ax)))
    return max(0.0, min(ta1, tb1) - max(ta0, tb0))


def extract_annular_composites_aag(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
) -> list[dict[str, Any]]:
    """Pair coaxial inner holes with outer cylinders on the same solid."""
    inners = [c for c in cylinders if c.is_concave and c.total_angular_span_deg >= 180.0]
    outers = [c for c in cylinders if not c.is_concave and c.total_angular_span_deg >= 180.0]
    composites: list[dict[str, Any]] = []
    used_pairs: set[tuple[str, str]] = set()

    for inner in inners:
        best_outer = None
        best_wall = math.inf
        for outer in outers:
            if outer.solid_index != inner.solid_index:
                continue
            if outer.radius <= inner.radius + 0.05:
                continue
            if not _axes_coaxial(inner.axis_origin, inner.axis_dir, outer.axis_origin, outer.axis_dir, dist_tol=max(0.08, outer.radius * 0.015)):
                continue
            ov = _axial_overlap(inner, outer, outer.axis_origin, outer.axis_dir)
            min_len = min(inner.axial_length, outer.axial_length)
            if min_len <= 0.1 or ov < min_len * 0.35:
                continue
            wall = outer.radius - inner.radius
            if wall < best_wall:
                best_wall = wall
                best_outer = outer
        if best_outer is None:
            continue
        pair_key = (inner.cylinder_id, best_outer.cylinder_id)
        if pair_key in used_pairs:
            continue
        used_pairs.add(pair_key)

        ax = best_outer.axis_dir
        org = best_outer.axis_origin
        p_lo = best_outer.endpoint_3d(best_outer.axial_min)
        p_hi = best_outer.endpoint_3d(best_outer.axial_max)
        # Solid full axial extent along annular axis
        solid_faces = [f for f in aag.faces.values() if f.solid_index == best_outer.solid_index]
        ext_vals = []
        for f in solid_faces:
            for x in (f.bbox_min[0], f.bbox_max[0]):
                for y in (f.bbox_min[1], f.bbox_max[1]):
                    for z in (f.bbox_min[2], f.bbox_max[2]):
                        ext_vals.append(_dot(_sub((x, y, z), org), ax))
        overall_height = (max(ext_vals) - min(ext_vals)) if ext_vals else best_outer.axial_length
        composites.append({
            "id": f"annular_{len(composites) + 1:03d}",
            "solid_index": best_outer.solid_index,
            "inner_cylinder": inner,
            "outer_cylinder": best_outer,
            "inner_diameter": inner.diameter,
            "outer_diameter": best_outer.diameter,
            "wall_thickness": best_wall,
            "axial_height": best_outer.axial_length,
            "overall_height": overall_height,
            "axis_origin": org,
            "axis_dir": ax,
            "center": best_outer.center,
            "p_lo": p_lo,
            "p_hi": p_hi,
            "face_ids": list(dict.fromkeys(inner.face_ids + best_outer.face_ids)),
        })
    return composites


def extract_solid_shaft_chains_aag(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
    annular_composites: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Group coaxial outer cylinders into ordered stepped-shaft chains."""
    annular_outer_ids = {item["outer_cylinder"].cylinder_id for item in annular_composites}
    inners = [c for c in cylinders if c.is_concave and c.total_angular_span_deg >= 180.0]
    outers = [
        c for c in cylinders
        if not c.is_concave
        and c.total_angular_span_deg >= 180.0
        and c.cylinder_id not in annular_outer_ids
        and c.axial_length >= 0.15
    ]

    chains_raw: list[list[LogicalCylinder]] = []
    for cyl in outers:
        # Exclude if wrapped around a large coaxial inner hole (>50% axial overlap)
        wrapped_hole = any(
            h.solid_index == cyl.solid_index
            and h.radius < cyl.radius
            and _axes_coaxial(h.axis_origin, h.axis_dir, cyl.axis_origin, cyl.axis_dir, dist_tol=max(0.08, cyl.radius * 0.02))
            and _axial_overlap(h, cyl, cyl.axis_origin, cyl.axis_dir) > cyl.axial_length * 0.5
            for h in inners
        )
        if wrapped_hole:
            continue
        placed = False
        for grp in chains_raw:
            ref = grp[0]
            if ref.solid_index != cyl.solid_index:
                continue
            if _axes_coaxial(ref.axis_origin, ref.axis_dir, cyl.axis_origin, cyl.axis_dir, dist_tol=max(0.05, max(ref.radius, cyl.radius) * 0.02)):
                grp.append(cyl)
                placed = True
                break
        if not placed:
            chains_raw.append([cyl])

    chains: list[dict[str, Any]] = []
    for idx, grp in enumerate(chains_raw, start=1):
        # Must either have >=2 coaxial segments OR be an elongated solid cylinder (L/D >= 1.5)
        ref = max(grp, key=lambda c: c.axial_length)
        ax = _canonical_axis(ref.axis_dir)
        org = ref.axis_origin

        # Compute full solid axial extent along shaft axis
        solid_faces = [f for f in aag.faces.values() if f.solid_index == ref.solid_index]
        ext_vals = []
        for f in solid_faces:
            for x in (f.bbox_min[0], f.bbox_max[0]):
                for y in (f.bbox_min[1], f.bbox_max[1]):
                    for z in (f.bbox_min[2], f.bbox_max[2]):
                        ext_vals.append(_dot(_sub((x, y, z), org), ax))
        t_solid_min, t_solid_max = (min(ext_vals), max(ext_vals)) if ext_vals else (ref.axial_min, ref.axial_max)
        overall_len = max(0.0, t_solid_max - t_solid_min)
        max_diam = max(c.diameter for c in grp)
        if len(grp) < 2 and (max_diam <= 0 or overall_len / max_diam < 1.5):
            continue

        # Sort segments along canonical shaft axis
        segments = []
        for c in grp:
            p0, p1 = c.endpoint_3d(c.axial_min), c.endpoint_3d(c.axial_max)
            t0, t1 = sorted((_dot(_sub(p0, org), ax), _dot(_sub(p1, org), ax)))
            segments.append({
                "cylinder": c,
                "t_start": t0,
                "t_end": t1,
                "length": t1 - t0,
                "diameter": c.diameter,
                "p_start": (org[0] + t0 * ax[0], org[1] + t0 * ax[1], org[2] + t0 * ax[2]),
                "p_end": (org[0] + t1 * ax[0], org[1] + t1 * ax[1], org[2] + t1 * ax[2]),
                "face_ids": list(c.face_ids),
            })
        segments.sort(key=lambda s: (s["t_start"], -s["diameter"]))

        # Label grooves (narrower segment flanked by two larger-diameter segments)
        for s_idx, seg in enumerate(segments):
            left_bigger = s_idx > 0 and segments[s_idx - 1]["diameter"] > seg["diameter"] + 0.08
            right_bigger = s_idx + 1 < len(segments) and segments[s_idx + 1]["diameter"] > seg["diameter"] + 0.08
            seg["is_groove"] = bool(left_bigger and right_bigger and seg["length"] < seg["diameter"] * 1.2)
            seg["segment_index"] = s_idx + 1

        chains.append({
            "id": f"solid_shaft_s{ref.solid_index:02d}_c{idx:02d}",
            "solid_index": ref.solid_index,
            "axis_origin": org,
            "axis_dir": ax,
            "t_min": t_solid_min,
            "t_max": t_solid_max,
            "overall_length": overall_len,
            "max_diameter": max_diam,
            "p_overall_start": (org[0] + t_solid_min * ax[0], org[1] + t_solid_min * ax[1], org[2] + t_solid_min * ax[2]),
            "p_overall_end": (org[0] + t_solid_max * ax[0], org[1] + t_solid_max * ax[1], org[2] + t_solid_max * ax[2]),
            "segments": segments,
            "face_ids": [fid for s in segments for fid in s["face_ids"]],
        })
    return chains


def extract_counterbores_aag(cylinders: Sequence[LogicalCylinder]) -> list[dict[str, Any]]:
    """Detect coaxial stepped holes (counterbore / countersink bore pairs)."""
    holes = [c for c in cylinders if c.is_concave and c.total_angular_span_deg >= 180.0]
    counterbores: list[dict[str, Any]] = []
    visited: set[tuple[str, str]] = set()
    for i in range(len(holes)):
        for j in range(i + 1, len(holes)):
            a, b = holes[i], holes[j]
            if a.solid_index != b.solid_index:
                continue
            if abs(a.radius - b.radius) < 0.1:
                continue
            if not _axes_coaxial(a.axis_origin, a.axis_dir, b.axis_origin, b.axis_dir, dist_tol=0.08):
                continue
            # Ensure they are axially adjacent (not overlapping annularly)
            ax = a.axis_dir
            org = a.axis_origin
            ta0, ta1 = sorted((_dot(_sub(a.endpoint_3d(a.axial_min), org), ax), _dot(_sub(a.endpoint_3d(a.axial_max), org), ax)))
            tb0, tb1 = sorted((_dot(_sub(b.endpoint_3d(b.axial_min), org), ax), _dot(_sub(b.endpoint_3d(b.axial_max), org), ax)))
            gap = max(ta0, tb0) - min(ta1, tb1)
            if abs(gap) > 1.5:
                continue
            key = tuple(sorted((a.cylinder_id, b.cylinder_id)))
            if key in visited:
                continue
            visited.add(key)
            big, small = (a, b) if a.radius > b.radius else (b, a)
            counterbores.append({
                "id": f"counterbore_{len(counterbores) + 1:03d}",
                "solid_index": big.solid_index,
                "major_diameter": big.diameter,
                "major_depth": big.axial_length,
                "minor_diameter": small.diameter,
                "minor_depth": small.axial_length,
                "axis_origin": org,
                "axis_dir": ax,
                "center": big.center,
                "face_ids": list(dict.fromkeys(big.face_ids + small.face_ids)),
            })
    return counterbores


def _detect_periodic_fin_stack_aag(
    aag: BRepAAG,
    sz_raw: Sequence[float],
    solid_index: int | None = None,
) -> dict[str, Any] | None:
    """Universal 3D periodic thin parallel fin-stack detector (pure B-Rep planes)."""
    if len(sz_raw) != 3 or max(sz_raw) < 5.0:
        return None
    planes = [
        f for f in aag.faces.values()
        if f.surface_type == "PLANE"
        and getattr(f, "outward_normal", None) is not None
        and float(getattr(f, "area", 0.0)) >= 5.0
        and (solid_index is None or getattr(f, "solid_index", 1) == solid_index)
    ]
    if len(planes) < 16:
        return None

    best: dict[str, Any] | None = None
    for ax_i in range(3):
        pos_coords = sorted(
            float(f.center[ax_i])
            for f in planes
            if f.outward_normal[ax_i] >= 0.98
        )
        neg_coords = sorted(
            float(f.center[ax_i])
            for f in planes
            if f.outward_normal[ax_i] <= -0.98
        )
        if len(pos_coords) < 8 or len(neg_coords) < 8:
            continue
        # Deduplicate distinct fin stations along ax_i
        pos_uniq: list[float] = []
        for c in pos_coords:
            if not pos_uniq or abs(c - pos_uniq[-1]) > 0.35:
                pos_uniq.append(c)
        if len(pos_uniq) < 8:
            continue
        diffs = [pos_uniq[k + 1] - pos_uniq[k] for k in range(len(pos_uniq) - 1)]
        diffs_sorted = sorted(diffs)
        median_pitch = diffs_sorted[len(diffs_sorted) // 2]
        if not (0.40 <= median_pitch <= 8.0):
            continue
        pitch_tol = max(0.25, median_pitch * 0.25)
        regular_cnt = sum(1 for d in diffs if abs(d - median_pitch) <= pitch_tol)
        if regular_cnt < len(diffs) * 0.65:
            continue

        # Measure thin sheet thickness between each +ax face and nearest opposing -ax face below it
        neg_uniq: list[float] = []
        for c in neg_coords:
            if not neg_uniq or abs(c - neg_uniq[-1]) > 0.20:
                neg_uniq.append(c)
        thicks: list[float] = []
        max_thick = min(2.2, median_pitch * 0.78)
        for p_v in pos_uniq:
            below = [n_v for n_v in neg_uniq if 0.06 <= (p_v - n_v) <= max_thick]
            if below:
                thicks.append(p_v - max(below))
        if len(thicks) < max(5, int(len(pos_uniq) * 0.50)):
            continue
        thicks.sort()
        median_thick = thicks[len(thicks) // 2]

        # Dominant-area, axis-span & per-station uniformity guard:
        # A true periodic fin stack has:
        # 1. Parallel fin planes covering >= 30% of total part surface area.
        # 2. Stacking span >= 42% of ax_i AND >= max(12.0 mm, 0.22 * max(sz_raw))
        #    (prevents stacking tiny stepped bosses along the thin 8mm Z-axis of a 107mm cover!).
        # 3. Uniform per-station fin areas (median station area >= 20% of max station area),
        #    preventing 2 giant cover plates + 11 tiny bosses from masquerading as uniform fins!
        scope_faces = [
            f for f in aag.faces.values()
            if solid_index is None or getattr(f, "solid_index", 1) == solid_index
        ]
        total_scope_area = sum(float(getattr(f, "area", 0.0)) for f in scope_faces) or 1.0
        fin_plane_area = sum(
            float(getattr(f, "area", 0.0))
            for f in planes
            if abs(f.outward_normal[ax_i]) >= 0.98
        )
        fin_area_ratio = fin_plane_area / total_scope_area
        fin_span_mm = pos_uniq[-1] - pos_uniq[0]
        fin_span_ratio = fin_span_mm / max(float(sz_raw[ax_i]), 1e-6)
        if fin_area_ratio < 0.30 or fin_span_ratio < 0.42:
            continue
        if solid_index is None and fin_span_mm < max(12.0, 0.22 * max(float(x) for x in sz_raw)):
            continue
        # Per-station area uniformity check
        station_areas: list[float] = []
        st_tol = max(0.18, median_pitch * 0.25)
        pos_axis_faces = [f for f in planes if f.outward_normal[ax_i] >= 0.98]
        for st_c in pos_uniq:
            st_a = sum(
                float(getattr(f, "area", 0.0))
                for f in pos_axis_faces
                if abs(float(f.center[ax_i]) - st_c) <= st_tol
            )
            station_areas.append(st_a)
        station_areas.sort()
        med_st_area = station_areas[len(station_areas) // 2] if station_areas else 0.0
        max_st_area = station_areas[-1] if station_areas else 1.0
        if max_st_area <= 0.0 or (med_st_area / max_st_area) < 0.20:
            continue

        cand = {
            "axis_i": ax_i,
            "axis_dir": tuple(1.0 if k == ax_i else 0.0 for k in range(3)),
            "fin_count": len(pos_uniq),
            "fin_pitch_mm": round(median_pitch, 4),
            "fin_thickness_mm": round(median_thick, 4),
            "regularity_ratio": round(regular_cnt / max(1, len(diffs)), 4),
            "fin_area_ratio": round(fin_area_ratio, 4),
            "fin_span_ratio": round(fin_span_ratio, 4),
        }
        if best is None or cand["fin_count"] > best["fin_count"]:
            best = cand
    return best


def _detect_heatpipe_tube_aag(
    aag: BRepAAG,
    primitives: dict[str, Any],
    semantics: dict[str, Any],
    s: dict[str, Any],
    d_mid: float,
    d_max: float,
    top_bot_area_ratio: float,
    solid_index: int | None = None,
) -> dict[str, Any] | None:
    """Universal 3D swept/bent tube & heatpipe detector (runs BEFORE IMPELLER_BLADE)."""
    solid_cnt = int(getattr(aag, "solid_count", 1) or 1)
    if solid_index is None and solid_cnt > 2:
        return None
    if solid_index is None:
        if len(semantics.get("annular_composites") or ()) > 0:
            return None
        if len(primitives.get("hole_patterns") or ()) > 0:
            return None
    if d_max < 20.0 or top_bot_area_ratio >= 0.38:
        return None

    # Solid volume fill ratio guard (bent tubes fill < 0.22 of their 3D bbox volume)
    fill_ratio: float | None = None
    if solid_index is None:
        raw_fill = getattr(aag, "volume_fill_ratio", None)
        if raw_fill is None:
            raw_fill = s.get("volume_fill_ratio")
        if raw_fill is not None and float(raw_fill) > 0.0:
            fill_ratio = float(raw_fill)
    else:
        svols = getattr(aag, "solid_volumes", None) or {}
        if solid_index in svols:
            sfaces = [f for f in aag.faces.values() if getattr(f, "solid_index", 1) == solid_index]
            if sfaces:
                sbmin = [min(f.bbox_min[k] for f in sfaces) for k in range(3)]
                sbmax = [max(f.bbox_max[k] for f in sfaces) for k in range(3)]
                sbvol = max((sbmax[0] - sbmin[0]) * (sbmax[1] - sbmin[1]) * (sbmax[2] - sbmin[2]), 1e-6)
                fill_ratio = min(1.0, float(svols[solid_index]) / sbvol)

    if fill_ratio is not None and fill_ratio > 0.24:
        return None

    faces_scope = [
        f for f in aag.faces.values()
        if solid_index is None or getattr(f, "solid_index", 1) == solid_index
    ]
    if not faces_scope:
        return None
    n_faces = len(faces_scope)
    cyl_faces = [f for f in faces_scope if f.surface_type == "CYLINDER"]
    tor_faces = [f for f in faces_scope if f.surface_type == "TORUS"]
    bsp_faces = [f for f in faces_scope if f.surface_type == "BSPLINE"]
    curved_ratio = (len(cyl_faces) + len(tor_faces) + len(bsp_faces)) / max(1, n_faces)
    bspline_ratio = len(bsp_faces) / max(1, n_faces)
    if curved_ratio < 0.45:
        return None

    # Gather slender convex cylindrical tube segments
    max_tube_r = min(16.0, d_max * 0.14)
    tube_axes: list[tuple[Vec3, float, float]] = []  # (axis_dir, radius, length)
    for f in cyl_faces:
        if getattr(f, "is_concave", None) is not False:
            continue
        r = float(getattr(f, "radius", 0.0) or 0.0)
        ax_len = float(getattr(f, "axial_length", 0.0) or 0.0)
        ax = getattr(f, "axis_dir", None)
        if ax is None or not (1.0 <= r <= max_tube_r):
            continue
        if ax_len < max(5.0, r * 2.0):
            continue
        ax_c = _canonical_axis(ax)
        merged = False
        for i_t, (ex_ax, ex_r, ex_l) in enumerate(tube_axes):
            if abs(_dot(ex_ax, ax_c)) >= 0.990 and abs(ex_r - r) <= max(0.2, ex_r * 0.15):
                if ax_len > ex_l:
                    tube_axes[i_t] = (ex_ax, ex_r, ax_len)
                merged = True
                break
        if not merged:
            tube_axes.append((ax_c, r, ax_len))

    if not tube_axes:
        return None

    # Check if tube has non-collinear segments (bent path >= 8 deg)
    has_bend_axes = False
    for i in range(len(tube_axes)):
        for j in range(i + 1, len(tube_axes)):
            if abs(_dot(tube_axes[i][0], tube_axes[j][0])) <= math.cos(math.radians(8.0)):
                has_bend_axes = True
                break
        if has_bend_axes:
            break

    # Check toroidal bend faces matching tube radius
    ref_radii = [r for _, r, _ in tube_axes]
    torus_bends = 0
    for tf in tor_faces:
        if getattr(tf, "is_concave", None) is True:
            continue
        r_min = float(getattr(tf, "minor_radius", 0.0) or 0.0)
        r_maj = float(getattr(tf, "radius", 0.0) or 0.0)
        if r_min >= 1.0 and r_maj > r_min * 1.05:
            if any(abs(r_min - rr) <= max(0.35, rr * 0.40) for rr in ref_radii):
                torus_bends += 1

    # Exclude straight axisymmetric shafts (all collinear, narrow transverse bbox, no bends)
    if (not has_bend_axes) and torus_bends == 0:
        if d_mid / max(d_max, 1e-6) < 0.18:
            return None
        if not (bspline_ratio >= 0.15 and fill_ratio is not None and fill_ratio <= 0.16):
            return None

    if has_bend_axes or torus_bends >= 1 or (bspline_ratio >= 0.15 and fill_ratio is not None and fill_ratio <= 0.16):
        dom_r = max(tube_axes, key=lambda item: item[2])[1]
        return {
            "tube_diameter_mm": round(dom_r * 2.0, 3),
            "segment_axis_count": len(tube_axes),
            "torus_bend_faces": torus_bends,
            "volume_fill_ratio": round(fill_ratio, 5) if fill_ratio is not None else None,
        }
    return None


def _detect_heterogeneous_assembly_aag(
    aag: BRepAAG,
    primitives: dict[str, Any],
    semantics: dict[str, Any],
    sz_raw: Sequence[float],
    d_max: float,
) -> dict[str, Any] | None:
    """Detect heterogeneous multi-component assemblies (e.g. NB thermal modules) vs single-shell sub-assemblies."""
    solid_cnt = int(getattr(aag, "solid_count", 1) or 1)
    if solid_cnt < 3 or len(sz_raw) != 3 or d_max < 10.0 or not aag.faces:
        return None

    by_solid: dict[int, list[Any]] = {}
    for f in aag.faces.values():
        by_solid.setdefault(int(getattr(f, "solid_index", 1)), []).append(f)
    if len(by_solid) < 3:
        return None

    total_area = sum(float(getattr(f, "area", 0.0)) for f in aag.faces.values()) or 1.0
    thin_global = min(range(3), key=lambda k: sz_raw[k])
    maj_global = [k for k in range(3) if k != thin_global]

    substantial_solids: list[dict[str, Any]] = []
    has_enclosing_shell = False
    sub_families: set[str] = set()

    for sidx, fs in sorted(by_solid.items()):
        sbmin = [min(float(f.bbox_min[k]) for f in fs) for k in range(3)]
        sbmax = [max(float(f.bbox_max[k]) for f in fs) for k in range(3)]
        ssz = [sbmax[k] - sbmin[k] for k in range(3)]
        s_sorted = sorted(ssz)
        s_dmin, s_dmid, s_dmax = s_sorted[0], s_sorted[1], s_sorted[2]
        s_area = sum(float(getattr(f, "area", 0.0)) for f in fs)
        span_fracs = [ssz[k] / max(float(sz_raw[k]), 1e-6) for k in range(3)]
        if (
            span_fracs[maj_global[0]] >= 0.88
            and span_fracs[maj_global[1]] >= 0.88
            and span_fracs[thin_global] >= 0.72
        ):
            has_enclosing_shell = True

        if s_dmax < d_max * 0.14 or len(fs) < 4:
            continue

        # Lightweight geometric sub-family classification for this solid
        s_thin = min(range(3), key=lambda k: ssz[k])
        s_top_bot = sum(
            float(f.area) for f in fs
            if f.surface_type == "PLANE" and f.outward_normal and abs(f.outward_normal[s_thin]) >= 0.98
        ) / max(s_area, 1e-6)
        s_fin = _detect_periodic_fin_stack_aag(aag, ssz, solid_index=sidx)
        if s_fin is not None:
            stag = "FIN_STACK"
        else:
            s_tube = _detect_heatpipe_tube_aag(
                aag, primitives, semantics, {}, s_dmid, s_dmax, s_top_bot, solid_index=sidx
            )
            if s_tube is not None:
                stag = "HEATPIPE_TUBE"
            elif s_dmax > 0 and (s_dmin / max(s_dmax, 1e-6)) <= 0.14 and s_top_bot >= 0.52:
                stag = "COLDPLATE_PLATE"
            elif s_dmax > 0 and (s_dmax / max(s_dmid, 1e-6)) >= 2.0 and (s_dmin / max(s_dmid, 1e-6)) >= 0.65:
                stag = "SHAFT"
            else:
                stag = "BRACKET"
        sub_families.add(stag)
        substantial_solids.append({
            "solid_index": sidx,
            "sub_family": stag,
            "size": [round(v, 2) for v in ssz],
            "area_ratio": round(s_area / total_area, 4),
        })

    if len(substantial_solids) < 3:
        return None
    if (not has_enclosing_shell) or len(sub_families) >= 3:
        return {
            "sub_families": sorted(sub_families),
            "substantial_solid_count": len(substantial_solids),
            "has_enclosing_shell": has_enclosing_shell,
            "solid_tags": substantial_solids,
        }
    return None


def _classify_planar_subfamily_aag(
    aag: BRepAAG,
    primitives: dict[str, Any],
    semantics: dict[str, Any],
    sz_raw: Sequence[float],
    d_min: float,
    d_mid: float,
    d_max: float,
    top_bot_area_ratio: float,
) -> tuple[str, str]:
    """Classify fine-grained planar/sheet/housing/plate/bracket sub-family purely from 3D B-Rep."""
    thin_ax = min(range(3), key=lambda k: sz_raw[k]) if len(sz_raw) == 3 else 2
    u_axes = [k for k in range(3) if k != thin_ax]
    cyls = list(primitives.get("cylinders") or ())
    annulars = list(semantics.get("annular_composites") or ())

    # Detect true circular blower cavities / air-inlet cutouts aligned with thin_ax.
    # Prefer full (>= 180 deg) circular bores so partial outer scroll walls (110..179 deg) on an
    # open-inlet stamped cover never override the main open intake; fall back to >= 110 deg only
    # when no >= 180 deg bore exists (e.g. tabbed circular inlets).
    full_big_holes = [
        c for c in cyls
        if c.is_concave
        and c.total_angular_span_deg >= 180.0
        and abs(c.axis_dir[thin_ax]) >= 0.88
        and c.diameter >= max(d_mid * 0.35, d_max * 0.25)
        and c.diameter <= d_mid * 0.98
    ]
    if full_big_holes:
        big_holes = full_big_holes
    else:
        arc_big_holes = [
            c for c in cyls
            if c.is_concave
            and c.total_angular_span_deg >= 110.0
            and abs(c.axis_dir[thin_ax]) >= 0.88
            and c.diameter >= max(d_mid * 0.35, d_max * 0.25)
            and c.diameter <= d_mid * 0.98
        ]
        big_holes = [max(arc_big_holes, key=lambda c: c.diameter)] if arc_big_holes else []
    has_stator_hub = False
    has_open_inlet = False
    for bh in big_holes:
        # True blower/fan housing or motor-side base dish (CASING) has EITHER a concentric
        # motor/bearing hub OR a closed/occupied dish floor inside the cavity center (> 4 inner faces).
        # True air-inlet COVER has open air (0..4 faces) inside the central 35% of the intake bore!
        conc_tol = max(2.0, 0.28 * bh.radius)
        small_conc = [
            c for c in cyls
            if c.total_angular_span_deg >= 110.0
            and abs(c.axis_dir[thin_ax]) >= 0.85
            and c.diameter <= 0.45 * bh.diameter
            and math.hypot(
                c.axis_origin[u_axes[0]] - bh.axis_origin[u_axes[0]],
                c.axis_origin[u_axes[1]] - bh.axis_origin[u_axes[1]],
            ) <= conc_tol
        ]
        inner_faces = [
            f for f in aag.faces.values()
            if math.hypot(
                f.center[u_axes[0]] - bh.axis_origin[u_axes[0]],
                f.center[u_axes[1]] - bh.axis_origin[u_axes[1]],
            ) <= 0.35 * bh.radius
        ]
        if len(small_conc) >= 1 or len(inner_faces) > 10:
            has_stator_hub = True
        else:
            has_open_inlet = True

    aspect_thin = d_min / max(d_max, 1e-6)
    is_axial_frame = (
        (d_mid / max(d_max, 1e-6)) >= 0.85
        and d_min >= 14.0
        and aspect_thin >= 0.14
        and (len(big_holes) >= 1 or len(annulars) >= 2)
    )
    if has_stator_hub or is_axial_frame:
        return (
            "HOUSING_BLOWER",
            f"Blower/fan housing or motor base dish ({len(big_holes)} cavity bore(s), {len(annulars)} annular hub(s))",
        )
    if has_open_inlet:
        return (
            "COVER_SHELL",
            f"Stamped/formed cover shell with open circular inlet cutout (Ø{max(h.diameter for h in big_holes):.1f})",
        )
    if aspect_thin <= 0.145 and (top_bot_area_ratio >= 0.50 or len(aag.faces) == 0):
        return (
            "COLDPLATE_PLATE",
            f"Flat thermal plate/coldplate (thickness ratio={aspect_thin:.3f}, parallel face coverage={top_bot_area_ratio:.0%})",
        )
    return (
        "BRACKET",
        f"Formed/prismatic bracket (aspect={aspect_thin:.3f}, {len(primitives.get('hole_patterns') or ())} hole pattern(s))",
    )


def classify_part_family_aag(
    aag: BRepAAG,
    primitives: dict[str, Any],
    semantics: dict[str, Any],
) -> dict[str, Any]:
    """Classify part family & fine-grained V5 10-family subtype purely from AAG topology & geometry (never filenames)."""
    s = aag.summary()
    total_faces = max(1, s["face_count"])
    bspline_ratio = s["surface_types"].get("BSPLINE", 0) / total_faces
    plane_ratio = s["surface_types"].get("PLANE", 0) / total_faces
    cyl_count = s["surface_types"].get("CYLINDER", 0)
    shaft_chains = semantics.get("shaft_chains") or []
    annulars = semantics.get("annular_composites") or []
    hole_patterns = primitives.get("hole_patterns") or []

    sz_raw = [float(x) for x in (s.get("size") or (0.0, 0.0, 0.0))]
    if len(sz_raw) == 3:
        sz_sorted = sorted(sz_raw)
        d_min, d_mid, d_max = sz_sorted[0], sz_sorted[1], sz_sorted[2]
    else:
        d_min, d_mid, d_max = 0.0, 0.0, 0.0

    # Precompute thin-axis parallel planar face area ratio (pure 3D flatness metric)
    top_bot_area_ratio = 0.0
    if len(sz_raw) == 3 and aag.faces:
        thin_ax_g = min(range(3), key=lambda k: sz_raw[k])
        total_area_g = sum(float(getattr(f, "area", 0.0)) for f in aag.faces.values())
        if total_area_g > 1e-6:
            tb_area = sum(
                float(getattr(f, "area", 0.0))
                for f in aag.faces.values()
                if f.surface_type == "PLANE"
                and getattr(f, "outward_normal", None) is not None
                and abs(f.outward_normal[thin_ax_g]) >= 0.98
            )
            top_bot_area_ratio = tb_area / total_area_g

    # 1. HEATPIPE_TUBE (MUST run BEFORE IMPELLER_BLADE so bent copper tubes never misclassify as impellers!)
    tube_info = _detect_heatpipe_tube_aag(
        aag, primitives, semantics, s, d_mid, d_max, top_bot_area_ratio
    )
    if tube_info is not None:
        return {
            "part_family": "HEATPIPE_TUBE",
            "part_subfamily": "HEATPIPE_TUBE",
            "is_rotationally_symmetric": False,
            "primary_axis": None,
            "tube_metrics": tube_info,
            "reason": (
                f"Swept bent tube/heatpipe (Ø{tube_info['tube_diameter_mm']:.1f}, "
                f"{tube_info['segment_axis_count']} axis segs, fill={tube_info['volume_fill_ratio']})"
            ),
        }

    # 2. SHAFT (elongated coaxial turned rod)
    if shaft_chains:
        best_shaft = max(shaft_chains, key=lambda c: c["overall_length"])
        ratio = best_shaft["overall_length"] / max(best_shaft["max_diameter"], 1e-6)
        dominates_part = best_shaft["overall_length"] >= aag.diagonal * 0.65 and getattr(aag, "solid_count", 1) <= 1
        # Universal elongated-rod envelope guard: a true shaft must be elongated along its axis
        # and compact transversely (excludes flat plates/coldplates that happen to contain a long
        # coaxial fillet/pipe channel).
        is_elongated_rod = (
            d_max > 0.0
            and (d_max / max(d_mid, 1e-6)) >= 1.45
            and (d_min / max(d_mid, 1e-6)) >= 0.40
        )
        if dominates_part and is_elongated_rod and ratio >= 2.0 and bspline_ratio < 0.15 and len(annulars) == 0:
            return {
                "part_family": "SHAFT",
                "part_subfamily": "SHAFT",
                "is_rotationally_symmetric": True,
                "primary_axis": best_shaft["axis_dir"],
                "reason": f"Solid coaxial shaft chain L/D={ratio:.2f} with {len(best_shaft['segments'])} segments",
            }

    # 3. IMPELLER_BLADE (rotational BSpline or circular-arc blade rotor — single solid OR coaxial blade+casing+shaft assembly)
    raw_fill_imp = getattr(aag, "volume_fill_ratio", None)
    if raw_fill_imp is None:
        raw_fill_imp = s.get("volume_fill_ratio")
    is_ultra_sparse_nonhub = (
        raw_fill_imp is not None
        and float(raw_fill_imp) > 0.0
        and float(raw_fill_imp) < 0.06
        and len(annulars) == 0
    )

    # Universal rotational-disk & non-prismatic outer-boundary guard for BSpline impellers:
    # Real fan impellers/rotors have a circular disk envelope (d_mid/d_max >= 0.88, d_min/d_max <= 0.65)
    # with curved outer blade tips (never 3+ full-span orthogonal flat outer box walls like a square
    # heatsink or rectangular plate/bent heatpipe).
    is_bspline_disk_env = (
        d_max >= 10.0
        and (d_mid / max(d_max, 1e-6)) >= 0.88
        and (d_min / max(d_max, 1e-6)) <= 0.65
    )
    outer_box_wall_sides = 0
    if is_bspline_disk_env and len(sz_raw) == 3:
        bmin = s.get("bbox_min") or (0.0, 0.0, 0.0)
        bmax = s.get("bbox_max") or (0.0, 0.0, 0.0)
        thin_ax = min(range(3), key=lambda k: sz_raw[k])
        maj_axes = [k for k in range(3) if k != thin_ax]
        wall_tol = max(0.5, d_max * 0.03)
        min_wall_area = max(1.0, d_max * sz_raw[thin_ax] * 0.02)
        hit_sides: set[tuple[int, str]] = set()
        for fnode in aag.faces.values():
            if fnode.surface_type != "PLANE" or fnode.outward_normal is None or fnode.area < min_wall_area:
                continue
            for ax in maj_axes:
                if abs(fnode.outward_normal[ax]) >= 0.98:
                    coord = fnode.center[ax]
                    if abs(coord - float(bmin[ax])) <= wall_tol:
                        hit_sides.add((ax, "min"))
                    elif abs(coord - float(bmax[ax])) <= wall_tol:
                        hit_sides.add((ax, "max"))
        outer_box_wall_sides = len(hit_sides)

    if (
        (not is_ultra_sparse_nonhub)
        and bspline_ratio >= 0.08
        and is_bspline_disk_env
        and outer_box_wall_sides < 3
        and (len(annulars) >= 1 or cyl_count >= 10)
    ):
        if annulars:
            primary_axis = annulars[0]["axis_dir"]
        elif len(sz_raw) == 3:
            thin_i = min(range(3), key=lambda k: sz_raw[k])
            primary_axis = (1.0, 0.0, 0.0) if thin_i == 0 else ((0.0, 1.0, 0.0) if thin_i == 1 else (0.0, 0.0, 1.0))
        else:
            primary_axis = (0.0, 0.0, 1.0)
        return {
            "part_family": "IMPELLER_BLADE",
            "part_subfamily": "IMPELLER_BLADE",
            "is_rotationally_symmetric": False,
            "primary_axis": primary_axis,
            "reason": f"Freeform BSpline blades ({bspline_ratio:.0%}) around rotational disk (Ø{d_max:.1f})",
        }

    # Universal circular-arc radial blade impeller detection (blower rotors modeled with CYLINDER/TORUS blades instead of BSPLINE!)
    # Strictly requires a true circular disk (d_mid/d_max >= 0.97) with hundreds of 1:1 paired concave/convex blade walls
    # (never triggers on square housings or stamped dishes with embossed text fillets!).
    cyl_bd = s.get("cylinder_breakdown") or {}
    concave_cyls = int(cyl_bd.get("concave_holes", 0))
    convex_cyls = int(cyl_bd.get("convex_shafts", 0))
    cyl_ratio = cyl_count / total_faces
    cc_balance = concave_cyls / max(1, convex_cyls)
    if len(sz_raw) == 3:
        is_disk_env = (
            d_max >= 15.0
            and abs(d_mid - d_max) / max(d_max, 1e-6) <= 0.03
            and (d_min / max(d_max, 1e-6)) <= 0.45
        )
        if (
            (not is_ultra_sparse_nonhub)
            and is_disk_env
            and outer_box_wall_sides < 3
            and (raw_fill_imp is None or float(raw_fill_imp) <= 0.32)
            and cyl_count >= 300
            and cyl_ratio >= 0.34
            and plane_ratio <= 0.45
            and concave_cyls >= 120
            and convex_cyls >= 120
            and 0.45 <= cc_balance <= 2.60
            and (len(annulars) >= 1 or cyl_count >= 360)
        ):
            if annulars:
                primary_axis = annulars[0]["axis_dir"]
            else:
                thin_i = min(range(3), key=lambda k: sz_raw[k])
                primary_axis = (1.0, 0.0, 0.0) if thin_i == 0 else ((0.0, 1.0, 0.0) if thin_i == 1 else (0.0, 0.0, 1.0))
            return {
                "part_family": "IMPELLER_BLADE",
                "part_subfamily": "IMPELLER_BLADE",
                "is_rotationally_symmetric": False,
                "primary_axis": primary_axis,
                "reason": f"Circular-arc radial blade impeller ({cyl_count} cyls: {concave_cyls} concave/{convex_cyls} convex) on Ø{d_max:.1f} disk",
            }

    # 4 & 5. FIN_STACK vs ASSEMBLY_MODULE disambiguation:
    # A standalone multi-solid stamped fin stack (e.g. 49 identical thin parallel fins + small
    # retaining tabs, NO heatpipes/VC/coldplates) has >= 55% of its total surface area in
    # periodic parallel fin planes spanning >= 55% of the stacking axis. Check periodic fin stack
    # alongside heterogeneous assembly so pure fin stacks never misclassify as ASSEMBLY_MODULE,
    # while true thermal modules (fin stack + heatpipes + coldplate + brackets) remain ASSEMBLY_MODULE.
    fin_info = _detect_periodic_fin_stack_aag(aag, sz_raw)
    assy_info = _detect_heterogeneous_assembly_aag(aag, primitives, semantics, sz_raw, d_max)
    is_pure_fin_stack = bool(
        fin_info is not None
        and (
            assy_info is None
            or (
                "HEATPIPE_TUBE" not in (assy_info.get("sub_families") or ())
                and "SHAFT" not in (assy_info.get("sub_families") or ())
                and float(fin_info.get("fin_area_ratio") or 0.0) >= 0.55
                and float(fin_info.get("fin_span_ratio") or 0.0) >= 0.55
            )
        )
    )
    if is_pure_fin_stack and fin_info is not None:
        return {
            "part_family": "FIN_STACK",
            "part_subfamily": "FIN_STACK",
            "fin_metrics": fin_info,
            "is_rotationally_symmetric": False,
            "primary_axis": None,
            "reason": (
                f"Periodic thin fin stack ({fin_info['fin_count']} fins @ "
                f"{fin_info['fin_pitch_mm']:.2f}mm pitch, T={fin_info['fin_thickness_mm']:.2f}mm, "
                f"area={fin_info.get('fin_area_ratio', 0):.0%})"
            ),
        }

    if assy_info is not None:
        return {
            "part_family": "ASSEMBLY_MODULE",
            "part_subfamily": "ASSEMBLY_MODULE",
            "sub_families": assy_info["sub_families"],
            "substantial_solid_count": assy_info["substantial_solid_count"],
            "is_rotationally_symmetric": False,
            "primary_axis": None,
            "reason": (
                f"Heterogeneous multi-part assembly ({aag.solid_count} solids, "
                f"sub-families={','.join(assy_info['sub_families'])})"
            ),
        }

    if fin_info is not None:
        return {
            "part_family": "FIN_STACK",
            "part_subfamily": "FIN_STACK",
            "fin_metrics": fin_info,
            "is_rotationally_symmetric": False,
            "primary_axis": None,
            "reason": (
                f"Periodic thin fin stack ({fin_info['fin_count']} fins @ "
                f"{fin_info['fin_pitch_mm']:.2f}mm pitch, T={fin_info['fin_thickness_mm']:.2f}mm)"
            ),
        }

    # 6. CASING_RING (coaxial annular shell / motor cup / bushing)
    if annulars and plane_ratio < 0.5 and len(hole_patterns) == 0:
        primary_ann = max(annulars, key=lambda a: a["outer_diameter"])
        return {
            "part_family": "CASING_RING",
            "part_subfamily": "CASING_RING",
            "is_rotationally_symmetric": True,
            "primary_axis": primary_ann["axis_dir"],
            "reason": f"Coaxial annular shell OD={primary_ann['outer_diameter']:.2f}, wall={primary_ann['wall_thickness']:.2f}",
        }

    # 7-10. Planar / Sheet / Housing / Plate / Bracket Sub-Families
    # Keep part_family="PLATE_HOUSING_BRACKET" for 100% backward compatibility with renderer & existing tests,
    # while exposing exact V5 10-family precision in part_subfamily:
    # HOUSING_BLOWER | COVER_SHELL | COLDPLATE_PLATE | BRACKET.
    if hole_patterns or (plane_ratio >= 0.35 and len(primitives.get("planar_pairs") or ()) >= 1):
        subfam, sub_reason = _classify_planar_subfamily_aag(
            aag, primitives, semantics, sz_raw, d_min, d_mid, d_max, top_bot_area_ratio
        )
        return {
            "part_family": "PLATE_HOUSING_BRACKET",
            "part_subfamily": subfam,
            "is_rotationally_symmetric": False,
            "primary_axis": None,
            "reason": sub_reason,
        }

    return {
        "part_family": "GENERAL_MECHANICAL",
        "part_subfamily": "GENERAL_MECHANICAL",
        "is_rotationally_symmetric": False,
        "primary_axis": None,
        "reason": "Generic mechanical solid covered by Layer 2A primitives",
    }


def extract_semantics(aag: BRepAAG, primitives: dict[str, Any]) -> dict[str, Any]:
    cylinders = primitives["cylinders"]
    annulars = extract_annular_composites_aag(aag, cylinders)
    shaft_chains = extract_solid_shaft_chains_aag(aag, cylinders, annulars)
    counterbores = extract_counterbores_aag(cylinders)
    result = {
        "annular_composites": annulars,
        "shaft_chains": shaft_chains,
        "counterbores": counterbores,
    }
    result["classification"] = classify_part_family_aag(aag, primitives, result)
    return result
