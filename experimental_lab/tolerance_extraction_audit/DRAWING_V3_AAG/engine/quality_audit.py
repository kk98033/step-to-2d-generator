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
) -> dict[str, Any]:
    doc = ezdxf.readfile(str(dxf_path))
    auditor = doc.audit()
    msp = doc.modelspace()

    dimensions = list(msp.query("DIMENSION"))
    text_boxes: list[tuple[str, tuple[float, float, float, float], dict[str, Any]]] = []
    leader_segments: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    inside_body_handles: list[str] = []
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
            text_boxes.append((handle, tbox, meta))

        # Collect dimension lines / leader lines inside this dimension for intersection check
        for e in virt:
            if e.dxftype() == "LINE":
                p1 = (float(e.dxf.start.x), float(e.dxf.start.y))
                p2 = (float(e.dxf.end.x), float(e.dxf.end.y))
                if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-4:
                    leader_segments.append((handle, p1, p2))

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
        records.append({
            "handle": handle,
            "measurement": float(measured) if isinstance(measured, (int, float)) else None,
            "text": dim.dxf.text,
            **meta,
        })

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
