"""Phase 3B + V5-M6A: Strict 14-Gate V3/V5 DXF quality audit.

Enforces Gates 1-9 (existing):
  1. units_mm == True & native_geometry_scale == 1.0 & audit_error/fix == 0
  2. text_collision_pairs == []
  3. leader_text_intersection_count == 0
  4. dimensions_inside_body_count == 0
  5. floating_text_count == 0 & max_shoulder_len_mm <= 20.0
  6. cpk_on_body_count == 0
  7. empty_section_views == 0
  8. viewport_clipped_count == 0
  9. detail_b_floating_count == 0 (+ standard scale / centerlines / dashed hidden / smooth arcs)

Enforces Gates 10-14 (V5-M6A blind-spot closures):
  10. unanchored_extline_count == 0 (every linear/aligned DIMENSION defpoint2/defpoint3 <= 1.5 mm from visible/centerline geom)
  11. void_leader_count == 0 (every LEADER / MULTILEADER / CALLOUT leader tip <= 2.0 mm from visible/centerline geom)
  12. collinear_dim_overlap_count == 0 (no parallel same-view linear dims < 1.1*text_height apart with overlapping spans)
  13. dimline_text_hit_count == 0 (no DIMENSION line/ext segment slicing through any other TEXT/MTEXT bbox)
  14. orphan_centerline_and_title_mismatch_count == 0 (no orphaned centerline cross without geometry & no view title closer to another view)
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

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


def _min_dist_to_exit_box_qa(pt: tuple[float, float], box: tuple[float, float, float, float]) -> float:
    x0, y0, x1, y1 = box
    px, py = pt
    if px <= x0 or px >= x1 or py <= y0 or py >= y1:
        return 0.0
    return min(px - x0, x1 - px, py - y0, y1 - py)


def _segment_len_inside_box(
    p1: tuple[float, float],
    p2: tuple[float, float],
    box: tuple[float, float, float, float],
) -> float:
    """Return Euclidean length of the portion of segment (p1, p2) lying inside ``box`` via Liang-Barsky."""
    x0, y0, x1, y1 = box
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, p1[0] - x0),
        (dx, x1 - p1[0]),
        (-dy, p1[1] - y0),
        (dy, y1 - p1[1]),
    ):
        if abs(p) < 1e-12:
            if q < 0.0:
                return 0.0
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return 0.0
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return 0.0
                if r < t1:
                    t1 = r
    if t1 <= t0:
        return 0.0
    return math.hypot(dx, dy) * (t1 - t0)


def _box_inside_part_body(
    abox: tuple[float, float, float, float],
    pb: tuple[float, float, float, float],
) -> bool:
    """True iff annotation box overlaps the part's body (tight part bbox OR inscribed circle on circular views)."""
    pw = max(pb[2] - pb[0], 1e-3)
    ph = max(pb[3] - pb[1], 1e-3)
    inset_x = min(0.15, 0.02 * pw)
    inset_y = min(0.15, 0.02 * ph)
    tight_pb = (pb[0] + inset_x, pb[1] + inset_y, pb[2] - inset_x, pb[3] - inset_y)
    if _box_overlaps(abox, tight_pb, pad=0.0):
        return True
    if abs(pw - ph) / max(pw, ph) < 0.12:
        pcx, pcy = 0.5 * (pb[0] + pb[2]), 0.5 * (pb[1] + pb[3])
        r_chk = 0.98 * (0.5 * max(pw, ph))
        cx_a = 0.5 * (abox[0] + abox[2])
        cy_a = 0.5 * (abox[1] + abox[3])
        # Closest point on abox to circle center
        qx = max(abox[0], min(pcx, abox[2]))
        qy = max(abox[1], min(pcy, abox[3]))
        if math.hypot(qx - pcx, qy - pcy) <= r_chk or math.hypot(cx_a - pcx, cy_a - pcy) <= r_chk:
            return True
    return False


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


def _is_visible_layer(layer_name: Any) -> bool:
    """Recognize primary ``VISIBLE``, ``VISIBLE_BLIND_HOLE``, and multi-solid ``VISIBLE_SOLID_*`` layers as visible part geometry."""
    lu = str(layer_name or "").upper()
    return (
        lu == "VISIBLE"
        or lu == "VISIBLE_BLIND_HOLE"
        or lu.startswith("VISIBLE_SOLID_")
        or lu.startswith("SECTION_SOLID_")
        or lu == "REF_OVERLAY"
    )


def _box_distance(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    """Exact minimum Euclidean clearance between two axis-aligned 2D rectangles (0.0 if overlapping)."""
    dx = max(b[0] - a[2], a[0] - b[2], 0.0)
    dy = max(b[1] - a[3], a[1] - b[3], 0.0)
    return math.hypot(dx, dy)


def _display_cols_approx(text: str) -> float:
    cols = 0.0
    for ch in text:
        cols += 1.85 if ord(ch) > 126 else 1.0
    return cols


def _standalone_text_bbox(ent: Any) -> tuple[float, float, float, float] | None:
    """Compute a robust 2D bbox for standalone TEXT/MTEXT entities (guarding CJK glyph width underestimation)."""
    try:
        ext = bbox.extents([ent])
    except Exception:
        ext = None
    et = ent.dxftype()
    raw_txt = ""
    h = 2.5
    ins = None
    if et == "TEXT":
        raw_txt = str(getattr(ent.dxf, "text", "") or "")
        h = max(float(getattr(ent.dxf, "height", 2.5) or 2.5), 0.1)
        ins = getattr(ent.dxf, "insert", None)
    elif et == "MTEXT":
        try:
            raw_txt = str(ent.plain_text() or "")
        except Exception:
            raw_txt = str(getattr(ent, "text", "") or "")
        h = max(float(getattr(ent.dxf, "char_height", 2.5) or 2.5), 0.1)
        ins = getattr(ent.dxf, "insert", None)
    lines = [ln for ln in raw_txt.splitlines() if ln.strip()] or [raw_txt.strip()]
    max_cols = max((_display_cols_approx(ln) for ln in lines), default=1.0)
    est_w = max(h * 0.65, max_cols * h * 0.62)
    est_h = max(h, len(lines) * h * 1.25)

    if ext is not None and ext.has_data:
        x0, y0, x1, y1 = float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y)
        if (x1 - x0) < est_w * 0.85:
            x1 = max(x1, x0 + est_w)
        if (y1 - y0) < h * 0.65:
            y1 = max(y1, y0 + h)
        return (x0, y0, x1, y1)
    if ins is not None:
        ix, iy = float(ins.x), float(ins.y)
        return (ix, iy, ix + est_w, iy + est_h)
    return None


def _collect_visible_geometry(
    msp: Any,
) -> tuple[
    list[tuple[float, float, float, float]],
    list[tuple[float, float, float]],
    list[tuple[float, float, float, float, float]],
]:
    """Collect exact VISIBLE (and VISIBLE_SOLID_*) segments, circles, and arcs for physical anchor-proximity auditing."""
    vis_segs: list[tuple[float, float, float, float]] = []
    vis_circles: list[tuple[float, float, float]] = []
    vis_arcs: list[tuple[float, float, float, float, float]] = []
    for e in msp:
        if not _is_visible_layer(getattr(e.dxf, "layer", "")):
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


def _collect_centerline_geometry(
    msp: Any,
) -> tuple[
    list[tuple[str, float, float, float, float]],
    list[tuple[float, float, float]],
]:
    """Collect CENTER and CENTER_PITCH segments and circles for Gate 10/11/14 auditing."""
    cen_segs: list[tuple[str, float, float, float, float]] = []
    cen_circs: list[tuple[float, float, float]] = []
    for e in msp:
        lyr = str(getattr(e.dxf, "layer", "") or "").upper()
        if lyr not in ("CENTER", "CENTER_PITCH"):
            continue
        et = e.dxftype()
        if et == "LINE":
            p1, p2 = e.dxf.start, e.dxf.end
            if math.hypot(float(p2.x) - float(p1.x), float(p2.y) - float(p1.y)) > 1e-4:
                cen_segs.append((e.dxf.handle, float(p1.x), float(p1.y), float(p2.x), float(p2.y)))
        elif et == "CIRCLE":
            c = e.dxf.center
            cen_circs.append((float(c.x), float(c.y), float(e.dxf.radius)))
    return cen_segs, cen_circs


def _min_dist_to_centerlines(
    pt: tuple[float, float],
    cen_segs: Sequence[tuple[str, float, float, float, float]],
    cen_circs: Sequence[tuple[float, float, float]],
) -> float:
    px, py = pt
    dmin = 999.0
    for _h, x1, y1, x2, y2 in cen_segs:
        d = _point_to_segment_dist(px, py, x1, y1, x2, y2)
        if d < dmin:
            dmin = d
            if dmin <= 0.01:
                return dmin
    for cx, cy, r in cen_circs:
        dc = math.hypot(px - cx, py - cy)
        d = min(abs(dc - r), dc)
        if d < dmin:
            dmin = d
    return dmin


def _min_dist_to_visible_or_center(
    pt: tuple[float, float],
    vis_segs: list[tuple[float, float, float, float]],
    vis_circles: list[tuple[float, float, float]],
    vis_arcs: list[tuple[float, float, float, float, float]],
    cen_segs: Sequence[tuple[str, float, float, float, float]],
    cen_circs: Sequence[tuple[float, float, float]],
) -> float:
    px, py = pt
    dmin = _min_dist_to_visible(pt, vis_segs, vis_circles, vis_arcs, allow_circle_center=True)
    # Also allow exact center of any visible circle/arc (hole-center/PCD/axis anchor)
    for cx, cy, _r in vis_circles:
        dc = math.hypot(px - cx, py - cy)
        if dc < dmin:
            dmin = dc
    for cx, cy, _r, _a0, _a1 in vis_arcs:
        dc = math.hypot(px - cx, py - cy)
        if dc < dmin:
            dmin = dc
    d_cen = _min_dist_to_centerlines(pt, cen_segs, cen_circs)
    return min(dmin, d_cen)


def _segment_intersection_2d(
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    p4: tuple[float, float],
) -> tuple[float, float, float, float] | None:
    """Return ``(ix, iy, t1, t2)`` if segments (p1,p2) and (p3,p4) intersect strictly inside [0,1]."""
    x1, y1 = p1
    x2, y2 = p2
    x3, y3 = p3
    x4, y4 = p4
    dx1, dy1 = x2 - x1, y2 - y1
    dx2, dy2 = x4 - x3, y4 - y3
    denom = dx1 * dy2 - dy1 * dx2
    if abs(denom) < 1e-9:
        return None
    t1 = ((x3 - x1) * dy2 - (y3 - y1) * dx2) / denom
    t2 = ((x3 - x1) * dy1 - (y3 - y1) * dx1) / denom
    if 0.0 <= t1 <= 1.0 and 0.0 <= t2 <= 1.0:
        return (x1 + t1 * dx1, y1 + t1 * dy1, t1, t2)
    return None


_VIEW_TITLE_AUDIT_RE = re.compile(
    r"^\s*(?:(FRONT|BACK|TOP|BOTTOM|LEFT|RIGHT)\s+VIEW\b|(SECTION)\s+[A-Z]\s*[-–—]\s*[A-Z]\b|(DETAIL)\s+[A-Z]\b)",
    re.IGNORECASE,
)


def _parse_view_title_owner(text: str, meta: Mapping[str, Any] | None = None) -> str | None:
    if isinstance(meta, Mapping) and str(meta.get("entity_role") or "").upper() == "VIEW_TITLE":
        ov = str(meta.get("owner_view") or "").strip().lower()
        if ov:
            return ov
    m = _VIEW_TITLE_AUDIT_RE.search(str(text or "").strip())
    if not m:
        return None
    if m.group(1):
        return m.group(1).lower()
    if m.group(2):
        return "section"
    if m.group(3):
        return "detail_b"
    return None


def _extract_linear_dim_track_info(
    dim: Any,
    virt: Sequence[Any],
    inv_s: float,
) -> dict[str, Any] | None:
    """Extract canonical direction, perpendicular track coordinate, [u_min, u_max] span,
    and text height for a linear or aligned DIMENSION entity (Gate 12)."""
    dt = int(getattr(dim.dxf, "dimtype", 0) or 0) & 0x0F
    if dt not in (0, 1):
        return None
    try:
        p2 = (float(dim.dxf.defpoint2.x), float(dim.dxf.defpoint2.y))
        p3 = (float(dim.dxf.defpoint3.x), float(dim.dxf.defpoint3.y))
        dp = (float(dim.dxf.defpoint.x), float(dim.dxf.defpoint.y))
    except Exception:
        return None

    if dt == 0:
        ang_rad = math.radians(float(getattr(dim.dxf, "angle", 0.0) or 0.0))
        ux, uy = math.cos(ang_rad), math.sin(ang_rad)
    else:
        dx, dy = p3[0] - p2[0], p3[1] - p2[1]
        L = math.hypot(dx, dy)
        if L < 1e-5:
            return None
        ux, uy = dx / L, dy / L

    # Canonicalize undirected measurement axis u so parallel dims share identical (u, n)
    if ux < -1e-6 or (abs(ux) <= 1e-6 and uy < 0.0):
        ux, uy = -ux, -uy
    nx, ny = -uy, ux

    u2 = p2[0] * ux + p2[1] * uy
    u3 = p3[0] * ux + p3[1] * uy
    u_min, u_max = (u2, u3) if u2 <= u3 else (u3, u2)
    if u_max - u_min < 1e-4:
        return None

    track_coord = dp[0] * nx + dp[1] * ny

    # Determine actual rendered text height
    th = 2.5 * inv_s
    for ve in virt:
        vet = ve.dxftype()
        if vet == "MTEXT":
            ch = float(getattr(ve.dxf, "char_height", 0.0) or 0.0)
            if ch > 0.05:
                th = ch
                break
        elif vet == "TEXT":
            ch = float(getattr(ve.dxf, "height", 0.0) or 0.0)
            if ch > 0.05:
                th = ch
                break

    return {
        "handle": dim.dxf.handle,
        "ux": ux,
        "uy": uy,
        "nx": nx,
        "ny": ny,
        "track": track_coord,
        "u_min": u_min,
        "u_max": u_max,
        "text_height": th,
    }


def format_standard_scale(scale: float) -> str:
    if not (math.isfinite(scale) and scale > 0.0):
        return "INVALID"
    if scale >= 1.0:
        if abs(scale - round(scale)) < 1e-4:
            return f"{int(round(scale))}:1"
        return f"{round(scale, 2):g}:1"
    inv = 1.0 / scale
    if abs(inv - round(inv)) < 1e-4:
        return f"1:{int(round(inv))}"
    return f"1:{round(inv, 2):g}"


def is_standard_scale(scale: float) -> bool:
    if not (math.isfinite(scale) and scale > 0.0):
        return False
    if any(math.isclose(scale, s, rel_tol=1e-4, abs_tol=1e-5) for s in STANDARD_SCALES):
        return True
    # V5.5 Continuous Auto-Scale Maximizer: accept clean 0.05-step engineering ratios
    # (e.g. 1:1.6, 1:1.55, 1:1.35, 1:1.15, 1.2:1, 1.35:1) within [0.05, 20.0].
    if not (0.05 - 1e-5 <= scale <= 20.0 + 1e-5):
        return False
    if scale >= 1.0:
        return abs(scale * 20.0 - round(scale * 20.0)) < 1e-3
    inv = 1.0 / scale
    return abs(inv * 20.0 - round(inv * 20.0)) < 1e-3


def audit_v3_dxf(
    dxf_path: Path,
    *,
    view_part_bboxes: dict[str, tuple[float, float, float, float]] | None = None,
    paper_scale: float | None = None,
    expect_centerlines: bool = False,
    expect_circles: bool = False,
    strict_physics: bool = False,
    unhatched_shaft_bboxes: list[tuple[float, float, float, float]] | None = None,
    part_3d_extent: tuple[float, float, float] | None = None,
    hlr_outliers_dropped: int = 0,
) -> dict[str, Any]:
    doc = ezdxf.readfile(str(dxf_path))
    auditor = doc.audit()
    msp = doc.modelspace()

    vis_segs, vis_circles, vis_arcs = _collect_visible_geometry(msp)
    cen_segs, cen_circs = _collect_centerline_geometry(msp)
    has_visible_geom = bool(vis_segs or vis_circles or vis_arcs)

    # Phase G3 Red-Line Metric 1: HLR micro-speckle visible edge audit (< 0.30 mm)
    vis_linear_total = 0
    micro_speckle_count = 0
    for e in msp:
        if not _is_visible_layer(getattr(e.dxf, "layer", "")):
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

    raw_scale_valid = True
    if paper_scale is not None:
        try:
            _ps_val = float(paper_scale)
            raw_scale_valid = math.isfinite(_ps_val) and _ps_val > 0.0
            eff_scale = _ps_val if raw_scale_valid else 1.0
        except Exception:
            raw_scale_valid = False
            eff_scale = 1.0
    else:
        eff_scale = 1.0
    inv_s = 1.0 / max(eff_scale, 0.05)

    def _infer_view_for_box(b: tuple[float, float, float, float]) -> str:
        if not view_part_bboxes:
            return ""
        cx_b = 0.5 * (b[0] + b[2])
        cy_b = 0.5 * (b[1] + b[3])
        best_v = ""
        best_d = 1e18
        for vn_k, pb_k in view_part_bboxes.items():
            d_k = _point_to_box_dist(cx_b, cy_b, pb_k)
            if d_k < best_d:
                best_d = d_k
                best_v = vn_k
        return best_v

    # Collect standalone DIM and CALLOUT lines for floating-text, leader-hit & length-cap auditing
    msp_dim_lines: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    msp_dim_line_meta: dict[str, dict[str, Any]] = {}
    msp_callout_lines: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    for e in msp:
        if e.dxftype() != "LINE":
            continue
        lyr_u = str(getattr(e.dxf, "layer", "") or "").upper()
        p1 = (float(e.dxf.start.x), float(e.dxf.start.y))
        p2 = (float(e.dxf.end.x), float(e.dxf.end.y))
        if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) <= 1e-4:
            continue
        if lyr_u in ("DIM", "DIMENSIONS"):
            msp_dim_lines.append((e.dxf.handle, p1, p2))
            em = _metadata(e)
            if em:
                msp_dim_line_meta[e.dxf.handle] = em
        elif lyr_u in ("CALLOUT", "CALLOUT_THROUGH", "CALLOUT_BLIND"):
            if str(_metadata(e).get("entity_role") or "").upper() != "DIRECTION_ARROW":
                msp_callout_lines.append((e.dxf.handle, p1, p2))

    dimensions = list(msp.query("DIMENSION"))
    # Unified all-entity annotation registry: (ann_id, box, kind, view_name, text_preview, owner_id)
    all_annotation_boxes: list[tuple[str, tuple[float, float, float, float], str, str, str, str]] = []
    # Unified all-entity leader/dim segment registry: (owner_id, p1, p2, seg_kind)
    all_leader_segments: list[tuple[str, tuple[float, float], tuple[float, float], str]] = []
    dim_diam_handles_and_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
    vertical_dim_handles: set[str] = set()
    inside_body_handles: list[str] = []
    floating_dimensions: list[dict[str, Any]] = []
    floating_texts: list[dict[str, Any]] = []
    unanchored_extlines: list[dict[str, Any]] = []
    linear_dim_tracks: list[dict[str, Any]] = []
    dim_only_segments: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    records: list[dict[str, Any]] = []

    for dim in dimensions:
        meta = _metadata(dim)
        handle = dim.dxf.handle
        virt = list(dim.virtual_entities())
        text_ents = [e for e in virt if e.dxftype() in ("TEXT", "MTEXT")]
        ext = bbox.extents(text_ents)
        tbox = None
        if ext.has_data:
            tbox = (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
            v_dim = str(meta.get("view") or _infer_view_for_box(tbox))
            txt_prev = str(dim.dxf.text or "")[:40]
            all_annotation_boxes.append((handle, tbox, "DIM", v_dim, txt_prev, handle))
            if (int(dim.dxf.dimtype) & 0x0F) == 3:
                dim_diam_handles_and_boxes.append((handle, tbox))
            for te in text_ents:
                try:
                    rot_deg = float(te.get_rotation()) if te.dxftype() == "MTEXT" else float(getattr(te.dxf, "rotation", 0.0) or 0.0)
                    if abs((rot_deg % 180.0) - 90.0) <= 25.0:
                        vertical_dim_handles.add(handle)
                        break
                except Exception:
                    continue

        # Collect dimension lines / leader lines inside this dimension for intersection & floating-text checks
        dim_own_lines: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for e in virt:
            if e.dxftype() == "LINE":
                p1 = (float(e.dxf.start.x), float(e.dxf.start.y))
                p2 = (float(e.dxf.end.x), float(e.dxf.end.y))
                if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-4:
                    all_leader_segments.append((handle, p1, p2, "DIM_LINE"))
                    dim_own_lines.append((p1, p2))
                    dim_only_segments.append((handle, p1, p2))

        # V5-M6A Gate 12: Collect linear/aligned dimension track descriptor
        track_info = _extract_linear_dim_track_info(dim, virt, inv_s)
        if track_info is not None:
            v_tr = str(meta.get("view") or (_infer_view_for_box(tbox) if tbox is not None else "") or "_sheet")
            track_info["view"] = v_tr
            linear_dim_tracks.append(track_info)
            # If virtual block had no LINE entities (e.g. unrendered synthetic DXF), synthesize dim line for Gate 13
            if not dim_own_lines:
                ux_t, uy_t = track_info["ux"], track_info["uy"]
                nx_t, ny_t = track_info["nx"], track_info["ny"]
                tr_t = track_info["track"]
                u0_t, u1_t = track_info["u_min"], track_info["u_max"]
                dl_a = (u0_t * ux_t + tr_t * nx_t, u0_t * uy_t + tr_t * ny_t)
                dl_b = (u1_t * ux_t + tr_t * nx_t, u1_t * uy_t + tr_t * ny_t)
                dim_only_segments.append((handle, dl_a, dl_b))

        # Phase G3 Red-Line Metric 2: Detached floating dimension text (> 12 mm paper-space from dim/shoulder line)
        dt_chk = int(dim.dxf.dimtype) & 0x0F
        if tbox is not None and dt_chk in (0, 1, 3):
            min_d_model = 1e9
            for s1, s2 in dim_own_lines:
                dm = _segment_to_box_dist(s1, s2, tbox)
                if dm < min_d_model:
                    min_d_model = dm
            for _lh, s1, s2 in msp_dim_lines:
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

        vname = meta.get("view")
        dmode = meta.get("render_mode")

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
                ext_tol_mm = 1.5 / min(eff_scale, 1.0)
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
                    # V5-M6A Gate 10: Every linear/aligned extension-line defpoint2/defpoint3 must anchor
                    # within <= 1.5 mm (scaled) of visible geometry edges, circles, or centerlines!
                    d_anchor = _min_dist_to_visible_or_center(
                        pt, vis_segs, vis_circles, vis_arcs, cen_segs, cen_circs
                    )
                    if allow_cc:
                        d_anchor = min(d_anchor, dmin)
                    if d_anchor > ext_tol_mm:
                        unanchored_extlines.append({
                            "handle": handle,
                            "intent_id": meta.get("intent_id"),
                            "view": vname,
                            "anchor": pname,
                            "min_dist_mm": round(d_anchor, 2),
                            "threshold_mm": round(ext_tol_mm, 2),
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

    # H2-6 + V5.9.1: Collect ALL standalone annotations (RADIUS_CHAMFER, CALLOUT, CPK_SYMBOL, FAI_BALLOON, BOM_BALLOON, CUTLINE) into all_annotation_boxes!
    radius_chamfer_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
    callout_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
    cpk_balloon_entries: list[tuple[str, tuple[float, float, float, float], str]] = []
    cpk_texts_raw: list[tuple[str, tuple[float, float, float, float], str, str]] = []
    bom_balloon_entries: list[tuple[str, tuple[float, float, float, float]]] = []
    bom_texts_raw: list[tuple[str, tuple[float, float, float, float], str]] = []

    for e in msp:
        et = e.dxftype()
        lyr_u = str(getattr(e.dxf, "layer", "") or "").upper()
        if et in ("TEXT", "MTEXT"):
            tb = _standalone_text_bbox(e)
            if tb is None:
                continue
            txt_raw = str(getattr(e.dxf, "text", "") or "") if et == "TEXT" else str(getattr(e, "text", "") or "")
            txt_p = txt_raw.strip()[:40]
            vn_t = _infer_view_for_box(tb)
            if lyr_u in ("DIM", "DIMENSIONS"):
                all_annotation_boxes.append((e.dxf.handle, tb, "RADIUS_CHAMFER", vn_t, txt_p, e.dxf.handle))
                radius_chamfer_boxes.append((e.dxf.handle, tb))
            elif lyr_u in ("CALLOUT", "CALLOUT_THROUGH", "CALLOUT_BLIND"):
                all_annotation_boxes.append((e.dxf.handle, tb, "CALLOUT", vn_t, txt_p, e.dxf.handle))
                callout_boxes.append((e.dxf.handle, tb))
            elif lyr_u in ("CPK_SYMBOL", "FAI_BALLOON"):
                cpk_texts_raw.append((e.dxf.handle, tb, txt_p, lyr_u))
            elif lyr_u == "BOM_BALLOON":
                bom_texts_raw.append((e.dxf.handle, tb, txt_p))
            elif lyr_u == "CUTLINE":
                all_annotation_boxes.append((e.dxf.handle, tb, "CUTLINE", vn_t, txt_p, e.dxf.handle))
        elif lyr_u in ("CPK_SYMBOL", "FAI_BALLOON") and et in ("LWPOLYLINE", "CIRCLE"):
            try:
                ext_c = bbox.extents([e])
                if ext_c.has_data:
                    cb = (float(ext_c.extmin.x), float(ext_c.extmin.y), float(ext_c.extmax.x), float(ext_c.extmax.y))
                    cpk_balloon_entries.append((e.dxf.handle, cb, lyr_u))
            except Exception:
                pass
        elif lyr_u == "BOM_BALLOON" and et == "CIRCLE":
            try:
                # Ignore tiny BOM anchor dot circles sitting on part body (r <= 1.0 * inv_s)
                if float(getattr(e.dxf, "radius", 0.0) or 0.0) >= 1.2 * inv_s:
                    ext_b = bbox.extents([e])
                    if ext_b.has_data:
                        bb_m = (float(ext_b.extmin.x), float(ext_b.extmin.y), float(ext_b.extmax.x), float(ext_b.extmax.y))
                        bom_balloon_entries.append((e.dxf.handle, bb_m))
            except Exception:
                pass

    # Merge inner CPK_SYMBOL / FAI_BALLOON texts with their enclosing balloon polygon/circle into 1 atomic box
    merged_cpk_text_handles: set[str] = set()
    cpk_boxes_all: list[tuple[str, tuple[float, float, float, float], str]] = []
    for bh, bb, b_lyr in cpk_balloon_entries:
        merged_box = bb
        lbl_parts: list[str] = []
        for th, tb, tp, _t_lyr in cpk_texts_raw:
            tcx, tcy = 0.5 * (tb[0] + tb[2]), 0.5 * (tb[1] + tb[3])
            if bb[0] - 0.5 <= tcx <= bb[2] + 0.5 and bb[1] - 0.5 <= tcy <= bb[3] + 0.5:
                merged_cpk_text_handles.add(th)
                merged_box = (
                    min(merged_box[0], tb[0]),
                    min(merged_box[1], tb[1]),
                    max(merged_box[2], tb[2]),
                    max(merged_box[3], tb[3]),
                )
                if tp:
                    lbl_parts.append(tp)
        vn_c = _infer_view_for_box(merged_box)
        kind_c = "FAI_BALLOON" if b_lyr == "FAI_BALLOON" else "CPK_SYMBOL"
        lbl_c = "".join(lbl_parts) or ("FAI" if kind_c == "FAI_BALLOON" else "CPK")
        all_annotation_boxes.append((bh, merged_box, kind_c, vn_c, lbl_c, bh))
        cpk_boxes_all.append((bh, merged_box, vn_c))
    for th, tb, tp, t_lyr in cpk_texts_raw:
        if th not in merged_cpk_text_handles:
            vn_c = _infer_view_for_box(tb)
            kind_c = "FAI_BALLOON" if t_lyr == "FAI_BALLOON" else "CPK_SYMBOL"
            all_annotation_boxes.append((th, tb, kind_c, vn_c, tp or kind_c, th))
            cpk_boxes_all.append((th, tb, vn_c))

    # Merge BOM_BALLOON item texts with their enclosing outer BOM circle (outside part body)
    merged_bom_text_handles: set[str] = set()
    for bh, bb in bom_balloon_entries:
        merged_box = bb
        lbl_parts = []
        for th, tb, tp in bom_texts_raw:
            tcx, tcy = 0.5 * (tb[0] + tb[2]), 0.5 * (tb[1] + tb[3])
            if bb[0] - 0.5 <= tcx <= bb[2] + 0.5 and bb[1] - 0.5 <= tcy <= bb[3] + 0.5:
                merged_bom_text_handles.add(th)
                merged_box = (
                    min(merged_box[0], tb[0]),
                    min(merged_box[1], tb[1]),
                    max(merged_box[2], tb[2]),
                    max(merged_box[3], tb[3]),
                )
                if tp:
                    lbl_parts.append(tp)
        vn_b = _infer_view_for_box(merged_box)
        all_annotation_boxes.append((bh, merged_box, "BOM_BALLOON", vn_b, "".join(lbl_parts) or "BOM", bh))
    for th, tb, tp in bom_texts_raw:
        if th not in merged_bom_text_handles:
            vn_b = _infer_view_for_box(tb)
            all_annotation_boxes.append((th, tb, "BOM_BALLOON", vn_b, tp or "BOM", th))

    # Classify standalone DIM & CALLOUT lines into shoulders vs landings vs leaders, and add to all_leader_segments
    max_shoulder_len_mm = 0.0
    max_leader_len_mm = 0.0
    long_leaders: list[dict[str, Any]] = []

    def _is_horizontal_underline_of(p1: tuple[float, float], p2: tuple[float, float], boxes: Sequence[tuple[str, tuple[float, float, float, float]]]) -> str | None:
        if abs(p2[1] - p1[1]) > 1e-2:
            return None
        lx0, lx1 = min(p1[0], p2[0]), max(p1[0], p2[0])
        ly = 0.5 * (p1[1] + p2[1])
        for bh, bx in boxes:
            if (bx[1] - 3.2 * inv_s <= ly <= bx[3] + 0.5 * inv_s) and (min(lx1, bx[2]) >= max(lx0, bx[0]) - 2.2 * inv_s):
                return bh
        return None

    def _leader_min_req_clearance_mm(p1: tuple[float, float], p2: tuple[float, float]) -> float:
        if not view_part_bboxes:
            return 0.0
        mx, my = 0.5 * (p1[0] + p2[0]), 0.5 * (p1[1] + p2[1])
        best_pb = None
        best_d = 1e18
        for pb_k in view_part_bboxes.values():
            d_k = min(_point_to_box_dist(p1[0], p1[1], pb_k), _point_to_box_dist(mx, my, pb_k))
            if d_k < best_d:
                best_d = d_k
                best_pb = pb_k
        if best_pb is None or best_d > 5.0:
            return 0.0
        in_body_mm = _segment_len_inside_box(p1, p2, best_pb) * eff_scale
        min_exit_mm = max(_min_dist_to_exit_box_qa(p1, best_pb), _min_dist_to_exit_box_qa(p2, best_pb)) * eff_scale
        return max(in_body_mm, min_exit_mm)

    for lh, p1, p2 in msp_dim_lines:
        seg_len = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        len_mm = seg_len * eff_scale
        is_axis = (abs(p2[0] - p1[0]) <= 1e-2) or (abs(p2[1] - p1[1]) <= 1e-2)
        dl_meta = msp_dim_line_meta.get(lh) or {}
        dl_role = str(dl_meta.get("entity_role") or "").upper()
        if dl_role == "DIAM_LANDING":
            all_leader_segments.append((str(dl_meta.get("owner_handle") or lh), p1, p2, "DIAM_LANDING"))
            continue
        if dl_role == "THERMAL_DIM_LINE":
            all_leader_segments.append((str(dl_meta.get("owner_handle") or lh), p1, p2, "DIM_LINE"))
            continue
        if dl_role == "DIM_SHOULDER":
            all_leader_segments.append((str(dl_meta.get("owner_handle") or lh), p1, p2, "DIM_SHOULDER"))
            if len_mm > max_shoulder_len_mm:
                max_shoulder_len_mm = len_mm
            if len_mm > 19.0:
                long_leaders.append({
                    "kind": "SHOULDER",
                    "owner_id": str(dl_meta.get("owner_handle") or lh),
                    "paper_len_mm": round(len_mm, 2),
                    "p1": [round(p1[0], 3), round(p1[1], 3)],
                    "p2": [round(p2[0], 3), round(p2[1], 3)],
                })
            continue
        if dl_role == "DIAM_LEADER":
            is_axis = False
        rc_owner = _is_horizontal_underline_of(p1, p2, radius_chamfer_boxes)
        if rc_owner is not None:
            all_leader_segments.append((rc_owner, p1, p2, "RADIUS_LANDING"))
        elif is_axis:
            diam_owner = _is_horizontal_underline_of(p1, p2, dim_diam_handles_and_boxes)
            if diam_owner is not None:
                all_leader_segments.append((diam_owner, p1, p2, "DIAM_LANDING"))
            else:
                all_leader_segments.append((lh, p1, p2, "DIM_SHOULDER"))
                if len_mm > max_shoulder_len_mm:
                    max_shoulder_len_mm = len_mm
                if len_mm > 19.0:
                    long_leaders.append({
                        "kind": "SHOULDER",
                        "owner_id": lh,
                        "paper_len_mm": round(len_mm, 2),
                        "p1": [round(p1[0], 3), round(p1[1], 3)],
                        "p2": [round(p2[0], 3), round(p2[1], 3)],
                    })
        else:
            all_leader_segments.append((lh, p1, p2, "DIM_LEADER"))
            if len_mm > max_leader_len_mm:
                max_leader_len_mm = len_mm
            req_clr = _leader_min_req_clearance_mm(p1, p2)
            if len_mm > max(36.0, req_clr + 16.0):
                long_leaders.append({
                    "kind": "LEADER",
                    "owner_id": lh,
                    "paper_len_mm": round(len_mm, 2),
                    "allowed_mm": round(max(36.0, req_clr + 16.0), 2),
                    "p1": [round(p1[0], 3), round(p1[1], 3)],
                    "p2": [round(p2[0], 3), round(p2[1], 3)],
                })

    for lh, p1, p2 in msp_callout_lines:
        seg_len = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        len_mm = seg_len * eff_scale
        co_owner = _is_horizontal_underline_of(p1, p2, callout_boxes)
        if co_owner is not None:
            all_leader_segments.append((co_owner, p1, p2, "CALLOUT_LANDING"))
        else:
            all_leader_segments.append((lh, p1, p2, "CALLOUT_LEADER"))
            if len_mm > max_leader_len_mm:
                max_leader_len_mm = len_mm
            req_clr = _leader_min_req_clearance_mm(p1, p2)
            if len_mm > max(36.0, req_clr + 16.0):
                long_leaders.append({
                    "kind": "CALLOUT_LEADER",
                    "owner_id": lh,
                    "paper_len_mm": round(len_mm, 2),
                    "allowed_mm": round(max(36.0, req_clr + 16.0), 2),
                    "p1": [round(p1[0], 3), round(p1[1], 3)],
                    "p2": [round(p2[0], 3), round(p2[1], 3)],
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

    # Pairwise collisions & near-misses (< 0.5 mm paper-space clearance) across ALL annotation kinds!
    collisions: list[list[str]] = []
    near_miss_pairs: list[dict[str, Any]] = []
    for i in range(len(all_annotation_boxes)):
        h1, b1, k1, _v1, _t1, _o1 = all_annotation_boxes[i]
        for j in range(i + 1, len(all_annotation_boxes)):
            h2, b2, k2, _v2, _t2, _o2 = all_annotation_boxes[j]
            if _box_overlaps(b1, b2, pad=1e-4):
                collisions.append([h1, h2])
            else:
                d_clr_mm = _box_distance(b1, b2) * eff_scale
                if d_clr_mm < 0.5:
                    near_miss_pairs.append({
                        "a": h1,
                        "b": h2,
                        "kind_a": k1,
                        "kind_b": k2,
                        "clearance_mm": round(d_clr_mm, 3),
                    })

    # Leader / dim-line / shoulder cutting through ANY non-owner annotation box (plus DIM_LINE self-cuts
    # AND V5 Round-2 rotated 90° vertical dim-text vs leader/shoulder clearance <= 0.4 mm paper space!)
    leader_text_hits: list[dict[str, Any]] = []
    for seg_owner, p1, p2, seg_kind in all_leader_segments:
        is_leader_or_shoulder = seg_kind in (
            "DIM_LEADER", "CALLOUT_LEADER", "DIM_SHOULDER", "DIAM_LANDING", "RADIUS_LANDING", "CALLOUT_LANDING"
        )
        for txt_id, tbox, t_kind, _tv, _tt, t_owner in all_annotation_boxes:
            if seg_kind != "DIM_LINE" and seg_owner == t_owner:
                continue
            hit = _segments_intersect_box(p1, p2, tbox)
            if (not hit) and is_leader_or_shoulder and t_kind == "DIM":
                tw_b = max(tbox[2] - tbox[0], 1e-6)
                th_b = max(tbox[3] - tbox[1], 1e-6)
                if (txt_id in vertical_dim_handles) or (th_b > 1.15 * tw_b):
                    # Rotated 90° vertical dimension text: enforce > 0.4 mm paper-space clearance from leaders/shoulders!
                    if (_segment_to_box_dist(p1, p2, tbox) * eff_scale) <= 0.4:
                        hit = True
            if hit:
                leader_text_hits.append({
                    "line_handle": seg_owner,
                    "line_kind": seg_kind,
                    "text_handle": txt_id,
                    "text_kind": t_kind,
                })

    # R2-3 + R3-1 + C4-1: Check ALL annotation kinds (DIM including DIAMETER, RADIUS_CHAMFER, CALLOUT, CPK_SYMBOL,
    # and "DETAIL B" CUTLINE labels) against part body!
    # For concave L/C/U-shaped views where visible geometry fills < 35% of the rectangular bbox
    # (e.g. thin bent heatpipes with a huge open air bay inside the L-bend), check actual visible-edge
    # proximity (<= 1.2 mm) instead of penalizing clean open-bay engineering dimensions.
    if view_part_bboxes:
        view_is_sparse_concave: dict[str, bool] = {}
        view_vis_segs_map: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]] = {}
        for vn_p, pb_p in view_part_bboxes.items():
            pw_p = max(pb_p[2] - pb_p[0], 1e-3)
            ph_p = max(pb_p[3] - pb_p[1], 1e-3)
            v_segs = [
                ((sx0, sy0), (sx1, sy1)) for sx0, sy0, sx1, sy1 in vis_segs
                if (min(sx0, sx1) <= pb_p[2] + 1.0 and max(sx0, sx1) >= pb_p[0] - 1.0
                    and min(sy0, sy1) <= pb_p[3] + 1.0 and max(sy0, sy1) >= pb_p[1] - 1.0)
            ]
            view_vis_segs_map[vn_p] = v_segs
            if len(v_segs) >= 4 and pw_p > 15.0 and ph_p > 15.0:
                grid_n = 10
                hit_cells: set[tuple[int, int]] = set()
                for sa, sb in v_segs:
                    steps_g = max(2, int(math.hypot(sb[0] - sa[0], sb[1] - sa[1]) / max(min(pw_p, ph_p) / grid_n, 1.0)) + 1)
                    steps_g = min(steps_g, 24)
                    for kg in range(steps_g + 1):
                        t_g = kg / float(steps_g)
                        gx = sa[0] + t_g * (sb[0] - sa[0])
                        gy = sa[1] + t_g * (sb[1] - sa[1])
                        ci = max(0, min(grid_n - 1, int((gx - pb_p[0]) / pw_p * grid_n)))
                        cj = max(0, min(grid_n - 1, int((gy - pb_p[1]) / ph_p * grid_n)))
                        hit_cells.add((ci, cj))
                # Only treat as concave open-bay when occupancy < 32% AND part spans a large 2D L-envelope (not thin strip)
                aspect_p = max(pw_p, ph_p) / max(min(pw_p, ph_p), 1e-3)
                view_is_sparse_concave[vn_p] = (len(hit_cells) / float(grid_n * grid_n)) < 0.32 and aspect_p < 2.2
            else:
                view_is_sparse_concave[vn_p] = False

        for aid, abox, akind, vn_a, tp_a, _oid in all_annotation_boxes:
            is_detail_lbl = (akind == "CUTLINE" and "DETAIL" in str(tp_a or "").upper())
            if akind not in ("DIM", "RADIUS_CHAMFER", "CALLOUT", "CPK_SYMBOL", "FAI_BALLOON", "BOM_BALLOON") and not is_detail_lbl:
                continue
            for vn_p, pb_p in view_part_bboxes.items():
                if _box_inside_part_body(abox, pb_p):
                    if view_is_sparse_concave.get(vn_p):
                        ab_pad = (abox[0] - 1.2 * inv_s, abox[1] - 1.2 * inv_s, abox[2] + 1.2 * inv_s, abox[3] + 1.2 * inv_s)
                        if not any(_segments_intersect_box(sa, sb, ab_pad) for sa, sb in view_vis_segs_map.get(vn_p, ())):
                            continue
                    if aid not in inside_body_handles:
                        inside_body_handles.append(aid)
                    break

    # R3-1: Strict DETAIL B floating-defpoint gate (no linear dim inside detail_b > 3.0 mm from clipped visible wall!)
    detail_b_floating: list[dict[str, Any]] = [
        fd for fd in floating_dimensions
        if str(fd.get("view") or "").lower() == "detail_b" and float(fd.get("min_dist_mm") or 0.0) > 3.0
    ]
    detail_b_floating_count = len(detail_b_floating)

    # CPK_SYMBOL balloon overlapping any view's part body bbox OR floating > 12 mm paper-space from nearest dim text
    cpk_on_body: list[dict[str, Any]] = []
    if view_part_bboxes:
        for ch, cbox, _cv in cpk_boxes_all:
            for vn_p, pb_p in view_part_bboxes.items():
                if _box_inside_part_body(cbox, pb_p):
                    cpk_on_body.append({"handle": ch, "view": vn_p})
                    break
    cpk_on_body_count = len(cpk_on_body)

    dim_only_boxes = [b for _h, b, k, _v, _t, _o in all_annotation_boxes if k in ("DIM", "RADIUS_CHAMFER")]
    floating_cpk_balloons: list[dict[str, Any]] = []
    if cpk_boxes_all and dim_only_boxes:
        for ch, cbox, cv in cpk_boxes_all:
            min_cpk_mm = min(_box_distance(cbox, db) * eff_scale for db in dim_only_boxes)
            if min_cpk_mm > 12.0:
                entry = {"handle": ch, "kind": "CPK_SYMBOL", "view": cv, "paper_dist_mm": round(min_cpk_mm, 2)}
                floating_cpk_balloons.append(entry)
                floating_texts.append(entry)

    # Empty section view check (section view with 0 hatch entities AND 0 visible section cut outline)
    hatch_segs_all: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for e in msp:
        if str(getattr(e.dxf, "layer", "") or "").upper() in ("SECTION_HATCH", "SECTION_HATCH_INSERT"):
            if e.dxftype() == "LINE":
                hatch_segs_all.append(
                    ((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)))
                )
            elif e.dxftype() == "HATCH":
                hatch_segs_all.append(((0.0, 0.0), (0.0, 0.0)))

    empty_sections: list[str] = []
    section_hatch_count = len(hatch_segs_all)
    if view_part_bboxes and "section" in view_part_bboxes:
        sb = view_part_bboxes["section"]
        sx0, sy0, sx1, sy1 = sb[0] - 2.0, sb[1] - 2.0, sb[2] + 2.0, sb[3] + 2.0
        sec_hatch_in = sum(
            1 for hs1, hs2 in hatch_segs_all
            if (sx0 <= hs1[0] <= sx1 and sy0 <= hs1[1] <= sy1) or (sx0 <= hs2[0] <= sx1 and sy0 <= hs2[1] <= sy1)
        )
        sec_vis_in = sum(
            1 for x1, y1, x2, y2 in vis_segs
            if (sx0 <= x1 <= sx1 and sy0 <= y1 <= sy1) or (sx0 <= x2 <= sx1 and sy0 <= y2 <= sy1)
        ) + sum(
            1 for cx_v, cy_v, _r_v in vis_circles if sx0 <= cx_v <= sx1 and sy0 <= cy_v <= sy1
        ) + sum(
            1 for cx_v, cy_v, _r_v, _a0, _a1 in vis_arcs if sx0 <= cx_v <= sx1 and sy0 <= cy_v <= sy1
        )
        section_hatch_count = sec_hatch_in
        if sec_hatch_in == 0 and sec_vis_in == 0:
            empty_sections.append("section")
    empty_section_views = len(empty_sections)

    # Phase G3 Red-Line Metric 3 + R2-2: Empty viewport detection & PaperSpace viewport clipping / REVISIONS overlap check!
    empty_view_count = 0
    ps_viewports: list[dict[str, Any]] = []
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
                pc = vp_ent.dxf.center
                mcx_v, mcy_v = float(vc.x), float(vc.y)
                pcx_v, pcy_v = float(pc.x), float(pc.y)
                vp_scale = vh_p / mh_v
                ps_viewports.append({
                    "handle": vp_ent.dxf.handle,
                    "layout": str(layout_name),
                    "view": str(_metadata(vp_ent).get("view") or "").strip().lower(),
                    "mc": (mcx_v, mcy_v),
                    "pc": (pcx_v, pcy_v),
                    "mw": mw_v,
                    "mh": mh_v,
                    "pw": vw_p,
                    "ph": vh_p,
                    "scale": vp_scale,
                    "m_rect": (mcx_v - 0.5 * mw_v, mcy_v - 0.5 * mh_v, mcx_v + 0.5 * mw_v, mcy_v + 0.5 * mh_v),
                    "p_rect": (pcx_v - 0.5 * vw_p, pcy_v - 0.5 * vh_p, pcx_v + 0.5 * vw_p, pcy_v + 0.5 * vh_p),
                })
                vx0, vy0 = mcx_v - mw_v * 0.52, mcy_v - mh_v * 0.52
                vx1, vy1 = mcx_v + mw_v * 0.52, mcy_v + mh_v * 0.52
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

    # R2-2: Check EVERY annotation box against its owning PaperSpace viewport & A3 REVISIONS / TITLE_BLOCK / TOLERANCE zones!
    viewport_clipped: list[dict[str, Any]] = []
    sheet_tables = (
        ("REVISIONS", (292.0, 267.0, 412.0, 289.0)),
        ("TITLE_BLOCK", (228.0, 8.0, 412.0, 50.0)),
        ("GENERAL_TOLERANCE", (8.0, 8.0, 88.0, 46.0)),
    )
    if ps_viewports:
        for aid, abox, akind, vn_a, txt_p, _oid in all_annotation_boxes:
            cx_a = 0.5 * (abox[0] + abox[2])
            cy_a = 0.5 * (abox[1] + abox[3])
            best_vp = None
            best_vd = 1e18
            for vinfo in ps_viewports:
                d_v = _point_to_box_dist(cx_a, cy_a, vinfo["m_rect"])
                if d_v < best_vd:
                    best_vd = d_v
                    best_vp = vinfo
            if best_vp is None:
                continue
            mcx_v, mcy_v = best_vp["mc"]
            pcx_v, pcy_v = best_vp["pc"]
            sc_v = best_vp["scale"]
            p_box = (
                pcx_v + (abox[0] - mcx_v) * sc_v,
                pcy_v + (abox[1] - mcy_v) * sc_v,
                pcx_v + (abox[2] - mcx_v) * sc_v,
                pcy_v + (abox[3] - mcy_v) * sc_v,
            )
            vp_x0, vp_y0, vp_x1, vp_y1 = best_vp["p_rect"]
            clip_mm = max(
                vp_x0 - p_box[0],
                p_box[2] - vp_x1,
                vp_y0 - p_box[1],
                p_box[3] - vp_y1,
                0.0,
            )
            hit_table = None
            for tname, trect in sheet_tables:
                if _box_overlaps(p_box, trect, pad=0.0):
                    hit_table = tname
                    break
            if clip_mm > 0.5 or hit_table is not None:
                viewport_clipped.append({
                    "id": aid,
                    "kind": akind,
                    "view": vn_a,
                    "text": txt_p,
                    "clip_mm": round(clip_mm, 2),
                    "table_overlap": hit_table,
                    "paper_bbox": [round(x, 2) for x in p_box],
                    "vp_rect": [round(x, 2) for x in best_vp["p_rect"]],
                })
    viewport_clipped_count = len(viewport_clipped)

    # Phase G3 Red-Line Metric 4: ISO 128 unhatched solid shaft check
    hatched_solid_shaft_count = 0
    if unhatched_shaft_bboxes:
        for sbox in unhatched_shaft_bboxes:
            if any(_segments_intersect_box(hs1, hs2, sbox) for hs1, hs2 in hatch_segs_all):
                hatched_solid_shaft_count += 1

    # -------------------------------------------------------------------------
    # V5-M6A Gates 10-14: Closing ALL 5 blind spots from cad-drawing-auditor v2.0
    # -------------------------------------------------------------------------
    unanchored_extline_count = len(unanchored_extlines)

    # Gate 11: Void Leader Check (LEADER, MULTILEADER, and rendered CALLOUT leader tips <= 2.0 mm)
    void_leaders: list[dict[str, Any]] = []
    if has_visible_geom:
        ldr_tol_mm = 2.0 / min(eff_scale, 1.0)
        # 11A. Native DXF LEADER entities
        for ent in msp.query("LEADER"):
            try:
                verts = list(ent.vertices)
                if not verts:
                    continue
                tip = (float(verts[0][0]), float(verts[0][1]))
                d_tip = _min_dist_to_visible_or_center(tip, vis_segs, vis_circles, vis_arcs, cen_segs, cen_circs)
                if d_tip > ldr_tol_mm:
                    void_leaders.append({
                        "handle": ent.dxf.handle,
                        "kind": "LEADER",
                        "tip": [round(tip[0], 3), round(tip[1], 3)],
                        "min_dist_mm": round(d_tip, 2),
                    })
            except Exception:
                continue
        # 11B. Native DXF MULTILEADER entities
        for ent in msp.query("MULTILEADER"):
            try:
                ctx = getattr(ent, "context", None)
                leaders_ml = getattr(ctx, "leaders", None) or ()
                for ld in leaders_ml:
                    for ll in (getattr(ld, "lines", None) or ()):
                        lverts = list(getattr(ll, "vertices", None) or ())
                        if not lverts:
                            continue
                        tip = (float(lverts[0][0]), float(lverts[0][1]))
                        d_tip = _min_dist_to_visible_or_center(tip, vis_segs, vis_circles, vis_arcs, cen_segs, cen_circs)
                        if d_tip > ldr_tol_mm:
                            void_leaders.append({
                                "handle": ent.dxf.handle,
                                "kind": "MULTILEADER",
                                "tip": [round(tip[0], 3), round(tip[1], 3)],
                                "min_dist_mm": round(d_tip, 2),
                            })
            except Exception:
                continue
        # 11C. Rendered CALLOUT leader lines (identify tip via CALLOUT SOLID arrowhead or endpoint farthest from text)
        callout_arrow_tips: list[tuple[float, float]] = []
        for ent in msp:
            if ent.dxftype() == "SOLID" and str(getattr(ent.dxf, "layer", "") or "").upper() in ("CALLOUT", "CALLOUT_THROUGH", "CALLOUT_BLIND"):
                try:
                    v0 = ent.dxf.vtx0
                    callout_arrow_tips.append((float(v0.x), float(v0.y)))
                except Exception:
                    continue
        for seg_owner, p1_l, p2_l, seg_kind in all_leader_segments:
            if seg_kind != "CALLOUT_LEADER":
                continue
            tip_c: tuple[float, float] | None = None
            if callout_arrow_tips:
                d1_a = min(math.hypot(p1_l[0] - ax, p1_l[1] - ay) for ax, ay in callout_arrow_tips)
                d2_a = min(math.hypot(p2_l[0] - ax, p2_l[1] - ay) for ax, ay in callout_arrow_tips)
                if min(d1_a, d2_a) <= 0.8:
                    tip_c = p1_l if d1_a <= d2_a else p2_l
            if tip_c is None and callout_boxes:
                d1_b = min(_point_to_box_dist(p1_l[0], p1_l[1], cb) for _, cb in callout_boxes)
                d2_b = min(_point_to_box_dist(p2_l[0], p2_l[1], cb) for _, cb in callout_boxes)
                tip_c = p1_l if d1_b >= d2_b else p2_l
            if tip_c is None:
                continue
            d_tip = _min_dist_to_visible_or_center(tip_c, vis_segs, vis_circles, vis_arcs, cen_segs, cen_circs)
            if d_tip > ldr_tol_mm:
                void_leaders.append({
                    "handle": seg_owner,
                    "kind": "CALLOUT_LEADER",
                    "tip": [round(tip_c[0], 3), round(tip_c[1], 3)],
                    "min_dist_mm": round(d_tip, 2),
                })
    void_leader_count = len(void_leaders)

    # Gate 12: Collinear Overlapping Linear Dimension Lines in the same view
    collinear_dim_overlaps: list[dict[str, Any]] = []
    for i in range(len(linear_dim_tracks)):
        ti = linear_dim_tracks[i]
        for j in range(i + 1, len(linear_dim_tracks)):
            tj = linear_dim_tracks[j]
            if ti["view"] != tj["view"]:
                continue
            dot_u = ti["ux"] * tj["ux"] + ti["uy"] * tj["uy"]
            if abs(dot_u) < 0.998:
                continue
            h_ref = min(float(ti["text_height"]), float(tj["text_height"]))
            track_diff = abs(float(ti["track"]) - float(tj["track"]))
            if track_diff >= 1.1 * h_ref:
                continue
            ov_span = min(float(ti["u_max"]), float(tj["u_max"])) - max(float(ti["u_min"]), float(tj["u_min"]))
            if ov_span > 0.25:
                collinear_dim_overlaps.append({
                    "dim_a": ti["handle"],
                    "dim_b": tj["handle"],
                    "view": ti["view"],
                    "track_diff": round(track_diff, 3),
                    "min_allowed": round(1.1 * h_ref, 3),
                    "span_overlap": round(ov_span, 3),
                })
    collinear_dim_overlap_count = len(collinear_dim_overlaps)

    # Gate 13: DIMENSION Line / Extension Segment hitting ANY other TEXT/MTEXT bbox (all layers!)
    all_msp_text_boxes: list[tuple[str, tuple[float, float, float, float], str | None, str]] = []
    # Include all DIMENSION rendered text boxes
    for aid, abox, akind, _vn_a, tp_a, a_owner in all_annotation_boxes:
        if akind == "DIM":
            all_msp_text_boxes.append((aid, abox, a_owner, tp_a))
    # Include EVERY standalone TEXT / MTEXT entity across ALL modelspace layers
    for ent in msp:
        if ent.dxftype() in ("TEXT", "MTEXT"):
            tb_all = _standalone_text_bbox(ent)
            if tb_all is None:
                continue
            raw_s = str(getattr(ent.dxf, "text", "") or "") if ent.dxftype() == "TEXT" else str(getattr(ent, "text", "") or "")
            all_msp_text_boxes.append((ent.dxf.handle, tb_all, None, raw_s.strip()[:40]))

    dimline_text_hits: list[dict[str, Any]] = []
    seen_dim_txt_hits: set[tuple[str, str]] = set()
    for d_handle, s1_d, s2_d in dim_only_segments:
        for txt_h_id, tbox_m, txt_owner, txt_prev in all_msp_text_boxes:
            if txt_owner is not None and txt_owner == d_handle:
                continue
            hit_key = (d_handle, txt_h_id)
            if hit_key in seen_dim_txt_hits:
                continue
            if _segments_intersect_box(s1_d, s2_d, tbox_m):
                seen_dim_txt_hits.add(hit_key)
                dimline_text_hits.append({
                    "dim_handle": d_handle,
                    "text_handle": txt_h_id,
                    "text": txt_prev,
                })
    dimline_text_hit_count = len(dimline_text_hits)

    # Gate 14A: Orphan Centerline Crosses (standalone CENTER crosshair with NO geometry within 2.0 mm)
    orphan_centerlines: list[dict[str, Any]] = []
    if has_visible_geom and len(cen_segs) >= 2:
        cen_tol_mm = 2.0 / min(eff_scale, 1.0)
        detected_crosses: list[tuple[float, float, tuple[float, float, float, float], tuple[float, float, float, float]]] = []
        for i in range(len(cen_segs)):
            _hi, x1a, y1a, x2a, y2a = cen_segs[i]
            la = math.hypot(x2a - x1a, y2a - y1a)
            if la < 1e-4:
                continue
            uxa, uya = (x2a - x1a) / la, (y2a - y1a) / la
            for j in range(i + 1, len(cen_segs)):
                _hj, x1b, y1b, x2b, y2b = cen_segs[j]
                lb = math.hypot(x2b - x1b, y2b - y1b)
                if lb < 1e-4:
                    continue
                uxb, uyb = (x2b - x1b) / lb, (y2b - y1b) / lb
                if abs(uxa * uxb + uya * uyb) > 0.12:
                    continue
                inter = _segment_intersection_2d((x1a, y1a), (x2a, y2a), (x1b, y1b), (x2b, y2b))
                if inter is None:
                    continue
                ix, iy, t1, t2 = inter
                if not (0.15 <= t1 <= 0.85 and 0.15 <= t2 <= 0.85):
                    continue
                if any(math.hypot(ix - cx_e, iy - cy_e) <= 1.0 for cx_e, cy_e, _, _ in detected_crosses):
                    continue
                detected_crosses.append((ix, iy, (x1a, y1a, x2a, y2a), (x1b, y1b, x2b, y2b)))

        for ix, iy, seg_a, seg_b in detected_crosses:
            # Valid if any visible circle/arc center is within cen_tol_mm of (ix, iy)
            has_backing = False
            for vcx, vcy, _vr in vis_circles:
                if math.hypot(vcx - ix, vcy - iy) <= cen_tol_mm:
                    has_backing = True
                    break
            if not has_backing:
                for vcx, vcy, _vr, _a0, _a1 in vis_arcs:
                    if math.hypot(vcx - ix, vcy - iy) <= cen_tol_mm:
                        has_backing = True
                        break
            if not has_backing:
                # Valid if any visible geometry passes within cen_tol_mm of the crosshair center
                if _min_dist_to_visible((ix, iy), vis_segs, vis_circles, vis_arcs, allow_circle_center=True) <= cen_tol_mm:
                    has_backing = True
            if not has_backing:
                # Valid if visible geometry crosses both arms (e.g. polygon-approximated circle or symmetric slot)
                arm_a_hit = any(
                    _segment_intersection_2d((seg_a[0], seg_a[1]), (seg_a[2], seg_a[3]), (vx1, vy1), (vx2, vy2)) is not None
                    for vx1, vy1, vx2, vy2 in vis_segs
                )
                arm_b_hit = any(
                    _segment_intersection_2d((seg_b[0], seg_b[1]), (seg_b[2], seg_b[3]), (vx1, vy1), (vx2, vy2)) is not None
                    for vx1, vy1, vx2, vy2 in vis_segs
                )
                if arm_a_hit and arm_b_hit:
                    has_backing = True
            if not has_backing:
                orphan_centerlines.append({"center": [round(ix, 3), round(iy, 3)]})
    orphan_centerline_count = len(orphan_centerlines)

    # Gate 14B: View-Title Ownership Mismatch (PaperSpace AND ModelSpace!)
    title_mismatches: list[dict[str, Any]] = []
    # Map each PaperSpace viewport to its view name if not already tagged via XDATA
    if ps_viewports and view_part_bboxes:
        for vinfo in ps_viewports:
            if not vinfo.get("view"):
                mcx_v, mcy_v = vinfo["mc"]
                best_vn = ""
                best_md = 1e18
                for vn_k, pb_k in view_part_bboxes.items():
                    dm = _point_to_box_dist(mcx_v, mcy_v, pb_k)
                    if dm < best_md:
                        best_md = dm
                        best_vn = str(vn_k).lower()
                if best_vn:
                    vinfo["view"] = best_vn

    # Check PaperSpace view titles against all PaperSpace viewports
    if len(ps_viewports) >= 2:
        for layout_name in doc.layout_names():
            if str(layout_name).lower() == "model":
                continue
            lyt = doc.layouts.get(layout_name)
            lyt_vps = [v for v in ps_viewports if v["layout"] == str(layout_name)]
            if len(lyt_vps) < 2:
                continue
            for ent in lyt:
                if ent.dxftype() not in ("TEXT", "MTEXT"):
                    continue
                raw_t = str(getattr(ent.dxf, "text", "") or "") if ent.dxftype() == "TEXT" else str(getattr(ent, "text", "") or "")
                owner_v = _parse_view_title_owner(raw_t, _metadata(ent))
                if not owner_v:
                    continue
                tbox_p = _standalone_text_bbox(ent)
                if tbox_p is None:
                    continue
                tcx_p = 0.5 * (tbox_p[0] + tbox_p[2])
                tcy_p = 0.5 * (tbox_p[1] + tbox_p[3])
                # 1. Check if title overlaps ANY viewport box (e.g. sitting ON TOP of SECTION A-A!)
                hit_vp = None
                for vinfo in lyt_vps:
                    if _box_overlaps(tbox_p, vinfo["p_rect"], pad=0.2):
                        hit_vp = vinfo
                        break
                if hit_vp is not None:
                    title_mismatches.append({
                        "space": str(layout_name),
                        "text": raw_t.strip()[:40],
                        "owner_view": owner_v,
                        "reason": f"overlaps_viewport:{hit_vp.get('view') or hit_vp['handle']}",
                    })
                    continue
                # 2. Check if title is strictly closer to another viewport than its own viewport
                own_vps = [v for v in lyt_vps if v.get("view") == owner_v]
                if own_vps:
                    d_own = min(_point_to_box_dist(tcx_p, tcy_p, v["p_rect"]) for v in own_vps)
                    other_vps = [v for v in lyt_vps if v.get("view") != owner_v]
                    if other_vps:
                        closest_other = min(other_vps, key=lambda v: _point_to_box_dist(tcx_p, tcy_p, v["p_rect"]))
                        d_other = _point_to_box_dist(tcx_p, tcy_p, closest_other["p_rect"])
                        if d_other + 0.25 < d_own:
                            title_mismatches.append({
                                "space": str(layout_name),
                                "text": raw_t.strip()[:40],
                                "owner_view": owner_v,
                                "closer_view": closest_other.get("view") or closest_other["handle"],
                                "d_own": round(d_own, 2),
                                "d_other": round(d_other, 2),
                            })

    # Also check ModelSpace view titles against view_part_bboxes (catches MSP-only DXFs!)
    if view_part_bboxes and len(view_part_bboxes) >= 2:
        norm_vb = {str(k).strip().lower(): v for k, v in view_part_bboxes.items()}
        for ent in msp:
            if ent.dxftype() not in ("TEXT", "MTEXT"):
                continue
            raw_t = str(getattr(ent.dxf, "text", "") or "") if ent.dxftype() == "TEXT" else str(getattr(ent, "text", "") or "")
            owner_v = _parse_view_title_owner(raw_t, _metadata(ent))
            if not owner_v or owner_v not in norm_vb:
                continue
            tbox_m = _standalone_text_bbox(ent)
            if tbox_m is None:
                continue
            tcx_m = 0.5 * (tbox_m[0] + tbox_m[2])
            tcy_m = 0.5 * (tbox_m[1] + tbox_m[3])
            d_own = _point_to_box_dist(tcx_m, tcy_m, norm_vb[owner_v])
            for ov_k, ov_box in norm_vb.items():
                if ov_k == owner_v:
                    continue
                d_oth = _point_to_box_dist(tcx_m, tcy_m, ov_box)
                if _box_overlaps(tbox_m, ov_box, pad=0.1) or (d_oth + 0.25 < d_own):
                    title_mismatches.append({
                        "space": "modelspace",
                        "text": raw_t.strip()[:40],
                        "owner_view": owner_v,
                        "closer_view": ov_k,
                        "d_own": round(d_own, 2),
                        "d_other": round(d_oth, 2),
                    })
                    break

    title_mismatch_count = len(title_mismatches)
    orphan_centerline_and_title_mismatch_count = orphan_centerline_count + title_mismatch_count

    # Check linetypes & entities
    center_ents = [e for e in msp if str(getattr(e.dxf, "layer", "") or "").upper() in ("CENTER", "CENTER_PITCH")]
    hidden_ents = [e for e in msp if str(getattr(e.dxf, "layer", "") or "").upper() == "HIDDEN"]
    circle_arc_ents = [e for e in msp if e.dxftype() in ("CIRCLE", "ARC")]
    callout_text_ents = [
        e for e in msp
        if e.dxftype() in ("TEXT", "MTEXT") and str(getattr(e.dxf, "layer", "") or "").upper() in ("DIM", "DIMENSIONS", "CALLOUT", "CALLOUT_THROUGH", "CALLOUT_BLIND")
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

    # V5 Round-2 Scale-Collapse Gate + Layer-3 Scale/BBox Sanity Check
    scale_bbox_anomalies: list[dict[str, Any]] = []
    if not raw_scale_valid or not (math.isfinite(eff_scale) and eff_scale > 0.0):
        scale_bbox_anomalies.append({
            "kind": "invalid_paper_scale",
            "paper_scale": paper_scale,
        })

    finite_view_bboxes: dict[str, tuple[float, float, float, float]] = {}
    for vn_k, pb_k in (view_part_bboxes or {}).items():
        try:
            coords_k = tuple(float(c) for c in pb_k)
            if len(coords_k) == 4 and all(math.isfinite(c) for c in coords_k):
                finite_view_bboxes[str(vn_k)] = coords_k  # type: ignore[assignment]
            else:
                scale_bbox_anomalies.append({
                    "kind": "non_finite_view_bbox",
                    "view": str(vn_k),
                })
        except Exception:
            scale_bbox_anomalies.append({
                "kind": "non_finite_view_bbox",
                "view": str(vn_k),
            })

    if part_3d_extent is not None:
        try:
            ext_vals = [abs(float(x)) for x in part_3d_extent]
            if len(ext_vals) == 3 and all(math.isfinite(x) for x in ext_vals):
                d_max = max(ext_vals)
                d_diag = math.hypot(*ext_vals)
                if d_diag > 1.0:
                    max_allowed_2d = max(2.2 * d_diag + 40.0, 2.5 * d_max + 40.0)
                    for vn_k, pb_k in finite_view_bboxes.items():
                        vw_k = abs(pb_k[2] - pb_k[0])
                        vh_k = abs(pb_k[3] - pb_k[1])
                        if vw_k > max_allowed_2d or vh_k > max_allowed_2d:
                            scale_bbox_anomalies.append({
                                "kind": "view_bbox_explosion",
                                "view": vn_k,
                                "width_mm": round(vw_k, 2),
                                "height_mm": round(vh_k, 2),
                                "limit_mm": round(max_allowed_2d, 2),
                                "part_3d_max_mm": round(d_max, 2),
                            })
                    if paper_scale is not None and raw_scale_valid:
                        paper_span_mm = eff_scale * d_max
                        if (eff_scale < 0.05 and d_max < 600.0) or (
                            eff_scale < 0.10 and d_max >= 20.0 and paper_span_mm < 12.0
                        ):
                            scale_bbox_anomalies.append({
                                "kind": "catastrophic_scale_collapse",
                                "paper_scale": round(eff_scale, 6),
                                "part_3d_max_mm": round(d_max, 2),
                                "paper_span_mm": round(paper_span_mm, 2),
                            })
        except Exception:
            pass

    scale_bbox_sanity_ok = len(scale_bbox_anomalies) == 0

    max_part_dim_audit = max(
        (max(pb[2] - pb[0], pb[3] - pb[1]) for pb in finite_view_bboxes.values()),
        default=0.0,
    )
    scale_collapse_detected = bool(
        paper_scale is not None and raw_scale_valid and float(paper_scale) < 0.10 and 0.0 < max_part_dim_audit < 450.0
    )

    gate_results = {
        "gate_01_dxf_integrity": bool(units_mm and len(auditor.errors) == 0 and len(auditor.fixes) == 0),
        "gate_02_text_collisions": len(collisions) == 0,
        "gate_03_leader_text_hits": len(leader_text_hits) == 0,
        "gate_04_dims_outside_body": len(inside_body_handles) == 0,
        "gate_05_no_floating_text_or_long_shoulder": bool(len(floating_texts) == 0 and max_shoulder_len_mm <= 20.0),
        "gate_06_cpk_outside_body": cpk_on_body_count == 0,
        "gate_07_non_empty_sections": empty_section_views == 0,
        "gate_08_no_viewport_clipping": bool(viewport_clipped_count == 0 and scale_bbox_sanity_ok),
        "gate_09_detail_b_and_cad_standards": bool(
            detail_b_floating_count == 0
            and (not scale_collapse_detected)
            and std_scale_ok
            and centerline_ok
            and dashed_hidden_ok
            and smooth_arc_ok
        ),
        "gate_10_anchored_extlines": unanchored_extline_count == 0,
        "gate_11_grounded_leaders": void_leader_count == 0,
        "gate_12_no_collinear_dim_overlap": collinear_dim_overlap_count == 0,
        "gate_13_no_dimline_text_hit": dimline_text_hit_count == 0,
        "gate_14_no_orphan_centerline_or_title_mismatch": orphan_centerline_and_title_mismatch_count == 0,
    }
    gates_passed_count = sum(1 for v in gate_results.values() if v)

    passed = all(gate_results.values()) and physics_ok

    geometry_snapshot = {
        "paper_scale": eff_scale,
        "view_bboxes": {
            str(k): [round(float(x), 3) if math.isfinite(float(x)) else None for x in v]
            for k, v in (view_part_bboxes or {}).items()
        },
        "annotation_boxes": [
            {
                "id": aid,
                "kind": kind,
                "view": vn_a,
                "bbox": [round(b[0], 3), round(b[1], 3), round(b[2], 3), round(b[3], 3)],
                "text": txt_p,
            }
            for aid, b, kind, vn_a, txt_p, _oid in all_annotation_boxes
        ],
        "leader_segments": [
            {
                "owner_id": oid,
                "kind": sk,
                "p1": [round(p1[0], 3), round(p1[1], 3)],
                "p2": [round(p2[0], 3), round(p2[1], 3)],
                "paper_len_mm": round(math.hypot(p2[0] - p1[0], p2[1] - p1[1]) * eff_scale, 2),
            }
            for oid, p1, p2, sk in all_leader_segments
        ],
        "collision_pairs": collisions,
        "near_miss_pairs": near_miss_pairs,
        "leader_hits": leader_text_hits,
        "long_leaders": long_leaders,
        "empty_sections": empty_sections,
        "viewport_clipped": viewport_clipped,
        "unanchored_extlines": unanchored_extlines,
        "void_leaders": void_leaders,
        "collinear_dim_overlaps": collinear_dim_overlaps,
        "dimline_text_hits": dimline_text_hits,
        "orphan_centerlines": orphan_centerlines,
        "title_mismatches": title_mismatches,
    }

    return {
        "passed": passed,
        "gates_total": 14,
        "gates_passed_count": gates_passed_count,
        "gate_results": gate_results,
        "units_mm": units_mm,
        "native_geometry_scale": 1.0,
        "dimension_count": len(dimensions),
        "callout_count": len(callout_text_ents),
        "total_annotation_count": len(dimensions) + len(callout_text_ents),
        "audit_error_count": len(auditor.errors),
        "audit_fix_count": len(auditor.fixes),
        "text_collision_pairs": collisions,
        "near_miss_pairs": near_miss_pairs,
        "leader_text_intersection_count": len(leader_text_hits),
        "leader_text_intersections": leader_text_hits[:20],
        "dimensions_inside_body_count": len(inside_body_handles),
        "dimensions_inside_body": inside_body_handles,
        "cpk_on_body_count": cpk_on_body_count,
        "cpk_on_body": cpk_on_body[:20],
        "viewport_clipped_count": viewport_clipped_count,
        "viewport_clipped": viewport_clipped[:20],
        "detail_b_floating_count": detail_b_floating_count,
        "detail_b_floating": detail_b_floating[:20],
        "unanchored_extline_count": unanchored_extline_count,
        "unanchored_extlines": unanchored_extlines[:20],
        "void_leader_count": void_leader_count,
        "void_leaders": void_leaders[:20],
        "collinear_dim_overlap_count": collinear_dim_overlap_count,
        "collinear_dim_overlaps": collinear_dim_overlaps[:20],
        "dimline_text_hit_count": dimline_text_hit_count,
        "dimline_text_hits": dimline_text_hits[:20],
        "orphan_centerline_count": orphan_centerline_count,
        "orphan_centerlines": orphan_centerlines[:20],
        "title_mismatch_count": title_mismatch_count,
        "title_mismatches": title_mismatches[:20],
        "orphan_centerline_and_title_mismatch_count": orphan_centerline_and_title_mismatch_count,
        "floating_dimension_count": len(floating_dimensions),
        "floating_dimensions": floating_dimensions[:20],
        "floating_text_count": len(floating_texts),
        "floating_texts": floating_texts[:20],
        "max_shoulder_len_mm": round(max_shoulder_len_mm, 2),
        "max_leader_len_mm": round(max_leader_len_mm, 2),
        "long_leaders": long_leaders[:20],
        "visible_edge_count": vis_linear_total,
        "micro_speckle_count": micro_speckle_count,
        "micro_speckle_ratio": micro_speckle_ratio,
        "empty_view_count": empty_view_count,
        "empty_section_views": empty_section_views,
        "section_hatch_count": section_hatch_count,
        "hatched_solid_shaft_count": hatched_solid_shaft_count,
        "duplicate_envelope_warnings": duplicate_envelope_warnings,
        "paper_scale": paper_scale,
        "paper_scale_label": format_standard_scale(paper_scale) if (paper_scale is not None and raw_scale_valid) else None,
        "is_standard_scale": std_scale_ok,
        "scale_collapse_detected": scale_collapse_detected,
        "scale_bbox_sanity_ok": scale_bbox_sanity_ok,
        "scale_bbox_anomalies": scale_bbox_anomalies,
        "hlr_outliers_dropped": int(hlr_outliers_dropped),
        "floating_cpk_count": len(floating_cpk_balloons),
        "centerline_count": len(center_ents),
        "centerline_ok": centerline_ok,
        "hidden_entity_count": len(hidden_ents),
        "dashed_hidden_linetype": dashed_hidden_ok,
        "circle_arc_entity_count": len(circle_arc_ents),
        "smooth_arc_circle_preserved": smooth_arc_ok,
        "dimension_records": records,
        "geometry_snapshot": geometry_snapshot,
    }
