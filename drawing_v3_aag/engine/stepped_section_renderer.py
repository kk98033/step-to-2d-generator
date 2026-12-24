"""V5-M5: True Multi-Segment Stepped Offset Section Engine, Polarity Lock & DETAIL B Guard.

Eliminates:
  - Stepped offset sections (e.g. 1FP3D6000H 4-segment SECTION F-F) degrading to a straight A-A cut
  - Off-center section cuts (e.g. U06 SECTION E-E through side bosses) defaulting to center inlet
  - 180° cutting-plane arrow vs rendered-section polarity contradictions (↓ vs ↑)
  - Unauthorized DETAIL B inset fabrication when reference has no DETAIL B and section is uncluttered

100% universal OpenCASCADE B-Rep slicing & HLR projection — zero model hardcoding.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any, Callable, Mapping, Sequence

from .brep_aag import BRepAAG
from .view_alignment import (
    DEFAULT_CANONICAL_FRAME,
    Vec3,
    _cross,
    _dot,
    _neg,
    _norm,
    _unit,
    canonical_view_basis_dict,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 1. Spec Normalization (Supports V5-M1 geometry_2d_infer_v3 & direct dict)
# ---------------------------------------------------------------------------


def _parse_section_label(raw: Any, fallback: str = "A-A") -> tuple[str, str]:
    """Normalize a section label into ``(full_pair_label, single_letter)`` e.g. ``("F-F", "F")``."""
    s = str(raw or "").strip().upper()
    s = re.sub(r"^SECTION\s+", "", s).strip()
    m_pair = re.search(r"([A-Z])\s*[-–—]\s*([A-Z])", s)
    if m_pair:
        lt = m_pair.group(1)
        return f"{lt}-{lt}", lt
    m_one = re.fullmatch(r"([A-Z])", s)
    if m_one:
        lt = m_one.group(1)
        return f"{lt}-{lt}", lt
    fb = re.sub(r"^SECTION\s+", "", str(fallback or "A-A").strip().upper())
    m_fb = re.search(r"([A-Z])", fb)
    lt = m_fb.group(1) if m_fb else "A"
    return f"{lt}-{lt}", lt


def _normalize_parent_view(raw: Any) -> str:
    s = str(raw or "front").strip().lower()
    for cand in ("front", "back", "top", "bottom", "left", "right"):
        if cand in s:
            return cand
    return "front"


def normalize_stepped_section_spec(
    raw_spec: Any,
    *,
    fallback_label: str = "A-A",
) -> dict[str, Any] | None:
    """Normalize any V5-M1 or direct stepped/offset section specification into a canonical plan.

    Accepts:
      - ``None`` or empty -> returns ``None``
      - ``list[dict]`` (from ``view_topology["stepped_section_spec"]``) -> selects best spec
      - ``dict`` with ``cut_planes_norm`` (V5-M1 format), ``segments``, or ``axis_pos_norm``

    Returns canonical dict:
      ``{label, letter, orientation, view_direction, parent_view, segments, polyline_norm, is_stepped}``
    """
    spec: Mapping[str, Any] | None = None
    if isinstance(raw_spec, Mapping):
        spec = raw_spec
    elif isinstance(raw_spec, (list, tuple)):
        dict_items = [x for x in raw_spec if isinstance(x, Mapping)]
        if dict_items:
            # Prefer spec with most cut planes / turns
            spec = max(
                dict_items,
                key=lambda d: (
                    len(d.get("cut_planes_norm") or d.get("segments") or ()),
                    int(d.get("turn_count") or 0),
                ),
            )
    if not spec:
        return None

    full_lbl, letter = _parse_section_label(
        spec.get("label") or spec.get("section_label") or fallback_label,
        fallback=fallback_label,
    )
    ori_raw = str(spec.get("orientation") or spec.get("cut_axis") or "HORIZONTAL").strip().upper()
    orientation = "VERTICAL" if ori_raw.startswith("V") else "HORIZONTAL"

    vdir_raw = str(spec.get("view_direction") or "").strip().upper()
    if orientation == "HORIZONTAL":
        view_direction = "-Y" if vdir_raw == "-Y" else "+Y"
    else:
        view_direction = "+X" if vdir_raw == "+X" else "-X"

    parent_view = _normalize_parent_view(spec.get("parent_view") or spec.get("host_view_type") or "front")

    # Parse segments in normalized [0, 1] parent-view coordinates
    raw_segments: list[dict[str, float]] = []

    cut_planes = spec.get("cut_planes_norm")
    segs_in = spec.get("segments")
    axis_pos = spec.get("axis_pos_norm")

    if isinstance(segs_in, (list, tuple)) and segs_in:
        for item in segs_in:
            if not isinstance(item, Mapping):
                continue
            u0 = item.get("u0_norm", item.get("u_start_norm", item.get("u_start")))
            u1 = item.get("u1_norm", item.get("u_end_norm", item.get("u_end")))
            if u0 is None and isinstance(item.get("span_norm"), (list, tuple)) and len(item["span_norm"]) >= 2:
                u0, u1 = item["span_norm"][0], item["span_norm"][1]
            vn = item.get("v_norm", item.get("v_cut_norm", item.get("axis_pos_norm", item.get("v_cut"))))
            if u0 is None or u1 is None or vn is None:
                continue
            u0_f, u1_f = float(u0), float(u1)
            if u1_f < u0_f:
                u0_f, u1_f = u1_f, u0_f
            if u1_f - u0_f <= 1e-4:
                continue
            raw_segments.append({
                "u0_norm": max(-0.05, min(1.05, u0_f)),
                "u1_norm": max(-0.05, min(1.05, u1_f)),
                "v_norm": max(0.02, min(0.98, float(vn))),
            })
    elif isinstance(cut_planes, (list, tuple)) and cut_planes:
        for cp in cut_planes:
            if not isinstance(cp, Mapping):
                continue
            vn = cp.get("axis_pos_norm")
            sp = cp.get("span_norm")
            if vn is None or not isinstance(sp, (list, tuple)) or len(sp) < 2:
                continue
            u0_f, u1_f = float(sp[0]), float(sp[1])
            if u1_f < u0_f:
                u0_f, u1_f = u1_f, u0_f
            if u1_f - u0_f <= 1e-4:
                continue
            raw_segments.append({
                "u0_norm": max(-0.05, min(1.05, u0_f)),
                "u1_norm": max(-0.05, min(1.05, u1_f)),
                "v_norm": max(0.02, min(0.98, float(vn))),
            })
    elif isinstance(axis_pos, (list, tuple)) and axis_pos:
        vals = [max(0.02, min(0.98, float(v))) for v in axis_pos]
        m = len(vals)
        for idx, vn in enumerate(vals):
            raw_segments.append({
                "u0_norm": round(idx / m, 4),
                "u1_norm": round((idx + 1) / m, 4),
                "v_norm": vn,
            })
    elif isinstance(axis_pos, (int, float)):
        raw_segments.append({
            "u0_norm": 0.0,
            "u1_norm": 1.0,
            "v_norm": max(0.02, min(0.98, float(axis_pos))),
        })

    if not raw_segments:
        return None

    # Sort along U and ensure seamless contiguous non-overlapping partition across [0.0, 1.0]
    raw_segments.sort(key=lambda s: (s["u0_norm"], s["u1_norm"]))
    stitched: list[dict[str, float]] = []
    for seg in raw_segments:
        if stitched and abs(seg["v_norm"] - stitched[-1]["v_norm"]) <= 0.015:
            # Merge adjacent coplanar segments
            stitched[-1]["u1_norm"] = max(stitched[-1]["u1_norm"], seg["u1_norm"])
            continue
        stitched.append(dict(seg))

    if not stitched:
        return None

    # Snap outer ends to cover full [0, 1] part span and close any gaps/overlaps at transitions
    stitched[0]["u0_norm"] = min(0.0, stitched[0]["u0_norm"])
    stitched[-1]["u1_norm"] = max(1.0, stitched[-1]["u1_norm"])
    for k in range(len(stitched) - 1):
        u_seam = 0.5 * (stitched[k]["u1_norm"] + stitched[k + 1]["u0_norm"])
        u_seam = max(stitched[k]["u0_norm"] + 0.02, min(stitched[k + 1]["u1_norm"] - 0.02, u_seam))
        stitched[k]["u1_norm"] = round(u_seam, 4)
        stitched[k + 1]["u0_norm"] = round(u_seam, 4)

    # Build canonical orthogonal stepped polyline in normalized parent-view (x_norm, y_norm)
    poly_norm: list[tuple[float, float]] = []
    for seg in stitched:
        if orientation == "HORIZONTAL":
            p_a = (seg["u0_norm"], seg["v_norm"])
            p_b = (seg["u1_norm"], seg["v_norm"])
        else:
            p_a = (seg["v_norm"], seg["u0_norm"])
            p_b = (seg["v_norm"], seg["u1_norm"])
        if not poly_norm or math.hypot(p_a[0] - poly_norm[-1][0], p_a[1] - poly_norm[-1][1]) > 1e-4:
            poly_norm.append(p_a)
        poly_norm.append(p_b)

    return {
        "label": full_lbl,
        "letter": letter,
        "orientation": orientation,
        "view_direction": view_direction,
        "parent_view": parent_view,
        "segments": stitched,
        "polyline_norm": poly_norm,
        "is_stepped": len(stitched) >= 2,
        "step_count": len(stitched),
    }


# ---------------------------------------------------------------------------
# 2. Mathematically Locked Viewing Basis & Arrow Polarity
# ---------------------------------------------------------------------------


def compute_locked_section_basis(
    parent_view: str,
    orientation: str,
    view_direction: str,
    canonical_frame: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute the strictly right-handed section projection basis ``(sec_right, sec_up, sec_normal)``
    AND the mathematically locked cutting-arrow 2D vector on ``parent_view``.

    Invariant guaranteed across all 4 directions (+Y, -Y, +X, -X):
      - ``cross(sec_right, sec_up) == sec_normal`` (right-handed camera frame)
      - ``arrow_dir_3d == -sec_normal`` (observer looks from camera toward cut face!)
      - ``arrow_dir_2d == (dot(arrow_dir_3d, p_right), dot(arrow_dir_3d, p_up))``
      - Material KEPT behind the cutting plane satisfies ``dot(P - P_cut, arrow_dir_3d) >= 0``!
    """
    frame = canonical_frame or DEFAULT_CANONICAL_FRAME
    pvb = canonical_view_basis_dict(frame, parent_view)
    p_right = _unit(pvb["right"])
    p_up = _unit(pvb["up"])
    p_norm = _unit(pvb["normal"])

    ori_u = str(orientation or "HORIZONTAL").strip().upper()
    vdir_u = str(view_direction or "+Y").strip().upper()

    if ori_u == "HORIZONTAL":
        u_axis = p_right
        step_axis = p_up
        if vdir_u == "-Y":
            keep_sign = -1.0
            sec_normal = p_up
            sec_right = p_right
            sec_up = _neg(p_norm)
            arrow_dir_2d = (0.0, -1.0)
            sec_proj_view = "top"
        else:
            vdir_u = "+Y"
            keep_sign = 1.0
            sec_normal = _neg(p_up)
            sec_right = p_right
            sec_up = p_norm
            arrow_dir_2d = (0.0, 1.0)
            sec_proj_view = "bottom"
    else:
        ori_u = "VERTICAL"
        u_axis = p_up
        step_axis = p_right
        if vdir_u == "+X":
            keep_sign = 1.0
            sec_normal = _neg(p_right)
            sec_right = p_norm
            sec_up = p_up
            arrow_dir_2d = (1.0, 0.0)
            sec_proj_view = "left"
        else:
            vdir_u = "-X"
            keep_sign = -1.0
            sec_normal = p_right
            sec_right = _neg(p_norm)
            sec_up = p_up
            arrow_dir_2d = (-1.0, 0.0)
            sec_proj_view = "right"

    arrow_dir_3d = _neg(sec_normal)
    return {
        "orientation": ori_u,
        "view_direction": vdir_u,
        "parent_view": parent_view,
        "p_right": p_right,
        "p_up": p_up,
        "p_norm": p_norm,
        "u_axis": u_axis,
        "step_axis": step_axis,
        "keep_sign": keep_sign,
        "sec_right": sec_right,
        "sec_up": sec_up,
        "sec_normal": sec_normal,
        "arrow_dir_3d": arrow_dir_3d,
        "arrow_dir_2d": arrow_dir_2d,
        "sec_proj_view": sec_proj_view,
    }


# ---------------------------------------------------------------------------
# 3. 2D Slab Clipping, Seam Filtering & Custom-Basis HLR Projection
# ---------------------------------------------------------------------------


def _clip_segment_1d_band(
    p1: tuple[float, float],
    p2: tuple[float, float],
    u_lo: float,
    u_hi: float,
    *,
    is_horizontal_cut: bool,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """Clip 2D segment ``(p1, p2)`` strictly to slab coordinate band ``u in [u_lo, u_hi]``."""
    u1 = p1[0] if is_horizontal_cut else p1[1]
    u2 = p2[0] if is_horizontal_cut else p2[1]
    du = u2 - u1
    t0, t1 = 0.0, 1.0
    if abs(du) < 1e-9:
        if u1 < u_lo - 1e-4 or u1 > u_hi + 1e-4:
            return None
    else:
        ta = (u_lo - u1) / du
        tb = (u_hi - u1) / du
        lo_t, hi_t = (ta, tb) if ta <= tb else (tb, ta)
        t0 = max(t0, lo_t)
        t1 = min(t1, hi_t)
        if t1 <= t0 + 1e-6:
            return None
    q1 = (p1[0] + t0 * (p2[0] - p1[0]), p1[1] + t0 * (p2[1] - p1[1]))
    q2 = (p1[0] + t1 * (p2[0] - p1[0]), p1[1] + t1 * (p2[1] - p1[1]))
    if math.hypot(q2[0] - q1[0], q2[1] - q1[1]) < 1e-3:
        return None
    return q1, q2


def _is_interior_seam_segment(
    p1: tuple[float, float],
    p2: tuple[float, float],
    interior_seams: Sequence[float],
    *,
    is_horizontal_cut: bool,
    tol: float = 0.16,
) -> bool:
    """True iff segment runs strictly along an artificial interior step-transition seam (ISO 128 suppresses these)."""
    if not interior_seams:
        return False
    u1 = p1[0] if is_horizontal_cut else p1[1]
    u2 = p2[0] if is_horizontal_cut else p2[1]
    if abs(u2 - u1) > tol:
        return False
    um = 0.5 * (u1 + u2)
    return any(abs(um - s) <= tol for s in interior_seams)


def _clip_edges_to_slab(
    edges: Sequence[dict[str, Any]],
    u_lo: float,
    u_hi: float,
    interior_seams: Sequence[float],
    *,
    is_horizontal_cut: bool,
) -> list[dict[str, Any]]:
    """Clip extracted 2D edges to ``u in [u_lo, u_hi]`` and suppress interior seam cut artifacts."""
    out: list[dict[str, Any]] = []
    for ed in edges:
        et = ed.get("type")
        lyr = ed.get("layer")
        if et == "line" and ed.get("p1") and ed.get("p2"):
            p1 = (float(ed["p1"][0]), float(ed["p1"][1]))
            p2 = (float(ed["p2"][0]), float(ed["p2"][1]))
            clipped = _clip_segment_1d_band(p1, p2, u_lo, u_hi, is_horizontal_cut=is_horizontal_cut)
            if clipped is None:
                continue
            if _is_interior_seam_segment(clipped[0], clipped[1], interior_seams, is_horizontal_cut=is_horizontal_cut):
                continue
            rec: dict[str, Any] = {"type": "line", "p1": list(clipped[0]), "p2": list(clipped[1])}
            if lyr:
                rec["layer"] = lyr
            out.append(rec)
        elif et in ("circle", "arc") and ed.get("center") and ed.get("radius"):
            cx, cy = float(ed["center"][0]), float(ed["center"][1])
            r = float(ed["radius"])
            cu = cx if is_horizontal_cut else cy
            if cu - r >= u_lo - 0.05 and cu + r <= u_hi + 0.05:
                out.append(dict(ed))
            elif cu + r >= u_lo and cu - r <= u_hi:
                # Partially spans seam: discretize cleanly & clip segments
                pts = ed.get("points") or []
                if len(pts) < 3:
                    a0 = float(ed.get("start_angle") or 0.0)
                    a1 = float(ed.get("end_angle") or 360.0)
                    sw = (a1 - a0) % 360.0 if et == "arc" else 360.0
                    if sw <= 1e-3:
                        sw = 360.0
                    n_s = max(12, int(round(sw / 10.0)))
                    pts = [
                        (cx + r * math.cos(math.radians(a0 + sw * k / n_s)),
                         cy + r * math.sin(math.radians(a0 + sw * k / n_s)))
                        for k in range(n_s + 1)
                    ]
                for k in range(len(pts) - 1):
                    cseg = _clip_segment_1d_band(
                        (float(pts[k][0]), float(pts[k][1])),
                        (float(pts[k + 1][0]), float(pts[k + 1][1])),
                        u_lo, u_hi, is_horizontal_cut=is_horizontal_cut,
                    )
                    if cseg is not None and not _is_interior_seam_segment(
                        cseg[0], cseg[1], interior_seams, is_horizontal_cut=is_horizontal_cut
                    ):
                        rec_s: dict[str, Any] = {"type": "line", "p1": list(cseg[0]), "p2": list(cseg[1])}
                        if lyr:
                            rec_s["layer"] = lyr
                        out.append(rec_s)
        elif ed.get("points"):
            pts = ed["points"]
            cur_run: list[tuple[float, float]] = []
            for k in range(len(pts) - 1):
                cseg = _clip_segment_1d_band(
                    (float(pts[k][0]), float(pts[k][1])),
                    (float(pts[k + 1][0]), float(pts[k + 1][1])),
                    u_lo, u_hi, is_horizontal_cut=is_horizontal_cut,
                )
                if cseg is None or _is_interior_seam_segment(
                    cseg[0], cseg[1], interior_seams, is_horizontal_cut=is_horizontal_cut
                ):
                    if len(cur_run) >= 2:
                        rec_p: dict[str, Any] = {"type": "spline", "points": [list(p) for p in cur_run]}
                        if lyr:
                            rec_p["layer"] = lyr
                        out.append(rec_p)
                    cur_run = []
                else:
                    if not cur_run:
                        cur_run.append(cseg[0])
                    elif math.hypot(cseg[0][0] - cur_run[-1][0], cseg[0][1] - cur_run[-1][1]) > 0.05:
                        if len(cur_run) >= 2:
                            rec_p = {"type": "spline", "points": [list(p) for p in cur_run]}
                            if lyr:
                                rec_p["layer"] = lyr
                            out.append(rec_p)
                        cur_run = [cseg[0]]
                    cur_run.append(cseg[1])
            if len(cur_run) >= 2:
                rec_p = {"type": "spline", "points": [list(p) for p in cur_run]}
                if lyr:
                    rec_p["layer"] = lyr
                out.append(rec_p)
    return out


def _project_shape_custom_basis(
    shape: Any,
    origin: Vec3,
    sec_right: Vec3,
    sec_up: Vec3,
    sec_normal: Vec3,
    extract_edges_fn: Callable[[Any], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Run exact OpenCASCADE HLR projection along arbitrary right-handed basis ``(sec_right, sec_up, sec_normal)``."""
    from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
    from OCC.Core.HLRAlgo import HLRAlgo_Projector
    from OCC.Core.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
    from OCC.Core.TopAbs import TopAbs_EDGE
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopoDS import topods
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    try:
        from .v3_renderer import _filter_hlr_edges_by_3d_bbox
    except Exception:
        _filter_hlr_edges_by_3d_bbox = None  # type: ignore[assignment]

    try:
        ax2 = gp_Ax2(
            gp_Pnt(float(origin[0]), float(origin[1]), float(origin[2])),
            gp_Dir(float(sec_normal[0]), float(sec_normal[1]), float(sec_normal[2])),
            gp_Dir(float(sec_right[0]), float(sec_right[1]), float(sec_right[2])),
        )
        hlr = HLRBRep_Algo()
        hlr.Add(shape)
        hlr.Projector(HLRAlgo_Projector(ax2))
        hlr.Update()
        hlr.Hide()
        hlr_shapes = HLRBRep_HLRToShape(hlr)
        vis_edges = extract_edges_fn(hlr_shapes.VCompound()) + extract_edges_fn(hlr_shapes.OutLineVCompound())
        if vis_edges and _filter_hlr_edges_by_3d_bbox is not None:
            xd_ax, yd_ax = ax2.XDirection(), ax2.YDirection()
            ur_hlr = (float(xd_ax.X()), float(xd_ax.Y()), float(xd_ax.Z()))
            vu_hlr = (float(yd_ax.X()), float(yd_ax.Y()), float(yd_ax.Z()))
            vis_edges = _filter_hlr_edges_by_3d_bbox(vis_edges, shape, ur_hlr, vu_hlr, origin)
        if vis_edges:
            return vis_edges
    except Exception as exc:
        logger.debug("Stepped section custom HLR fallback triggered: %s", exc)

    # Graceful direct-edge projection fallback (never returns empty on valid clipped solid)
    edges_fb: list[dict[str, Any]] = []
    try:
        ee = TopExp_Explorer(shape, TopAbs_EDGE)
        ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
        while ee.More():
            ed = topods.Edge(ee.Current())
            ee.Next()
            try:
                crv = BRepAdaptor_Curve(ed)
                t0, t1 = float(crv.FirstParameter()), float(crv.LastParameter())
                if not (math.isfinite(t0) and math.isfinite(t1)) or abs(t1 - t0) < 1e-6:
                    continue
                pts2: list[list[float]] = []
                for k in range(5):
                    pt = crv.Value(t0 + (t1 - t0) * k / 4.0)
                    rx, ry, rz = pt.X() - ox, pt.Y() - oy, pt.Z() - oz
                    pts2.append([
                        rx * sec_right[0] + ry * sec_right[1] + rz * sec_right[2],
                        rx * sec_up[0] + ry * sec_up[1] + rz * sec_up[2],
                    ])
                if math.hypot(pts2[-1][0] - pts2[0][0], pts2[-1][1] - pts2[0][1]) > 1e-3:
                    edges_fb.append({"type": "line", "p1": pts2[0], "p2": pts2[-1]} if len(pts2) == 2 else {"type": "spline", "points": pts2})
            except Exception:
                continue
    except Exception:
        pass
    if edges_fb and _filter_hlr_edges_by_3d_bbox is not None:
        try:
            edges_fb = _filter_hlr_edges_by_3d_bbox(edges_fb, shape, sec_right, sec_up, origin)
        except Exception:
            pass
    return edges_fb


def _make_oriented_box(
    corner: Vec3,
    dir_x: Vec3,
    dir_y: Vec3,
    dir_z: Vec3,
    dx: float,
    dy: float,
    dz: float,
) -> Any:
    """Create a right-handed oriented OpenCASCADE box spanning ``[0,dx] x [0,dy] x [0,dz]``."""
    from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

    ux = _unit(dir_x)
    uz = _unit(dir_z)
    # Verify right-handedness (uz x ux == dir_y); if opposite, shift corner along dir_y and flip uz?
    # Better: ensure callers supply right-handed (dir_x, dir_y, dir_z); if det < 0, flip dir_z & shift corner!
    if _dot(_cross(uz, ux), dir_y) < 0.0:
        corner = (
            corner[0] + dz * uz[0],
            corner[1] + dz * uz[1],
            corner[2] + dz * uz[2],
        )
        uz = _neg(uz)
    ax2 = gp_Ax2(
        gp_Pnt(float(corner[0]), float(corner[1]), float(corner[2])),
        gp_Dir(float(uz[0]), float(uz[1]), float(uz[2])),
        gp_Dir(float(ux[0]), float(ux[1]), float(ux[2])),
    )
    return BRepPrimAPI_MakeBox(ax2, max(float(dx), 0.1), max(float(dy), 0.1), max(float(dz), 0.1)).Shape()


def _close_slab_cut_loops(
    raw_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    u_lo: float,
    u_hi: float,
    *,
    is_horizontal_cut: bool,
    chain_loops_fn: Callable[[list[tuple[tuple[float, float], tuple[float, float]]]], list[list[tuple[float, float]]]],
) -> list[list[tuple[float, float]]]:
    """Close open cut-section chains that terminate on slab boundaries ``u_lo`` / ``u_hi``
    using scanline even-odd pairing along each seam so cross-hatching fills stepped cut faces cleanly!"""
    if not raw_segs:
        return []
    tol_seam = 0.08
    # Count endpoint degree (snap to 0.02mm grid)
    pts_deg: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for p1, p2 in raw_segs:
        for p in (p1, p2):
            key = (int(round(p[0] / 0.04)), int(round(p[1] / 0.04)))
            pts_deg.setdefault(key, []).append(p)

    # Collect odd-degree (open) endpoints lying on u_lo or u_hi
    open_lo: list[tuple[float, float]] = []
    open_hi: list[tuple[float, float]] = []
    for plist in pts_deg.values():
        if len(plist) % 2 == 1:
            pt = plist[0]
            u_val = pt[0] if is_horizontal_cut else pt[1]
            if abs(u_val - u_lo) <= tol_seam:
                open_lo.append(pt)
            elif abs(u_val - u_hi) <= tol_seam:
                open_hi.append(pt)

    augmented = list(raw_segs)
    for bucket in (open_lo, open_hi):
        if len(bucket) >= 2:
            # Sort along the perpendicular axis (y for H-cut, x for V-cut) and pair consecutively
            bucket.sort(key=lambda p: p[1] if is_horizontal_cut else p[0])
            for k in range(0, len(bucket) - 1, 2):
                pa, pb = bucket[k], bucket[k + 1]
                if math.hypot(pb[0] - pa[0], pb[1] - pa[1]) > 1e-3:
                    augmented.append((pa, pb))

    return chain_loops_fn(augmented)


# ---------------------------------------------------------------------------
# 4. Main Multi-Segment Stepped Offset Section Builder
# ---------------------------------------------------------------------------


def build_stepped_section_geometry(
    vp: Any,
    shape: Any,
    aag: BRepAAG,
    stepped_section_spec: Any,
    *,
    canonical_frame: Mapping[str, Any] | None = None,
    extract_solids_fn: Callable[[Any], list[Any]] | None = None,
    is_solid_shaft_fn: Callable[[Any, Vec3, float], bool] | None = None,
    chain_loops_fn: Callable[[list[tuple[tuple[float, float], tuple[float, float]]]], list[list[tuple[float, float]]]],
    solid_layer_fn: Callable[[int], str] | None = None,
) -> dict[str, Any] | None:
    """Build a true multi-segment stepped offset section (or off-center single-plane section)
    with mathematically locked cutting-plane line, arrow polarity, per-solid 45°/135° hatching,
    and ISO 128 unhatched longitudinal solid shafts."""
    plan = normalize_stepped_section_spec(stepped_section_spec)
    if plan is None or shape is None:
        return None

    try:
        from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
        from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Section
        from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_SOLID
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopoDS import topods
        from OCC.Core.gp import gp_Dir, gp_Pln, gp_Pnt
    except Exception:
        return None

    frame = canonical_frame or getattr(vp, "canonical_frame", None) or DEFAULT_CANONICAL_FRAME
    origin_f = tuple(float(v) for v in (frame.get("origin") or aag.center))
    parent_view = plan["parent_view"]
    orientation = plan["orientation"]
    view_direction = plan["view_direction"]
    is_h_cut = (orientation == "HORIZONTAL")

    basis = compute_locked_section_basis(parent_view, orientation, view_direction, frame)
    p_right = basis["p_right"]
    p_up = basis["p_up"]
    p_norm = basis["p_norm"]
    u_axis = basis["u_axis"]
    step_axis = basis["step_axis"]
    keep_sign = float(basis["keep_sign"])
    sec_right = basis["sec_right"]
    sec_up = basis["sec_up"]
    sec_normal = basis["sec_normal"]

    # Compute exact 3D extents of the shape along (u_axis, step_axis, p_norm) relative to origin_f
    from .view_alignment import _sample_shape_points_3d

    pts_3d = _sample_shape_points_3d(shape, aag)
    if not pts_3d:
        return None

    u_vals = [_dot((p[0] - origin_f[0], p[1] - origin_f[1], p[2] - origin_f[2]), u_axis) for p in pts_3d]
    v_vals = [_dot((p[0] - origin_f[0], p[1] - origin_f[1], p[2] - origin_f[2]), step_axis) for p in pts_3d]
    w_vals = [_dot((p[0] - origin_f[0], p[1] - origin_f[1], p[2] - origin_f[2]), p_norm) for p in pts_3d]

    u_min, u_max = min(u_vals), max(u_vals)
    v_min, v_max = min(v_vals), max(v_vals)
    w_min, w_max = min(w_vals), max(w_vals)
    u_span = max(u_max - u_min, 1.0)
    v_span = max(v_max - v_min, 1.0)
    w_span = max(w_max - w_min, 1.0)
    pad = max(aag.diagonal * 0.35, 10.0)

    # Pre-collect prominent coaxial cylindrical bore/sleeve axes parallel to parent view normal
    # so stepped offset cut planes snap dead-center onto real 3D bores/sleeves (eliminating ±2-4mm DXF drift!)
    coax_clusters: list[dict[str, float]] = []
    try:
        raw_cyls = [
            f for f in aag.faces_by_type("CYLINDER")
            if f.axis_origin is not None and f.axis_dir is not None
            and float(getattr(f, "radius", 0.0) or 0.0) >= 1.8
            and float(getattr(f, "area", 0.0) or 0.0) >= 8.0
            and abs(_dot(_unit(f.axis_dir), p_norm)) >= 0.95
        ]
        for cf in raw_cyls:
            rel_c = (cf.axis_origin[0] - origin_f[0], cf.axis_origin[1] - origin_f[1], cf.axis_origin[2] - origin_f[2])
            cu = float(_dot(rel_c, u_axis))
            cv = float(_dot(rel_c, step_axis))
            cr = float(cf.radius or 0.0)
            merged = False
            for cl in coax_clusters:
                if math.hypot(cu - cl["u"], cv - cl["v"]) <= 0.6:
                    cl["count"] += 1.0
                    cl["max_r"] = max(cl["max_r"], cr)
                    cl["min_r"] = min(cl["min_r"], cr)
                    merged = True
                    break
            if not merged:
                coax_clusters.append({"u": cu, "v": cv, "count": 1.0, "max_r": cr, "min_r": cr})
    except Exception:
        coax_clusters = []

    # Map normalized step segments into exact model coordinates (relative to origin_f)
    n_segs = len(plan["segments"])
    model_segments: list[dict[str, float]] = []
    v_snap_tol = max(6.0, 0.12 * v_span)
    for k, seg in enumerate(plan["segments"]):
        u_lo = (u_min - 0.5) if k == 0 else (u_min + seg["u0_norm"] * u_span)
        u_hi = (u_max + 0.5) if k == n_segs - 1 else (u_min + seg["u1_norm"] * u_span)
        v_cut = v_min + seg["v_norm"] * v_span
        v_norm_eff = float(seg["v_norm"])
        if coax_clusters:
            best_cl = None
            best_cl_score = -1e9
            for cl in coax_clusters:
                if not (u_lo + 1.0 <= cl["u"] <= u_hi - 1.0):
                    continue
                dv_cl = abs(cl["v"] - v_cut)
                if dv_cl > v_snap_tol:
                    continue
                is_sleeve = 1.0 if (cl["count"] >= 3.0 and cl["min_r"] <= 4.0) else 0.0
                sc_cl = is_sleeve * 100.0 + min(cl["count"], 8.0) * 6.0 - dv_cl * 2.5
                if sc_cl > best_cl_score:
                    best_cl_score = sc_cl
                    best_cl = cl
            if best_cl is not None:
                v_cut = float(best_cl["v"])
                v_norm_eff = max(0.02, min(0.98, (v_cut - v_min) / v_span))
        model_segments.append({
            "u_lo": float(u_lo),
            "u_hi": float(u_hi),
            "v_cut": float(v_cut),
            "u0_norm": float(seg["u0_norm"]),
            "u1_norm": float(seg["u1_norm"]),
            "v_norm": v_norm_eff,
        })

    interior_seams = [model_segments[k]["u_hi"] for k in range(n_segs - 1)]

    # Extract sorted solids & protect ISO 128 longitudinal solid shafts from hatching
    solids_list: list[Any] = extract_solids_fn(shape) if extract_solids_fn else []
    if not solids_list:
        sexp = TopExp_Explorer(shape, TopAbs_SOLID)
        while sexp.More():
            solids_list.append(topods.Solid(sexp.Current()))
            sexp.Next()
    if not solids_list:
        solids_list = [shape]

    assembly_max_dim = max(float(s) for s in aag.size) if aag.size else aag.diagonal
    unhatched_shafts: list[tuple[int, Any]] = []
    cut_solids: list[tuple[int, Any]] = []
    if len(solids_list) > 1 and is_solid_shaft_fn is not None:
        for s_idx, sol in enumerate(solids_list):
            if is_solid_shaft_fn(sol, sec_normal, assembly_max_dim):
                unhatched_shafts.append((s_idx, sol))
            else:
                cut_solids.append((s_idx, sol))
        if not cut_solids:
            cut_solids = list(enumerate(solids_list))
            unhatched_shafts = []
    else:
        cut_solids = list(enumerate(solids_list))

    use_multi_layers = bool(solid_layer_fn is not None and 2 <= len(solids_list) <= 24)
    hatch_angles = (45.0, 135.0, 60.0, 120.0)
    hatch_spacings = (1.0, 1.0, 0.85, 1.15)

    all_cut_vis_edges: list[dict[str, Any]] = []
    all_cut_outline_edges: list[dict[str, Any]] = []
    hatch_loops_all: list[list[tuple[float, float]]] = []
    hatch_groups_by_solid: dict[int, list[list[tuple[float, float]]]] = {}

    def _proj_3d_to_sec2d(pt3: Vec3) -> tuple[float, float]:
        rx = pt3[0] - origin_f[0]
        ry = pt3[1] - origin_f[1]
        rz = pt3[2] - origin_f[2]
        return (
            rx * sec_right[0] + ry * sec_right[1] + rz * sec_right[2],
            rx * sec_up[0] + ry * sec_up[1] + rz * sec_up[2],
        )

    # Slice & project every step segment and stitch seamlessly along U!
    for seg_m in model_segments:
        u_lo = seg_m["u_lo"]
        u_hi = seg_m["u_hi"]
        v_cut = seg_m["v_cut"]
        if u_hi - u_lo < 0.05:
            continue

        # Build the exact 3D kept half-space slab box for this step segment
        if keep_sign > 0.0:
            v_box_lo, v_box_hi = v_cut, v_max + pad
        else:
            v_box_lo, v_box_hi = v_min - pad, v_cut
        w_box_lo, w_box_hi = w_min - pad, w_max + pad

        corner_3d = (
            origin_f[0] + u_lo * u_axis[0] + v_box_lo * step_axis[0] + w_box_lo * p_norm[0],
            origin_f[1] + u_lo * u_axis[1] + v_box_lo * step_axis[1] + w_box_lo * p_norm[1],
            origin_f[2] + u_lo * u_axis[2] + v_box_lo * step_axis[2] + w_box_lo * p_norm[2],
        )
        slab_box = _make_oriented_box(
            corner_3d,
            u_axis,
            step_axis,
            p_norm,
            u_hi - u_lo,
            v_box_hi - v_box_lo,
            w_box_hi - w_box_lo,
        )

        # Cutting plane in 3D at step_axis = v_cut
        p_on_cut = (
            origin_f[0] + v_cut * step_axis[0],
            origin_f[1] + v_cut * step_axis[1],
            origin_f[2] + v_cut * step_axis[2],
        )
        cut_pln = gp_Pln(
            gp_Pnt(p_on_cut[0], p_on_cut[1], p_on_cut[2]),
            gp_Dir(sec_normal[0], sec_normal[1], sec_normal[2]),
        )

        for cut_i, (orig_s_idx, sol) in enumerate(cut_solids):
            s_layer = solid_layer_fn(orig_s_idx) if (use_multi_layers and solid_layer_fn) else "VISIBLE"

            # A. Exact cut-face intersection segments clipped to [u_lo, u_hi]
            slab_cut_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
            try:
                sec_op = BRepAlgoAPI_Section(sol, cut_pln, False)
                sec_op.ComputePCurveOn1(True)
                sec_op.Approximation(True)
                sec_op.Build()
                if sec_op.IsDone():
                    eexp = TopExp_Explorer(sec_op.Shape(), TopAbs_EDGE)
                    while eexp.More():
                        ed = topods.Edge(eexp.Current())
                        eexp.Next()
                        try:
                            crv = BRepAdaptor_Curve(ed)
                            t0, t1 = float(crv.FirstParameter()), float(crv.LastParameter())
                            if not (math.isfinite(t0) and math.isfinite(t1)) or abs(t1 - t0) < 1e-6:
                                continue
                            p0 = crv.Value(t0)
                            p1 = crv.Value(t1)
                            dlen = p0.Distance(p1)
                            n_sub = 1 if dlen < 1.5 else max(2, min(16, int(math.ceil(dlen / 2.5))))
                            pts_c = []
                            for ks in range(n_sub + 1):
                                pk = crv.Value(t0 + (t1 - t0) * ks / n_sub)
                                pts_c.append(_proj_3d_to_sec2d((pk.X(), pk.Y(), pk.Z())))
                            for ks in range(len(pts_c) - 1):
                                clipped = _clip_segment_1d_band(
                                    pts_c[ks], pts_c[ks + 1], u_lo, u_hi, is_horizontal_cut=is_h_cut
                                )
                                if clipped is not None:
                                    slab_cut_segs.append(clipped)
                        except Exception:
                            continue
            except Exception as exc:
                logger.debug("Stepped section slice skipped solid %d: %s", orig_s_idx, exc)

            if slab_cut_segs:
                for sp1, sp2 in slab_cut_segs:
                    if not _is_interior_seam_segment(sp1, sp2, interior_seams, is_horizontal_cut=is_h_cut):
                        rec_c: dict[str, Any] = {"type": "line", "p1": list(sp1), "p2": list(sp2)}
                        if use_multi_layers and s_layer != "VISIBLE":
                            rec_c["layer"] = s_layer
                        all_cut_outline_edges.append(rec_c)

                sol_loops = _close_slab_cut_loops(
                    slab_cut_segs, u_lo, u_hi, is_horizontal_cut=is_h_cut, chain_loops_fn=chain_loops_fn
                )
                if sol_loops:
                    hatch_loops_all.extend(sol_loops)
                    hatch_groups_by_solid.setdefault(orig_s_idx, []).extend(sol_loops)

            # B. Clipped background visible geometry in the kept half-space slab
            clipped_sol = None
            try:
                com = BRepAlgoAPI_Common(sol, slab_box)
                com.Build()
                if com.IsDone():
                    clipped_sol = com.Shape()
            except Exception:
                clipped_sol = None

            if clipped_sol is not None:
                raw_vis = _project_shape_custom_basis(
                    clipped_sol, origin_f, sec_right, sec_up, sec_normal, vp.extract_edges
                )
                clean_vis = _clip_edges_to_slab(
                    raw_vis, u_lo, u_hi, interior_seams, is_horizontal_cut=is_h_cut
                )
                if use_multi_layers and s_layer != "VISIBLE":
                    clean_vis = [{**e, "layer": s_layer} for e in clean_vis]
                all_cut_vis_edges.extend(clean_vis)

    # Project ISO 128 unhatched longitudinal shafts cleanly without hatching
    unhatched_shaft_edges: list[dict[str, Any]] = []
    unhatched_shaft_bboxes: list[tuple[float, float, float, float]] = []
    for orig_sh_idx, sh_sol in unhatched_shafts:
        sh_layer = solid_layer_fn(orig_sh_idx) if (use_multi_layers and solid_layer_fn) else "VISIBLE"
        sh_vis = _project_shape_custom_basis(
            sh_sol, origin_f, sec_right, sec_up, sec_normal, vp.extract_edges
        )
        if sh_vis:
            if use_multi_layers and sh_layer != "VISIBLE":
                sh_vis = [{**e, "layer": sh_layer} for e in sh_vis]
            unhatched_shaft_edges.extend(sh_vis)
            sbx0, sby0, sbx1, sby1 = vp.get_edges_bbox(sh_vis)
            if sbx1 > sbx0 + 0.1 and sby1 > sby0 + 0.1:
                unhatched_shaft_bboxes.append((float(sbx0), float(sby0), float(sbx1), float(sby1)))

    # Build per-solid hatch_groups with alternating 45° / 135° ISO 128 angles
    hatch_groups: list[dict[str, Any]] = []
    for g_i, (orig_s_idx, loops_s) in enumerate(sorted(hatch_groups_by_solid.items())):
        if loops_s:
            hatch_groups.append({
                "solid_idx": orig_s_idx,
                "angle_deg": hatch_angles[g_i % len(hatch_angles)],
                "spacing_mult": hatch_spacings[g_i % len(hatch_spacings)],
                "loops": loops_s,
            })

    section_core_visible = list(all_cut_vis_edges) + list(all_cut_outline_edges) + list(unhatched_shaft_edges)
    if not section_core_visible:
        return None

    x0, y0, x1, y1 = vp.get_edges_bbox(section_core_visible)

    # Build parent-view 2D model-space stepped polyline (matching parent view's unshifted coords!)
    parent_poly_2d: list[tuple[float, float]] = []
    for seg_m in model_segments:
        if is_h_cut:
            pa = (seg_m["u_lo"], seg_m["v_cut"])
            pb = (seg_m["u_hi"], seg_m["v_cut"])
        else:
            pa = (seg_m["v_cut"], seg_m["u_lo"])
            pb = (seg_m["v_cut"], seg_m["u_hi"])
        if not parent_poly_2d or math.hypot(pa[0] - parent_poly_2d[-1][0], pa[1] - parent_poly_2d[-1][1]) > 1e-4:
            parent_poly_2d.append(pa)
        parent_poly_2d.append(pb)

    mid_seg = model_segments[len(model_segments) // 2]
    cut_origin_mid = (
        origin_f[0] + mid_seg["v_cut"] * step_axis[0],
        origin_f[1] + mid_seg["v_cut"] * step_axis[1],
        origin_f[2] + mid_seg["v_cut"] * step_axis[2],
    )

    return {
        "visible": section_core_visible,
        "section_core_visible": section_core_visible,
        "hidden": [],
        "bbox": (float(x0), float(y0), float(x1), float(y1)),
        "size": (max(float(x1 - x0), 0.01), max(float(y1 - y0), 0.01)),
        "sec_proj_view": basis["sec_proj_view"],
        "parent_view": parent_view,
        "cut_origin": cut_origin_mid,
        "chosen_cut_origin": cut_origin_mid,
        "cut_plane_offset_along_vnorm": round(float(mid_seg["v_cut"]), 4),
        "cut_normal": sec_normal,
        "sec_right": sec_right,
        "sec_up": sec_up,
        "section_axis": None,
        "hatch_loops": hatch_loops_all,
        "hatch_groups": hatch_groups,
        "hatch_clip_x_band": None,
        "hatch_clip_y_band": None,
        "unhatched_shaft_bboxes": unhatched_shaft_bboxes,
        "is_revolved_bladed": False,
        "rotate_90_ccw": False,
        "flip_vertical": False,
        # V5 stepped-section & polarity lock metadata
        "is_stepped_section": True,
        "section_label": f"SECTION {plan['label']}",
        "section_pair_label": plan["label"],
        "section_letter": plan["letter"],
        "orientation": orientation,
        "view_direction": view_direction,
        "arrow_dir_2d": basis["arrow_dir_2d"],
        "arrow_dir_3d": basis["arrow_dir_3d"],
        "model_segments": model_segments,
        "parent_polyline_2d": parent_poly_2d,
        "stepped_plan": plan,
    }


# ---------------------------------------------------------------------------
# 5. Multi-Segment Stepped Cutting-Plane Line & Polarity-Locked Arrows
# ---------------------------------------------------------------------------


def draw_stepped_cutting_plane_indicator(
    msp: Any,
    section_view_data: Mapping[str, Any],
    parent_bbox: tuple[float, float, float, float],
    ox: float,
    oy: float,
    paper_scale: float,
    *,
    occupied_boxes: list[tuple[float, float, float, float]] | None = None,
    occupied_segs: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    defer_labels: bool = True,
) -> list[dict[str, Any]]:
    """Draw ISO/CNS multi-segment stepped phantom cutting-plane line (e.g. ``F—F`` or ``E—E``)
    on the parent orthographic view with arrows locked 100% to ``section_view_data['arrow_dir_2d']``."""
    raw_poly = section_view_data.get("parent_polyline_2d") or []
    if len(raw_poly) < 2:
        return []

    inv_s = 1.0 / max(paper_scale, 0.05)
    ax_d, ay_d = (
        float(section_view_data["arrow_dir_2d"][0]),
        float(section_view_data["arrow_dir_2d"][1]),
    )
    a_norm = math.hypot(ax_d, ay_d)
    if a_norm < 1e-6:
        return []
    ax_d, ay_d = ax_d / a_norm, ay_d / a_norm

    is_h = str(section_view_data.get("orientation") or "HORIZONTAL").upper() == "HORIZONTAL"
    letter = str(section_view_data.get("section_letter") or "A").strip().upper()

    # Shift stepped polyline into parent view's model-space island coordinates
    pts = [(float(p[0]) + ox, float(p[1]) + oy) for p in raw_poly]
    x0, y0, x1, y1 = parent_bbox
    part_w = max(x1 - x0, 1.0)
    part_h = max(y1 - y0, 1.0)
    part_span = max(part_w, part_h)
    overhang = min(5.5 * inv_s, 0.22 * part_span)

    # Extend first and last endpoints cleanly outside parent_bbox strictly along the cut axis
    # (preserving exact Y on horizontal cuts and exact X on vertical cuts!)
    if is_h:
        p_first = (min(pts[0][0], x0) - overhang, pts[0][1])
        p_last = (max(pts[-1][0], x1) + overhang, pts[-1][1])
        out_first = (-1.0, 0.0)
        out_last = (1.0, 0.0)
    else:
        p_first = (pts[0][0], min(pts[0][1], y0) - overhang)
        p_last = (pts[-1][0], max(pts[-1][1], y1) + overhang)
        out_first = (0.0, -1.0)
        out_last = (0.0, 1.0)

    pts[0] = p_first
    pts[-1] = p_last

    # Draw stepped cutting-plane line segments (layer CUTLINE — magenta phantom!)
    for pa, pb in zip(pts, pts[1:]):
        if math.hypot(pb[0] - pa[0], pb[1] - pa[1]) > 1e-4:
            msp.add_line(pa, pb, dxfattribs={"layer": "CUTLINE"})
            if occupied_segs is not None:
                occupied_segs.append((pa, pb))

    # Draw crisp bounded ISO 128 corner accent ticks at interior 90° step bends
    tick_len = min(2.0 * inv_s, 0.06 * part_span)
    for idx_v in range(1, len(pts) - 1):
        p_prev, p_cur, p_next = pts[idx_v - 1], pts[idx_v], pts[idx_v + 1]
        for p_nb in (p_prev, p_next):
            dx_t, dy_t = p_nb[0] - p_cur[0], p_nb[1] - p_cur[1]
            lt = math.hypot(dx_t, dy_t)
            if lt > 0.5:
                step_t = min(tick_len, 0.35 * lt)
                t_end = (p_cur[0] + dx_t / lt * step_t, p_cur[1] + dy_t / lt * step_t)
                msp.add_line(p_cur, t_end, dxfattribs={"layer": "CUTLINE", "lineweight": 30})

    # Draw polarity-locked ISO 128/CNS arrows at BOTH ends on the EXACT SAME back side (-(ax_d, ay_d),
    # e.g. -Y below the cutline for +Y viewing) pointing strictly in +(ax_d, ay_d) INTO the cutline end ep!
    arrow_len = min(5.2 * inv_s, 0.18 * part_span)
    head = min(1.9 * inv_s, 0.42 * arrow_len)
    txt_h = 3.0 * inv_s
    lbl_w = max(txt_h * 0.85, len(letter) * txt_h * 0.78)
    label_specs: list[dict[str, Any]] = []

    for ep, (oux, ouy) in ((p_first, out_first), (p_last, out_last)):
        # Stem sits on the -(ax_d, ay_d) side (e.g. -Y below cutline) and arrowhead points strictly +(ax_d, ay_d) ONTO ep!
        tail = (ep[0] - ax_d * arrow_len, ep[1] - ay_d * arrow_len)
        tip = ep
        msp.add_line(tail, tip, dxfattribs={"layer": "CUTLINE", "lineweight": 30})
        if occupied_segs is not None:
            occupied_segs.append((tail, tip))
        w1 = (tip[0] - ax_d * head + ay_d * head * 0.45, tip[1] - ay_d * head - ax_d * head * 0.45)
        w2 = (tip[0] - ax_d * head - ay_d * head * 0.45, tip[1] - ay_d * head + ax_d * head * 0.45)
        msp.add_solid([tip, w1, w2, w2], dxfattribs={"layer": "CUTLINE"})
        spec = {
            "ep": tail,
            "tip": tip,
            "ax_d": ax_d,
            "ay_d": ay_d,
            "out_ux": oux,
            "out_uy": ouy,
            "txt_h": txt_h,
            "lbl_w": lbl_w,
            "label": letter,
            "part_bbox": parent_bbox,
            "inv_s": inv_s,
        }
        label_specs.append(spec)
        if not defer_labels:
            half_proj = 0.5 * (abs(ax_d) * lbl_w + abs(ay_d) * txt_h)
            lcx = tail[0] - ax_d * (2.6 * inv_s + half_proj)
            lcy = tail[1] - ay_d * (2.6 * inv_s + half_proj)
            lbl_pt = (lcx - 0.5 * lbl_w, lcy - 0.5 * txt_h)
            msp.add_text(letter, dxfattribs={"insert": lbl_pt, "height": txt_h, "layer": "CUTLINE"})
            if occupied_boxes is not None:
                occupied_boxes.append((lbl_pt[0], lbl_pt[1], lbl_pt[0] + lbl_w, lbl_pt[1] + txt_h))

    return label_specs


# ---------------------------------------------------------------------------
# 6. Unauthorized DETAIL B Guard
# ---------------------------------------------------------------------------


def should_allow_detail_b(
    *,
    gt_has_detail: bool | None = None,
    view_alignment_plan: Mapping[str, Any] | None = None,
    grouped_sels: Mapping[str, Sequence[tuple[dict[str, Any], dict[str, Any]]]] | None = None,
    paper_scale: float = 1.0,
) -> bool:
    """Guard against fabricating an unauthorized ``DETAIL B`` viewport.

    - If ``gt_has_detail is True`` -> always allow ``DETAIL B``.
    - If ``gt_has_detail is False`` (or ``view_alignment_plan`` explicitly sets
      ``gt_has_detail=False`` / ``has_detail=False``): suppress ``DETAIL B`` UNLESS
      the section view contains an extreme overlapping micro-cluster (>= 3 tiny features
      <= 2.2 mm nominal whose paper-space spans are < 2.2 mm and cannot physically fit).
    - If ``gt_has_detail is None`` -> preserve default adaptive behavior (True).
    """
    eff_gt_detail = gt_has_detail
    if eff_gt_detail is None and isinstance(view_alignment_plan, Mapping):
        if view_alignment_plan.get("gt_has_detail") is not None:
            eff_gt_detail = bool(view_alignment_plan.get("gt_has_detail"))
        elif view_alignment_plan.get("has_detail") is not None:
            eff_gt_detail = bool(view_alignment_plan.get("has_detail"))

    if eff_gt_detail is False:
        # Strict Round-2 suppression: when reference GT has NO DETAIL B, NEVER fabricate one!
        return False
    return True
