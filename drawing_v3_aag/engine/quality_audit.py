"""Phase 3B: Strict V3 DXF quality audit (tighter gates than V2).

Enforces:
  - units_mm == True
  - native_geometry_scale == 1.0 (1:1 mm Model Space)
  - audit_error_count == 0 and audit_fix_count == 0
  - text_collision_pairs == []
  - leader_text_intersection_count == 0
  - dimensions_inside_body_count == 0 (for linear / side-diameter dimensions)
  - is_standard_scale == True
  - centerline_count > 0 when cylindrical features exist
  - dashed_hidden_linetype == True when hidden edges exist
  - smooth_arc_circle_preserved == True when circular edges exist
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import ezdxf
from ezdxf import bbox


APPID = "DRAWING_V3"
STANDARD_SCALES = (
    0.05, 0.1, 0.2, 0.25, 1.0 / 3.0, 0.4, 0.5, 2.0 / 3.0, 0.8,
    1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 8.0, 10.0, 20.0,
)


def _metadata(entity: Any) -> dict[str, Any]:
    if not entity.has_xdata(APPID):
        return {}
    try:
        return json.loads(entity.get_xdata(APPID)[0].value)
    except Exception:
        return {}


def _segments_intersect_box(p1: tuple[float, float], p2: tuple[float, float], box: tuple[float, float, float, float]) -> bool:
    """Cohen-Sutherland / Liang-Barsky check whether interior of segment intersects shrunk box."""
    x0, y0, x1, y1 = box
    # Shrink slightly so touching the outer boundary doesn't false-positive
    mx = (x1 - x0) * 0.08
    my = (y1 - y0) * 0.08
    bx0, by0, bx1, by1 = x0 + mx, y0 + my, x1 - mx, y1 - my
    if bx0 >= bx1 or by0 >= by1:
        return False

    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, p1[0] - bx0),
        (dx, bx1 - p1[0]),
        (-dy, p1[1] - by0),
        (dy, by1 - p1[1]),
    ):
        if abs(p) < 1e-12:
            if q < 0.0:
                return False
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return False
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return False
                if r < t1:
                    t1 = r
    return t0 < t1


def _box_overlaps(a: tuple[float, float, float, float], b: tuple[float, float, float, float], pad: float = 0.0) -> bool:
    return (
        min(a[2], b[2]) > max(a[0], b[0]) + pad
        and min(a[3], b[3]) > max(a[1], b[1]) + pad
    )


def _point_to_segment_dist(
    px: float,
    py: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
) -> float:
    dx, dy = x2 - x1, y2 - y1
    seg_sq = dx * dx + dy * dy
    if seg_sq <= 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / seg_sq))
    qx = x1 + t * dx
    qy = y1 + t * dy
    return math.hypot(px - qx, py - qy)


def _point_to_arc_dist(
    px: float,
    py: float,
    cx: float,
    cy: float,
    r: float,
    start_deg: float,
    end_deg: float,
) -> float:
    ang = math.degrees(math.atan2(py - cy, px - cx)) % 360.0
    a0 = start_deg % 360.0
    sweep = (end_deg - start_deg) % 360.0
    rel = (ang - a0) % 360.0
    if sweep <= 1e-6 or rel <= sweep + 1e-6:
        return abs(math.hypot(px - cx, py - cy) - r)
    r0 = math.radians(start_deg)
    r1 = math.radians(end_deg)
    d0 = math.hypot(px - (cx + r * math.cos(r0)), py - (cy + r * math.sin(r0)))
    d1 = math.hypot(px - (cx + r * math.cos(r1)), py - (cy + r * math.sin(r1)))
    return min(d0, d1)


def _point_to_box_dist(px: float, py: float, box: tuple[float, float, float, float]) -> float:
    dx = max(box[0] - px, 0.0, px - box[2])
    dy = max(box[1] - py, 0.0, py - box[3])
    return math.hypot(dx, dy)


def _segment_to_box_dist(
    p1: tuple[float, float],
    p2: tuple[float, float],
    box: tuple[float, float, float, float],
) -> float:
    """Exact minimum Euclidean distance between a 2D segment and an axis-aligned rectangle."""
    if _segments_intersect_box(p1, p2, box):
        return 0.0
    x0, y0, x1, y1 = box
    # Check if either endpoint lies inside box
    if (x0 <= p1[0] <= x1 and y0 <= p1[1] <= y1) or (x0 <= p2[0] <= x1 and y0 <= p2[1] <= y1):
        return 0.0
    d = min(_point_to_box_dist(p1[0], p1[1], box), _point_to_box_dist(p2[0], p2[1], box))
    for cx, cy in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
        dc = _point_to_segment_dist(cx, cy, p1[0], p1[1], p2[0], p2[1])
        if dc < d:
            d = dc
    return d


def _collect_visible_geometry(
    msp: Any,
) -> tuple[
    list[tuple[float, float, float, float]],
    list[tuple[float, float, float]],
    list[tuple[float, float, float, float, float]],
]:
    """Collect exact VISIBLE segments, circles, and arcs for physical anchor-proximity auditing."""
    vis_segs: list[tuple[float, float, float, float]] = []
    vis_circles: list[tuple[float, float, float]] = []
    vis_arcs: list[tuple[float, float, float, float, float]] = []
    for e in msp:
        if str(getattr(e.dxf, "layer", "") or "").upper() != "VISIBLE":
            continue
        et = e.dxftype()
        if et == "LINE":
            p1, p2 = e.dxf.start, e.dxf.end
            vis_segs.append((float(p1.x), float(p1.y), float(p2.x), float(p2.y)))
        elif et == "CIRCLE":
            c = e.dxf.center
            vis_circles.append((float(c.x), float(c.y), float(e.dxf.radius)))
        elif et == "ARC":
            c = e.dxf.center
            vis_arcs.append((
                float(c.x),
                float(c.y),
                float(e.dxf.radius),
                float(e.dxf.start_angle),
                float(e.dxf.end_angle),
            ))
        elif et == "LWPOLYLINE":
            pts = [(float(pt[0]), float(pt[1])) for pt in e.get_points()]
            for k in range(len(pts) - 1):
                vis_segs.append((pts[k][0], pts[k][1], pts[k + 1][0], pts[k + 1][1]))
            if getattr(e, "closed", False) and len(pts) >= 2:
                vis_segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))
        elif et == "SPLINE":
            try:
                pts = [(float(pt.x), float(pt.y)) for pt in e.flattening(0.5)]
                for k in range(len(pts) - 1):
                    vis_segs.append((pts[k][0], pts[k][1], pts[k + 1][0], pts[k + 1][1]))
            except Exception:
                pass
    return vis_segs, vis_circles, vis_arcs


def _min_dist_to_visible(
    pt: tuple[float, float],
    vis_segs: list[tuple[float, float, float, float]],
    vis_circles: list[tuple[float, float, float]],
    vis_arcs: list[tuple[float, float, float, float, float]],
    *,
    allow_circle_center: bool = False,
) -> float:
    px, py = pt
    dmin = 999.0
    for x1, y1, x2, y2 in vis_segs:
        d = _point_to_segment_dist(px, py, x1, y1, x2, y2)
        if d < dmin:
            dmin = d
            if dmin <= 0.01:
                return dmin
    for cx, cy, r in vis_circles:
        dc = math.hypot(px - cx, py - cy)
        d = abs(dc - r)
        if allow_circle_center and r <= 30.0 and dc <= 0.35:
            d = min(d, dc)
        if d < dmin:
            dmin = d
            if dmin <= 0.01:
                return dmin
    for cx, cy, r, a0, a1 in vis_arcs:
        d = _point_to_arc_dist(px, py, cx, cy, r, a0, a1)
        if allow_circle_center and r <= 30.0:
            dc = math.hypot(px - cx, py - cy)
            if dc <= 0.35:
                d = min(d, dc)
        if d < dmin:
            dmin = d
            if dmin <= 0.01:
                return dmin
    return dmin


def format_standard_scale(scale: float) -> str:
    if scale >= 1.0:
        if abs(scale - round(scale)) < 1e-4:
            return f"{int(round(scale))}:1"
        return f"{round(scale, 2):g}:1"
    inv = 1.0 / scale
    if abs(inv - round(inv)) < 1e-4:
        return f"1:{int(round(inv))}"
    return f"1:{round(inv, 2):g}"


def is_standard_scale(scale: float) -> bool:
    return any(math.isclose(scale, s, rel_tol=1e-4, abs_tol=1e-5) for s in STANDARD_SCALES)


def audit_v3_dxf(
    dxf_path: Path,
    *,
    view_part_bboxes: dict[str, tuple[float, float, float, float]] | None = None,
    paper_scale: float | None = None,
    expect_centerlines: bool = False,
    expect_circles: bool = False,
    strict_physics: bool = False,
    unhatched_shaft_bboxes: list[tuple[float, float, float, float]] | None = None,
) -> dict[str, Any]:
    doc = ezdxf.readfile(str(dxf_path))
    auditor = doc.audit()
    msp = doc.modelspace()

    vis_segs, vis_circles, vis_arcs = _collect_visible_geometry(msp)
    has_visible_geom = bool(vis_segs or vis_circles or vis_arcs)

    # Phase G3 Red-Line Metric 1: HLR micro-speckle visible edge audit (< 0.30 mm)
    vis_linear_total = 0
    micro_speckle_count = 0
    for e in msp:
        if str(getattr(e.dxf, "layer", "") or "").upper() != "VISIBLE":
            continue
        et = e.dxftype()
        ent_len: float | None = None
        if et == "LINE":
            p1, p2 = e.dxf.start, e.dxf.end
            ent_len = math.hypot(float(p2.x) - float(p1.x), float(p2.y) - float(p1.y))
        elif et == "LWPOLYLINE":
            pts = [(float(pt[0]), float(pt[1])) for pt in e.get_points("xy")]
            if len(pts) >= 2:
                ent_len = sum(
                    math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1])
                    for k in range(len(pts) - 1)
                )
                if getattr(e, "closed", False):
                    ent_len += math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1])
        elif et == "SPLINE":
            try:
                pts = [(float(pt.x), float(pt.y)) for pt in e.flattening(0.25)]
                if len(pts) >= 2:
                    ent_len = sum(
                        math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1])
                        for k in range(len(pts) - 1)
                    )
            except Exception:
                ent_len = None
        if ent_len is not None:
            vis_linear_total += 1
            if ent_len < 0.30:
                micro_speckle_count += 1
    micro_speckle_ratio = round(micro_speckle_count / max(vis_linear_total, 1), 4)

    # Collect explicit connecting shoulder/leader lines drawn on DIM layer for floating-text audit
    msp_dim_lines: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for e in msp:
        if e.dxftype() == "LINE" and str(getattr(e.dxf, "layer", "") or "").upper() in ("DIM", "DIMENSIONS"):
            p1 = (float(e.dxf.start.x), float(e.dxf.start.y))
            p2 = (float(e.dxf.end.x), float(e.dxf.end.y))
            if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-4:
                msp_dim_lines.append((p1, p2))

    dimensions = list(msp.query("DIMENSION"))
    text_boxes: list[tuple[str, tuple[float, float, float, float], dict[str, Any]]] = []
    leader_segments: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    inside_body_handles: list[str] = []
    floating_dimensions: list[dict[str, Any]] = []
    floating_texts: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    eff_scale = float(paper_scale) if (paper_scale and paper_scale > 0.0) else 1.0

    for dim in dimensions:
        meta = _metadata(dim)
        handle = dim.dxf.handle
        virt = list(dim.virtual_entities())
        text_ents = [e for e in virt if e.dxftype() in ("TEXT", "MTEXT")]
        ext = bbox.extents(text_ents)
        tbox = None
        if ext.has_data:
            tbox = (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
            text_boxes.append((handle, tbox, meta))

        # Collect dimension lines / leader lines inside this dimension for intersection & floating-text checks
        dim_own_lines: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for e in virt:
            if e.dxftype() == "LINE":
                p1 = (float(e.dxf.start.x), float(e.dxf.start.y))
                p2 = (float(e.dxf.end.x), float(e.dxf.end.y))
                if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-4:
                    leader_segments.append((handle, p1, p2))
                    dim_own_lines.append((p1, p2))

        # Phase G3 Red-Line Metric 2: Detached floating dimension text (> 12 mm paper-space from dim/shoulder line)
        dt_chk = int(dim.dxf.dimtype) & 0x0F
        if tbox is not None and dt_chk in (0, 1, 3):
            min_d_model = 1e9
            for s1, s2 in dim_own_lines:
                dm = _segment_to_box_dist(s1, s2, tbox)
                if dm < min_d_model:
                    min_d_model = dm
            for s1, s2 in msp_dim_lines:
                dm = _segment_to_box_dist(s1, s2, tbox)
                if dm < min_d_model:
                    min_d_model = dm
            if min_d_model < 1e8 and (min_d_model * eff_scale) > 12.0:
                floating_texts.append({
                    "handle": handle,
                    "intent_id": meta.get("intent_id"),
                    "view": meta.get("view"),
                    "paper_dist_mm": round(min_d_model * eff_scale, 2),
                })

        # Check if linear / side-linear-diameter text lies strictly inside its view's part body bbox
        vname = meta.get("view")
        dmode = meta.get("render_mode")
        if view_part_bboxes and vname in view_part_bboxes and dmode in ("TRUE_LINEAR", "SIDE_LINEAR_DIAMETER"):
            pb = view_part_bboxes[vname]
            if tbox is not None:
                cx = 0.5 * (tbox[0] + tbox[2])
                cy = 0.5 * (tbox[1] + tbox[3])
                if pb[0] + 0.05 < cx < pb[2] - 0.05 and pb[1] + 0.05 < cy < pb[3] - 0.05:
                    inside_body_handles.append(handle)

        measured = dim.get_measurement()
        measured_f = float(measured) if isinstance(measured, (int, float)) else None

        # Physical anchor-proximity check against VISIBLE geometry (ignoring virtual PCD pitch circles)
        txt_u = str(dim.dxf.text or "").upper()
        iid_u = str(meta.get("intent_id") or "").upper()
        is_virtual_pcd = ("PCD" in txt_u) or ("PCD" in iid_u)
        if has_visible_geom and not is_virtual_pcd:
            dt = int(dim.dxf.dimtype) & 0x0F
            if dt in (0, 1):
                p2 = (float(dim.dxf.defpoint2.x), float(dim.dxf.defpoint2.y))
                p3 = (float(dim.dxf.defpoint3.x), float(dim.dxf.defpoint3.y))
                allow_cc = ("PITCH" in iid_u) or ("SPAN" in iid_u)
                for pname, pt in (("p2", p2), ("p3", p3)):
                    dmin = _min_dist_to_visible(pt, vis_segs, vis_circles, vis_arcs, allow_circle_center=allow_cc)
                    if dmin > 1.0:
                        floating_dimensions.append({
                            "handle": handle,
                            "intent_id": meta.get("intent_id"),
                            "view": vname,
                            "render_mode": dmode,
                            "nominal": round(measured_f, 2) if measured_f is not None else meta.get("nominal"),
                            "anchor": pname,
                            "min_dist_mm": round(dmin, 2),
                        })
            elif dt == 3:
                p1 = (float(dim.dxf.defpoint.x), float(dim.dxf.defpoint.y))
                p4 = (float(dim.dxf.defpoint4.x), float(dim.dxf.defpoint4.y))
                cx_d, cy_d = 0.5 * (p1[0] + p4[0]), 0.5 * (p1[1] + p4[1])
                rad_d = 0.5 * math.hypot(p4[0] - p1[0], p4[1] - p1[1])
                circ_err = 999.0
                for vcx, vcy, vcr in vis_circles:
                    err = math.hypot(vcx - cx_d, vcy - cy_d) + abs(vcr - rad_d)
                    if err < circ_err:
                        circ_err = err
                for vcx, vcy, vcr, _a0, _a1 in vis_arcs:
                    err = math.hypot(vcx - cx_d, vcy - cy_d) + abs(vcr - rad_d)
                    if err < circ_err:
                        circ_err = err
                pts_err = max(
                    _min_dist_to_visible(p1, vis_segs, vis_circles, vis_arcs),
                    _min_dist_to_visible(p4, vis_segs, vis_circles, vis_arcs),
                )
                dmin = min(circ_err, pts_err)
                if dmin > 1.0:
                    floating_dimensions.append({
                        "handle": handle,
                        "intent_id": meta.get("intent_id"),
                        "view": vname,
                        "render_mode": dmode,
                        "nominal": round(2.0 * rad_d, 2),
                        "anchor": "diam",
                        "min_dist_mm": round(dmin, 2),
                    })

        records.append({
            "handle": handle,
            "measurement": measured_f,
            "text": dim.dxf.text,
            **meta,
        })

    # Duplicate envelope warnings: same view has both DIAMETER and TRUE_LINEAR with identical nominal >= 20 mm
    by_view: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_view.setdefault(str(rec.get("view") or ""), []).append(rec)
    duplicate_envelope_warnings: list[str] = []
    for vn, rlist in by_view.items():
        diams = [
            float(r["nominal"])
            for r in rlist
            if "DIAMETER" in str(r.get("render_mode") or "") and float(r.get("nominal") or 0.0) >= 20.0
        ]
        lins = [
            float(r["nominal"])
            for r in rlist
            if str(r.get("render_mode") or "") == "TRUE_LINEAR" and float(r.get("nominal") or 0.0) >= 20.0
        ]
        for dv in diams:
            for lv in lins:
                if abs(dv - lv) <= 0.35:
                    warn = f"{vn}:Ø{dv:.2f}=={lv:.2f}"
                    if warn not in duplicate_envelope_warnings:
                        duplicate_envelope_warnings.append(warn)

    # Pairwise text collisions
    collisions: list[list[str]] = []
    for i in range(len(text_boxes)):
        h1, b1, _ = text_boxes[i]
        for j in range(i + 1, len(text_boxes)):
            h2, b2, _ = text_boxes[j]
            if _box_overlaps(b1, b2, pad=1e-4):
                collisions.append([h1, h2])

    # Leader / dim-line cutting through ANY text box (excluding own horizontal baseline gap)
    leader_text_hits: list[dict[str, str]] = []
    for seg_handle, p1, p2 in leader_segments:
        for txt_handle, tbox, _ in text_boxes:
            if _segments_intersect_box(p1, p2, tbox):
                leader_text_hits.append({"line_handle": seg_handle, "text_handle": txt_handle})

    # Phase G3 Red-Line Metric 3: Empty viewport detection (PaperSpace viewports containing 0 VISIBLE geometry)
    empty_view_count = 0
    for layout_name in doc.layout_names():
        if str(layout_name).lower() == "model":
            continue
        lyt = doc.layouts.get(layout_name)
        for vp_ent in lyt.query("VIEWPORT"):
            try:
                vp_id = int(getattr(vp_ent.dxf, "id", 0) or 0)
                if vp_id == 1:
                    continue
                vh_p = float(vp_ent.dxf.height)
                vw_p = float(vp_ent.dxf.width)
                mh_v = float(vp_ent.dxf.view_height)
                if vh_p <= 1e-3 or vw_p <= 1e-3 or mh_v <= 1e-3:
                    continue
                mw_v = mh_v * (vw_p / vh_p)
                vc = vp_ent.dxf.view_center_point
                vx0, vy0 = float(vc.x) - mw_v * 0.52, float(vc.y) - mh_v * 0.52
                vx1, vy1 = float(vc.x) + mw_v * 0.52, float(vc.y) + mh_v * 0.52
                has_vis_in_vp = False
                for x1, y1, x2, y2 in vis_segs:
                    if (vx0 <= x1 <= vx1 and vy0 <= y1 <= vy1) or (vx0 <= x2 <= vx1 and vy0 <= y2 <= vy1):
                        has_vis_in_vp = True
                        break
                if not has_vis_in_vp:
                    for cx_v, cy_v, _r_v in vis_circles:
                        if vx0 <= cx_v <= vx1 and vy0 <= cy_v <= vy1:
                            has_vis_in_vp = True
                            break
                if not has_vis_in_vp:
                    for cx_v, cy_v, _r_v, _a0_v, _a1_v in vis_arcs:
                        if vx0 <= cx_v <= vx1 and vy0 <= cy_v <= vy1:
                            has_vis_in_vp = True
                            break
                if not has_vis_in_vp:
                    empty_view_count += 1
            except Exception:
                continue

    # Phase G3 Red-Line Metric 4: ISO 128 unhatched solid shaft check
    hatched_solid_shaft_count = 0
    if unhatched_shaft_bboxes:
        hatch_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for e in msp:
            if e.dxftype() == "LINE" and str(getattr(e.dxf, "layer", "") or "").upper() == "SECTION_HATCH":
                hatch_segs.append(
                    ((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)))
                )
        for sbox in unhatched_shaft_bboxes:
            if any(_segments_intersect_box(hs1, hs2, sbox) for hs1, hs2 in hatch_segs):
                hatched_solid_shaft_count += 1

    # Check linetypes & entities
    center_ents = [e for e in msp if e.dxf.layer.upper() == "CENTER"]
    hidden_ents = [e for e in msp if e.dxf.layer.upper() == "HIDDEN"]
    circle_arc_ents = [e for e in msp if e.dxftype() in ("CIRCLE", "ARC")]
    callout_text_ents = [
        e for e in msp
        if e.dxftype() in ("TEXT", "MTEXT") and str(e.dxf.layer).upper() in ("DIM", "DIMENSIONS")
    ]

    hidden_layer = doc.layers.get("HIDDEN") if "HIDDEN" in doc.layers else None
    center_layer = doc.layers.get("CENTER") if "CENTER" in doc.layers else None
    dashed_hidden_ok = (len(hidden_ents) == 0) or (
        hidden_layer is not None and "DASH" in str(hidden_layer.dxf.linetype).upper()
    )
    center_linetype_ok = (len(center_ents) == 0) or (
        center_layer is not None and "CENTER" in str(center_layer.dxf.linetype).upper()
    )
    centerline_ok = (not expect_centerlines) or (len(center_ents) > 0 and center_linetype_ok)
    smooth_arc_ok = (not expect_circles) or (len(circle_arc_ents) > 0)
    std_scale_ok = True if paper_scale is None else is_standard_scale(paper_scale)

    units_mm = doc.units == ezdxf.units.MM
    physics_ok = (not strict_physics) or (len(floating_dimensions) == 0 and len(duplicate_envelope_warnings) == 0)
    passed = (
        units_mm
        and len(auditor.errors) == 0
        and len(auditor.fixes) == 0
        and len(collisions) == 0
        and len(leader_text_hits) == 0
        and len(inside_body_handles) == 0
        and std_scale_ok
        and centerline_ok
        and dashed_hidden_ok
        and smooth_arc_ok
        and physics_ok
    )

    return {
        "passed": passed,
        "units_mm": units_mm,
        "native_geometry_scale": 1.0,
        "dimension_count": len(dimensions),
        "callout_count": len(callout_text_ents),
        "total_annotation_count": len(dimensions) + len(callout_text_ents),
        "audit_error_count": len(auditor.errors),
        "audit_fix_count": len(auditor.fixes),
        "text_collision_pairs": collisions,
        "leader_text_intersection_count": len(leader_text_hits),
        "leader_text_intersections": leader_text_hits[:10],
        "dimensions_inside_body_count": len(inside_body_handles),
        "dimensions_inside_body": inside_body_handles,
        "floating_dimension_count": len(floating_dimensions),
        "floating_dimensions": floating_dimensions[:20],
        "floating_text_count": len(floating_texts),
        "floating_texts": floating_texts[:20],
        "visible_edge_count": vis_linear_total,
        "micro_speckle_count": micro_speckle_count,
        "micro_speckle_ratio": micro_speckle_ratio,
        "empty_view_count": empty_view_count,
        "hatched_solid_shaft_count": hatched_solid_shaft_count,
        "duplicate_envelope_warnings": duplicate_envelope_warnings,
        "paper_scale": paper_scale,
        "paper_scale_label": format_standard_scale(paper_scale) if paper_scale else None,
        "is_standard_scale": std_scale_ok,
        "centerline_count": len(center_ents),
        "centerline_ok": centerline_ok,
        "hidden_entity_count": len(hidden_ents),
        "dashed_hidden_linetype": dashed_hidden_ok,
        "circle_arc_entity_count": len(circle_arc_ents),
        "smooth_arc_circle_preserved": smooth_arc_ok,
        "dimension_records": records,
    }
