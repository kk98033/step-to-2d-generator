"""V5-M5: Dominant-Face & Straight-Leg Orthogonal Frame Alignment Engine.

Eliminates PCA diagonal roll on bent heatpipes (45°), oblique assemblies/baseplates
(7.48° on NB_MODULE, 9° on PLATE), and 180° symmetric-envelope flips (FIN upside-down
keyhole notches) using 100% universal OpenCASCADE B-Rep geometry — zero model hardcoding.

Priority hierarchy:
  1. Rotational parts (``IMPELLER_BLADE``, ``SHAFT``, ``CASING_RING``, or
     ``ROTATIONAL_DISK`` / ``ROTATIONAL_SHAFT``): preserve proven rotational canonical frame
     unchanged (guaranteed zero regressions on impellers, rotors, shafts, and casings).
  2. Bent tubes / heatpipes (``HEATPIPE_TUBE``): align ``ez`` to the dominant bend plane
     normal and lock the longest straight cylindrical/flattened leg strictly to 0° / 90°.
  3. Non-rotational plates, modules, housings, covers, fins, brackets:
     - Select the dominant functional flat datum face (excluding periodic stacked fin
       arrays when a non-periodic baseplate solid exists in multi-solid assemblies) and
       align its normal to ``ez``.
     - Align ``(ex, ey)`` to the length-weighted modulo-90° dominant straight boundary
       edges of that datum face (peak-filtered circular mean, snapping to world axes only
       within 1.5° so real 7.48°/9° CAD assembly tilts are corrected instead of snapped back).
     - Perform a 180° in-plane asymmetry polarity check using internal feature centroids
       (holes, keyhole notches, concave cutouts) vs projected bbox center.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Mapping, Sequence

from .brep_aag import BRepAAG
from .view_alignment import (
    DEFAULT_CANONICAL_FRAME,
    Vec3,
    _canonical_positive,
    _cross,
    _dot,
    _extent_along,
    _neg,
    _norm,
    _orthonormalize_frame,
    _pca_principal_axes,
    _pick_perpendicular_axis,
    _sample_shape_points_3d,
    _snap_to_world_axis,
    _unit,
    compute_canonical_frame,
)

logger = logging.getLogger(__name__)

_ROTATIONAL_FAMILIES = frozenset({"IMPELLER_BLADE", "SHAFT", "CASING_RING"})
_ROTATIONAL_KINDS = frozenset({"ROTATIONAL_DISK", "ROTATIONAL_SHAFT"})
_TUBE_FAMILIES = frozenset({"HEATPIPE_TUBE"})


def _safe_unit(v: Sequence[float]) -> Vec3 | None:
    if len(v) < 3:
        return None
    n = _norm(v)
    if n <= 1e-9:
        return None
    return (float(v[0]) / n, float(v[1]) / n, float(v[2]) / n)


def _snap_tight_world(v: Sequence[float], snap_deg: float = 1.5) -> tuple[Vec3, bool]:
    """Snap to nearest world ±X/±Y/±Z ONLY when already aligned within ``snap_deg``."""
    return _snap_to_world_axis(v, snap_deg=snap_deg)


def _detect_periodic_fin_solid_indices(aag: BRepAAG) -> set[int]:
    """Universally identify periodic fin-stack solids (>= 8 parallel planar faces of near-equal area
    at >= 4 distinct plane offsets) so multi-solid assemblies align to their baseplate datum face
    rather than skewed or stacked fin arrays."""
    by_solid: dict[int, list[Any]] = {}
    for f in aag.faces.values():
        if f.surface_type == "PLANE" and f.outward_normal is not None and f.area >= 20.0:
            by_solid.setdefault(int(f.solid_index), []).append(f)

    periodic_solids: set[int] = set()
    for s_idx, faces in by_solid.items():
        if len(faces) < 8:
            continue
        # Group by undirected rounded normal + 8% area bucket
        buckets: dict[tuple[int, int, int, int], list[float]] = {}
        for f in faces:
            un = _canonical_positive(f.outward_normal)
            nkey = (int(round(un[0] * 20)), int(round(un[1] * 20)), int(round(un[2] * 20)))
            akey = int(round(math.log(max(float(f.area), 1.0)) / 0.08))
            d_val = float(f.plane_d) if f.plane_d is not None else _dot(f.center, un)
            buckets.setdefault((nkey[0], nkey[1], nkey[2], akey), []).append(d_val)
        for ds in buckets.values():
            if len(ds) < 8:
                continue
            ds_sorted = sorted(ds)
            distinct_d = 1
            last_d = ds_sorted[0]
            for d in ds_sorted[1:]:
                if abs(d - last_d) >= 0.20:
                    distinct_d += 1
                    last_d = d
            if distinct_d >= 4:
                periodic_solids.add(s_idx)
                break
    return periodic_solids


def _extract_straight_boundary_edges_for_normal(
    shape: Any,
    ez: Vec3,
    *,
    preferred_solid_indices: set[int] | None = None,
    min_edge_len: float = 2.0,
    min_face_area_ratio: float = 0.20,
) -> list[tuple[Vec3, float]]:
    """Extract straight 3D LINE boundary edges from planar faces whose normal aligns with ``ez``."""
    if shape is None:
        return []
    try:
        from OCC.Core.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
        from OCC.Core.BRepGProp import brepgprop
        from OCC.Core.GeomAbs import GeomAbs_Line, GeomAbs_Plane
        from OCC.Core.GProp import GProp_GProps
        from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SOLID
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopoDS import topods
    except Exception:
        return []

    cos_3 = math.cos(math.radians(3.5))
    ez_u = _unit(ez)

    def _collect_from_subshape(subshape: Any) -> list[tuple[Any, float]]:
        matched: list[tuple[Any, float]] = []
        fe = TopExp_Explorer(subshape, TopAbs_FACE)
        while fe.More():
            face = topods.Face(fe.Current())
            fe.Next()
            try:
                surf = BRepAdaptor_Surface(face)
                if surf.GetType() != GeomAbs_Plane:
                    continue
                d_occ = surf.Plane().Axis().Direction()
                fn = (float(d_occ.X()), float(d_occ.Y()), float(d_occ.Z()))
                if abs(_dot(fn, ez_u)) < cos_3:
                    continue
                gp = GProp_GProps()
                brepgprop.SurfaceProperties(face, gp)
                area = abs(float(gp.Mass()))
                if area >= 4.0:
                    matched.append((face, area))
            except Exception:
                continue
        return matched

    candidate_faces: list[tuple[Any, float]] = []
    if preferred_solid_indices:
        sexp = TopExp_Explorer(shape, TopAbs_SOLID)
        s_counter = 1  # BRepAAG solid_index is 1-based
        while sexp.More():
            sol = topods.Solid(sexp.Current())
            sexp.Next()
            if s_counter in preferred_solid_indices:
                candidate_faces.extend(_collect_from_subshape(sol))
            s_counter += 1
    if not candidate_faces:
        candidate_faces = _collect_from_subshape(shape)
    if not candidate_faces:
        return []

    max_area = max(a for _, a in candidate_faces)
    area_floor = max(4.0, max_area * min_face_area_ratio)
    dom_faces = [f for f, a in candidate_faces if a >= area_floor]
    # Limit to top 16 faces by area to keep periodic fin stacks blazing fast
    if len(dom_faces) > 16:
        paired = sorted(((a, f) for f, a in candidate_faces if a >= area_floor), key=lambda x: -x[0])
        dom_faces = [f for _, f in paired[:16]]

    out_edges: list[tuple[Vec3, float]] = []
    for face in dom_faces:
        ee = TopExp_Explorer(face, TopAbs_EDGE)
        while ee.More():
            ed = topods.Edge(ee.Current())
            ee.Next()
            try:
                crv = BRepAdaptor_Curve(ed)
                if crv.GetType() != GeomAbs_Line:
                    continue
                t0, t1 = float(crv.FirstParameter()), float(crv.LastParameter())
                if not (math.isfinite(t0) and math.isfinite(t1)) or abs(t1 - t0) < 1e-6:
                    continue
                p0 = crv.Value(t0)
                p1 = crv.Value(t1)
                dv = (float(p1.X() - p0.X()), float(p1.Y() - p0.Y()), float(p1.Z() - p0.Z()))
                L = _norm(dv)
                if L < min_edge_len:
                    continue
                # Project into plane perpendicular to ez_u
                proj_z = _dot(dv, ez_u)
                dp = (dv[0] - proj_z * ez_u[0], dv[1] - proj_z * ez_u[1], dv[2] - proj_z * ez_u[2])
                Lp = _norm(dp)
                if Lp < min_edge_len:
                    continue
                out_edges.append(((dp[0] / Lp, dp[1] / Lp, dp[2] / Lp), Lp))
            except Exception:
                continue
    return out_edges


def _dominant_mod90_direction(
    edges_in_plane: Sequence[tuple[Vec3, float]],
    ez: Vec3,
) -> tuple[Vec3, float] | None:
    """Find the dominant orthogonal grid direction in the XY plane perpendicular to ``ez``
    by folding edge angles modulo 90° and taking the peak-filtered length-weighted circular mean.

    Returns ``(unit_dir_in_plane, peak_concentration_ratio)`` or ``None``.
    """
    if not edges_in_plane:
        return None
    ez_u = _unit(ez)
    b0 = _pick_perpendicular_axis(ez_u, prefer_order=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)))
    b1 = _unit(_cross(ez_u, b0))

    # Build 0.5-degree resolution histogram over [0, 90) degrees
    n_bins = 180
    hist = [0.0] * n_bins
    samples: list[tuple[float, float]] = []
    total_w = 0.0
    for d_vec, length in edges_in_plane:
        cx = _dot(d_vec, b0)
        cy = _dot(d_vec, b1)
        if math.hypot(cx, cy) < 1e-6:
            continue
        ang_deg = math.degrees(math.atan2(cy, cx)) % 90.0
        w = float(length) ** 1.3
        samples.append((ang_deg, w))
        total_w += w
        bin_i = int(round(ang_deg * 2.0)) % n_bins
        # Smooth into ±1.5 deg kernel
        for off, kw in ((-3, 0.25), (-2, 0.5), (-1, 0.8), (0, 1.0), (1, 0.8), (2, 0.5), (3, 0.25)):
            hist[(bin_i + off) % n_bins] += w * kw

    if not samples or total_w <= 1e-9:
        return None

    best_bin = max(range(n_bins), key=lambda i: hist[i])
    peak_deg = best_bin * 0.5

    # Circular mean over edges within ±4.0° of the dominant mod-90 peak
    sum_c = 0.0
    sum_s = 0.0
    peak_w = 0.0
    for ang_deg, w in samples:
        diff = abs(ang_deg - peak_deg)
        diff = min(diff, 90.0 - diff)
        if diff <= 4.0:
            rad4 = math.radians(ang_deg * 4.0)
            sum_c += w * math.cos(rad4)
            sum_s += w * math.sin(rad4)
            peak_w += w

    if peak_w <= 1e-9 or math.hypot(sum_c, sum_s) <= 1e-9:
        refined_deg = peak_deg
    else:
        refined_deg = (math.degrees(math.atan2(sum_s, sum_c)) / 4.0) % 90.0

    rad = math.radians(refined_deg)
    u_dom = _unit((
        math.cos(rad) * b0[0] + math.sin(rad) * b1[0],
        math.cos(rad) * b0[1] + math.sin(rad) * b1[1],
        math.cos(rad) * b0[2] + math.sin(rad) * b1[2],
    ))
    return u_dom, (peak_w / max(total_w, 1e-9))


def _compute_heatpipe_orthogonal_frame(
    shape: Any,
    aag: BRepAAG,
    tube_spine: Mapping[str, Any] | None,
    pts: Sequence[Vec3],
) -> dict[str, Any] | None:
    """Priority 2: Compute bent-tube orthogonal frame locking bend plane -> Z and longest
    straight leg strictly to 0° / 90°."""
    spine_data = dict(tube_spine) if isinstance(tube_spine, Mapping) else {}
    if not spine_data.get("segments"):
        try:
            from .tube_spine_extractor import extract_tube_spine

            spine_data = extract_tube_spine(aag)
        except Exception:
            spine_data = {}

    segments: list[dict[str, Any]] = list(spine_data.get("segments") or [])
    if not segments:
        # Fallback: gather straight convex cylindrical legs directly from AAG
        for f in aag.faces_by_type("CYLINDER"):
            if (
                f.is_concave is False
                and f.axis_dir is not None
                and float(f.axial_length or 0.0) >= 8.0
                and float(f.radius or 0.0) <= 25.0
            ):
                u_ax = _safe_unit(f.axis_dir)
                if u_ax is not None:
                    segments.append({
                        "kind": "ROUND_TUBE",
                        "axis_dir": u_ax,
                        "length": float(f.axial_length or 0.0),
                        "n_flat": None,
                    })

    if not segments:
        return None

    # Deduplicate / normalize segment directions and sort longest first
    clean_segs: list[dict[str, Any]] = []
    for s in segments:
        u_ax = _safe_unit(s.get("axis_dir") or ())
        L = float(s.get("length") or 0.0)
        if u_ax is None or L < 4.0:
            continue
        p0 = s.get("p_start")
        p1 = s.get("p_end")
        p_mid = (
            (0.5 * (float(p0[0]) + float(p1[0])), 0.5 * (float(p0[1]) + float(p1[1])), 0.5 * (float(p0[2]) + float(p1[2])))
            if (p0 and p1 and len(p0) >= 3 and len(p1) >= 3)
            else None
        )
        clean_segs.append({
            "kind": str(s.get("kind") or "ROUND_TUBE"),
            "axis_dir": _canonical_positive(u_ax),
            "length": L,
            "n_flat": _safe_unit(s.get("n_flat") or ()) if s.get("n_flat") else None,
            "p_start": tuple(float(v) for v in p0[:3]) if (p0 and len(p0) >= 3) else None,
            "p_end": tuple(float(v) for v in p1[:3]) if (p1 and len(p1) >= 3) else None,
            "p_mid": p_mid,
        })
    if not clean_segs:
        return None
    clean_segs.sort(key=lambda s: -s["length"])

    # V5 Round-2 exact flattened-leg lock: when a bent tube has a long FLATTENED_TUBE straight leg
    # paired with a non-parallel straight ROUND_TUBE leg, lock ex EXACTLY to the flattened straight
    # leg (0.000 deg yaw in BOTTOM & LEFT!) and ey strictly orthogonal in their exact bend plane!
    flat_legs = [s for s in clean_segs if s["kind"] == "FLATTENED_TUBE" and s["length"] >= 15.0]
    round_legs = [s for s in clean_segs if s["kind"] == "ROUND_TUBE" and s["length"] >= 15.0]
    if flat_legs and round_legs:
        f_leg = flat_legs[0]
        # Pick longest round leg nearly orthogonal to f_leg
        ortho_rounds = [r for r in round_legs if abs(_dot(r["axis_dir"], f_leg["axis_dir"])) < 0.35]
        if ortho_rounds:
            r_leg = ortho_rounds[0]
            ex_dir = f_leg["axis_dir"]
            # Orient +ex from the round-leg side toward the flattened-leg free end
            if f_leg["p_mid"] is not None and r_leg["p_mid"] is not None:
                v_rf = (
                    f_leg["p_mid"][0] - r_leg["p_mid"][0],
                    f_leg["p_mid"][1] - r_leg["p_mid"][1],
                    f_leg["p_mid"][2] - r_leg["p_mid"][2],
                )
                if _dot(v_rf, ex_dir) < 0.0:
                    ex_dir = _neg(ex_dir)
            # Orthogonalize r_leg against ex_dir -> exact vertical leg axis ey
            d_re = _dot(r_leg["axis_dir"], ex_dir)
            ey_raw = (
                r_leg["axis_dir"][0] - d_re * ex_dir[0],
                r_leg["axis_dir"][1] - d_re * ex_dir[1],
                r_leg["axis_dir"][2] - d_re * ex_dir[2],
            )
            ey_dir = _unit(ey_raw)
            # Orient +ey from the round-leg free end toward the flattened-leg bend (so flattened leg sits on top-right
            # and ISO 3rd-angle BOTTOM bends downward cleanly without 180 deg Z flip!)
            if f_leg["p_mid"] is not None and r_leg["p_mid"] is not None:
                v_rf = (
                    f_leg["p_mid"][0] - r_leg["p_mid"][0],
                    f_leg["p_mid"][1] - r_leg["p_mid"][1],
                    f_leg["p_mid"][2] - r_leg["p_mid"][2],
                )
                if _dot(v_rf, ey_dir) < 0.0:
                    ey_dir = _neg(ey_dir)
            ez_dir = _unit(_cross(ex_dir, ey_dir))
            # Out-of-plane jog polarity: keep flattened end toward +ez observer side so ISO
            # 3rd-angle LEFT shows the flattened end on the right (+Z) and BOTTOM bends downward!
            if f_leg["p_mid"] is not None and r_leg["p_mid"] is not None:
                v_rf_z = (
                    f_leg["p_mid"][0] - r_leg["p_mid"][0],
                    f_leg["p_mid"][1] - r_leg["p_mid"][1],
                    f_leg["p_mid"][2] - r_leg["p_mid"][2],
                )
                if _dot(v_rf_z, ez_dir) < -0.5:
                    ex_dir = _neg(ex_dir)
                    ez_dir = _neg(ez_dir)
            ex, ey, ez = _orthonormalize_frame(ex_dir, ey_dir, ez_dir)
            origin = [float(aag.center[0]), float(aag.center[1]), float(aag.center[2])]
            exts = [
                round(_extent_along(pts, ex), 4),
                round(_extent_along(pts, ey), 4),
                round(_extent_along(pts, ez), 4),
            ]
            return {
                "ex": [round(ex[0], 8), round(ex[1], 8), round(ex[2], 8)],
                "ey": [round(ey[0], 8), round(ey[1], 8), round(ey[2], 8)],
                "ez": [round(ez[0], 8), round(ez[1], 8), round(ez[2], 8)],
                "origin": origin,
                "orientation_kind": "HEATPIPE_ORTHO",
                "extents": exts,
                "rotational_axis": None,
                "axial_aspect": None,
                "snapped_to_world": bool(
                    _snap_tight_world(ex, 1.5)[1] and _snap_tight_world(ey, 1.5)[1] and _snap_tight_world(ez, 1.5)[1]
                ),
                "alignment_method_v5": "TUBE_SPINE_STRAIGHT_LEG",
                "longest_leg_axis_deg": 90.0 if r_leg["length"] >= f_leg["length"] else 0.0,
            }

        # Universal Parallel U-Bend Heatpipe Polarity Lock (C5 P0-2):
        # When a U-shaped heatpipe has two parallel straight legs (one flattened evaporator leg and
        # one round condenser leg), lock +ex along the parallel legs (pointing from U-apex toward
        # open leg tips) and +ey from the flattened leg toward the round leg so round Ø end sits on
        # TOP (+Y) and flattened heating leg sits on BOTTOM (-Y) — eliminating 180° flips!
        parallel_rounds = [r for r in round_legs if abs(_dot(r["axis_dir"], f_leg["axis_dir"])) >= 0.85]
        if parallel_rounds and f_leg["p_mid"] is not None:
            r_leg = max(parallel_rounds, key=lambda r: r["length"])
            if r_leg["p_mid"] is not None:
                ex_dir = f_leg["axis_dir"]
                # Vector from flattened leg midpoint toward round leg midpoint -> defines U-plane +ey
                v_fr = (
                    r_leg["p_mid"][0] - f_leg["p_mid"][0],
                    r_leg["p_mid"][1] - f_leg["p_mid"][1],
                    r_leg["p_mid"][2] - f_leg["p_mid"][2],
                )
                d_fe = _dot(v_fr, ex_dir)
                ey_raw = (
                    v_fr[0] - d_fe * ex_dir[0],
                    v_fr[1] - d_fe * ex_dir[1],
                    v_fr[2] - d_fe * ex_dir[2],
                )
                if _norm(ey_raw) >= 4.0:
                    ey_dir = _unit(ey_raw)
                    # Orient +ex from U-bend apex toward the open free tips of the parallel legs
                    leg_mid_avg = (
                        0.5 * (f_leg["p_mid"][0] + r_leg["p_mid"][0]),
                        0.5 * (f_leg["p_mid"][1] + r_leg["p_mid"][1]),
                        0.5 * (f_leg["p_mid"][2] + r_leg["p_mid"][2]),
                    )
                    # Check where non-leg (U-bend apex) points sit relative to leg_mid_avg along ex_dir
                    end_roles_s = spine_data.get("end_roles") or {}
                    de_pt = (end_roles_s.get("dead_end") or {}).get("point_3d")
                    da_pt = (end_roles_s.get("datum_end") or {}).get("point_3d")
                    if de_pt is not None and da_pt is not None:
                        tip_avg = (
                            0.5 * (float(de_pt[0]) + float(da_pt[0])),
                            0.5 * (float(de_pt[1]) + float(da_pt[1])),
                            0.5 * (float(de_pt[2]) + float(da_pt[2])),
                        )
                        v_mt = (
                            tip_avg[0] - leg_mid_avg[0],
                            tip_avg[1] - leg_mid_avg[1],
                            tip_avg[2] - leg_mid_avg[2],
                        )
                        if _dot(v_mt, ex_dir) < 0.0:
                            ex_dir = _neg(ex_dir)
                    ez_dir = _unit(_cross(ex_dir, ey_dir))
                    ex, ey, ez = _orthonormalize_frame(ex_dir, ey_dir, ez_dir)
                    origin = [float(aag.center[0]), float(aag.center[1]), float(aag.center[2])]
                    exts = [
                        round(_extent_along(pts, ex), 4),
                        round(_extent_along(pts, ey), 4),
                        round(_extent_along(pts, ez), 4),
                    ]
                    return {
                        "ex": [round(ex[0], 8), round(ex[1], 8), round(ex[2], 8)],
                        "ey": [round(ey[0], 8), round(ey[1], 8), round(ey[2], 8)],
                        "ez": [round(ez[0], 8), round(ez[1], 8), round(ez[2], 8)],
                        "origin": origin,
                        "orientation_kind": "HEATPIPE_ORTHO",
                        "extents": exts,
                        "rotational_axis": None,
                        "axial_aspect": None,
                        "snapped_to_world": bool(
                            _snap_tight_world(ex, 1.5)[1] and _snap_tight_world(ey, 1.5)[1] and _snap_tight_world(ez, 1.5)[1]
                        ),
                        "alignment_method_v5": "TUBE_SPINE_UBEND_POLARITY",
                        "longest_leg_axis_deg": 0.0,
                    }

    # 1. Dominant bend plane normal ez from weighted cross products of non-parallel straight legs
    cross_cands: list[tuple[Vec3, float]] = []
    for i in range(len(clean_segs)):
        di = clean_segs[i]["axis_dir"]
        li = clean_segs[i]["length"]
        for j in range(i + 1, len(clean_segs)):
            dj = clean_segs[j]["axis_dir"]
            lj = clean_segs[j]["length"]
            cr = _cross(di, dj)
            sin_t = _norm(cr)
            if sin_t >= 0.15:
                u_n = _canonical_positive((cr[0] / sin_t, cr[1] / sin_t, cr[2] / sin_t))
                cross_cands.append((u_n, ((li * lj) ** 2) * sin_t))

    ez: Vec3 | None = None
    if cross_cands:
        # Cluster plane normals within 12° and pick dominant cluster
        cos_12 = math.cos(math.radians(12.0))
        clusters: list[dict[str, Any]] = []
        for u_n, w in cross_cands:
            placed = False
            for cl in clusters:
                d = _dot(u_n, cl["axis"])
                if abs(d) >= cos_12:
                    sgn = 1.0 if d >= 0.0 else -1.0
                    cl["vec"] = (
                        cl["vec"][0] + sgn * u_n[0] * w,
                        cl["vec"][1] + sgn * u_n[1] * w,
                        cl["vec"][2] + sgn * u_n[2] * w,
                    )
                    cl["w"] += w
                    cl["axis"] = _canonical_positive(cl["vec"])
                    placed = True
                    break
            if not placed:
                clusters.append({"vec": (u_n[0] * w, u_n[1] * w, u_n[2] * w), "axis": u_n, "w": w})
        win_cl = max(clusters, key=lambda cl: cl["w"])
        ez = _canonical_positive(win_cl["axis"])
    else:
        # Try spine_polyline_3d PCA smallest axis or flattened face normal
        spine_pts_raw = spine_data.get("spine_polyline_3d") or []
        spine_pts = [
            (float(p[0]), float(p[1]), float(p[2]))
            for p in spine_pts_raw
            if isinstance(p, (list, tuple)) and len(p) >= 3
        ]
        if len(spine_pts) >= 3:
            pca_ax = _pca_principal_axes(spine_pts)
            ez = _canonical_positive(pca_ax[2])
        else:
            flat_n = next((s["n_flat"] for s in clean_segs if s["n_flat"] is not None), None)
            if flat_n is not None:
                ez = _canonical_positive(flat_n)
            else:
                ez = _canonical_positive(_pick_perpendicular_axis(clean_segs[0]["axis_dir"]))

    ez, _ = _snap_tight_world(ez, snap_deg=1.5)
    ez = _canonical_positive(ez)

    # 2. Project all straight legs into the XY plane perpendicular to ez and lock longest leg to 0°/90°
    best_leg_dir: Vec3 | None = None
    best_leg_proj_len = 0.0
    for s in clean_segs:
        d = s["axis_dir"]
        dz = _dot(d, ez)
        dp = (d[0] - dz * ez[0], d[1] - dz * ez[1], d[2] - dz * ez[2])
        n_dp = _norm(dp)
        if n_dp < 0.25:
            continue
        proj_len = s["length"] * n_dp
        if proj_len > best_leg_proj_len:
            best_leg_proj_len = proj_len
            best_leg_dir = _canonical_positive((dp[0] / n_dp, dp[1] / n_dp, dp[2] / n_dp))

    if best_leg_dir is None:
        return None

    u_leg = best_leg_dir
    u_perp = _unit(_cross(ez, u_leg))

    ext_leg = _extent_along(pts, u_leg)
    ext_perp = _extent_along(pts, u_perp)

    # Place larger overall span horizontally (ex) while locking u_leg strictly to 0° or 90°!
    if ext_leg >= 0.90 * ext_perp:
        ex_raw = u_leg
        ey_raw = u_perp
        longest_leg_angle_deg = 0.0
    else:
        # Longest straight leg is vertical (+ey), perpendicular span is horizontal (+ex)
        ey_raw = u_leg
        ex_raw = _unit(_cross(ey_raw, ez))
        longest_leg_angle_deg = 90.0

    ex_s, ex_snap = _snap_tight_world(ex_raw, snap_deg=1.5)
    if ex_snap and abs(_dot(ex_s, ez)) < 1e-4:
        ex_raw = ex_s
        ey_raw = _unit(_cross(ez, ex_raw))

    ex, ey, ez = _orthonormalize_frame(ex_raw, ey_raw, ez)
    origin = [float(aag.center[0]), float(aag.center[1]), float(aag.center[2])]
    exts = [
        round(_extent_along(pts, ex), 4),
        round(_extent_along(pts, ey), 4),
        round(_extent_along(pts, ez), 4),
    ]
    return {
        "ex": [round(ex[0], 8), round(ex[1], 8), round(ex[2], 8)],
        "ey": [round(ey[0], 8), round(ey[1], 8), round(ey[2], 8)],
        "ez": [round(ez[0], 8), round(ez[1], 8), round(ez[2], 8)],
        "origin": origin,
        "orientation_kind": "HEATPIPE_ORTHO",
        "extents": exts,
        "rotational_axis": None,
        "axial_aspect": None,
        "snapped_to_world": bool(
            _snap_tight_world(ex, 1.5)[1] and _snap_tight_world(ey, 1.5)[1] and _snap_tight_world(ez, 1.5)[1]
        ),
        "alignment_method_v5": "TUBE_SPINE_STRAIGHT_LEG",
        "longest_leg_axis_deg": longest_leg_angle_deg,
    }


def _select_dominant_datum_plane(
    aag: BRepAAG,
    part_family: str,
) -> tuple[Vec3, set[int] | None] | None:
    """Priority 3A: Select dominant functional flat datum face normal (and owning solid set).

    For multi-solid assemblies (e.g. NB_MODULE with a copper baseplate + 44-fin periodic stack),
    prefers the largest contiguous non-periodic planar baseplate face over periodic fin arrays!
    """
    planes = [
        f for f in aag.faces.values()
        if f.surface_type == "PLANE" and f.outward_normal is not None and float(f.area) >= 4.0
    ]
    if not planes:
        return None

    distinct_solids = {int(f.solid_index) for f in planes}
    periodic_solids = _detect_periodic_fin_solid_indices(aag)

    preferred_planes = planes
    preferred_solid_ids: set[int] | None = None
    if len(distinct_solids) >= 2 and periodic_solids:
        non_periodic = [f for f in planes if int(f.solid_index) not in periodic_solids]
        if non_periodic:
            max_np_area = max(float(f.area) for f in non_periodic)
            if max_np_area >= 120.0:
                preferred_planes = non_periodic
                # Identify the top non-periodic baseplate solid(s) carrying substantial datum faces
                top_np_solids = {
                    int(f.solid_index)
                    for f in non_periodic
                    if float(f.area) >= max(120.0, 0.35 * max_np_area)
                }
                preferred_solid_ids = top_np_solids

    # Cluster candidate faces by (undirected normal within 3.5°, plane_d within 0.25 mm)
    cos_3 = math.cos(math.radians(3.5))
    coplanar_clusters: list[dict[str, Any]] = []
    for f in sorted(preferred_planes, key=lambda x: -float(x.area)):
        un = _canonical_positive(f.outward_normal)
        d_val = _dot(f.center, un)
        area = float(f.area)
        placed = False
        for cl in coplanar_clusters:
            if abs(_dot(un, cl["normal"])) >= cos_3 and abs(d_val - cl["d"]) <= 0.25:
                cl["area_sum"] += area
                if area > cl["max_single"]:
                    cl["max_single"] = area
                cl["solids"].add(int(f.solid_index))
                placed = True
                break
        if not placed:
            coplanar_clusters.append({
                "normal": un,
                "d": d_val,
                "area_sum": area,
                "max_single": area,
                "solids": {int(f.solid_index)},
            })

    if not coplanar_clusters:
        return None

    # Rank by largest contiguous planar face area (slightly boosted by coplanar cluster total)
    winner = max(coplanar_clusters, key=lambda cl: (cl["max_single"] + 0.35 * cl["area_sum"], cl["max_single"]))
    ez, _ = _snap_tight_world(winner["normal"], snap_deg=1.5)
    ez = _canonical_positive(ez)
    if preferred_solid_ids is None and len(distinct_solids) >= 2:
        preferred_solid_ids = set(winner["solids"])
    return ez, preferred_solid_ids


def detect_keyhole_notch_direction(aag: BRepAAG) -> tuple[Vec3, Vec3, int] | None:
    """Universally detect keyhole / teardrop / slotted-hole notch direction from adjacent parallel
    concave cylinders (``small_center - large_center`` where ``dist < R_large + R_small + 1.5 mm``
    and ``R_small < 0.65 * R_large``).

    Returns ``(unit_notch_dir_3d, unit_hole_axis_3d, pair_count)`` or ``None``.
    """
    conc = [
        f for f in aag.faces.values()
        if f.surface_type == "CYLINDER"
        and f.is_concave is True
        and f.radius is not None
        and f.axis_dir is not None
        and float(f.radius) >= 0.3
    ]
    if len(conc) < 2:
        return None

    # Deduplicate repeated coaxial fin-stack hole instances into unique (axis, perp_center, radius) entries
    unique_holes: list[dict[str, Any]] = []
    for f in conc:
        ax = _canonical_positive(f.axis_dir)
        r = float(f.radius)
        c = (float(f.center[0]), float(f.center[1]), float(f.center[2]))
        c_ax = _dot(c, ax)
        c_perp = (c[0] - c_ax * ax[0], c[1] - c_ax * ax[1], c[2] - c_ax * ax[2])
        merged = False
        for h in unique_holes:
            if abs(_dot(ax, h["axis"])) >= 0.99 and abs(r - h["radius"]) <= max(0.08, 0.04 * r):
                dp = (c_perp[0] - h["c_perp"][0], c_perp[1] - h["c_perp"][1], c_perp[2] - h["c_perp"][2])
                if _norm(dp) <= 0.35:
                    merged = True
                    break
        if not merged:
            unique_holes.append({"axis": ax, "c_perp": c_perp, "radius": r})

    if len(unique_holes) < 2:
        return None

    # Pair each large hole with its closest adjacent small keyhole-notch cylinder
    notch_vecs: list[tuple[Vec3, Vec3]] = []
    for i in range(len(unique_holes)):
        hi = unique_holes[i]
        for j in range(len(unique_holes)):
            if i == j:
                continue
            hj = unique_holes[j]
            if hj["radius"] >= 0.65 * hi["radius"]:
                continue
            if abs(_dot(hi["axis"], hj["axis"])) < 0.985:
                continue
            diff = (
                hj["c_perp"][0] - hi["c_perp"][0],
                hj["c_perp"][1] - hi["c_perp"][1],
                hj["c_perp"][2] - hi["c_perp"][2],
            )
            dist = _norm(diff)
            if 0.25 < dist < (hi["radius"] + hj["radius"] + 1.5):
                notch_vecs.append(((diff[0] / dist, diff[1] / dist, diff[2] / dist), hi["axis"]))

    if not notch_vecs:
        return None

    sx = sum(v[0][0] for v in notch_vecs)
    sy = sum(v[0][1] for v in notch_vecs)
    sz = sum(v[0][2] for v in notch_vecs)
    res_n = math.sqrt(sx * sx + sy * sy + sz * sz)
    if res_n / len(notch_vecs) < 0.80 or res_n < 1e-6:
        return None
    u_notch = (sx / res_n, sy / res_n, sz / res_n)
    return u_notch, notch_vecs[0][1], len(notch_vecs)


def enforce_keyhole_upright_v5(
    aag: BRepAAG,
    frame: Mapping[str, Any],
    *,
    view_alignment_plan: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Enforce ``keyhole_notch_vec · (+ey) > 0`` so teardrop/keyhole notches always point ``+Y`` UP!

    - If keyholes point ``-Y`` upside down (``dot(u_notch, ey) < -0.5``): rotate 180° around ``ex``
      (``ey -> -ey, ez -> -ez``, preserving ``ex`` and right-handedness ``det == +1``!).
    - If keyholes point sideways ``±X`` in the XY front plane (``|dot(u_notch, ex)| > 0.85`` and
      ``|dot(u_notch, ez)| < 0.25``): rotate ±90° in-plane around ``ez`` so ``ey = +u_notch``.
    """
    out = dict(frame)
    kh = detect_keyhole_notch_direction(aag)
    if kh is None:
        return out

    u_notch, _h_ax, n_pairs = kh
    plan = view_alignment_plan if isinstance(view_alignment_plan, Mapping) else {}
    # Respect explicit negative reference polarity only if caller explicitly requested ref_asym_dy < 0
    if plan.get("ref_asym_dy") is not None and float(plan["ref_asym_dy"]) < -0.02:
        return out

    ex = _unit(frame["ex"])
    ey = _unit(frame["ey"])
    ez = _unit(frame["ez"])
    d_y = _dot(u_notch, ey)
    d_x = _dot(u_notch, ex)
    d_z = _dot(u_notch, ez)

    changed = False
    if d_y < -0.50:
        # Rotate 180° around ex -> flips ey & ez so keyholes point +Y UP in LEFT/RIGHT/FRONT!
        ey = _neg(ey)
        ez = _neg(ez)
        changed = True
    elif abs(d_x) > 0.85 and abs(d_z) < 0.25 and abs(d_y) < 0.35:
        # Rotate ±90° around ez so +ey aligns with +u_notch!
        ey = u_notch
        ex = _unit(_cross(ey, ez))
        changed = True

    if changed:
        ex_u, ey_u, ez_u = _orthonormalize_frame(ex, ey, ez)
        out["ex"] = [round(ex_u[0], 8), round(ex_u[1], 8), round(ex_u[2], 8)]
        out["ey"] = [round(ey_u[0], 8), round(ey_u[1], 8), round(ey_u[2], 8)]
        out["ez"] = [round(ez_u[0], 8), round(ez_u[1], 8), round(ez_u[2], 8)]
        out["keyhole_upright_enforced"] = True
        out["keyhole_pair_count"] = int(n_pairs)
    elif d_y > 0.50:
        out["keyhole_upright_enforced"] = True
        out["keyhole_pair_count"] = int(n_pairs)
    return out


def align_plan_frame_to_v5_ortho(
    shape: Any,
    aag: BRepAAG,
    plan_frame: Mapping[str, Any],
    classification: Mapping[str, Any] | None = None,
    *,
    tube_spine: Mapping[str, Any] | None = None,
    view_alignment_plan: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Eliminate oblique PCA roll (> 2.0°) carried by an incoming ``view_alignment_plan`` on
    non-rotational parts while preserving cardinal 90°/180° view choices and enforcing keyhole +Y upright."""
    cls = dict(classification or {})
    part_fam = str(cls.get("part_family") or "GENERAL").upper()
    ori_kind = str(plan_frame.get("orientation_kind") or "").upper()
    if (
        part_fam in _ROTATIONAL_FAMILIES
        or ori_kind in _ROTATIONAL_KINDS
        or bool(cls.get("is_rotationally_symmetric"))
    ):
        return dict(plan_frame)

    # Do not override a 24-orientation SO(3) multi-view cube frame (already strictly orthogonal 0.0°!)
    if isinstance(view_alignment_plan, Mapping) and bool(view_alignment_plan.get("cube_so3_solved")):
        return dict(plan_frame)

    # Do not override fine 1° polar roll explicitly refined on circular/bladed silhouettes
    ev = (view_alignment_plan or {}).get("evidence") if isinstance(view_alignment_plan, Mapping) else None
    if isinstance(ev, Mapping) and ev.get("fine_polar_roll") is not None:
        return enforce_keyhole_upright_v5(aag, plan_frame, view_alignment_plan=view_alignment_plan)

    v5_f = compute_orthogonal_frame_v5(
        shape, aag, cls, tube_spine=tube_spine, base_frame=plan_frame, view_alignment_plan=view_alignment_plan
    )
    err_plan = measure_frame_orthogonal_roll_error_deg(shape, aag, plan_frame, classification=cls, tube_spine=tube_spine)
    err_v5 = measure_frame_orthogonal_roll_error_deg(shape, aag, v5_f, classification=cls, tube_spine=tube_spine)

    out = dict(plan_frame)
    if err_plan > 2.0 and err_v5 <= 0.6:
        ez_p = _unit(plan_frame["ez"])
        ez_v = _unit(v5_f["ez"])
        if abs(_dot(ez_p, ez_v)) >= 0.90:
            # Same front face: snap (ex, ey) to closest 90° cardinal alignment of v5 orthogonal axes!
            sgn_z = 1.0 if _dot(ez_p, ez_v) >= 0.0 else -1.0
            ez_new = ez_v if sgn_z > 0.0 else _neg(ez_v)
            ex_p = _unit(plan_frame["ex"])
            v5_ex = _unit(v5_f["ex"])
            v5_ey = _unit(v5_f["ey"])
            cands = (v5_ex, _neg(v5_ex), v5_ey, _neg(v5_ey))
            ex_new = max(cands, key=lambda c: _dot(c, ex_p))
            ey_new = _unit(_cross(ez_new, ex_new))
            ex_u, ey_u, ez_u = _orthonormalize_frame(ex_new, ey_new, ez_new)
            out["ex"] = [round(ex_u[0], 8), round(ex_u[1], 8), round(ex_u[2], 8)]
            out["ey"] = [round(ey_u[0], 8), round(ey_u[1], 8), round(ey_u[2], 8)]
            out["ez"] = [round(ez_u[0], 8), round(ez_u[1], 8), round(ez_u[2], 8)]
            out["alignment_method_v5"] = "PLAN_DEROLLED_TO_V5_ORTHO"
        else:
            out = dict(v5_f)

    return enforce_keyhole_upright_v5(aag, out, view_alignment_plan=view_alignment_plan)


def compute_internal_asymmetry_centroid(
    aag: BRepAAG,
    frame: Mapping[str, Any],
    pts: Sequence[Vec3] | None = None,
) -> tuple[float, float, int]:
    """Compute normalized ``(dx_asym, dy_asym, feature_count)`` of asymmetric internal features
    (concave cylinders, keyhole notches, holes, and cutout faces) relative to the projected 2D
    bbox center in ``frame``.

    Values are normalized to ``[-0.5, +0.5]`` of projected width/height.
    """
    ex = _unit(frame["ex"])
    ey = _unit(frame["ey"])
    ez = _unit(frame["ez"])
    origin = frame.get("origin") or [float(aag.center[0]), float(aag.center[1]), float(aag.center[2])]

    def _proj_xy(p: Sequence[float]) -> tuple[float, float]:
        rx = float(p[0]) - float(origin[0])
        ry = float(p[1]) - float(origin[1])
        rz = float(p[2]) - float(origin[2])
        return (rx * ex[0] + ry * ex[1] + rz * ex[2], rx * ey[0] + ry * ey[1] + rz * ey[2])

    ref_pts = list(pts) if pts else []
    if not ref_pts:
        for f in aag.faces.values():
            ref_pts.append(f.bbox_min)
            ref_pts.append(f.bbox_max)
            ref_pts.append(f.center)
    if not ref_pts:
        return 0.0, 0.0, 0

    xy_all = [_proj_xy(p) for p in ref_pts]
    x0 = min(p[0] for p in xy_all)
    x1 = max(p[0] for p in xy_all)
    y0 = min(p[1] for p in xy_all)
    y1 = max(p[1] for p in xy_all)
    w = max(x1 - x0, 1e-3)
    h = max(y1 - y0, 1e-3)
    cx_bb = 0.5 * (x0 + x1)
    cy_bb = 0.5 * (y0 + y1)

    # Prefer through-plane concave cylinders (holes, keyhole notches, mounting bores)
    feat_xy: list[tuple[float, float, float]] = []
    for f in aag.faces.values():
        if f.surface_type == "CYLINDER" and f.is_concave is True and f.axis_dir is not None:
            if abs(_dot(_unit(f.axis_dir), ez)) >= 0.85:
                px, py = _proj_xy(f.center)
                wt = max(float(f.radius or 1.0), 0.5)
                feat_xy.append((px, py, wt))

    # Fallback: any concave cylindrical faces or small non-outer planar cutout faces
    if not feat_xy:
        for f in aag.faces.values():
            if f.surface_type == "CYLINDER" and f.is_concave is True:
                px, py = _proj_xy(f.center)
                feat_xy.append((px, py, max(float(f.radius or 1.0), 0.5)))

    if not feat_xy:
        return 0.0, 0.0, 0

    w_sum = sum(wt for _, _, wt in feat_xy)
    mx = sum(px * wt for px, _, wt in feat_xy) / max(w_sum, 1e-9)
    my = sum(py * wt for _, py, wt in feat_xy) / max(w_sum, 1e-9)
    return (mx - cx_bb) / w, (my - cy_bb) / h, len(feat_xy)


def resolve_180_asymmetry_polarity(
    aag: BRepAAG,
    frame: dict[str, Any],
    *,
    pts: Sequence[Vec3] | None = None,
    view_alignment_plan: Mapping[str, Any] | None = None,
    min_asym_threshold: float = 0.035,
) -> dict[str, Any]:
    """Score 0° vs 180° in-plane flip ``(-ex, -ey, +ez)`` using asymmetric internal feature
    centroids (keyhole notches, holes, mounting ears) relative to the projected bbox center.

    - If ``view_alignment_plan`` supplies reference asymmetric centroid ``ref_asym_dy`` /
      ``ref_asym_dx`` (or ``ref_feature_polarity_y``), match the reference polarity directly.
    - Otherwise in cold-start, if the part has clear vertical internal feature asymmetry
      (``|dy_asym| >= min_asym_threshold``), orient the feature/keyhole-rich side strictly
      toward ``+Y`` upright instead of ``-Y`` upside down!
    """
    dx_a, dy_a, n_feat = compute_internal_asymmetry_centroid(aag, frame, pts=pts)
    out = dict(frame)
    out["asymmetry_centroid_norm"] = [round(dx_a, 4), round(dy_a, 4)]
    out["asymmetry_feature_count"] = int(n_feat)
    out["flipped_180_in_plane"] = False

    if n_feat == 0:
        return out

    should_flip = False
    plan = view_alignment_plan if isinstance(view_alignment_plan, Mapping) else {}
    ref_dy = plan.get("ref_asym_dy")
    ref_dx = plan.get("ref_asym_dx")
    if ref_dy is not None or ref_dx is not None:
        rdy = float(ref_dy or 0.0)
        rdx = float(ref_dx or 0.0)
        score_0 = dx_a * rdx + dy_a * rdy
        score_180 = (-dx_a) * rdx + (-dy_a) * rdy
        if score_180 > score_0 + 1e-4:
            should_flip = True
    elif abs(dy_a) >= min_asym_threshold and dy_a < 0.0:
        # Cold-start upright convention: keyhole notches / cutouts point +Y upright!
        should_flip = True

    if should_flip:
        ex_f = _neg(frame["ex"])
        ey_f = _neg(frame["ey"])
        ez_f = tuple(float(v) for v in frame["ez"])
        ex_u, ey_u, ez_u = _orthonormalize_frame(ex_f, ey_f, ez_f)
        out["ex"] = [round(ex_u[0], 8), round(ex_u[1], 8), round(ex_u[2], 8)]
        out["ey"] = [round(ey_u[0], 8), round(ey_u[1], 8), round(ey_u[2], 8)]
        out["ez"] = [round(ez_u[0], 8), round(ez_u[1], 8), round(ez_u[2], 8)]
        out["asymmetry_centroid_norm"] = [round(-dx_a, 4), round(-dy_a, 4)]
        out["flipped_180_in_plane"] = True
    return out


def enumerate_24_so3_frames(base_frame: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Enumerate all 24 chiral right-handed orthogonal axis permutations in SO(3)
    built strictly from ``base_frame``'s orthonormal triad ``(u0, u1, u2)`` (0.000° roll error)."""
    u0 = _unit(base_frame["ex"])
    u1 = _unit(base_frame["ey"])
    u2 = _unit(base_frame["ez"])
    signed_axes: list[tuple[str, Vec3]] = [
        ("+u0", u0),
        ("-u0", _neg(u0)),
        ("+u1", u1),
        ("-u1", _neg(u1)),
        ("+u2", u2),
        ("-u2", _neg(u2)),
    ]
    out: list[dict[str, Any]] = []
    for z_tag, ez in signed_axes:
        for x_tag, ex in signed_axes:
            if abs(_dot(ex, ez)) > 0.1:
                continue
            # Right-handed triad: ex x ey = ez  =>  ey = ez x ex
            ey = _unit(_cross(ez, ex))
            ex_u, ey_u, ez_u = _orthonormalize_frame(ex, ey, ez)
            cand = dict(base_frame)
            cand["ex"] = [round(ex_u[0], 8), round(ex_u[1], 8), round(ex_u[2], 8)]
            cand["ey"] = [round(ey_u[0], 8), round(ey_u[1], 8), round(ey_u[2], 8)]
            cand["ez"] = [round(ez_u[0], 8), round(ez_u[1], 8), round(ez_u[2], 8)]
            cand["so3_tag"] = f"ez={z_tag},ex={x_tag}"
            out.append(cand)
    return out


def _enforce_blind_deep_frame_z_polarity(
    aag: BRepAAG,
    frame: Mapping[str, Any],
    pts: Sequence[Vec3],
) -> dict[str, Any]:
    """Intrinsic 3D +Z/-Z polarity law for zero-shot blind deep frames / housings (no GT reference).

    Per ISO/ASME mechanical drafting convention, the primary FRONT view (``+ez``) always faces
    the feature-rich / stepped-cavity / protruding-wall side, while a single large flat featureless
    mounting backplate sits on the BACK (``-ez``) side. When the dominant flat mounting baseplate
    blocks ``+ez`` (``z_span >= 8.0 mm``, ``zbias >= +0.22``, and ``area_at_zmax >= 2.0 * area_at_zmin``)
    while deep walls/bosses protrude toward ``-ez``, rotate 180° around ``ey`` so the feature-rich
    side faces ``+ez`` (FRONT) and protrudes toward FRONT in TOP/RIGHT third-angle views.

    Thin embossed sheets (``z_span < 8.0 mm``) and symmetric flat blocks (``|zbias| < 0.22``)
    are left untouched.
    """
    out = dict(frame)
    if not pts:
        return out
    ex = _unit(frame["ex"])
    ey = _unit(frame["ey"])
    ez = _unit(frame["ez"])
    cx, cy, cz = float(aag.center[0]), float(aag.center[1]), float(aag.center[2])

    zs = [(p[0] - cx) * ez[0] + (p[1] - cy) * ez[1] + (p[2] - cz) * ez[2] for p in pts]
    zmin, zmax = min(zs), max(zs)
    zspan = zmax - zmin
    if zspan < 8.0:
        return out
    zmid = 0.5 * (zmin + zmax)
    # Use area-weighted B-Rep face centroid along ez (invariant to tessellation / vertex density!)
    sum_az = 0.0
    sum_a = 0.0
    z_band = max(0.5, 0.10 * zspan)
    area_at_zmax = 0.0
    area_at_zmin = 0.0
    for f in aag.faces.values():
        area = float(f.area)
        if area <= 1e-6:
            continue
        z_f = (float(f.center[0]) - cx) * ez[0] + (float(f.center[1]) - cy) * ez[1] + (float(f.center[2]) - cz) * ez[2]
        sum_az += area * z_f
        sum_a += area
        if f.surface_type == "PLANE" and f.outward_normal is not None:
            d_n = _dot(f.outward_normal, ez)
            if d_n > 0.95 and abs(z_f - zmax) <= z_band:
                area_at_zmax += area
            elif d_n < -0.95 and abs(z_f - zmin) <= z_band:
                area_at_zmin += area

    zmean = (sum_az / sum_a) if sum_a > 1e-6 else (sum(zs) / len(zs))
    zbias = (zmean - zmid) / zspan
    if abs(zbias) < 0.22:
        return out

    # If the dominant flat mounting baseplate sits at zmax (blocking +ez FRONT) while tall walls /
    # cavities protrude toward zmin (-ez) -> rotate 180° around ey so feature-rich side faces +ez!
    if zbias >= 0.22 and area_at_zmax >= 2.0 * max(area_at_zmin, 1.0):
        ex_u, ey_u, ez_u = _orthonormalize_frame(_neg(ex), ey, _neg(ez))
        out["ex"] = [round(ex_u[0], 8), round(ex_u[1], 8), round(ex_u[2], 8)]
        out["ey"] = [round(ey_u[0], 8), round(ey_u[1], 8), round(ey_u[2], 8)]
        out["ez"] = [round(ez_u[0], 8), round(ez_u[1], 8), round(ez_u[2], 8)]
        out["blind_deep_frame_z_flipped"] = True
        out["blind_z_bias"] = round(zbias, 4)
    return out


def compute_orthogonal_frame_v5(
    shape: Any,
    aag: BRepAAG,
    classification: Mapping[str, Any] | None = None,
    *,
    tube_spine: Mapping[str, Any] | None = None,
    base_frame: Mapping[str, Any] | None = None,
    view_alignment_plan: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Universal V5 orthogonal frame alignment entry point.

    Preserves rotational parts verbatim (Priority 1), locks bent heatpipes to their bend plane
    and longest straight leg (Priority 2), and locks non-rotational plates/modules/housings/fins
    to their dominant functional flat datum face + boundary edges + 180° asymmetry polarity
    (Priority 3).
    """
    cls = dict(classification or {})
    part_fam = str(cls.get("part_family") or "GENERAL").upper()
    is_rot_cls = bool(cls.get("is_rotationally_symmetric"))

    raw_base = (
        dict(base_frame)
        if isinstance(base_frame, Mapping) and all(k in base_frame for k in ("ex", "ey", "ez"))
        else compute_canonical_frame(shape, aag, cls)
    )
    base_kind = str(raw_base.get("orientation_kind") or "").upper()

    # Priority 1: Rotational parts (ZERO regressions on BLADE_ASSY-1AC085000H, shafts, casings!)
    if part_fam in _ROTATIONAL_FAMILIES or base_kind in _ROTATIONAL_KINDS or is_rot_cls:
        out = dict(raw_base)
        out["alignment_method_v5"] = "ROTATIONAL_PRESERVED"
        return out

    pts = _sample_shape_points_3d(shape, aag)

    # Priority 2: Bent tubes / heatpipes -> bend plane normal + longest straight leg at 0°/90°
    if part_fam in _TUBE_FAMILIES or (isinstance(tube_spine, Mapping) and bool(tube_spine.get("segments"))):
        hp_frame = _compute_heatpipe_orthogonal_frame(shape, aag, tube_spine, pts)
        if hp_frame is not None:
            return hp_frame

    # Priority 3: Dominant functional flat datum face + boundary edge orthogonal lock + 180° check
    dom = _select_dominant_datum_plane(aag, part_fam)
    if dom is None:
        out = dict(raw_base)
        out["alignment_method_v5"] = "CANONICAL_FALLBACK"
        return out

    ez, pref_solids = dom
    edges_2d = _extract_straight_boundary_edges_for_normal(
        shape, ez, preferred_solid_indices=pref_solids
    )
    dom_edge = _dominant_mod90_direction(edges_2d, ez)

    if dom_edge is not None:
        u0, peak_ratio = dom_edge
        u1 = _unit(_cross(ez, u0))
        ext0 = _extent_along(pts, u0)
        ext1 = _extent_along(pts, u1)
        if abs(ext0 - ext1) / max(ext0, ext1, 1e-6) <= 0.03:
            # Near-square: prefer axis closest to world +X
            if abs(_dot(u1, (1.0, 0.0, 0.0))) > abs(_dot(u0, (1.0, 0.0, 0.0))):
                ex_raw, ey_raw = _canonical_positive(u1), _unit(_cross(ez, _canonical_positive(u1)))
            else:
                ex_raw, ey_raw = _canonical_positive(u0), _unit(_cross(ez, _canonical_positive(u0)))
        elif ext0 >= ext1:
            ex_raw = _canonical_positive(u0)
            ey_raw = _unit(_cross(ez, ex_raw))
        else:
            ex_raw = _canonical_positive(u1)
            ey_raw = _unit(_cross(ez, ex_raw))

        ex_s, ex_snapped = _snap_tight_world(ex_raw, snap_deg=1.5)
        if ex_snapped and abs(_dot(ex_s, ez)) < 1e-4:
            ex_raw = _canonical_positive(ex_s)
            ey_raw = _unit(_cross(ez, ex_raw))

        ex, ey, ez = _orthonormalize_frame(ex_raw, ey_raw, ez)
        method_tag = "DOMINANT_DATUM_FACE_EDGES"
        edge_conc = round(peak_ratio, 4)
    else:
        # Fallback within datum plane if datum face has no straight boundary edges (e.g. pure oval plate)
        ex_raw = _pick_perpendicular_axis(ez, prefer_order=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)))
        ey_raw = _unit(_cross(ez, ex_raw))
        ex, ey, ez = _orthonormalize_frame(ex_raw, ey_raw, ez)
        method_tag = "DOMINANT_DATUM_FACE_ONLY"
        edge_conc = 0.0

    origin = [float(aag.center[0]), float(aag.center[1]), float(aag.center[2])]
    exts = [
        round(_extent_along(pts, ex), 4),
        round(_extent_along(pts, ey), 4),
        round(_extent_along(pts, ez), 4),
    ]
    min_ext = min(exts)
    mid_ext = sorted(exts)[1]
    ori_kind = "FLAT_SHEET_OR_HOUSING" if (min_ext / max(mid_ext, 1e-6) <= 0.70) else "PRISMATIC"

    # Horizontal Long-Axis Rule (plates, coldplates, blocks, brackets): ensure longest in-plane
    # axis lies horizontally along X on A3 landscape paper whenever aspect >= 1.15 (unless keyhole
    # orientation constrains vertical Y).
    has_keyhole = detect_keyhole_notch_direction(aag) is not None
    if (not has_keyhole) and part_fam != "FIN_STACK":
        ext_x = _extent_along(pts, ex)
        ext_y = _extent_along(pts, ey)
        if ext_x > 1e-6 and (ext_y / ext_x) >= 1.15:
            ex_rot = ey
            ey_rot = _neg(ex)
            ex, ey, ez = _orthonormalize_frame(ex_rot, ey_rot, ez)
            exts = [
                round(_extent_along(pts, ex), 4),
                round(_extent_along(pts, ey), 4),
                round(_extent_along(pts, ez), 4),
            ]

    frame_out: dict[str, Any] = {
        "ex": [round(ex[0], 8), round(ex[1], 8), round(ex[2], 8)],
        "ey": [round(ey[0], 8), round(ey[1], 8), round(ey[2], 8)],
        "ez": [round(ez[0], 8), round(ez[1], 8), round(ez[2], 8)],
        "origin": origin,
        "orientation_kind": ori_kind,
        "extents": exts,
        "rotational_axis": None,
        "axial_aspect": None,
        "snapped_to_world": bool(
            _snap_tight_world(ex, 1.5)[1] and _snap_tight_world(ey, 1.5)[1] and _snap_tight_world(ez, 1.5)[1]
        ),
        "alignment_method_v5": method_tag,
        "datum_edge_concentration": edge_conc,
    }

    # Apply keyhole/teardrop +Y upright rule FIRST, then 180° in-plane asymmetry polarity check
    frame_out = enforce_keyhole_upright_v5(aag, frame_out, view_alignment_plan=view_alignment_plan)
    if frame_out.get("keyhole_upright_enforced"):
        dx_a, dy_a, n_feat = compute_internal_asymmetry_centroid(aag, frame_out, pts=pts)
        frame_out["asymmetry_centroid_norm"] = [round(dx_a, 4), round(dy_a, 4)]
        frame_out["asymmetry_feature_count"] = int(n_feat)
        frame_out.setdefault("flipped_180_in_plane", False)
    elif part_fam in (
        "FIN_STACK", "COLDPLATE_PLATE", "PLATE_HOUSING_BRACKET", "HOUSING_BLOWER", "COVER_SHELL", "BRACKET", "ASSEMBLY_MODULE"
    ):
        frame_out = resolve_180_asymmetry_polarity(
            aag,
            frame_out,
            pts=pts,
            view_alignment_plan=view_alignment_plan,
        )

    # Zero-shot blind deep-frame +Z/-Z polarity rule (ONLY when no GT view_alignment_plan is supplied)
    if view_alignment_plan is None and part_fam in (
        "PLATE_HOUSING_BRACKET", "HOUSING_BLOWER", "COVER_SHELL", "BRACKET", "COLDPLATE_PLATE"
    ):
        frame_out = _enforce_blind_deep_frame_z_polarity(aag, frame_out, pts)

    return frame_out


def measure_frame_orthogonal_roll_error_deg(
    shape: Any,
    aag: BRepAAG,
    frame: Mapping[str, Any],
    *,
    classification: Mapping[str, Any] | None = None,
    tube_spine: Mapping[str, Any] | None = None,
) -> float:
    """Measure residual roll error in degrees ``[0, 45]`` between the part's dominant straight
    leg (for bent tubes) or dominant datum-face boundary edges and the frame's ``(ex, ey)`` axes."""
    ex = _unit(frame["ex"])
    ey = _unit(frame["ey"])
    ez = _unit(frame["ez"])
    part_fam = str((classification or {}).get("part_family") or "").upper()

    if part_fam in _TUBE_FAMILIES or (isinstance(tube_spine, Mapping) and bool(tube_spine.get("segments"))):
        segs = list((tube_spine or {}).get("segments") or [])
        if not segs:
            try:
                from .tube_spine_extractor import extract_tube_spine

                segs = list(extract_tube_spine(aag).get("segments") or [])
            except Exception:
                segs = []
        if segs:
            best = max(segs, key=lambda s: float(s.get("length") or 0.0))
            u = _safe_unit(best.get("axis_dir") or ())
            if u is not None:
                px = _dot(u, ex)
                py = _dot(u, ey)
                if math.hypot(px, py) > 1e-4:
                    ang = abs(math.degrees(math.atan2(py, px))) % 90.0
                    return round(min(ang, 90.0 - ang), 3)

    dom = _select_dominant_datum_plane(aag, part_fam)
    pref_solids = dom[1] if dom is not None else None
    edges_2d = _extract_straight_boundary_edges_for_normal(shape, ez, preferred_solid_indices=pref_solids)
    dom_edge = _dominant_mod90_direction(edges_2d, ez)
    if dom_edge is None:
        return 0.0
    u_dom, _ = dom_edge
    px = _dot(u_dom, ex)
    py = _dot(u_dom, ey)
    if math.hypot(px, py) <= 1e-6:
        return 0.0
    ang = abs(math.degrees(math.atan2(py, px))) % 90.0
    return round(min(ang, 90.0 - ang), 3)
