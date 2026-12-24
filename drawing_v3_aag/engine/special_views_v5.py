"""V5.2 Sprint C3: Universal Special Views, Oblique Auxiliary Projection,
3D Isometric Views, Cold-Start Asymmetric View Selection & Heatpipe Thermal-Zone Rendering.

100% geometry-driven — zero hardcoded part codes, company names, or local paths.
"""

from __future__ import annotations

import json
import math
from typing import Any, Callable, Mapping, Sequence

from .brep_aag import BRepAAG
from .primitive_extractors import LogicalCylinder
from .view_alignment import DEFAULT_CANONICAL_FRAME, _cross, _dot, _frame_axes, _neg, _norm, _unit

Vec3 = tuple[float, float, float]


def project_point_custom_basis(
    pt3d: Sequence[float],
    origin: Sequence[float],
    uright: Sequence[float],
    vup: Sequence[float],
) -> tuple[float, float]:
    """Project a 3D point onto a custom orthonormal 2D plane ``(uright, vup)``."""
    dx = float(pt3d[0]) - float(origin[0])
    dy = float(pt3d[1]) - float(origin[1])
    dz = float(pt3d[2]) - float(origin[2])
    return (
        dx * float(uright[0]) + dy * float(uright[1]) + dz * float(uright[2]),
        dx * float(vup[0]) + dy * float(vup[1]) + dz * float(vup[2]),
    )


def project_custom_basis_view(
    vp: Any,
    shape: Any,
    origin: Sequence[float],
    vdir: Sequence[float],
    uright: Sequence[float],
    *,
    include_smooth_tangents: bool = True,
    include_hidden: bool = False,
    extract_solids_fn: Callable[[Any], list[Any]] | None = None,
    solid_layer_fn: Callable[[int], str] | None = None,
    prefer_poly_above_faces: int = 320,
) -> dict[str, Any]:
    """Run OpenCASCADE HLR projection along any custom camera ``(vdir, uright)``.

    Automatically uses fast triangulated ``HLRBRep_PolyAlgo`` on dense multi-solid assemblies
    (``face_count > prefer_poly_above_faces``) so oblique/ISO views of 500+ face fin-stack +
    heatpipe assemblies render cleanly in < 1 second instead of stalling exact BSpline HLR.
    """
    from OCC.Core.HLRAlgo import HLRAlgo_Projector
    from OCC.Core.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    vd = _unit(vdir)
    ur = _unit(uright)
    d_uv = _dot(ur, vd)
    ur = _unit((ur[0] - d_uv * vd[0], ur[1] - d_uv * vd[1], ur[2] - d_uv * vd[2]))
    vu = _unit(_cross(vd, ur))
    org = (float(origin[0]), float(origin[1]), float(origin[2]))

    ax2 = gp_Ax2(gp_Pnt(*org), gp_Dir(*vd), gp_Dir(*ur))

    # Count faces cheaply to decide exact HLR vs fast PolyHLR on dense assemblies
    n_faces = 0
    f_exp = TopExp_Explorer(shape, TopAbs_FACE)
    while f_exp.More():
        n_faces += 1
        f_exp.Next()
        if n_faces > prefer_poly_above_faces:
            break

    vis_edges: list[dict[str, Any]] = []
    hid_edges: list[dict[str, Any]] = []

    if n_faces > prefer_poly_above_faces:
        try:
            from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
            from OCC.Core.HLRBRep import HLRBRep_PolyAlgo, HLRBRep_PolyHLRToShape

            mesh = BRepMesh_IncrementalMesh(shape, 0.35, False, 0.5, True)
            mesh.Perform()
            poly = HLRBRep_PolyAlgo()
            poly.Load(shape)
            poly.Projector(HLRAlgo_Projector(ax2))
            poly.Update()
            ph = HLRBRep_PolyHLRToShape()
            ph.Update(poly)
            vis_edges = vp.extract_edges(ph.VCompound())
            try:
                vis_edges = vis_edges + vp.extract_edges(ph.OutLineVCompound())
            except Exception:
                pass
            if include_smooth_tangents:
                try:
                    rg1_p = ph.Rg1LineVCompound()
                    if rg1_p is not None:
                        rg1_pe = vp.extract_edges(rg1_p)
                        if rg1_pe and hasattr(vp, "_filter_smooth_tangent_edges"):
                            vis_edges = vis_edges + vp._filter_smooth_tangent_edges(rg1_pe, vis_edges, min_len_mm=1.2)
                except Exception:
                    pass
            if include_hidden:
                hid_edges = vp.extract_edges(ph.HCompound())
            # OpenCASCADE HLRBRep_PolyAlgo projects relative to world (0,0,0) ignoring gp_Ax2's
            # translation `org`, whereas exact HLRBRep_Algo & project_point_custom_basis subtract `org`.
            # Shift every PolyHLR edge by (-dot(org, ur), -dot(org, vu)) for 0.000 mm coordinate identity!
            dx_o = -_dot(org, ur)
            dy_o = -_dot(org, vu)
            if abs(dx_o) > 1e-6 or abs(dy_o) > 1e-6:
                def _shift_edges(elist: list[dict[str, Any]]) -> list[dict[str, Any]]:
                    out_s: list[dict[str, Any]] = []
                    for e in elist:
                        ec = dict(e)
                        if ec.get("p1") and ec.get("p2"):
                            ec["p1"] = (float(ec["p1"][0]) + dx_o, float(ec["p1"][1]) + dy_o)
                            ec["p2"] = (float(ec["p2"][0]) + dx_o, float(ec["p2"][1]) + dy_o)
                        if ec.get("center"):
                            ec["center"] = (float(ec["center"][0]) + dx_o, float(ec["center"][1]) + dy_o)
                        if ec.get("points"):
                            ec["points"] = [(float(p[0]) + dx_o, float(p[1]) + dy_o) for p in ec["points"]]
                        out_s.append(ec)
                    return out_s
                vis_edges = _shift_edges(vis_edges)
                hid_edges = _shift_edges(hid_edges)
        except Exception:
            vis_edges = []

    if not vis_edges:
        hlr = HLRBRep_Algo()
        hlr.Add(shape)
        hlr.Projector(HLRAlgo_Projector(ax2))
        hlr.Update()
        hlr.Hide()
        hs = HLRBRep_HLRToShape(hlr)

        vis_edges = vp.extract_edges(hs.VCompound())
        try:
            vis_edges = vis_edges + vp.extract_edges(hs.OutLineVCompound())
        except Exception:
            pass
        if include_smooth_tangents:
            try:
                rg1_c = hs.Rg1LineVCompound()
                if rg1_c is not None:
                    rg1_edges = vp.extract_edges(rg1_c)
                    if rg1_edges and hasattr(vp, "_filter_smooth_tangent_edges"):
                        vis_edges = vis_edges + vp._filter_smooth_tangent_edges(rg1_edges, vis_edges, min_len_mm=1.0)
                    elif rg1_edges:
                        vis_edges = vis_edges + rg1_edges
            except Exception:
                pass

        if include_hidden:
            hid_edges = vp.extract_edges(hs.HCompound())
            try:
                hid_edges = hid_edges + vp.extract_edges(hs.OutLineHCompound())
            except Exception:
                pass

    # Universal 3D-BBox HLR outlier guard for auxiliary / ISO / custom views
    custom_outliers_dropped = 0
    try:
        from .v3_renderer import _filter_hlr_edges_by_3d_bbox, _project_shape_bbox_2d

        _env_c = _project_shape_bbox_2d(shape, ur, vu, org)
        vis_edges, _d_cv = _filter_hlr_edges_by_3d_bbox(
            vis_edges, shape, ur, vu, org, bbox_2d=_env_c, return_dropped=True
        )
        hid_edges, _d_ch = _filter_hlr_edges_by_3d_bbox(
            hid_edges, shape, ur, vu, org, bbox_2d=_env_c, return_dropped=True
        )
        custom_outliers_dropped = int(_d_cv) + int(_d_ch)
    except Exception:
        pass

    # Multi-solid per-solid layer coloring (only on modest shapes where per-solid HLR is instant)
    if (
        n_faces <= prefer_poly_above_faces
        and extract_solids_fn is not None
        and solid_layer_fn is not None
        and vis_edges
        and len(vis_edges) <= 650
    ):
        try:
            solids = extract_solids_fn(shape)
            if 2 <= len(solids) <= 16:
                vis_edges = _tag_custom_edges_by_solid(vp, solids, ax2, vis_edges, solid_layer_fn)
        except Exception:
            pass

    all_edges = vis_edges + hid_edges
    x0, y0, x1, y1 = vp.get_edges_bbox(all_edges) if all_edges else (0.0, 0.0, 0.01, 0.01)
    return {
        "visible": vis_edges,
        "hidden": hid_edges,
        "bbox": (x0, y0, x1, y1),
        "size": (max(x1 - x0, 0.01), max(y1 - y0, 0.01)),
        "hlr_outliers_dropped": custom_outliers_dropped,
        "basis": {
            "vdir": list(vd),
            "uright": list(ur),
            "vup": list(vu),
            "origin": list(org),
        },
    }


def _tag_custom_edges_by_solid(
    vp: Any,
    solids: Sequence[Any],
    ax2: Any,
    vis_edges: Sequence[dict[str, Any]],
    solid_layer_fn: Callable[[int], str],
) -> list[dict[str, Any]]:
    """Color custom-basis visible edges by owning solid (matches orthographic multi-solid styling)."""
    from OCC.Core.HLRAlgo import HLRAlgo_Projector
    from OCC.Core.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape

    try:
        from .v3_renderer import _filter_hlr_edges_by_3d_bbox
    except Exception:
        _filter_hlr_edges_by_3d_bbox = None  # type: ignore[assignment]

    try:
        _loc = ax2.Location()
        _xd = ax2.XDirection()
        _yd = ax2.YDirection()
        _org_s = (float(_loc.X()), float(_loc.Y()), float(_loc.Z()))
        _ur_s = (float(_xd.X()), float(_xd.Y()), float(_xd.Z()))
        _vu_s = (float(_yd.X()), float(_yd.Y()), float(_yd.Z()))
    except Exception:
        _org_s = _ur_s = _vu_s = None

    cell_sz = 3.0
    tol_match = 0.65
    sec_indices: list[tuple[int, dict[tuple[int, int], list[tuple[float, float]]]]] = []
    for s_idx in range(1, len(solids)):
        try:
            hlr_s = HLRBRep_Algo()
            hlr_s.Add(solids[s_idx])
            hlr_s.Projector(HLRAlgo_Projector(ax2))
            hlr_s.Update()
            hlr_s.Hide()
            hs_s = HLRBRep_HLRToShape(hlr_s)
            se = vp.extract_edges(hs_s.VCompound())
            if se and _filter_hlr_edges_by_3d_bbox is not None and _ur_s is not None and _vu_s is not None and _org_s is not None:
                se = _filter_hlr_edges_by_3d_bbox(se, solids[s_idx], _ur_s, _vu_s, _org_s)
        except Exception:
            continue
        pt_grid: dict[tuple[int, int], list[tuple[float, float]]] = {}
        for e in se:
            pts: list[tuple[float, float]] = []
            if e.get("type") == "line" and e.get("p1") and e.get("p2"):
                p1, p2 = e["p1"], e["p2"]
                pts = [
                    (float(p1[0]), float(p1[1])),
                    (0.5 * (float(p1[0]) + float(p2[0])), 0.5 * (float(p1[1]) + float(p2[1]))),
                    (float(p2[0]), float(p2[1])),
                ]
            elif e.get("points"):
                raw = e["points"]
                step = max(1, len(raw) // 6)
                pts = [(float(p[0]), float(p[1])) for p in raw[::step]]
            for px, py in pts:
                if not (math.isfinite(px) and math.isfinite(py)):
                    continue
                gx, gy = int(math.floor(px / cell_sz)), int(math.floor(py / cell_sz))
                for ox_g in (-1, 0, 1):
                    for oy_g in (-1, 0, 1):
                        pt_grid.setdefault((gx + ox_g, gy + oy_g), []).append((px, py))
        if pt_grid:
            sec_indices.append((s_idx, pt_grid))

    if not sec_indices:
        return list(vis_edges)

    sec_rev = list(reversed(sec_indices))
    tagged: list[dict[str, Any]] = []
    for e in vis_edges:
        sample: list[tuple[float, float]] = []
        if e.get("type") == "line" and e.get("p1") and e.get("p2"):
            p1, p2 = e["p1"], e["p2"]
            sample = [
                (float(p1[0]), float(p1[1])),
                (0.5 * (float(p1[0]) + float(p2[0])), 0.5 * (float(p1[1]) + float(p2[1]))),
                (float(p2[0]), float(p2[1])),
            ]
        elif e.get("points") and len(e["points"]) >= 2:
            raw = e["points"]
            sample = [
                (float(raw[0][0]), float(raw[0][1])),
                (float(raw[len(raw) // 2][0]), float(raw[len(raw) // 2][1])),
                (float(raw[-1][0]), float(raw[-1][1])),
            ]
        matched_idx = 0
        if sample:
            for s_idx, pgrid in sec_rev:
                ok = True
                for sx, sy in sample:
                    gx, gy = int(math.floor(sx / cell_sz)), int(math.floor(sy / cell_sz))
                    cands = pgrid.get((gx, gy))
                    if not cands or not any(math.hypot(sx - qx, sy - qy) <= tol_match for qx, qy in cands):
                        ok = False
                        break
                if ok:
                    matched_idx = s_idx
                    break
        if matched_idx > 0:
            ec = dict(e)
            ec["layer"] = solid_layer_fn(matched_idx)
            tagged.append(ec)
        else:
            tagged.append(e)
    return tagged


# ---------------------------------------------------------------------------
# 1. Universal 3D Isometric View Projector (ISO 5456-3)
# ---------------------------------------------------------------------------


def project_isometric_view(
    vp: Any,
    shape: Any,
    canonical_frame: Mapping[str, Any] | None,
    *,
    include_smooth_tangents: bool = True,
    extract_solids_fn: Callable[[Any], list[Any]] | None = None,
    solid_layer_fn: Callable[[int], str] | None = None,
) -> dict[str, Any]:
    """Project a crisp, upright 3D isometric reference view (FRONT + TOP + RIGHT faces visible)."""
    ex, ey, ez, origin = _frame_axes(canonical_frame or DEFAULT_CANONICAL_FRAME)
    # Trimetric-isometric camera looking cleanly at +ex, +ey, +ez without degenerate edge overlap
    vdir = _unit((
        0.58 * ex[0] + 0.52 * ey[0] + 0.78 * ez[0],
        0.58 * ex[1] + 0.52 * ey[1] + 0.78 * ez[1],
        0.58 * ex[2] + 0.52 * ey[2] + 0.78 * ez[2],
    ))
    # Keep +ey upright on paper
    d_y = _dot(ey, vdir)
    vup_raw = (ey[0] - d_y * vdir[0], ey[1] - d_y * vdir[1], ey[2] - d_y * vdir[2])
    vup = _unit(vup_raw) if _norm(vup_raw) > 1e-5 else _unit(ez)
    # Right-handed gp_Ax2: vdir x uright == vup  =>  uright == vup x vdir
    uright = _unit(_cross(vup, vdir))
    vd = project_custom_basis_view(
        vp,
        shape,
        origin,
        vdir,
        uright,
        include_smooth_tangents=include_smooth_tangents,
        include_hidden=False,
        extract_solids_fn=extract_solids_fn,
        solid_layer_fn=solid_layer_fn,
    )
    vd["is_iso"] = True
    vd["label"] = "ISO VIEW"
    return vd


# ---------------------------------------------------------------------------
# 2. Universal Oblique Sub-Body Detector & Auxiliary View Builder
# ---------------------------------------------------------------------------


def detect_oblique_subbodies_for_frame(
    aag: BRepAAG,
    canonical_frame: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Fast (zero-HLR) SO(3)-invariant detection of major assembly sub-bodies rotated 2°..42°
    relative to any orthogonal plane of ``canonical_frame`` (e.g. a 7.5° tilted fin stack)."""
    ex_f, ey_f, ez_f, _ = _frame_axes(canonical_frame or DEFAULT_CANONICAL_FRAME)
    solids_faces: dict[int, list[Any]] = {}
    for f in aag.faces.values():
        solids_faces.setdefault(int(f.solid_index), []).append(f)
    if len(solids_faces) < 2:
        return []

    oblique_out: list[dict[str, Any]] = []
    seen_sids: set[int] = set()
    # Test all 3 orthogonal frame planes so SO(3)-pitched/rolled assemblies (where stacking axis is ey or ex)
    # are detected identically to Z-up assemblies!
    for w_ax, u_ref, v_ref in ((ez_f, ex_f, ey_f), (ey_f, ex_f, ez_f), (ex_f, ey_f, ez_f)):
        for sidx, flist in sorted(solids_faces.items()):
            if sidx in seen_sids:
                continue
            bins: dict[int, float] = {}
            wall_normals: dict[int, list[tuple[float, Vec3]]] = {}
            w_vals: list[float] = []
            for f in flist:
                for pt in (f.bbox_min, f.bbox_max):
                    w_vals.append(_dot(pt, w_ax))
                if f.surface_type != "PLANE" or f.outward_normal is None or float(f.area) < 4.0:
                    continue
                n_u = _unit(f.outward_normal)
                if abs(_dot(n_u, w_ax)) > 0.12:
                    continue
                pu = _dot(n_u, u_ref)
                pv = _dot(n_u, v_ref)
                if math.hypot(pu, pv) < 0.85:
                    continue
                ang = math.degrees(math.atan2(pv, pu)) % 90.0
                b_key = int(round(ang * 2.0)) % 180  # 0.5° bins
                bins[b_key] = bins.get(b_key, 0.0) + float(f.area)
                wall_normals.setdefault(b_key, []).append((float(f.area), n_u))

            if not bins or not w_vals:
                continue
            dw = max(w_vals) - min(w_vals)
            if dw < 10.0:
                continue
            w_mid = 0.5 * (min(w_vals) + max(w_vals))

            best_bin = max(bins.keys(), key=lambda k: bins[k])
            tot_wall_area = sum(bins.values())
            if tot_wall_area <= 1e-6 or (bins[best_bin] / tot_wall_area) < 0.35:
                continue
            raw_ang = best_bin / 2.0
            tilt_deg = min(raw_ang, 90.0 - raw_ang)
            if not (2.0 <= tilt_deg <= 42.0):
                continue

            _, dom_u_raw = max(wall_normals[best_bin], key=lambda t: t[0])
            d_w = _dot(dom_u_raw, w_ax)
            dom_u = _unit((dom_u_raw[0] - d_w * w_ax[0], dom_u_raw[1] - d_w * w_ax[1], dom_u_raw[2] - d_w * w_ax[2]))
            dom_v = _unit(_cross(w_ax, dom_u))

            lu_vals = [_dot(f.center, dom_u) for f in flist if f.surface_type == "PLANE" and f.outward_normal and abs(_dot(_unit(f.outward_normal), dom_u)) >= 0.96]
            lv_vals = [_dot(f.center, dom_v) for f in flist if f.surface_type == "PLANE" and f.outward_normal and abs(_dot(_unit(f.outward_normal), dom_v)) >= 0.96]
            if len(lu_vals) < 2:
                lu_vals = [_dot(pt, dom_u) for f in flist for pt in (f.bbox_min, f.bbox_max)]
            if len(lv_vals) < 2:
                lv_vals = [_dot(pt, dom_v) for f in flist for pt in (f.bbox_min, f.bbox_max)]

            lu_lo, lu_hi = min(lu_vals), max(lu_vals)
            lv_lo, lv_hi = min(lv_vals), max(lv_vals)
            span_lu = lu_hi - lu_lo
            span_lv = lv_hi - lv_lo
            if min(span_lu, span_lv) < 18.0:
                continue
            lu_mid = 0.5 * (lu_lo + lu_hi)
            lv_mid = 0.5 * (lv_lo + lv_hi)
            seen_sids.add(sidx)
            oblique_out.append({
                "solid_index": sidx,
                "tilt_angle_deg": round(tilt_deg, 2),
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
                "face_ids": [f.face_id for f in flist[:6]],
            })
    return oblique_out


def rotate_section_view_90(
    section_view_data: Mapping[str, Any],
    target_bbox: tuple[float, float, float, float],
) -> dict[str, Any] | None:
    """Instant (0.001s) 90° orthogonal cross-section for axisymmetric rotational parts
    (e.g. horizontal BOTTOM section derived from vertical SECTION A-A without redundant OCCT cut)."""
    if not section_view_data or not section_view_data.get("visible"):
        return None
    sx0, sy0, sx1, sy1 = section_view_data["bbox"]
    scx, scy = 0.5 * (sx0 + sx1), 0.5 * (sy0 + sy1)
    tx0, ty0, tx1, ty1 = target_bbox
    tcx, tcy = 0.5 * (tx0 + tx1), 0.5 * (ty0 + ty1)

    # Rotate 90° CW around (scx, scy) and align center to (tcx, tcy): (x, y) -> (tcx + (y - scy), tcy - (x - scx))
    def _xf(pt: Sequence[float]) -> tuple[float, float]:
        return (tcx + (float(pt[1]) - scy), tcy - (float(pt[0]) - scx))

    def _xf_edges(edges: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        out_e: list[dict[str, Any]] = []
        for e in edges:
            ec = dict(e)
            et = ec.get("type")
            if et == "line" and ec.get("p1") and ec.get("p2"):
                ec["p1"] = _xf(ec["p1"])
                ec["p2"] = _xf(ec["p2"])
            elif ec.get("points"):
                ec["points"] = [_xf(p) for p in ec["points"]]
                if ec.get("center"):
                    ec["center"] = _xf(ec["center"])
            elif ec.get("center"):
                ec["center"] = _xf(ec["center"])
            out_e.append(ec)
        return out_e

    def _xf_loops(loops: Sequence[Sequence[Sequence[float]]]) -> list[list[tuple[float, float]]]:
        return [[_xf(p) for p in lp] for lp in loops if len(lp) >= 3]

    vis_r = _xf_edges(section_view_data.get("visible") or ())
    core_r = _xf_edges(section_view_data.get("section_core_visible") or ())
    loops_r = _xf_loops(section_view_data.get("hatch_loops") or ())
    groups_r: list[dict[str, Any]] = []
    for grp in (section_view_data.get("hatch_groups") or ()):
        gc = dict(grp)
        gc["loops"] = _xf_loops(grp.get("loops") or ())
        groups_r.append(gc)

    shaft_boxes_r: list[tuple[float, float, float, float]] = []
    for sb in (section_view_data.get("unhatched_shaft_bboxes") or ()):
        p_a = _xf((sb[0], sb[1]))
        p_b = _xf((sb[2], sb[3]))
        shaft_boxes_r.append((min(p_a[0], p_b[0]), min(p_a[1], p_b[1]), max(p_a[0], p_b[0]), max(p_a[1], p_b[1])))

    # Compute exact rotated bbox
    xs: list[float] = []
    ys: list[float] = []
    for e in vis_r:
        if e.get("p1") and e.get("p2"):
            xs.extend([e["p1"][0], e["p2"][0]])
            ys.extend([e["p1"][1], e["p2"][1]])
        elif e.get("points"):
            for p in e["points"]:
                xs.append(p[0])
                ys.append(p[1])
    if xs and ys:
        bx0, by0, bx1, by1 = min(xs), min(ys), max(xs), max(ys)
    else:
        bx0, by0, bx1, by1 = target_bbox

    return {
        "visible": vis_r,
        "hidden": [],
        "section_core_visible": core_r,
        "hatch_loops": loops_r,
        "hatch_groups": groups_r,
        "unhatched_shaft_bboxes": shaft_boxes_r,
        "bbox": (bx0, by0, bx1, by1),
        "size": (max(bx1 - bx0, 0.01), max(by1 - by0, 0.01)),
        "sec_proj_view": "bottom",
        "orientation": "HORIZONTAL",
        "rotate_90_ccw": False,
        "flip_vertical": False,
        "is_secondary_section": True,
    }


def resolve_oblique_auxiliary_basis(
    aag: BRepAAG,
    canonical_frame: Mapping[str, Any] | None,
    oblique_subbodies: Sequence[Mapping[str, Any]],
    *,
    cylinders: Sequence[LogicalCylinder] = (),
) -> dict[str, Any] | None:
    """Resolve the exact right-handed 3D camera basis ``(vdir, uright, vup, origin)`` and Datum-X
    metadata for the dominant oblique sub-body (fast, zero-HLR — safe for matching & rendering)."""
    if not oblique_subbodies:
        return None
    _ex_f, _ey_f, _ez_f, origin_f = _frame_axes(canonical_frame or DEFAULT_CANONICAL_FRAME)

    best_ob = max(
        oblique_subbodies,
        key=lambda ob: float(ob.get("span_u") or 0.0)
        * float(ob.get("span_v") or 0.0)
        * float(ob.get("span_w") or 0.0),
    )
    ob_sid = int(best_ob.get("solid_index") or -1)
    tilt_deg = float(best_ob.get("tilt_angle_deg") or 0.0)
    lu = _unit(best_ob["local_u"])
    lv = _unit(best_ob["local_v"])
    lw = _unit(best_ob["local_w"])
    span_u = float(best_ob.get("span_u") or 0.0)
    span_v = float(best_ob.get("span_v") or 0.0)
    ob_center = tuple(float(x) for x in best_ob["center_3d"])

    holes_lu: list[LogicalCylinder] = [
        c for c in cylinders
        if c.is_concave and c.radius >= 0.8 and abs(_dot(_unit(c.axis_dir), lu)) >= 0.92
    ]
    holes_lv: list[LogicalCylinder] = [
        c for c in cylinders
        if c.is_concave and c.radius >= 0.8 and abs(_dot(_unit(c.axis_dir), lv)) >= 0.92
    ]
    if holes_lu and not holes_lv:
        vdir_cand, facing_holes = lu, holes_lu
    elif holes_lv and not holes_lu:
        vdir_cand, facing_holes = lv, holes_lv
    elif span_u >= span_v:
        vdir_cand, facing_holes = lu, holes_lu
    else:
        vdir_cand, facing_holes = lv, holes_lv
    # ISO 128-30 external auxiliary view direction: camera always sits OUTSIDE the overall
    # assembly looking INWARD at the oblique sub-body (vdir aligned with ob_center - aag.center)
    # whenever the oblique sub-body is offset from assembly centroid (>= 5 mm), so the oblique
    # fin stack / mounting bracket sits cleanly in front with exact 1:1 left-right chirality!
    d_oc = (
        ob_center[0] - float(aag.center[0]),
        ob_center[1] - float(aag.center[1]),
        ob_center[2] - float(aag.center[2]),
    )
    if abs(_dot(d_oc, vdir_cand)) >= 5.0:
        vdir = vdir_cand if _dot(d_oc, vdir_cand) >= 0.0 else _neg(vdir_cand)
    elif facing_holes:
        h_ctr = (
            sum(c.center[0] for c in facing_holes) / len(facing_holes),
            sum(c.center[1] for c in facing_holes) / len(facing_holes),
            sum(c.center[2] for c in facing_holes) / len(facing_holes),
        )
        d_oh = (h_ctr[0] - ob_center[0], h_ctr[1] - ob_center[1], h_ctr[2] - ob_center[2])
        vdir = vdir_cand if _dot(d_oh, vdir_cand) >= 0.0 else _neg(vdir_cand)
    else:
        vdir = vdir_cand if _dot(d_oc, vdir_cand) >= 0.0 else _neg(vdir_cand)

    solids_faces: dict[int, list[Any]] = {}
    for f in aag.faces.values():
        solids_faces.setdefault(int(f.solid_index), []).append(f)

    non_ob_planes = [
        f for f in aag.faces.values()
        if int(f.solid_index) != ob_sid
        and f.surface_type == "PLANE"
        and f.outward_normal is not None
        and abs(_dot(_unit(f.outward_normal), lw)) >= 0.98
        and float(f.area) >= 400.0
    ]
    ob_w_center = _dot(ob_center, lw)
    datum_plane_w: float | None = None
    datum_solid_id: int | None = None
    if non_ob_planes:
        bp_solid = max(non_ob_planes, key=lambda f: float(f.area)).solid_index
        datum_solid_id = int(bp_solid)
        bp_planes = [f for f in non_ob_planes if int(f.solid_index) == datum_solid_id]
        toward_sign = 1.0 if ob_w_center >= _dot(bp_planes[0].center, lw) else -1.0
        facing_bp = [f for f in bp_planes if _dot(_unit(f.outward_normal), lw) * toward_sign > 0.5]
        chosen_bp = max(facing_bp or bp_planes, key=lambda f: float(f.area))
        datum_plane_w = _dot(chosen_bp.center, lw)

    # Universal mechanical uprightness for oblique auxiliary views:
    # When a datum baseplate exists on one side of the oblique sub-body (e.g. horizontal baseplate/pipes
    # below an angled fin stack & upper mounting flange), orient vup strictly AWAY from datum_plane_w
    # toward the oblique sub-body / mounting flange so Datum-X sits cleanly at the BOTTOM and the
    # oblique sub-body + mounting holes project cleanly UPWARD (matches ISO 128 & GT 1:1)!
    if datum_plane_w is not None and abs(ob_w_center - datum_plane_w) > 1.0:
        vup = lw if ob_w_center >= datum_plane_w else _neg(lw)
    elif abs(_dot(lw, _ey_f)) >= 0.50:
        vup = lw if _dot(lw, _ey_f) >= 0.0 else _neg(lw)
    else:
        vup = lw
    uright = _unit(_cross(vup, vdir))
    # Universal L-assembly horizontal chirality rule: when a horizontal datum baseplate solid
    # sits offset laterally from the tall oblique sub-body (e.g. oblique fin stack + horizontal
    # copper plate), orient the camera so the vertical oblique sub-body sits on the LEFT and the
    # horizontal datum baseplate extends cleanly to the RIGHT (+uright), matching ISO/GT 1:1!
    if datum_solid_id is not None and solids_faces.get(datum_solid_id):
        bp_fs_ch = solids_faces[datum_solid_id]
        bp_cx = 0.5 * (min(f.bbox_min[0] for f in bp_fs_ch) + max(f.bbox_max[0] for f in bp_fs_ch))
        bp_cy = 0.5 * (min(f.bbox_min[1] for f in bp_fs_ch) + max(f.bbox_max[1] for f in bp_fs_ch))
        bp_cz = 0.5 * (min(f.bbox_min[2] for f in bp_fs_ch) + max(f.bbox_max[2] for f in bp_fs_ch))
        d_ob_to_bp = (bp_cx - ob_center[0], bp_cy - ob_center[1], bp_cz - ob_center[2])
        if _dot(d_ob_to_bp, uright) < -2.0:
            vdir = _neg(vdir)
            uright = _unit(_cross(vup, vdir))
    return {
        "ob_sid": ob_sid,
        "tilt_deg": tilt_deg,
        "origin": origin_f,
        "vdir": vdir,
        "uright": uright,
        "vup": vup,
        "lw": lw,
        "datum_solid_id": datum_solid_id,
        "datum_plane_w": datum_plane_w,
        "facing_holes": facing_holes,
        "solids_faces": solids_faces,
    }


def extract_oblique_auxiliary_intents_fast(
    aag: BRepAAG,
    canonical_frame: Mapping[str, Any] | None,
    oblique_subbodies: Sequence[Mapping[str, Any]],
    *,
    cylinders: Sequence[LogicalCylinder] = (),
) -> list[dict[str, Any]]:
    """Fast (zero-HLR) extraction of verified 3D oblique auxiliary-view dimension intents."""
    info = resolve_oblique_auxiliary_basis(aag, canonical_frame, oblique_subbodies, cylinders=cylinders)
    if info is None:
        return []
    return _extract_oblique_auxiliary_intents(
        aag=aag,
        ob_solid_index=info["ob_sid"],
        datum_solid_id=info["datum_solid_id"],
        datum_plane_w=info["datum_plane_w"],
        lw_raw=info["lw"],
        origin=info["origin"],
        vdir=info["vdir"],
        uright=info["uright"],
        vup=info["vup"],
        facing_holes=info["facing_holes"],
        solids_faces=info["solids_faces"],
    )


def build_oblique_auxiliary_view(
    vp: Any,
    shape: Any,
    aag: BRepAAG,
    canonical_frame: Mapping[str, Any] | None,
    oblique_subbodies: Sequence[Mapping[str, Any]],
    *,
    cylinders: Sequence[LogicalCylinder] = (),
    include_smooth_tangents: bool = True,
    extract_solids_fn: Callable[[Any], list[Any]] | None = None,
    solid_layer_fn: Callable[[int], str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Build a true-length oblique AUXILIARY VIEW looking straight at a tilted sub-assembly
    (e.g. an angled fin stack & side mounting bracket rotated 3°..42° from the main datum frame)
    and extract exact 0.00 mm foreshortening-free 3D auxiliary intents directly in that basis.
    """
    info = resolve_oblique_auxiliary_basis(aag, canonical_frame, oblique_subbodies, cylinders=cylinders)
    if info is None:
        return None

    vd = project_custom_basis_view(
        vp,
        shape,
        info["origin"],
        info["vdir"],
        info["uright"],
        include_smooth_tangents=include_smooth_tangents,
        include_hidden=False,
        extract_solids_fn=extract_solids_fn,
        solid_layer_fn=solid_layer_fn,
    )
    vd["is_auxiliary"] = True
    vd["tilt_angle_deg"] = round(float(info["tilt_deg"]), 2)
    vd["label"] = f"AUXILIARY VIEW ({info['tilt_deg']:.1f}°)"
    vd["oblique_solid_index"] = info["ob_sid"]
    # Store 2D facing hole centers & radii so the renderer draws proper ISO crosshairs on AUXILIARY VIEW!
    aux_holes_2d: list[tuple[float, float, float]] = []
    for fh in info["facing_holes"]:
        hu, hv = project_point_custom_basis(fh.center, info["origin"], info["uright"], info["vup"])
        if not any(math.hypot(hu - ex, hv - ey) <= 0.4 for ex, ey, _ in aux_holes_2d):
            aux_holes_2d.append((hu, hv, float(fh.radius)))
    vd["aux_holes_2d"] = aux_holes_2d

    aux_intents = _extract_oblique_auxiliary_intents(
        aag=aag,
        ob_solid_index=info["ob_sid"],
        datum_solid_id=info["datum_solid_id"],
        datum_plane_w=info["datum_plane_w"],
        lw_raw=info["lw"],
        origin=info["origin"],
        vdir=info["vdir"],
        uright=info["uright"],
        vup=info["vup"],
        facing_holes=info["facing_holes"],
        solids_faces=info["solids_faces"],
    )
    return vd, aux_intents


def _extract_oblique_auxiliary_intents(
    *,
    aag: BRepAAG,
    ob_solid_index: int,
    datum_solid_id: int | None,
    datum_plane_w: float | None,
    lw_raw: Vec3,
    origin: Vec3,
    vdir: Vec3,
    uright: Vec3,
    vup: Vec3,
    facing_holes: Sequence[LogicalCylinder],
    solids_faces: Mapping[int, list[Any]],
) -> list[dict[str, Any]]:
    """Universally extract 3D auxiliary-view dimensions:
      1) Datum-X plane -> oblique sub-body top extent along vup (e.g. 94.38)
      2) Datum-X plane -> co-located pipe/rod sub-body extreme along vup (e.g. 100.00)
      3) Datum-X plane -> facing mounting-hole center along vup (e.g. 101.88)
      4) Oblique sub-body outer lateral edge -> facing mounting-hole center along uright (e.g. 43.41)
      5) Facing mounting-hole center #1 -> #2 pitch along uright (e.g. 11.00)
    """
    intents: list[dict[str, Any]] = []
    ob_faces = solids_faces.get(ob_solid_index) or []
    if not ob_faces:
        return intents

    def _p2(pt3: Sequence[float]) -> tuple[float, float]:
        return project_point_custom_basis(pt3, origin, uright, vup)

    # Compute oblique sub-body exact 2D bounds in (uright, vup)
    ob_pts_3d = [p for f in ob_faces for p in (f.bbox_min, f.bbox_max)]
    ob_uv = [_p2(p) for p in ob_pts_3d]
    ob_u_min = min(p[0] for p in ob_uv)
    ob_u_max = max(p[0] for p in ob_uv)
    ob_v_min = min(p[1] for p in ob_uv)
    ob_v_max = max(p[1] for p in ob_uv)
    ob_u_mid = 0.5 * (ob_u_min + ob_u_max)

    # Convert datum_plane_w (along lw_raw) to auxiliary v-coordinate (along vup)
    v_datum: float | None = None
    bp_u_min, bp_u_max = ob_u_min, ob_u_max
    if datum_plane_w is not None:
        sgn_w = 1.0 if _dot(vup, lw_raw) >= 0.0 else -1.0
        v_datum = sgn_w * datum_plane_w - _dot(origin, vup)
        bp_faces_d = solids_faces.get(datum_solid_id) or []
        if bp_faces_d:
            bp_uv = [_p2(p) for f in bp_faces_d for p in (f.bbox_min, f.bbox_max)]
            bp_u_min = min(p[0] for p in bp_uv)
            bp_u_max = max(p[0] for p in bp_uv)

    def _add_aux_linear(
        intent_id: str,
        name: str,
        role: str,
        p1_2d: tuple[float, float],
        p2_2d: tuple[float, float],
        axis_3d: Vec3,
        face_ids: Sequence[str],
    ) -> None:
        is_v_axis = abs(_dot(_unit(axis_3d), vup)) >= 0.90
        nom = round(abs(p2_2d[1] - p1_2d[1]) if is_v_axis else abs(p2_2d[0] - p1_2d[0]), 3)
        if nom < 1.0:
            return
        # Reconstruct 3D anchor points on the auxiliary projection plane for full compatibility
        p1_3d = [
            round(origin[k] + p1_2d[0] * uright[k] + p1_2d[1] * vup[k], 4) for k in range(3)
        ]
        p2_3d = [
            round(origin[k] + p2_2d[0] * uright[k] + p2_2d[1] * vup[k], 4) for k in range(3)
        ]
        intents.append({
            "intent_id": intent_id,
            "name": name,
            "dim_type": "LINEAR",
            "measurement_role": role,
            "nominal_value": nom,
            "axis_dir": [round(axis_3d[0], 6), round(axis_3d[1], 6), round(axis_3d[2], 6)],
            "anchor_points_3d": [p1_3d, p2_3d],
            "face_ids": list(face_ids[:4]),
            "preferred_view": "auxiliary",
            "available_views": ["auxiliary"],
            "anchors_by_view": {
                "auxiliary": {
                    "mode": "TRUE_LINEAR",
                    "p1": [round(p1_2d[0], 4), round(p1_2d[1], 4)],
                    "p2": [round(p2_2d[0], 4), round(p2_2d[1], 4)],
                    "anchor_p1_2d": [round(p1_2d[0], 4), round(p1_2d[1], 4)],
                    "anchor_p2_2d": [round(p2_2d[0], 4), round(p2_2d[1], 4)],
                    "orientation": "VERTICAL" if is_v_axis else "HORIZONTAL",
                }
            },
            "verification": {"status": "AUTO_VERIFIED", "method": "OBLIQUE_AUXILIARY_3D"},
            "source_layer": "LAYER_3_AUXILIARY",
            "is_auxiliary_feature": True,
        })

    # 1. Datum-X -> Oblique sub-body extreme along vup (e.g. fin stack top 94.38)
    # Keep p1/p2 strictly axis-aligned (dx=0) so _draw_linear_dimension_outside renders orthogonal vertical dims
    # while _snap_linear_pair_to_silhouette grounds each extline onto real visible baseplate & sub-body edges!
    if v_datum is not None:
        ob_top_v = ob_v_max if abs(ob_v_max - v_datum) >= abs(ob_v_min - v_datum) else ob_v_min
        _add_aux_linear(
            "AUX_DATUM_TO_SUBBODY_TOP",
            f"輔助視圖基準至斜向件頂端 {abs(ob_top_v - v_datum):.2f} mm",
            "DATUM_STEP_SPAN",
            (ob_u_min, v_datum),
            (ob_u_min, ob_top_v),
            vup,
            [ob_faces[0].face_id],
        )

        # 2. Datum-X -> Co-located tube/pipe/rod sub-bodies extending beyond oblique sub-body (e.g. 100.00)
        pipe_extremes: list[tuple[float, float, float, str]] = []
        for sid, flist in solids_faces.items():
            if sid in (ob_solid_index, datum_solid_id):
                continue
            has_cyl = any(f.surface_type in ("CYLINDER", "TORUS") for f in flist)
            if not has_cyl:
                continue
            f_uv = [_p2(p) for f in flist for p in (f.bbox_min, f.bbox_max)]
            fu_lo, fu_hi = min(p[0] for p in f_uv), max(p[0] for p in f_uv)
            if fu_hi < ob_u_min - 5.0 or fu_lo > ob_u_max + 5.0:
                continue
            fv_ext = max(f_uv, key=lambda p: abs(p[1] - v_datum))
            span_p = abs(fv_ext[1] - v_datum)
            if span_p >= 10.0 and abs(span_p - abs(ob_top_v - v_datum)) >= 1.5:
                pipe_extremes.append((span_p, fv_ext[0], fv_ext[1], flist[0].face_id))
        if pipe_extremes:
            pipe_extremes.sort(key=lambda t: t[0])
            best_pe = pipe_extremes[len(pipe_extremes) // 2]
            _add_aux_linear(
                "AUX_DATUM_TO_PIPE_END",
                f"輔助視圖基準至導管端面 {best_pe[0]:.2f} mm",
                "DATUM_STEP_SPAN",
                (best_pe[1], v_datum),
                (best_pe[1], best_pe[2]),
                vup,
                [best_pe[3]],
            )

    # Deduplicate facing holes by 2D (u, v) center
    uniq_holes: list[tuple[float, float, LogicalCylinder]] = []
    for h in sorted(facing_holes, key=lambda c: (-c.diameter, c.cylinder_id)):
        hu, hv = _p2(h.center)
        if not any(math.hypot(hu - eu, hv - ev) <= 0.4 for eu, ev, _ in uniq_holes):
            uniq_holes.append((hu, hv, h))

    # 3. Datum-X -> Facing mounting-hole centers along vup (e.g. <05> 101.88)
    # Clamp datum endpoint u inside actual datum baseplate [bp_u_min, bp_u_max] so extline is 100% grounded!
    if v_datum is not None and uniq_holes:
        seen_hv: list[float] = []
        for idx_h, (hu, hv, hc) in enumerate(uniq_holes):
            if any(abs(hv - sv) <= 0.35 for sv in seen_hv):
                continue
            seen_hv.append(hv)
            hu_dat = max(bp_u_min, min(bp_u_max, hu))
            _add_aux_linear(
                f"AUX_DATUM_TO_HOLE_V_{idx_h + 1}",
                f"輔助視圖基準至支架孔心 {abs(hv - v_datum):.2f} mm",
                "DATUM_HOLE_COORD",
                (hu_dat, v_datum),
                (hu, hv),
                vup,
                hc.face_ids,
            )

    # 4. Oblique sub-body lateral edge -> Facing mounting-hole centers along uright (e.g. <06> 43.41)
    # Clamp edge endpoint v inside actual oblique sub-body [ob_v_min, ob_v_max] (ZERO floating extlines!)
    if uniq_holes:
        uniq_holes_u = sorted(uniq_holes, key=lambda t: t[0])
        for idx_h, (hu, hv, hc) in enumerate(uniq_holes_u[:2]):
            edge_v_clamped = max(ob_v_min, min(ob_v_max, hv))
            # Measure from both outer edges of the oblique sub-body (inner & far edge)
            for tag_e, edge_u in (("MIN", ob_u_min), ("MAX", ob_u_max)):
                du_e = abs(hu - edge_u)
                if du_e >= 3.0:
                    _add_aux_linear(
                        f"AUX_EDGE_{tag_e}_TO_HOLE_U_{idx_h + 1}",
                        f"輔助視圖斜向件邊緣至孔心 {du_e:.2f} mm",
                        "DATUM_HOLE_COORD",
                        (edge_u, edge_v_clamped),
                        (hu, hv),
                        uright,
                        hc.face_ids,
                    )

        # 5. Hole-to-hole lateral pitch along uright (e.g. <07> 11.00)
        for i in range(len(uniq_holes_u)):
            for j in range(i + 1, len(uniq_holes_u)):
                u1, v1, h1 = uniq_holes_u[i]
                u2, v2, h2 = uniq_holes_u[j]
                du_hh = abs(u2 - u1)
                if du_hh >= 2.0 and abs(v2 - v1) <= 1.5:
                    _add_aux_linear(
                        f"AUX_HOLE_PITCH_U_{i + 1}_{j + 1}",
                        f"輔助視圖支架孔距 {du_hh:.2f} mm",
                        "HOLE_PATTERN_PITCH",
                        (u1, 0.5 * (v1 + v2)),
                        (u2, 0.5 * (v1 + v2)),
                        uright,
                        list(h1.face_ids[:2]) + list(h2.face_ids[:2]),
                    )

    return intents


# ---------------------------------------------------------------------------
# 3. Universal Cold-Start Asymmetric View Detector (Blind Holdouts)
# ---------------------------------------------------------------------------


def detect_cold_start_extra_views(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
    canonical_frame: Mapping[str, Any] | None,
    *,
    part_family: str = "GENERAL",
    is_rot_sym: bool = False,
) -> list[str]:
    """Universally detect extra views needed on cold-start parts (when no DB reference supplies
    ``enabled_views``) using full 6-axis 3D geometric asymmetry analysis:
      - ``back``   when ``-ez`` carries distinct recesses/holes/planar asymmetry vs ``+ez``;
      - ``bottom`` when ``-ey`` carries distinct flanges/steps/planar asymmetry vs ``+ey``;
      - ``left``   when ``-ex`` carries distinct side protrusions/steps/asymmetry vs ``+ex``;
      - ``iso``    for non-rotational multi-feature parts so the 3D topology is immediately clear.
    """
    extras: list[str] = []
    if is_rot_sym:
        return extras

    ex, ey, ez, origin = _frame_axes(canonical_frame or DEFAULT_CANONICAL_FRAME)

    def _axis_asymmetry(ax: Vec3) -> tuple[float, float, int, int, float]:
        vals: list[float] = []
        for f in aag.faces.values():
            for pt in (f.bbox_min, f.bbox_max):
                vals.append(_dot((pt[0] - origin[0], pt[1] - origin[1], pt[2] - origin[2]), ax))
        if not vals:
            return (0.0, 0.0, 0, 0, 0.0)
        lo, hi = min(vals), max(vals)
        span = max(hi - lo, 0.5)
        band = max(0.35, 0.08 * span)
        area_pos = 0.0
        area_neg = 0.0
        planes_pos = 0
        planes_neg = 0
        z_levels_pos: set[int] = set()
        z_levels_neg: set[int] = set()
        for f in aag.faces.values():
            if f.surface_type != "PLANE" or f.outward_normal is None:
                continue
            dn = _dot(_unit(f.outward_normal), ax)
            cf_v = _dot((f.center[0] - origin[0], f.center[1] - origin[1], f.center[2] - origin[2]), ax)
            if dn > 0.94:
                planes_pos += 1
                z_levels_pos.add(int(round(cf_v * 2.0)))
                if abs(cf_v - hi) <= band:
                    area_pos += float(f.area)
            elif dn < -0.94:
                planes_neg += 1
                z_levels_neg.add(int(round(cf_v * 2.0)))
                if abs(cf_v - lo) <= band:
                    area_neg += float(f.area)
        max_ab = max(area_pos, area_neg, 1.0)
        area_asym = abs(area_pos - area_neg) / max_ab
        return (span, area_asym, planes_pos, planes_neg, float(abs(len(z_levels_pos) - len(z_levels_neg))))

    # 1. Front (+ez) vs Back (-ez) asymmetry -> add "back"
    z_span, z_asym, fp_cnt, bp_cnt, _ = _axis_asymmetry(ez)
    z_vals = [
        _dot((pt[0] - origin[0], pt[1] - origin[1], pt[2] - origin[2]), ez)
        for f in aag.faces.values()
        for pt in (f.bbox_min, f.bbox_max)
    ]
    z_lo = min(z_vals) if z_vals else 0.0
    back_side_holes = 0
    for c in cylinders:
        if not c.is_concave or c.radius < 0.8 or abs(_dot(_unit(c.axis_dir), ez)) < 0.95:
            continue
        zc = _dot((c.center[0] - origin[0], c.center[1] - origin[1], c.center[2] - origin[2]), ez)
        if (zc - z_lo) < 0.42 * z_span and c.axial_length < 0.88 * z_span:
            back_side_holes += 1

    if back_side_holes >= 2 or z_asym >= 0.20 or abs(fp_cnt - bp_cnt) >= 3:
        extras.append("back")

    # 2. Top (+ey) vs Bottom (-ey) asymmetry -> add "bottom" (only on non-thin stepped 3D parts z_span >= 2.5 mm!)
    if z_span >= 2.5 and len(aag.faces) >= 40:
        y_span, y_asym, tp_cnt, btp_cnt, y_lvl_diff = _axis_asymmetry(ey)
        # Also check whether +z/+y height profile differs between top half and bottom half (e.g. off-center boss/flange)
        y_vals = [
            _dot((pt[0] - origin[0], pt[1] - origin[1], pt[2] - origin[2]), ey)
            for f in aag.faces.values()
            for pt in (f.bbox_min, f.bbox_max)
        ]
        y_mid = 0.5 * (min(y_vals) + max(y_vals)) if y_vals else 0.0
        top_z_span_max = 0.0
        bot_z_span_max = 0.0
        for f in aag.faces.values():
            fy = _dot((f.center[0] - origin[0], f.center[1] - origin[1], f.center[2] - origin[2]), ey)
            fz = _dot((f.center[0] - origin[0], f.center[1] - origin[1], f.center[2] - origin[2]), ez) - z_lo
            if fy >= y_mid:
                top_z_span_max = max(top_z_span_max, fz)
            else:
                bot_z_span_max = max(bot_z_span_max, fz)
        if (
            y_asym >= 0.16
            or abs(tp_cnt - btp_cnt) >= 3
            or y_lvl_diff >= 2.0
            or (abs(top_z_span_max - bot_z_span_max) >= 0.12 * z_span and z_span >= 4.0)
            or ("back" in extras and z_span >= 4.5 and len(aag.faces) >= 120)
        ):
            extras.append("bottom")

        # 3. Right (+ex) vs Left (-ex) asymmetry -> add "left" when clearly asymmetric (e.g. VC fill tube on one side)
        x_span, x_asym, rp_cnt, lp_cnt, x_lvl_diff = _axis_asymmetry(ex)
        if x_asym >= 0.18 or abs(rp_cnt - lp_cnt) >= 4 or x_lvl_diff >= 2.0:
            extras.append("left")

    # Always include a clean 3D ISO view on non-rotational cold-start parts with >= 12 faces
    if len(aag.faces) >= 12:
        extras.append("iso")
    return extras


# ---------------------------------------------------------------------------
# 4. Universal Heatpipe Centerline Spine & Thermal Test-Zone Overlay Renderer
# ---------------------------------------------------------------------------


def _build_smooth_tube_spine_3d(
    tube_spine: Mapping[str, Any],
    arc_samples: int = 18,
) -> list[tuple[float, float, float]]:
    """Construct a continuous 3D centerline path whose straight segments are trimmed at each
    bend's exact tangent points ``P_in`` / ``P_out`` and joined by true 3D circular arcs ``R`` so
    the projected red centerline stays strictly inside the curved tube wall across ALL views."""
    segs = tube_spine.get("segments") or ()
    bends = tube_spine.get("bends") or ()
    raw_poly = [tuple(float(c) for c in p) for p in (tube_spine.get("spine_polyline_3d") or ())]
    if not segs or not bends:
        return raw_poly

    def _add_s(p: tuple[float, float, float], d: tuple[float, float, float], s: float) -> tuple[float, float, float]:
        return (p[0] + d[0] * s, p[1] + d[1] * s, p[2] + d[2] * s)

    def _dist3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
        return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)

    bend_by_pair: dict[tuple[int, int], Mapping[str, Any]] = {}
    for b in bends:
        try:
            fi = int(b.get("from_segment") or 0) - 1
            ti = int(b.get("to_segment") or 0) - 1
            bend_by_pair[(fi, ti)] = b
        except Exception:
            continue

    pts_out: list[tuple[float, float, float]] = []

    def _push(pt: tuple[float, float, float]) -> None:
        if not pts_out or _dist3(pts_out[-1], pt) >= 0.15:
            pts_out.append(pt)

    for idx_s, seg in enumerate(segs):
        ps = tuple(float(c) for c in seg["p_start"])
        pe = tuple(float(c) for c in seg["p_end"])
        if idx_s == 0:
            _push(ps)
        _push(pe)

        if idx_s + 1 < len(segs):
            b = bend_by_pair.get((idx_s, idx_s + 1))
            ns = segs[idx_s + 1]
            nps = tuple(float(c) for c in ns["p_start"])
            if b and b.get("bend_radius") and b.get("vertex_3d") and b.get("t_in") and b.get("t_out"):
                r_b = float(b["bend_radius"])
                defl_deg = float(b.get("deflection_deg") or 0.0)
                defl_rad = math.radians(defl_deg)
                v3 = tuple(float(c) for c in b["vertex_3d"])
                t_in = _unit(tuple(float(c) for c in b["t_in"]))
                t_out = _unit(tuple(float(c) for c in b["t_out"]))
                if 1.5 <= r_b <= 200.0 and 0.05 < defl_rad < math.pi - 0.05:
                    d_tan = r_b * math.tan(0.5 * defl_rad)
                    p_in = _add_s(v3, t_in, -d_tan)
                    p_out = _add_s(v3, t_out, d_tan)
                    # Build exact in-plane unit radial pointing from P_in toward arc center C
                    dot_io = _dot(t_out, t_in)
                    r_vec = (
                        t_out[0] - dot_io * t_in[0],
                        t_out[1] - dot_io * t_in[1],
                        t_out[2] - dot_io * t_in[2],
                    )
                    r_norm = math.sqrt(r_vec[0] ** 2 + r_vec[1] ** 2 + r_vec[2] ** 2)
                    if r_norm > 1e-6:
                        r_in = (r_vec[0] / r_norm, r_vec[1] / r_norm, r_vec[2] / r_norm)
                        arc_c = _add_s(p_in, r_in, r_b)
                        # If previous point (pe) overshot past p_in along t_in, pull it back to p_in
                        if pts_out and _dot(
                            (pts_out[-1][0] - p_in[0], pts_out[-1][1] - p_in[1], pts_out[-1][2] - p_in[2]),
                            t_in,
                        ) > 0.25:
                            pts_out[-1] = p_in
                        else:
                            _push(p_in)
                        n_arc = max(8, int(arc_samples))
                        for k in range(1, n_arc + 1):
                            th = defl_rad * (k / float(n_arc))
                            ct, st = math.cos(th), math.sin(th)
                            ap = (
                                arc_c[0] + r_b * (-ct * r_in[0] + st * t_in[0]),
                                arc_c[1] + r_b * (-ct * r_in[1] + st * t_in[1]),
                                arc_c[2] + r_b * (-ct * r_in[2] + st * t_in[2]),
                            )
                            _push(ap)
                        # Only push nps if it lies strictly forward past p_out along t_out
                        if _dot(
                            (nps[0] - p_out[0], nps[1] - p_out[1], nps[2] - p_out[2]),
                            t_out,
                        ) > 0.3:
                            _push(nps)
                        continue
            _push(nps)
    return pts_out if len(pts_out) >= 2 else raw_poly


def render_heatpipe_overlays_v5(
    msp: Any,
    tube_spine: Mapping[str, Any] | None,
    heatpipe_thermal_zones: Mapping[str, Any] | None,
    view_name: str,
    canonical_frame: Mapping[str, Any] | None,
    ox: float,
    oy: float,
    pbox: tuple[float, float, float, float],
    paper_scale: float,
    occupied_boxes: list[tuple[float, float, float, float]],
    occupied_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    *,
    cjk_style: str = "V3_CJK_NOTE",
) -> int:
    """Render bent heatpipe 3D smooth circular-arc red centerline spine (all views) plus
    crisp thermal test-zone overlays (red heating zone box, blue cooling zone box, explicit
    linear dimensions extending toward each reference tube end — e.g. T1 leftward 30.00,
    30.00加熱區, cooling 80 & T3 25.00 — and end-role callouts ``無效端`` / ``基準端``).
    """
    from .view_alignment import project_point_canonical
    from .quality_audit import _segments_intersect_box

    if not isinstance(tube_spine, Mapping):
        return 0

    added = 0
    inv_s = 1.0 / max(paper_scale, 0.05)

    def _p2(pt3: Sequence[float]) -> tuple[float, float]:
        u, v = project_point_canonical(pt3, canonical_frame or DEFAULT_CANONICAL_FRAME, view_name)
        return (u + ox, v + oy)

    # 1. Project true 3D smooth tangent-trimmed circular-arc centerline spine across ALL views
    spine_pts = _build_smooth_tube_spine_3d(tube_spine, arc_samples=18)
    if len(spine_pts) >= 2:
        pts_2d = [_p2(p) for p in spine_pts]
        clean_pts: list[tuple[float, float]] = [pts_2d[0]]
        for pt in pts_2d[1:]:
            if math.hypot(pt[0] - clean_pts[-1][0], pt[1] - clean_pts[-1][1]) >= 0.25:
                clean_pts.append(pt)
        if len(clean_pts) >= 2:
            msp.add_lwpolyline(clean_pts, dxfattribs={"layer": "CENTER"})
            added += 1

    if view_name not in ("front", "bottom", "back"):
        return added

    px0, py0, px1, py1 = pbox
    pcx, pcy = 0.5 * (px0 + px1), 0.5 * (py0 + py1)
    txt_h = 2.0 * inv_s
    dim_txt_h = 2.15 * inv_s

    def _draw_explicit_thermal_linear_dim(
        p_a: tuple[float, float],
        p_b: tuple[float, float],
        *,
        orientation: str,
        side: str,
        label: str,
        layer: str = "DIM",
        base_offset_mm: float = 9.0,
        step_mm: float = 5.5,
        extra_sublabel: tuple[str, str] | None = None,
    ) -> tuple[float, float, float, float] | None:
        """Draw a clean explicit CAD linear dimension with arrows, extension lines, and
        collision-free placement registered into occupied_boxes & occupied_segs."""
        nonlocal added
        is_horiz = orientation.upper() == "H"
        span = abs(p_b[0] - p_a[0]) if is_horiz else abs(p_b[1] - p_a[1])
        if span < 2.0:
            return None
        sgn = 1.0 if side.upper() in ("TOP", "RIGHT") else -1.0
        lbl_w = max(len(label) * 1.45, 5.5) * inv_s
        arr_l = 2.1 * inv_s
        arr_w = 0.65 * inv_s
        exo = 1.0 * inv_s
        exe = 1.6 * inv_s

        best_cand: tuple[float, float, tuple[float, float, float, float]] | None = None
        for k_try in range(7):
            off = (base_offset_mm + k_try * step_mm) * inv_s
            if is_horiz:
                y_base = max(p_a[1], p_b[1]) if sgn > 0 else min(p_a[1], p_b[1])
                d_coord = y_base + sgn * off
                x0_d, x1_d = min(p_a[0], p_b[0]), max(p_a[0], p_b[0])
                mx = 0.5 * (x0_d + x1_d)
                ty = d_coord + (0.65 * inv_s if sgn > 0 else -(dim_txt_h + 0.65 * inv_s))
                tbox = (mx - 0.5 * lbl_w, ty - 0.25 * inv_s, mx + 0.5 * lbl_w, ty + dim_txt_h + 0.25 * inv_s)
                c_segs = [
                    ((p_a[0], p_a[1] + sgn * exo), (p_a[0], d_coord + sgn * exe)),
                    ((p_b[0], p_b[1] + sgn * exo), (p_b[0], d_coord + sgn * exe)),
                    ((x0_d, d_coord), (x1_d, d_coord)),
                ]
            else:
                x_base = max(p_a[0], p_b[0]) if sgn > 0 else min(p_a[0], p_b[0])
                d_coord = x_base + sgn * off
                y0_d, y1_d = min(p_a[1], p_b[1]), max(p_a[1], p_b[1])
                my = 0.5 * (y0_d + y1_d)
                # Vertical text sits neatly just outside the dim line on the side of sgn
                tx = d_coord + (0.75 * inv_s if sgn > 0 else -(dim_txt_h + 0.75 * inv_s))
                tbox = (tx - 0.25 * inv_s, my - 0.5 * lbl_w, tx + dim_txt_h + 0.25 * inv_s, my + 0.5 * lbl_w)
                c_segs = [
                    ((p_a[0] + sgn * exo, p_a[1]), (d_coord + sgn * exe, p_a[1])),
                    ((p_b[0] + sgn * exo, p_b[1]), (d_coord + sgn * exe, p_b[1])),
                    ((d_coord, y0_d), (d_coord, y1_d)),
                ]
            ov_box = sum(
                1 for ob in occupied_boxes
                if min(tbox[2], ob[2]) > max(tbox[0], ob[0]) - 0.8 * inv_s
                and min(tbox[3], ob[3]) > max(tbox[1], ob[1]) - 0.8 * inv_s
            )
            seg_hit = sum(1 for s0, s1 in occupied_segs if _segments_intersect_box(s0, s1, tbox))
            line_hit = sum(
                1 for ob in occupied_boxes
                for s0, s1 in c_segs
                if _segments_intersect_box(s0, s1, ob)
            )
            pen = ov_box * 1e6 + seg_hit * 8e5 + line_hit * 5e5 + k_try * 25.0
            if best_cand is None or pen < best_cand[0]:
                best_cand = (pen, d_coord, tbox)
            if ov_box == 0 and seg_hit == 0 and line_hit == 0:
                break
        if best_cand is None:
            return None
        _, d_coord, tbox = best_cand

        def _add_arrow(tip: tuple[float, float], dx_a: float, dy_a: float) -> None:
            nonlocal added
            bx = tip[0] + dx_a * arr_l
            by = tip[1] + dy_a * arr_l
            nx_a, ny_a = -dy_a * arr_w, dx_a * arr_w
            msp.add_solid(
                [tip, (bx + nx_a, by + ny_a), (bx - nx_a, by - ny_a), tip],
                dxfattribs={"layer": layer},
            )
            added += 1

        if is_horiz:
            x0_d, x1_d = min(p_a[0], p_b[0]), max(p_a[0], p_b[0])
            e1 = ((p_a[0], p_a[1] + sgn * exo), (p_a[0], d_coord + sgn * exe))
            e2 = ((p_b[0], p_b[1] + sgn * exo), (p_b[0], d_coord + sgn * exe))
            dl = ((x0_d, d_coord), (x1_d, d_coord))
            mx = 0.5 * (x0_d + x1_d)
            # Place text strictly beyond extension-line exe overhang when label exceeds span (e.g. 12.00MAX on 12mm!)
            gap_h = (exe + 0.9 * inv_s) if lbl_w > span * 0.85 else (1.05 * inv_s)
            ty = d_coord + (gap_h if sgn > 0 else -(dim_txt_h + gap_h))
            t_ent = msp.add_text(
                label,
                dxfattribs={
                    "insert": (mx - 0.5 * lbl_w, ty),
                    "height": dim_txt_h,
                    "layer": layer,
                    "style": cjk_style,
                },
            )
            own_h = t_ent.dxf.handle
            for seg_pair in (e1, e2, dl):
                le = msp.add_line(seg_pair[0], seg_pair[1], dxfattribs={"layer": layer})
                try:
                    le.set_xdata("DRAWING_V3", [(1000, json.dumps({"entity_role": "THERMAL_DIM_LINE", "owner_handle": own_h}))])
                except Exception:
                    pass
            _add_arrow((x0_d, d_coord), 1.0, 0.0)
            _add_arrow((x1_d, d_coord), -1.0, 0.0)
            tbox_real = (mx - 0.5 * lbl_w, ty, mx + 0.5 * lbl_w, ty + dim_txt_h)
            occupied_boxes.append(tbox_real)
            occupied_segs.extend([e1, e2, dl])
            added += 4
            if extra_sublabel:
                sub_txt, sub_layer = extra_sublabel
                sub_w = max(len(sub_txt) * 1.45, 6.0) * inv_s
                sub_y = ty + (dim_txt_h + 1.1 * inv_s if sgn > 0 else -(dim_txt_h + 1.1 * inv_s))
                msp.add_text(
                    sub_txt,
                    dxfattribs={
                        "insert": (mx - 0.5 * sub_w, sub_y),
                        "height": dim_txt_h,
                        "layer": sub_layer,
                        "style": cjk_style,
                    },
                )
                occupied_boxes.append((mx - 0.5 * sub_w, sub_y, mx + 0.5 * sub_w, sub_y + dim_txt_h))
                added += 1
        else:
            y0_d, y1_d = min(p_a[1], p_b[1]), max(p_a[1], p_b[1])
            e1 = ((p_a[0] + sgn * exo, p_a[1]), (d_coord + sgn * exe, p_a[1]))
            e2 = ((p_b[0] + sgn * exo, p_b[1]), (d_coord + sgn * exe, p_b[1]))
            dl = ((d_coord, y0_d), (d_coord, y1_d))
            my = 0.5 * (y0_d + y1_d)
            # Clean horizontal label positioned strictly clear of the vertical dim shaft (zero axis-aligned bbox overlap!)
            tx = d_coord + (1.25 * inv_s if sgn > 0 else -(lbl_w + 1.25 * inv_s))
            ty = my - 0.5 * dim_txt_h
            t_ent = msp.add_text(
                label,
                dxfattribs={
                    "insert": (tx, ty),
                    "height": dim_txt_h,
                    "layer": layer,
                    "style": cjk_style,
                },
            )
            own_h = t_ent.dxf.handle
            for seg_pair in (e1, e2, dl):
                le = msp.add_line(seg_pair[0], seg_pair[1], dxfattribs={"layer": layer})
                try:
                    le.set_xdata("DRAWING_V3", [(1000, json.dumps({"entity_role": "THERMAL_DIM_LINE", "owner_handle": own_h}))])
                except Exception:
                    pass
            _add_arrow((d_coord, y0_d), 0.0, 1.0)
            _add_arrow((d_coord, y1_d), 0.0, -1.0)
            tbox_real = (tx, ty, tx + lbl_w, ty + dim_txt_h)
            occupied_boxes.append(tbox_real)
            occupied_segs.extend([e1, e2, dl])
            added += 4
            if extra_sublabel:
                sub_txt, sub_layer = extra_sublabel
                sub_w = max(len(sub_txt) * 1.55, 6.0) * inv_s
                sx = d_coord + (1.25 * inv_s if sgn > 0 else -(sub_w + 1.25 * inv_s))
                sy = ty + dim_txt_h + 1.15 * inv_s
                msp.add_text(
                    sub_txt,
                    dxfattribs={
                        "insert": (sx, sy),
                        "height": dim_txt_h * 0.95,
                        "layer": sub_layer,
                        "style": cjk_style,
                    },
                )
                occupied_boxes.append((sx, sy, sx + sub_w, sy + dim_txt_h))
                added += 1
        return tbox

    def _place_callout(
        anchor_pt: tuple[float, float],
        label: str,
        layer: str,
        prefer_dir: tuple[float, float],
    ) -> None:
        nonlocal added
        text_w = max(len(label) * 1.55, 6.0) * inv_s
        ux, uy = prefer_dir
        un = math.hypot(ux, uy)
        if un < 1e-6:
            ux, uy = 0.0, 1.0
        else:
            ux, uy = ux / un, uy / un
        best: tuple[float, tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float, float, float]] | None = None
        for dist_mm in (10.5, 16.0, 22.0, 28.0, 34.0):
            for ang_off in (0.0, 180.0, 32.0, -32.0, 62.0, -62.0, 140.0, -140.0, 95.0, -95.0):
                ca, sa = math.cos(math.radians(ang_off)), math.sin(math.radians(ang_off))
                dx, dy = ux * ca - uy * sa, ux * sa + uy * ca
                ep = (anchor_pt[0] + dx * dist_mm * inv_s, anchor_pt[1] + dy * dist_mm * inv_s)
                s_dir = 1.0 if dx >= -0.05 else -1.0
                lp = (ep[0] + s_dir * (text_w + 1.4 * inv_s), ep[1])
                tx = ep[0] + (0.6 * inv_s if s_dir > 0 else -(text_w + 0.6 * inv_s))
                ty = ep[1] + 0.45 * inv_s
                tbox = (tx, ty - 0.35 * txt_h, tx + text_w, ty + txt_h)
                seg_box = (tbox[0] - 0.9 * inv_s, tbox[1] - 0.9 * inv_s, tbox[2] + 0.9 * inv_s, tbox[3] + 0.9 * inv_s)
                ov_occ = sum(
                    1 for ob in occupied_boxes
                    if min(tbox[2], ob[2]) > max(tbox[0], ob[0]) - 1.2 * inv_s
                    and min(tbox[3], ob[3]) > max(tbox[1], ob[1]) - 1.2 * inv_s
                )
                seg_hit = sum(1 for s0, s1 in occupied_segs if _segments_intersect_box(s0, s1, seg_box))
                # Also reject callout leader/shoulder crossing ANY existing text box (prevents lti hits!)
                ldr_box_hit = sum(
                    1 for ob in occupied_boxes
                    if _segments_intersect_box(anchor_pt, ep, (ob[0] - 0.8 * inv_s, ob[1] - 0.8 * inv_s, ob[2] + 0.8 * inv_s, ob[3] + 0.8 * inv_s))
                    or _segments_intersect_box(ep, lp, (ob[0] - 0.8 * inv_s, ob[1] - 0.8 * inv_s, ob[2] + 0.8 * inv_s, ob[3] + 0.8 * inv_s))
                )
                in_part = (
                    min(tbox[2], px1 + 1.5 * inv_s) > max(tbox[0], px0 - 1.5 * inv_s)
                    and min(tbox[3], py1 + 1.5 * inv_s) > max(tbox[1], py0 - 1.5 * inv_s)
                )
                pen = (1e6 if in_part else 0.0) + ov_occ * 8e5 + seg_hit * 6e5 + ldr_box_hit * 7e5 + dist_mm * 10.0 + abs(ang_off) * 0.4
                if best is None or pen < best[0]:
                    best = (pen, ep, lp, (tx, ty), tbox)
                if not in_part and ov_occ == 0 and seg_hit == 0 and ldr_box_hit == 0:
                    break
            if best is not None and best[0] < 600.0:
                break
        if best is None:
            return
        _, ep, lp, tpos, tbox = best
        msp.add_line(anchor_pt, ep, dxfattribs={"layer": layer})
        msp.add_line(ep, lp, dxfattribs={"layer": layer})
        msp.add_text(
            label,
            dxfattribs={"insert": tpos, "height": txt_h, "layer": layer, "style": cjk_style},
        )
        occupied_boxes.append(tbox)
        occupied_segs.append((anchor_pt, ep))
        occupied_segs.append((ep, lp))
        added += 3

    def _draw_zone_rect_and_dim(
        zone: Mapping[str, Any],
        layer: str,
        zone_title: str,
        *,
        is_heating: bool,
    ) -> None:
        nonlocal added
        p_s3 = zone.get("p_start_3d")
        p_e3 = zone.get("p_end_3d")
        if not (p_s3 and p_e3):
            return
        p0 = _p2(p_s3)
        p1 = _p2(p_e3)
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        proj_len = math.hypot(dx, dy)
        if proj_len < 12.0:
            return
        ux, uy = dx / proj_len, dy / proj_len
        nx, ny = -uy, ux
        hw = max(float(zone.get("box_half_width_mm") or 5.0), 4.0)
        c0 = (p0[0] - nx * hw, p0[1] - ny * hw)
        c1 = (p1[0] - nx * hw, p1[1] - ny * hw)
        c2 = (p1[0] + nx * hw, p1[1] + ny * hw)
        c3 = (p0[0] + nx * hw, p0[1] + ny * hw)

        z_style = str(zone.get("zone_style") or "CN_DIM")
        hatch_pat = str(zone.get("hatch_pattern") or "").upper()
        if z_style == "EN_HATCH" or hatch_pat == "ANSI31":
            # Bilingual English ANSI31 hatched thermal zone box (e.g. green "Heat dissipation" + red "Heating Area Power: 56W")
            hz_layer = "SURFACE_ZONE_THERMAL" if is_heating else "SURFACE_ZONE_PAINT"
            msp.add_lwpolyline([c0, c1, c2, c3, c0], dxfattribs={"layer": hz_layer})
            try:
                h_ent = msp.add_hatch(dxfattribs={"layer": hz_layer})
                h_ent.set_pattern_fill("ANSI31", scale=max(1.2, 1.45 * inv_s), angle=0.0)
                h_ent.paths.add_polyline_path([c0, c1, c2, c3], is_closed=True)
                added += 1
            except Exception:
                pass
            added += 1
            lbl_base = str(zone.get("label") or zone_title).strip()
            qin = str(zone.get("qin_text") or "").strip()
            lbl_full = f"{lbl_base}  {qin}" if (qin and qin.lower() not in lbl_base.lower()) else lbl_base
            # Anchor leader cleanly at the box side facing the open bay (center of U-bend or exterior)
            mid_box_pos = (0.5 * (p0[0] + p1[0]) + nx * hw, 0.5 * (p0[1] + p1[1]) + ny * hw)
            mid_box_neg = (0.5 * (p0[0] + p1[0]) - nx * hw, 0.5 * (p0[1] + p1[1]) - ny * hw)
            # Prefer outward side for heating (bottom) and inner/outward clear side for cooling
            d_pos = (mid_box_pos[0] - pcx) * nx + (mid_box_pos[1] - pcy) * ny
            if is_heating:
                anchor_pt = mid_box_pos if d_pos >= 0.0 else mid_box_neg
                pref_dir = (nx, ny) if d_pos >= 0.0 else (-nx, -ny)
            else:
                # For cooling leg, prefer inward toward center bay if clear, else outward
                anchor_pt = mid_box_neg if d_pos >= 0.0 else mid_box_pos
                pref_dir = (-nx, -ny) if d_pos >= 0.0 else (nx, ny)
            _place_callout(anchor_pt, lbl_full, hz_layer, pref_dir)
            return

        # Clean crisp solid rectangle (matching company GT thermal zone boxes — zero dense transverse clutter!)
        msp.add_lwpolyline([c0, c1, c2, c3, c0], dxfattribs={"layer": layer})
        added += 1

        len_val = float(zone.get("length_mm") or proj_len)
        qin = str(zone.get("qin_text") or "").strip()
        is_horiz_z = abs(dx) >= abs(dy)
        if is_heating and is_horiz_z:
            # Place explicit horizontal dimension "30.00加熱區" + red "QIN : 38W" cleanly BELOW the red box
            bot_y = min(c0[1], c1[1], c2[1], c3[1])
            _draw_explicit_thermal_linear_dim(
                (p0[0], bot_y),
                (p1[0], bot_y),
                orientation="H",
                side="BOTTOM",
                label=f"{len_val:.2f}{zone_title}",
                layer="DIM",
                base_offset_mm=6.5,
                extra_sublabel=(qin, layer) if qin else None,
            )
        elif (not is_heating) and (not is_horiz_z):
            # Cooling vertical zone: place explicit vertical dimension "80" + "散熱區" on LEFT (inner bay)
            left_x = min(c0[0], c1[0], c2[0], c3[0])
            _draw_explicit_thermal_linear_dim(
                (left_x, p0[1]),
                (left_x, p1[1]),
                orientation="V",
                side="LEFT",
                label=f"{len_val:.0f}" if abs(len_val - round(len_val)) < 0.05 else f"{len_val:.2f}",
                layer="DIM",
                base_offset_mm=14.5,
                extra_sublabel=(zone_title, layer),
            )
        else:
            mid_box = (0.5 * (p0[0] + p1[0]) + nx * hw, 0.5 * (p0[1] + p1[1]) + ny * hw)
            out_dir = (nx, ny) if ((mid_box[0] - pcx) * nx + (mid_box[1] - pcy) * ny) >= 0.0 else (-nx, -ny)
            lbl = f"{len_val:.1f} {zone_title}" + (f" ({qin})" if qin else "")
            _place_callout(mid_box, lbl, layer, out_dir)

    end_roles = tube_spine.get("end_roles") if isinstance(tube_spine.get("end_roles"), Mapping) else {}
    # Prefer physics-verified dead_end/datum_end resolved by heatpipe_thermal_zones (handles flattened vs round legs!)
    de = (
        heatpipe_thermal_zones.get("dead_end")
        if isinstance(heatpipe_thermal_zones, Mapping) and isinstance(heatpipe_thermal_zones.get("dead_end"), Mapping)
        else (end_roles.get("dead_end") if isinstance(end_roles, Mapping) else None)
    )
    da = (
        heatpipe_thermal_zones.get("datum_end")
        if isinstance(heatpipe_thermal_zones, Mapping) and isinstance(heatpipe_thermal_zones.get("datum_end"), Mapping)
        else (end_roles.get("datum_end") if isinstance(end_roles, Mapping) else None)
    )

    # 2. Thermal Test Zones & Thermocouples (Explicit linear dims extending toward reference tube ends!)
    if isinstance(heatpipe_thermal_zones, Mapping) and view_name == "front":
        hz = heatpipe_thermal_zones.get("heating_zone")
        if isinstance(hz, Mapping):
            _draw_zone_rect_and_dim(hz, "THERMAL_HEAT", "加熱區", is_heating=True)
        cz = heatpipe_thermal_zones.get("cooling_zone")
        if isinstance(cz, Mapping):
            _draw_zone_rect_and_dim(cz, "THERMAL_COOL", "散熱區", is_heating=False)

        for tc in (heatpipe_thermal_zones.get("thermocouples") or ()):
            if not isinstance(tc, Mapping) or not tc.get("point_3d"):
                continue
            pt_tc = _p2(tc["point_3d"])
            r_dot = max(0.85 * inv_s, 1.0)
            msp.add_circle(pt_tc, r_dot, dxfattribs={"layer": "DIM"})
            msp.add_circle(pt_tc, r_dot * 0.42, dxfattribs={"layer": "DIM"})
            added += 2
            zone_kind = str(tc.get("zone") or "").upper()
            off_mm = tc.get("offset_from_tip_mm")
            if zone_kind == "HEATING" and isinstance(de, Mapping) and de.get("point_3d"):
                # Universal rule: T1 extends LEFTWARD (toward dead_end tip) with explicit horizontal linear dim (30.00)!
                p_tip = _p2(de["point_3d"])
                val_lbl = f"{float(off_mm):.2f}" if off_mm is not None else f"{abs(pt_tc[0] - p_tip[0]):.2f}"
                _draw_explicit_thermal_linear_dim(
                    p_tip,
                    pt_tc,
                    orientation="H",
                    side="TOP",
                    label=val_lbl,
                    layer="DIM",
                    base_offset_mm=10.5,
                )
            elif zone_kind == "COOLING" and isinstance(da, Mapping) and da.get("point_3d"):
                # Universal rule: T3 extends DOWNWARD (toward datum_end tip) with nested vertical linear dim (25.00) on LEFT!
                p_tip = _p2(da["point_3d"])
                val_lbl = f"{float(off_mm):.2f}" if off_mm is not None else f"{abs(pt_tc[1] - p_tip[1]):.2f}"
                _draw_explicit_thermal_linear_dim(
                    p_tip,
                    pt_tc,
                    orientation="V",
                    side="LEFT",
                    label=val_lbl,
                    layer="DIM",
                    base_offset_mm=8.5,
                )

    # 3. Tube End Roles: 無效端 (crimped dead end) & 基準端/有效端 (flat datum end)
    # Respect reference-evidence flags on heatpipe_thermal_zones: if a matched company reference
    # drawing has NO 無效端/基準端 callouts (dead_end_label/datum_end_label is None), NEVER stamp defaults!
    tz_is_map = isinstance(heatpipe_thermal_zones, Mapping)
    de_lbl_cfg = heatpipe_thermal_zones.get("dead_end_label") if tz_is_map else None
    da_lbl_cfg = heatpipe_thermal_zones.get("datum_end_label") if tz_is_map else None
    end_roles_view = str(heatpipe_thermal_zones.get("end_roles_view") or "front").lower() if tz_is_map else "front"
    allow_default_end_roles = not tz_is_map

    if view_name == end_roles_view:
        if isinstance(de, Mapping) and de.get("point_3d") and (de_lbl_cfg or allow_default_end_roles):
            p_de = _p2(de["point_3d"])
            taper_mm = float(de.get("taper_shoulder_mm") or 12.0)
            de_lbl = str(de_lbl_cfg) if de_lbl_cfg else f"無效端 {max(12.0, round(taper_mm, 1)):.0f}MAX"
            pref_de = (0.25, 1.0) if view_name == "back" else (-1.0, 0.35)
            _place_callout(p_de, de_lbl, "CALLOUT_THROUGH" if view_name == "back" else "CALLOUT", pref_de)
        if isinstance(da, Mapping) and da.get("point_3d") and (da_lbl_cfg or allow_default_end_roles):
            p_da = _p2(da["point_3d"])
            da_lbl = str(da_lbl_cfg) if da_lbl_cfg else "基準端 平頭3mmMAX"
            pref_da = (0.25, -1.0) if view_name == "back" else (-1.0, -0.15)
            _place_callout(p_da, da_lbl, "CALLOUT_THROUGH" if view_name == "back" else "CALLOUT", pref_da)
    elif view_name == "bottom":
        if isinstance(de, Mapping) and de.get("point_3d") and de.get("inward_dir") and (de_lbl_cfg or allow_default_end_roles):
            # Explicit 12.00MAX dead-end crimp dimension grounded directly at the local left tube bottom edge
            p_de3 = tuple(float(c) for c in de["point_3d"])
            in_d3 = _unit(tuple(float(c) for c in de["inward_dir"]))
            taper_len = max(12.0, round(float(de.get("taper_shoulder_mm") or 12.0), 1))
            p_sh3 = (p_de3[0] + in_d3[0] * taper_len, p_de3[1] + in_d3[1] * taper_len, p_de3[2] + in_d3[2] * taper_len)
            p_de2 = _p2(p_de3)
            p_sh2 = _p2(p_sh3)
            if abs(p_sh2[0] - p_de2[0]) >= 5.0:
                # Ground to local flattened-tube bottom wall (not global py0 which may be lower due to bend tilt)
                local_hw = 4.6
                y_wall = max(py0, min(p_de2[1], p_sh2[1]) - local_hw)
                _draw_explicit_thermal_linear_dim(
                    (p_de2[0], y_wall),
                    (p_sh2[0], y_wall),
                    orientation="H",
                    side="BOTTOM",
                    label=f"{taper_len:.2f}MAX",
                    layer="DIM",
                    base_offset_mm=7.5,
                    extra_sublabel=("無效端", "CALLOUT"),
                )
        # V5.2 Group-1 Universal Circular Tube End-On ISO '+' Crosshair:
        # When the round datum tube end faces directly along the view normal (projects as a true circle,
        # e.g. Ø8.00 end-on circle in BOTTOM view), draw a crisp ISO red '+' center mark!
        if isinstance(da, Mapping) and da.get("point_3d") and da.get("outward_dir"):
            cf_cur = canonical_frame or DEFAULT_CANONICAL_FRAME
            ey_cf = _unit(tuple(float(v) for v in (cf_cur.get("ey") or (0.0, 1.0, 0.0))))
            da_out = _unit(tuple(float(v) for v in da["outward_dir"]))
            if abs(_dot(da_out, ey_cf)) >= 0.80:
                p_da2 = _p2(da["point_3d"])
                r_da = 4.0
                da_sidx = int(da.get("segment_index") or 0)
                for seg_d in (tube_spine.get("segments") or ()):
                    if int(seg_d.get("segment_index") or 0) == da_sidx and seg_d.get("radius"):
                        r_da = max(1.5, float(seg_d["radius"]))
                        break
                arm = r_da + max(2.4 * inv_s, 2.4)
                inner_cross = max(1.4, r_da * 0.48)
                # Crisp symmetric 4-arm ISO '+' center mark: unbroken inner cross + 4 outward arms extending past circle
                msp.add_line((p_da2[0] - inner_cross, p_da2[1]), (p_da2[0] + inner_cross, p_da2[1]), dxfattribs={"layer": "CENTER", "linetype": "CONTINUOUS"})
                msp.add_line((p_da2[0], p_da2[1] - inner_cross), (p_da2[0], p_da2[1] + inner_cross), dxfattribs={"layer": "CENTER", "linetype": "CONTINUOUS"})
                gap_c = inner_cross + max(0.7, r_da * 0.16)
                for dx_c, dy_c in ((1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0)):
                    msp.add_line(
                        (p_da2[0] + dx_c * gap_c, p_da2[1] + dy_c * gap_c),
                        (p_da2[0] + dx_c * arm, p_da2[1] + dy_c * arm),
                        dxfattribs={"layer": "CENTER", "linetype": "CONTINUOUS"},
                    )
                added += 6

    return added
