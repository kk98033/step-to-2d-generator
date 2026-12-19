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


def classify_part_family_aag(
    aag: BRepAAG,
    primitives: dict[str, Any],
    semantics: dict[str, Any],
) -> dict[str, Any]:
    """Classify part family purely from AAG topology & geometry (never filenames)."""
    s = aag.summary()
    total_faces = max(1, s["face_count"])
    bspline_ratio = s["surface_types"].get("BSPLINE", 0) / total_faces
    plane_ratio = s["surface_types"].get("PLANE", 0) / total_faces
    cyl_count = s["surface_types"].get("CYLINDER", 0)
    shaft_chains = semantics["shaft_chains"]
    annulars = semantics["annular_composites"]
    hole_patterns = primitives["hole_patterns"]

    sz_raw = [float(x) for x in (s.get("size") or (0.0, 0.0, 0.0))]
    if len(sz_raw) == 3:
        sz_sorted = sorted(sz_raw)
        d_min, d_mid, d_max = sz_sorted[0], sz_sorted[1], sz_sorted[2]
    else:
        d_min, d_mid, d_max = 0.0, 0.0, 0.0

    if shaft_chains:
        best_shaft = max(shaft_chains, key=lambda c: c["overall_length"])
        ratio = best_shaft["overall_length"] / max(best_shaft["max_diameter"], 1e-6)
        dominates_part = best_shaft["overall_length"] >= aag.diagonal * 0.65 and aag.solid_count <= 1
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
                "is_rotationally_symmetric": True,
                "primary_axis": best_shaft["axis_dir"],
                "reason": f"Solid coaxial shaft chain L/D={ratio:.2f} with {len(best_shaft['segments'])} segments",
            }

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

    if bspline_ratio >= 0.08 and is_bspline_disk_env and outer_box_wall_sides < 3 and (len(annulars) >= 1 or cyl_count >= 10):
        if annulars:
            primary_axis = annulars[0]["axis_dir"]
        elif len(sz_raw) == 3:
            thin_i = min(range(3), key=lambda k: sz_raw[k])
            primary_axis = (1.0, 0.0, 0.0) if thin_i == 0 else ((0.0, 1.0, 0.0) if thin_i == 1 else (0.0, 0.0, 1.0))
        else:
            primary_axis = (0.0, 0.0, 1.0)
        return {
            "part_family": "IMPELLER_BLADE",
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
    sz_raw = [float(x) for x in (s.get("size") or (0.0, 0.0, 0.0))]
    if len(sz_raw) == 3:
        sz_sorted = sorted(sz_raw)
        d_min, d_mid, d_max = sz_sorted[0], sz_sorted[1], sz_sorted[2]
        is_disk_env = (
            d_max >= 15.0
            and abs(d_mid - d_max) / max(d_max, 1e-6) <= 0.03
            and (d_min / max(d_max, 1e-6)) <= 0.45
        )
        if (
            is_disk_env
            and outer_box_wall_sides < 3
            and cyl_count >= 300
            and cyl_ratio >= 0.42
            and plane_ratio <= 0.36
            and concave_cyls >= 120
            and convex_cyls >= 120
            and 0.75 <= cc_balance <= 1.35
            and (len(annulars) >= 1 or cyl_count >= 400)
        ):
            if annulars:
                primary_axis = annulars[0]["axis_dir"]
            else:
                thin_i = min(range(3), key=lambda k: sz_raw[k])
                primary_axis = (1.0, 0.0, 0.0) if thin_i == 0 else ((0.0, 1.0, 0.0) if thin_i == 1 else (0.0, 0.0, 1.0))
            return {
                "part_family": "IMPELLER_BLADE",
                "is_rotationally_symmetric": False,
                "primary_axis": primary_axis,
                "reason": f"Circular-arc radial blade impeller ({cyl_count} cyls: {concave_cyls} concave/{convex_cyls} convex) on Ø{d_max:.1f} disk",
            }

    if annulars and plane_ratio < 0.5 and len(hole_patterns) == 0:
        primary_ann = max(annulars, key=lambda a: a["outer_diameter"])
        return {
            "part_family": "CASING_RING",
            "is_rotationally_symmetric": True,
            "primary_axis": primary_ann["axis_dir"],
            "reason": f"Coaxial annular shell OD={primary_ann['outer_diameter']:.2f}, wall={primary_ann['wall_thickness']:.2f}",
        }

    if hole_patterns or (plane_ratio >= 0.35 and len(primitives["planar_pairs"]) >= 1):
        return {
            "part_family": "PLATE_HOUSING_BRACKET",
            "is_rotationally_symmetric": False,
            "primary_axis": None,
            "reason": f"Planar/stamped body with {len(hole_patterns)} hole pattern(s) and {len(primitives['planar_pairs'])} parallel span(s)",
        }

    return {
        "part_family": "GENERAL_MECHANICAL",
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
