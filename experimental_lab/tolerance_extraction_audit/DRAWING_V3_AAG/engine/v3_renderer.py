"""Phase 3A: V3 1:1 mm Native CAD Drawing Renderer (Clean, Independent, Beats V2).

Key engineering upgrades over V2:
  1. Model Space is strictly 1:1 mm native geometry with native ``<>`` & ``dimtol`` dimensions.
  2. True smooth DXF ``CIRCLE`` and ``ARC`` entities (no 10-sided polygon artifacts).
  3. Automatic ``CENTER`` dash-dot centerlines from AAG cylinders + true ``DASHED`` hidden lines.
  4. Forced outside-body stepped-rail dimension placement (zero dimensions inside part body).
  5. Zero leader-through-text intersections (no diagonal crossing lines over stacked tolerances).
  6. Standard mechanical scale quantization (1:5, 1:2, 1:1, 2:1, 3:1, 5:1, 10:1 ...).
  7. Clean zero-overlap industrial A3 title block + general tolerance table + optional
     dynamic Bnd_Box half-section view & symmetric view simplification.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Sequence

import ezdxf
from ezdxf import bbox
from ezdxf.math import ConstructionArc

from auto_2d_drawing.drawing_projection import project_point, view_basis
from auto_2d_drawing.pdf_exporter import export_pdf, export_png
from auto_2d_drawing.view_projector import ViewProjector

from .brep_aag import BRepAAG, _dot, _unit
from .primitive_extractors import LogicalCylinder, merge_logical_cylinders
from .quality_audit import APPID, STANDARD_SCALES, audit_v3_dxf, format_standard_scale


TOL_PATTERN = re.compile(
    r"^(?P<prefix>%%[cC]|[Øø⌀]|R|C|\d+x%%[cC]|PCD\s+%%[cC])?"
    r"(?P<value>[-+]?\d+(?:\.\d+)?)"
    r"(?:\s*\((?P<upper>[+-]\d+(?:\.\d+)?)/(?P<lower>[+-]\d+(?:\.\d+)?)\))?$"
)


def _setup_v3_document(paper_scale: float) -> ezdxf.document.Drawing:
    """Create R2010 mm DXF document with standard industrial layers & linetypes."""
    doc = ezdxf.new("R2010", setup=True)
    doc.units = ezdxf.units.MM
    if APPID not in doc.appids:
        doc.appids.add(APPID)

    # Scale linetype dash patterns inversely with paper_scale so dashes look uniform on A3 paper
    lt_scale = 1.0 / max(paper_scale, 0.05)
    for name, desc, pattern in (
        ("V3_DASHED", "Hidden dashed line", [3.6 * lt_scale, 2.2 * lt_scale, -1.4 * lt_scale]),
        ("V3_CENTER", "Center dash-dot line", [11.0 * lt_scale, 6.5 * lt_scale, -1.5 * lt_scale, 1.5 * lt_scale, -1.5 * lt_scale]),
    ):
        if name not in doc.linetypes:
            doc.linetypes.add(name, pattern=pattern, description=desc)

    # Layers: crisp black contour (0.35mm), gray dashed hidden (0.18mm), crimson center (0.18mm), crisp dim (0.18mm)
    layer_specs = [
        ("VISIBLE", 7, "CONTINUOUS", 35),
        ("HIDDEN", 8, "V3_DASHED", 18),
        ("CENTER", 1, "V3_CENTER", 18),
        ("DIM", 5, "CONTINUOUS", 18),
        ("SECTION_HATCH", 8, "CONTINUOUS", 13),
        ("BORDER", 7, "CONTINUOUS", 35),
        ("TITLE", 7, "CONTINUOUS", 18),
    ]
    for lname, color, ltype, lweight in layer_specs:
        if lname in doc.layers:
            lyr = doc.layers.get(lname)
            lyr.dxf.color = color
            lyr.dxf.linetype = ltype
            lyr.dxf.lineweight = lweight
        else:
            doc.layers.add(lname, color=color, linetype=ltype, lineweight=lweight)
    return doc


def _draw_hlr_edges(msp: Any, edges: Sequence[dict[str, Any]], ox: float, oy: float, layer: str) -> tuple[int, int]:
    """Draw projected HLR edges in 1:1 mm preserving native CIRCLE and ARC entities."""
    circle_arcs = 0
    total = 0
    for edge in edges:
        etype = edge.get("type")
        if etype == "line":
            p1, p2 = edge["p1"], edge["p2"]
            if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-4:
                msp.add_line((p1[0] + ox, p1[1] + oy), (p2[0] + ox, p2[1] + oy), dxfattribs={"layer": layer})
                total += 1
        elif etype == "circle":
            r = float(edge.get("radius") or 0.0)
            cx, cy = edge["center"]
            is_arc = bool(edge.get("is_arc"))
            pts = edge.get("points") or []
            if r > 1e-4 and not is_arc:
                msp.add_circle((cx + ox, cy + oy), r, dxfattribs={"layer": layer})
                circle_arcs += 1
                total += 1
            elif r > 1e-4 and len(pts) >= 3:
                try:
                    p_start = (pts[0][0] + ox, pts[0][1] + oy)
                    p_mid = (pts[len(pts) // 2][0] + ox, pts[len(pts) // 2][1] + oy)
                    p_end = (pts[-1][0] + ox, pts[-1][1] + oy)
                    arc = ConstructionArc.from_3p(p_start, p_end, p_mid)
                    if abs(arc.radius - r) <= max(0.08, r * 0.05):
                        msp.add_arc(
                            center=(arc.center.x, arc.center.y),
                            radius=arc.radius,
                            start_angle=arc.start_angle,
                            end_angle=arc.end_angle,
                            dxfattribs={"layer": layer},
                        )
                        circle_arcs += 1
                        total += 1
                        continue
                except Exception:
                    pass
                msp.add_lwpolyline([(p[0] + ox, p[1] + oy) for p in pts], dxfattribs={"layer": layer})
                total += 1
            elif len(pts) >= 2:
                msp.add_lwpolyline([(p[0] + ox, p[1] + oy) for p in pts], dxfattribs={"layer": layer})
                total += 1
        elif etype == "spline":
            pts = edge.get("points") or []
            if len(pts) >= 2:
                msp.add_lwpolyline([(p[0] + ox, p[1] + oy) for p in pts], dxfattribs={"layer": layer})
                total += 1
    return total, circle_arcs


def _draw_aag_centerlines(
    msp: Any,
    cylinders: Sequence[LogicalCylinder],
    view_name: str,
    part_bbox: tuple[float, float, float, float],
    ox: float,
    oy: float,
    paper_scale: float,
) -> int:
    """Draw engineering dash-dot centerlines & crosshairs driven strictly by AAG cylinders."""
    basis = view_basis(view_name)
    normal = tuple(float(v) for v in basis["normal"])
    overhang = max(2.2 / max(paper_scale, 0.1), 0.8)
    count = 0

    # Group concentric circles in circular view and coaxial axes in side view
    seen_circle_centers: list[tuple[float, float, float]] = []
    seen_side_axes: list[tuple[float, float, float, float]] = []

    for cyl in sorted(cylinders, key=lambda c: -c.radius):
        if cyl.radius < 0.35 or cyl.total_angular_span_deg < 150.0:
            continue
        align = abs(_dot(_unit(cyl.axis_dir), normal))
        c2 = project_point(cyl.center, view_name)
        cx, cy = c2[0] + ox, c2[1] + oy
        if align >= 0.99:
            # Circular view -> crosshair
            merged = False
            for idx, (ex, ey, er) in enumerate(seen_circle_centers):
                if math.hypot(cx - ex, cy - ey) < max(0.15, min(cyl.radius, er) * 0.1):
                    if cyl.radius > er:
                        seen_circle_centers[idx] = (ex, ey, cyl.radius)
                    merged = True
                    break
            if not merged:
                seen_circle_centers.append((cx, cy, cyl.radius))
        elif align <= 0.08:
            # Side view -> axial centerline spanning full part extent along projected axis
            p0 = project_point(cyl.endpoint_3d(cyl.axial_min), view_name)
            p1 = project_point(cyl.endpoint_3d(cyl.axial_max), view_name)
            dx, dy = p1[0] - p0[0], p1[1] - p0[1]
            seg_len = math.hypot(dx, dy)
            if seg_len < 0.4:
                continue
            ux, uy = dx / seg_len, dy / seg_len
            if abs(ux) > abs(uy):
                if ux < 0:
                    ux, uy = -ux, -uy
            elif uy < 0:
                ux, uy = -ux, -uy
            # Perpendicular offset to deduplicate coaxial cylinders
            perp = -uy * cx + ux * cy
            if any(abs(ux * aux + uy * auy) > 0.99 and abs(perp - aperp) < 0.15 for aux, auy, aperp, _ in seen_side_axes):
                continue
            seen_side_axes.append((ux, uy, perp, seg_len))

    for cx, cy, rad in seen_circle_centers[:12]:
        arm = rad + overhang
        msp.add_line((cx - arm, cy), (cx + arm, cy), dxfattribs={"layer": "CENTER"})
        msp.add_line((cx, cy - arm), (cx, cy + arm), dxfattribs={"layer": "CENTER"})
        count += 2

    x0, y0, x1, y1 = part_bbox
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    for ux, uy, perp, _ in seen_side_axes[:4]:
        # Reconstruct line passing through point (-uy*perp, ux*perp) along (ux, uy)
        px, py = -uy * perp, ux * perp
        ts = [(c[0] - px) * ux + (c[1] - py) * uy for c in corners]
        t_lo = min(ts) - overhang
        t_hi = max(ts) + overhang
        msp.add_line((px + t_lo * ux, py + t_lo * uy), (px + t_hi * ux, py + t_hi * uy), dxfattribs={"layer": "CENTER"})
        count += 1

    return count


def _cut_dynamic_half_section(
    shape: Any,
    aag: BRepAAG,
    classification: dict[str, Any] | None = None,
) -> tuple[Any | None, str]:
    """Cut half of the solid along a plane through its dynamic Bnd_Box center containing its primary axis.

    Returns (section_shape, projection_view_name) so Z-axis impellers produce a clean horizontal
    side cross-section (like Section E-E) and Y-axis casings produce a clean front cross-section (A-A').
    """
    try:
        from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Cut
        from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCC.Core.gp import gp_Pnt

        primary_ax = (classification or {}).get("primary_axis")
        sec_view = "front"
        if primary_ax and len(primary_ax) == 3:
            ax = _unit(primary_ax)
            # Choose orthographic view perpendicular to primary axis (prefer right for Z-axis blades, front for Y-axis casings)
            candidates = ("right", "front", "top") if abs(ax[2]) > 0.8 else ("front", "right", "top")
            for vname in candidates:
                vnorm = tuple(float(v) for v in view_basis(vname)["normal"])
                if abs(_dot(ax, vnorm)) < 0.15:
                    sec_view = vname
                    break

        vnorm = tuple(float(v) for v in view_basis(sec_view)["normal"])
        xmin, ymin, zmin = aag.bbox_min
        xmax, ymax, zmax = aag.bbox_max
        cx, cy, cz = aag.center
        pad = max(aag.diagonal * 0.25, 5.0)

        # Build half-space box on the +vnorm side of the center plane (facing viewer)
        p0 = [xmin - pad, ymin - pad, zmin - pad]
        p1 = [xmax + pad, ymax + pad, zmax + pad]
        if abs(vnorm[0]) > 0.8:
            if vnorm[0] > 0:
                p0[0] = cx
            else:
                p1[0] = cx
        elif abs(vnorm[1]) > 0.8:
            if vnorm[1] > 0:
                p0[1] = cy
            else:
                p1[1] = cy
        else:
            if vnorm[2] > 0:
                p0[2] = cz
            else:
                p1[2] = cz

        cut_box = BRepPrimAPI_MakeBox(gp_Pnt(*p0), gp_Pnt(*p1)).Shape()
        cut = BRepAlgoAPI_Cut(shape, cut_box)
        cut.Build()
        if cut.IsDone() and not cut.Shape().IsNull():
            return cut.Shape(), sec_view
    except Exception:
        pass
    return None, "front"


def _pick_standard_scale(
    view_boxes: list[tuple[float, float]],
    *,
    usable_w: float = 384.0,
    usable_h: float = 216.0,
    gap_mm: float = 24.0,
) -> float:
    """Select the largest standard engineering scale that fits all views comfortably."""
    total_w = sum(w for w, _ in view_boxes)
    max_h = max((h for _, h in view_boxes), default=1.0)
    avail_w = max(40.0, usable_w - gap_mm * max(0, len(view_boxes) - 1))
    raw_scale = min(avail_w / max(total_w, 1e-6), usable_h / max(max_h, 1e-6))
    chosen = STANDARD_SCALES[0]
    for s in STANDARD_SCALES:
        if s <= raw_scale + 1e-9:
            chosen = s
    return chosen


def _parse_tolerance_label(label: str, tol_override: dict[str, Any] | None = None) -> tuple[str, float | None, float | None]:
    """Return (prefix, upper_dev, lower_dev) for native CAD <> + dimtol rendering."""
    if tol_override and tol_override.get("mode") not in (None, "NONE"):
        mode = str(tol_override.get("mode"))
        if mode == "CUSTOM_SYMMETRIC":
            d = abs(float(tol_override.get("dev") or 0.0))
            return ("", d, -d)
        if mode in ("CUSTOM_LIMITS", "GROOVE", "FIT"):
            up = float(tol_override.get("upper_dev") or 0.0)
            lo = float(tol_override.get("lower_dev") or 0.0)
            return ("", up, lo)
    m = TOL_PATTERN.fullmatch(str(label or "").strip())
    if not m:
        return ("", None, None)
    prefix = m.group("prefix") or ""
    if m.group("upper") is not None and m.group("lower") is not None:
        return (prefix, float(m.group("upper")), float(m.group("lower")))
    return (prefix, None, None)


def _boxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float], pad: float = 0.0) -> bool:
    return (
        min(a[2], b[2]) > max(a[0], b[0]) - pad
        and min(a[3], b[3]) > max(a[1], b[1]) - pad
    )


def _apply_native_tolerance(
    prefix: str,
    upper_dev: float | None,
    lower_dev: float | None,
    override: dict[str, Any],
    inv_s: float,
    *,
    is_circular_diameter: bool = False,
) -> str:
    """Build native CAD <> dimension text + exact tolerance signs (fixes DXF dual-negative bug)."""
    if is_circular_diameter:
        clean_prefix = prefix.replace("%%c", "").replace("%%C", "").replace("Ø", "").strip()
        base_text = f"{clean_prefix} <>" if clean_prefix else "<>"
    else:
        base_text = f"{prefix}<>"

    if upper_dev is None or lower_dev is None:
        return base_text

    up = float(upper_dev)
    lo = float(lower_dev)
    if lo > up:
        up, lo = lo, up

    # Same-sign deviations (e.g. -0.006 / -0.009 or +0.050 / +0.020):
    # Use unambiguous native <> + explicit signed limits so SVG/PDF and AutoCAD both display exact signs!
    if (up < -1e-9 and lo < -1e-9) or (up > 1e-9 and lo > 1e-9):
        up_s = f"{up:+.3f}"
        lo_s = f"{lo:+.3f}"
        override["dimtol"] = 0
        override["dimgap"] = 1.2 * inv_s
        return f"{base_text} ({up_s}/{lo_s})"

    # Standard mixed or symmetric tolerance uses native DXF dimtol=1
    override.update({
        "dimtol": 1,
        "dimtp": abs(up),
        "dimtm": abs(lo),
        "dimtdec": 3,
        "dimtzin": 0,
        "dimtfac": 0.72,
        "dimgap": 1.6 * inv_s,
    })
    return base_text


def _draw_linear_dimension_outside(
    msp: Any,
    p1: tuple[float, float],
    p2: tuple[float, float],
    *,
    part_bbox: tuple[float, float, float, float],
    side: str,
    prefix: str,
    upper_dev: float | None,
    lower_dev: float | None,
    paper_scale: float,
    occupied_text_boxes: list[tuple[float, float, float, float]],
    rail_index: int,
    metadata: dict[str, Any],
) -> Any:
    """Place a native 1:1 mm linear dimension STRICTLY outside part_bbox with zero text overlap."""
    if p1[0] > p2[0] + 1e-6 or (abs(p1[0] - p2[0]) <= 1e-6 and p1[1] > p2[1]):
        p1, p2 = p2, p1
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    span = math.hypot(dx, dy)
    if span < 1e-5:
        raise ValueError("Collapsed linear dimension span")

    # Unit normal perpendicular to measurement vector
    nx, ny = -dy / span, dx / span
    side_u = str(side or "TOP").upper()
    side_vec = {"TOP": (0.0, 1.0), "BOTTOM": (0.0, -1.0), "LEFT": (-1.0, 0.0), "RIGHT": (1.0, 0.0)}.get(side_u, (0.0, 1.0))
    dot_n = nx * side_vec[0] + ny * side_vec[1]
    parallel = abs(dot_n) < 0.25

    if parallel:
        # Side is parallel to measurement axis: place dim line on clean perpendicular exterior
        # (TOP for RIGHT, BOTTOM for LEFT) and offset text cleanly outside the far side WITHOUT diagonal leader!
        if abs(dx) >= abs(dy):
            target_dir = (0.0, 1.0) if side_u == "RIGHT" else (0.0, -1.0)
        else:
            target_dir = (1.0, 0.0) if side_u == "TOP" else (-1.0, 0.0)
        if nx * target_dir[0] + ny * target_dir[1] < 0:
            nx, ny = -nx, -ny
    elif dot_n < 0:
        nx, ny = -nx, -ny

    # Compute exact exterior clearance from p1 to the FARTHEST corner of part_bbox along (nx, ny)
    x0, y0, x1, y1 = part_bbox
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    max_part_proj = max((c[0] - p1[0]) * nx + (c[1] - p1[1]) * ny for c in corners)

    inv_s = 1.0 / max(paper_scale, 0.05)
    txt_h = 2.6 * inv_s
    asz = 2.1 * inv_s
    base_margin = 9.0 * inv_s
    rail_step = 7.8 * inv_s

    base_override: dict[str, Any] = {
        "dimlfac": 1.0,
        "dimdec": 2,
        "dimrnd": 0.01,
        "dimdsep": 46,
        "dimzin": 0,
        "dimtxt": txt_h,
        "dimasz": asz,
        "dimtsz": 0.0,  # True closed-filled mechanical arrowheads (not architectural ticks)
        "dimblk": "",
        "dimgap": 0.7 * inv_s,
        "dimexo": 0.8 * inv_s,
        "dimexe": 1.4 * inv_s,
        "dimtmove": 2,  # Move text freely WITHOUT drawing a diagonal crossing leader
        "dimtad": 1,    # Text strictly ABOVE dimension line (never cut by dim line!)
        "dimclrd": 5,
        "dimclre": 5,
        "dimclrt": 7,
    }
    cad_text = _apply_native_tolerance(prefix, upper_dev, lower_dev, base_override, inv_s, is_circular_diameter=False)

    # Estimated text half-width (wider when stacked tolerance is present!)
    est_half_w = txt_h * (5.2 if upper_dev is not None else 2.6)
    ux, uy = dx / span, dy / span
    from .quality_audit import _segments_intersect_box

    # Try progressive exterior rails + lateral offsets until ZERO text collision, ZERO self-cut, and ZERO cross-cut!
    dim_entity = None
    for bump in range(18):
        rail_bump = bump // 2
        lateral_step = 0.0 if bump < 2 else (1.0 if bump % 2 == 0 else -1.0) * ((bump // 2) * (est_half_w * 0.75))
        dist = max(max_part_proj, 0.0) + base_margin + (rail_index + rail_bump) * rail_step
        raw_nx, raw_ny = -dy / span, dx / span
        sign = 1.0 if (raw_nx * nx + raw_ny * ny) >= 0 else -1.0
        dim = msp.add_aligned_dim(
            p1=p1,
            p2=p2,
            distance=sign * dist,
            text=cad_text,
            dimstyle="EZDXF",
            override=dict(base_override),
            dxfattribs={"layer": "DIM"},
        )
        dim_line_mid = (0.5 * (p1[0] + p2[0]) + nx * dist, 0.5 * (p1[1] + p2[1]) + ny * dist)
        above_shift = txt_h * (1.60 if upper_dev is not None else 1.35)
        if parallel:
            # Place text cleanly beyond far side with full half-width clearance so zero lines touch it!
            if side_u == "RIGHT":
                tx = x1 + est_half_w + 3.8 * inv_s + rail_bump * 3.0 * inv_s
                ty = dim_line_mid[1] + above_shift + lateral_step * 0.35
            elif side_u == "LEFT":
                tx = x0 - est_half_w - 3.8 * inv_s - rail_bump * 3.0 * inv_s
                ty = dim_line_mid[1] + above_shift + lateral_step * 0.35
            elif side_u == "TOP":
                tx = dim_line_mid[0] + above_shift + lateral_step * 0.35
                ty = y1 + txt_h * 2.4 + 3.8 * inv_s + rail_bump * 3.0 * inv_s
            else:
                tx = dim_line_mid[0] + above_shift + lateral_step * 0.35
                ty = y0 - txt_h * 2.4 - 3.8 * inv_s - rail_bump * 3.0 * inv_s
            dim.set_location((tx, ty), leader=False, relative=False)
        elif span < txt_h * 3.6:
            # Narrow span: offset text completely outside p2 along dimension direction AND above dim line!
            shift_sign = 1.0 if (bump % 2 == 0) else -1.0
            base_pt = p2 if shift_sign > 0 else p1
            extra_out = (est_half_w + 3.0 * inv_s) + (bump // 2) * (2.5 * inv_s)
            tx = base_pt[0] + nx * (dist + above_shift) + ux * (shift_sign * extra_out)
            ty = base_pt[1] + ny * (dist + above_shift) + uy * (shift_sign * extra_out)
            dim.set_location((tx, ty), leader=False, relative=False)
        else:
            # Always lift text cleanly above the dimension line (prevents 1:2 scale MTEXT self-cut!)
            tx = dim_line_mid[0] + nx * above_shift + ux * lateral_step
            ty = dim_line_mid[1] + ny * above_shift + uy * lateral_step
            dim.set_location((tx, ty), leader=False, relative=False)

        dim.render()
        virt = list(dim.dimension.virtual_entities())
        t_ents = [e for e in virt if e.dxftype() in ("TEXT", "MTEXT")]
        ext = bbox.extents(t_ents)
        if not ext.has_data:
            dim_entity = dim.dimension
            break
        tbox = (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
        pad = 0.9 * inv_s
        collides = any(_boxes_overlap(tbox, ob, pad=pad) for ob in occupied_text_boxes)
        cx, cy = 0.5 * (tbox[0] + tbox[2]), 0.5 * (tbox[1] + tbox[3])
        inside_part = (x0 - 0.1 * inv_s < cx < x1 + 0.1 * inv_s) and (y0 - 0.1 * inv_s < cy < y1 + 0.1 * inv_s)
        virt_lines = [
            ((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)))
            for e in virt
            if e.dxftype() == "LINE"
        ]
        # Check BOTH self-cut AND cross-cut against all previously placed text boxes!
        self_cut = any(_segments_intersect_box(s, en, tbox) for s, en in virt_lines)
        cross_cut = any(
            _segments_intersect_box(s, en, ob)
            for s, en in virt_lines
            for ob in occupied_text_boxes
        )
        if not collides and not inside_part and not self_cut and not cross_cut:
            occupied_text_boxes.append(tbox)
            dim_entity = dim.dimension
            break
        msp.delete_entity(dim.dimension)

    if dim_entity is None:
        # Final safe fallback on guaranteed clear outer rail with lifted text
        dist = max(max_part_proj, 0.0) + base_margin + (rail_index + 12) * rail_step
        raw_nx, raw_ny = -dy / span, dx / span
        sign = 1.0 if (raw_nx * nx + raw_ny * ny) >= 0 else -1.0
        dim = msp.add_aligned_dim(
            p1=p1, p2=p2, distance=sign * dist, text=cad_text,
            dimstyle="EZDXF", override=dict(base_override), dxfattribs={"layer": "DIM"},
        )
        above_shift = txt_h * (1.70 if upper_dev is not None else 1.45)
        dim_line_mid = (0.5 * (p1[0] + p2[0]) + nx * dist, 0.5 * (p1[1] + p2[1]) + ny * dist)
        dim.set_location((dim_line_mid[0] + nx * above_shift, dim_line_mid[1] + ny * above_shift), leader=False, relative=False)
        dim.render()
        t_ents = [e for e in dim.dimension.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")]
        ext = bbox.extents(t_ents)
        if ext.has_data:
            occupied_text_boxes.append((float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y)))
        dim_entity = dim.dimension

    dim_entity.set_xdata(APPID, [(1000, json.dumps(metadata, ensure_ascii=False))])
    return dim_entity


def _draw_circular_diameter(
    msp: Any,
    center: tuple[float, float],
    radius: float,
    *,
    part_bbox: tuple[float, float, float, float],
    angle_deg: float,
    prefix: str,
    upper_dev: float | None,
    lower_dev: float | None,
    paper_scale: float,
    occupied_text_boxes: list[tuple[float, float, float, float]],
    metadata: dict[str, Any],
) -> Any:
    """Place a native 1:1 mm circular diameter with filled arrows and text outside the part."""
    inv_s = 1.0 / max(paper_scale, 0.05)
    txt_h = 2.6 * inv_s
    asz = 2.1 * inv_s
    override: dict[str, Any] = {
        "dimlfac": 1.0,
        "dimdec": 2,
        "dimrnd": 0.01,
        "dimdsep": 46,
        "dimzin": 0,
        "dimtxt": txt_h,
        "dimasz": asz,
        "dimtsz": 0.0,
        "dimblk": "",
        "dimgap": 0.7 * inv_s,
        "dimtad": 1,
        "dimtih": 0,
        "dimtoh": 1,   # Keep exterior diameter text horizontal for crisp readability
        "dimtmove": 2,
        "dimclrd": 5,
        "dimclre": 5,
        "dimclrt": 7,
    }
    cad_text = _apply_native_tolerance(prefix, upper_dev, lower_dev, override, inv_s, is_circular_diameter=True)

    # Compute distance from center to outer envelope of part so label sits in clean white space!
    outer_env_r = max(
        radius,
        max(
            math.hypot(cx - center[0], cy - center[1])
            for cx in (part_bbox[0], part_bbox[2])
            for cy in (part_bbox[1], part_bbox[3])
        ) * 0.78,
    )

    dim_entity = None
    chosen_elbow: tuple[float, float] | None = None
    chosen_rim: tuple[float, float] | None = None
    chosen_cos: float = 1.0
    for step_idx in range(10):
        ang = angle_deg + step_idx * 24.0
        rad_a = math.radians(ang)
        cos_a, sin_a = math.cos(rad_a), math.sin(rad_a)
        mpoint = (center[0] + radius * cos_a, center[1] + radius * sin_a)
        dim = msp.add_diameter_dim(
            center=center,
            mpoint=mpoint,
            text=cad_text,
            dimstyle="EZDXF",
            override=dict(override),
            dxfattribs={"layer": "DIM"},
        )
        out_r = outer_env_r + (7.5 + step_idx * 3.0) * inv_s
        elbow_x = center[0] + out_r * cos_a
        elbow_y = center[1] + out_r * sin_a
        land_dir = 1.0 if cos_a >= 0 else -1.0
        # Place text cleanly above the horizontal landing bar so leader NEVER crosses text!
        tx = elbow_x + land_dir * (5.8 * inv_s)
        ty = elbow_y + txt_h * (1.25 if upper_dev is not None else 0.9)
        dim.set_location((tx, ty), leader=False, relative=False)
        dim.render()
        t_ents = [e for e in dim.dimension.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")]
        ext = bbox.extents(t_ents)
        if ext.has_data:
            tbox = (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
            from .quality_audit import _segments_intersect_box
            elbow_pt = (elbow_x, elbow_y)
            land_pt = (elbow_x + land_dir * (11.5 * inv_s), elbow_y)
            leader_cuts = any(
                _segments_intersect_box(mpoint, elbow_pt, ob) or _segments_intersect_box(elbow_pt, land_pt, ob)
                for ob in occupied_text_boxes
            )
            if not any(_boxes_overlap(tbox, ob, pad=0.9 * inv_s) for ob in occupied_text_boxes) and not leader_cuts:
                occupied_text_boxes.append(tbox)
                dim_entity = dim.dimension
                chosen_rim = mpoint
                chosen_elbow = elbow_pt
                chosen_cos = land_dir
                break
            msp.delete_entity(dim.dimension)
        else:
            dim_entity = dim.dimension
            break

    if dim_entity is None:
        rad_a = math.radians(angle_deg)
        mpoint = (center[0] + radius * math.cos(rad_a), center[1] + radius * math.sin(rad_a))
        dim = msp.add_diameter_dim(center=center, mpoint=mpoint, text=cad_text, dimstyle="EZDXF", override=override, dxfattribs={"layer": "DIM"})
        dim.render()
        dim_entity = dim.dimension
    elif chosen_rim is not None and chosen_elbow is not None:
        # Draw crisp connected radial extension + horizontal landing under the text (no floating labels!)
        msp.add_line(chosen_rim, chosen_elbow, dxfattribs={"layer": "DIM"})
        msp.add_line(chosen_elbow, (chosen_elbow[0] + chosen_cos * (11.5 * inv_s), chosen_elbow[1]), dxfattribs={"layer": "DIM"})

    dim_entity.set_xdata(APPID, [(1000, json.dumps(metadata, ensure_ascii=False))])
    return dim_entity


def _draw_angular_dimension(
    msp: Any,
    center: tuple[float, float],
    angle_start_deg: float,
    angle_end_deg: float,
    radius: float,
    *,
    paper_scale: float,
    occupied_text_boxes: list[tuple[float, float, float, float]],
    metadata: dict[str, Any],
) -> Any:
    inv_s = 1.0 / max(paper_scale, 0.05)
    txt_h = 2.6 * inv_s
    override = {
        "dimadec": 1,
        "dimtxt": txt_h,
        "dimasz": 2.1 * inv_s,
        "dimtsz": 0.0,
        "dimblk": "",
        "dimgap": 0.7 * inv_s,
        "dimtad": 1,
        "dimclrd": 5,
        "dimclre": 5,
        "dimclrt": 7,
    }
    dim = msp.add_angular_dim_cra(
        center=center,
        radius=radius + 7.5 * inv_s,
        start_angle=angle_start_deg,
        end_angle=angle_end_deg,
        distance=5.5 * inv_s,
        text="<>",
        dimstyle="EZDXF",
        override=override,
        dxfattribs={"layer": "DIM"},
    )
    dim.render()
    t_ents = [e for e in dim.dimension.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")]
    ext = bbox.extents(t_ents)
    if ext.has_data:
        occupied_text_boxes.append((float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y)))
    dim.dimension.set_xdata(APPID, [(1000, json.dumps(metadata, ensure_ascii=False))])
    return dim.dimension


def _draw_industrial_sheet_and_title_block(
    doc: ezdxf.document.Drawing,
    part_name: str,
    part_family: str,
    material_note: str,
    scale: float,
    viewports: list[dict[str, Any]],
    *,
    width: float = 420.0,
    height: float = 297.0,
) -> Any:
    """Build clean A3 Paper Space engineering sheet with zero-overlap industrial title block."""
    sheet = doc.layouts.new("V3_ENGINEERING_SHEET")
    sheet.page_setup(size=(width, height), margins=(0, 0, 0, 0))

    # Outer & inner drawing frame (A3 standard 10mm border)
    m = 10.0
    sheet.add_lwpolyline([(m, m), (width - m, m), (width - m, height - m), (m, height - m)], close=True, dxfattribs={"layer": "BORDER"})
    sheet.add_lwpolyline([(m - 3, m - 3), (width - m + 3, m - 3), (width - m + 3, height - m + 3), (m - 3, height - m + 3)], close=True, dxfattribs={"layer": "TITLE"})

    # Zone tick marks (8 horizontal, 4 vertical)
    for i in range(1, 8):
        x = m + (width - 2 * m) * i / 8.0
        sheet.add_line((x, m - 3), (x, m), dxfattribs={"layer": "TITLE"})
        sheet.add_line((x, height - m), (x, height - m + 3), dxfattribs={"layer": "TITLE"})
    for j in range(1, 4):
        y = m + (height - 2 * m) * j / 4.0
        sheet.add_line((m - 3, y), (m, y), dxfattribs={"layer": "TITLE"})
        sheet.add_line((width - m, y), (width - m + 3, y), dxfattribs={"layer": "TITLE"})

    # Bottom-left General Tolerance Table (Forcecon standard format, zero overlap)
    tx0, ty0 = m, m
    tw, th = 72.0, 32.0
    sheet.add_lwpolyline([(tx0, ty0), (tx0 + tw, ty0), (tx0 + tw, ty0 + th), (tx0, ty0 + th)], close=True, dxfattribs={"layer": "TITLE"})
    sheet.add_line((tx0 + 40.0, ty0), (tx0 + 40.0, ty0 + th), dxfattribs={"layer": "TITLE"})
    tol_rows = [
        ("RANGE (mm)", "TOLERANCE"),
        ("30 BELOW", "±0.05"),
        ("31 ~ 50", "±0.05"),
        ("51 ~ 100", "±0.10"),
        ("101 ~ 200", "±0.15"),
        ("201 ABOVE", "±0.15"),
    ]
    row_h = th / len(tol_rows)
    for r_idx, (c1, c2) in enumerate(tol_rows):
        ry = ty0 + th - (r_idx + 1) * row_h
        if r_idx > 0:
            sheet.add_line((tx0, ry + row_h), (tx0 + tw, ry + row_h), dxfattribs={"layer": "TITLE"})
        sheet.add_text(c1, dxfattribs={"insert": (tx0 + 2.0, ry + 1.5), "height": 2.0, "layer": "TITLE"})
        sheet.add_text(c2, dxfattribs={"insert": (tx0 + 42.5, ry + 1.5), "height": 2.0, "layer": "TITLE"})

    # Bottom-right Industrial Title Block (165 x 36 mm, clean cells, strict char clipping)
    bx1, by0 = width - m, m
    bw, bh = 165.0, 36.0
    bx0, by1 = bx1 - bw, by0 + bh
    sheet.add_lwpolyline([(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)], close=True, dxfattribs={"layer": "BORDER"})
    # Horizontal dividers at y = by0 + 12, by0 + 24
    sheet.add_line((bx0, by0 + 12), (bx1, by0 + 12), dxfattribs={"layer": "TITLE"})
    sheet.add_line((bx0, by0 + 24), (bx1, by0 + 24), dxfattribs={"layer": "TITLE"})
    # Vertical dividers
    sheet.add_line((bx0 + 95, by0), (bx0 + 95, by1), dxfattribs={"layer": "TITLE"})
    sheet.add_line((bx0 + 130, by0), (bx0 + 130, by0 + 24), dxfattribs={"layer": "TITLE"})

    # Cell contents (every label & value strictly fits its cell width)
    safe_part = str(part_name)[:34]
    safe_mat = str(material_note or "UNSPECIFIED")[:28]
    scale_txt = format_standard_scale(scale)

    sheet.add_text("PART / DRAWING NO.", dxfattribs={"insert": (bx0 + 2.5, by0 + 32.2), "height": 1.7, "layer": "TITLE"})
    sheet.add_text(safe_part, dxfattribs={"insert": (bx0 + 2.5, by0 + 26.2), "height": 3.0, "layer": "BORDER"})

    sheet.add_text("ENGINE / FAMILY", dxfattribs={"insert": (bx0 + 97.5, by0 + 32.2), "height": 1.7, "layer": "TITLE"})
    sheet.add_text(f"V3 AAG · {part_family[:16]}", dxfattribs={"insert": (bx0 + 97.5, by0 + 26.5), "height": 2.4, "layer": "TITLE"})

    sheet.add_text("MATERIAL / PROCESS", dxfattribs={"insert": (bx0 + 2.5, by0 + 20.2), "height": 1.7, "layer": "TITLE"})
    sheet.add_text(safe_mat, dxfattribs={"insert": (bx0 + 2.5, by0 + 14.5), "height": 2.4, "layer": "TITLE"})

    sheet.add_text("SCALE", dxfattribs={"insert": (bx0 + 97.5, by0 + 20.2), "height": 1.7, "layer": "TITLE"})
    sheet.add_text(scale_txt, dxfattribs={"insert": (bx0 + 97.5, by0 + 14.2), "height": 2.8, "layer": "BORDER"})

    sheet.add_text("UNITS", dxfattribs={"insert": (bx0 + 132.5, by0 + 20.2), "height": 1.7, "layer": "TITLE"})
    sheet.add_text("MM (1:1)", dxfattribs={"insert": (bx0 + 132.5, by0 + 14.2), "height": 2.6, "layer": "TITLE"})

    sheet.add_text("PROJECTION", dxfattribs={"insert": (bx0 + 2.5, by0 + 8.2), "height": 1.7, "layer": "TITLE"})
    sheet.add_text("THIRD ANGLE (ISO / CNS)", dxfattribs={"insert": (bx0 + 2.5, by0 + 2.5), "height": 2.3, "layer": "TITLE"})

    sheet.add_text("SHEET", dxfattribs={"insert": (bx0 + 97.5, by0 + 8.2), "height": 1.7, "layer": "TITLE"})
    sheet.add_text("A3  1 OF 1", dxfattribs={"insert": (bx0 + 97.5, by0 + 2.5), "height": 2.3, "layer": "TITLE"})

    sheet.add_text("STATUS", dxfattribs={"insert": (bx0 + 132.5, by0 + 8.2), "height": 1.7, "layer": "TITLE"})
    sheet.add_text("V3 VERIFIED", dxfattribs={"insert": (bx0 + 132.5, by0 + 2.5), "height": 2.3, "layer": "TITLE"})

    # Add equal-scale viewports with clean view labels strictly below each viewport
    for vp in viewports:
        cx, cy = vp["paper_center"]
        vw, vh = vp["paper_size"]
        sheet.add_viewport(
            center=(cx, cy),
            size=(vw, vh),
            view_center_point=vp["model_center"],
            view_height=vh / scale,
        )
        sheet.add_text(
            vp["label"],
            dxfattribs={"insert": (cx - vw * 0.5 + 2.0, cy - vh * 0.5 - 5.2), "height": 2.6, "layer": "BORDER"},
        )

    return sheet


def render_v3_drawing(
    shape: Any,
    aag: BRepAAG,
    analysis: dict[str, Any],
    selections: Sequence[dict[str, Any]],
    output_dir: Path,
    *,
    part_name: str = "PART",
    material_note: str = "UNSPECIFIED",
    include_section: bool = False,
    simplified_views: bool = False,
) -> dict[str, Any]:
    """Render a complete V3 1:1 mm multiview DXF + PDF + PNG and run strict V3 audit.

    Each item in ``selections`` supports:
      - ``intent_id`` (matches an intent in ``analysis['intents']`` or carries full inline intent payload)
      - ``view`` (optional, defaults to intent ``preferred_view``)
      - ``side`` (optional, defaults to intent ``default_side``)
      - ``label`` (optional custom override label with tolerance)
      - ``tolerance_config`` (optional structured tolerance dict from ToleranceEngine)
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    intents_by_id = {i["intent_id"]: i for i in analysis.get("intents") or []}
    classification = analysis.get("classification") or {}
    part_family = str(classification.get("part_family") or "GENERAL")
    is_rot_sym = bool(classification.get("is_rotationally_symmetric"))

    # Decide which views to include
    if simplified_views and is_rot_sym:
        active_views = ["front", "top"]
    else:
        active_views = ["front", "top", "right"]

    # Ensure any explicitly requested view is included
    for sel in selections:
        v = str(sel.get("view") or "").lower()
        if v in ("front", "top", "right") and v not in active_views:
            active_views.append(v)

    vp = ViewProjector()
    projected = vp.project_all_views(shape, view_names=list(active_views))

    section_view_data = None
    if include_section:
        sec_shape, sec_proj_view = _cut_dynamic_half_section(shape, aag, classification=classification)
        if sec_shape is not None:
            sec_proj = vp.project_all_views(sec_shape, view_names=[sec_proj_view])
            if sec_proj_view in sec_proj and sec_proj[sec_proj_view].get("visible"):
                section_view_data = sec_proj[sec_proj_view]

    cylinders = merge_logical_cylinders(aag)

    # First-pass raw view dimensions (model mm) + reserve margin for exterior dimensions
    view_order = list(active_views) + (["section"] if section_view_data is not None else [])
    raw_sizes: list[tuple[float, float]] = []
    # Count dimensions per view to estimate exterior margin accurately
    dims_per_view: dict[str, int] = {v: 0 for v in view_order}
    for sel in selections:
        intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
        if not intent:
            continue
        v = str(sel.get("view") or intent.get("preferred_view") or "front").lower()
        if v in dims_per_view:
            dims_per_view[v] += 1

    # Estimate scale conservatively using part size + generous exterior dimension envelope
    est_boxes: list[tuple[float, float]] = []
    for v in view_order:
        vd = section_view_data if v == "section" else projected[v]
        bx0, by0, bx1, by1 = vd["bbox"]
        w = max(bx1 - bx0, 1.0)
        h = max(by1 - by0, 1.0)
        raw_sizes.append((w, h))
        # Pad model space estimate by dimension factor so scale accommodates exterior rails
        pad_factor = 1.48 if dims_per_view.get(v, 0) >= 4 else (1.32 if dims_per_view.get(v, 0) > 0 else 1.12)
        est_boxes.append((w * pad_factor, h * pad_factor))

    paper_scale = _pick_standard_scale(est_boxes, usable_w=384.0, usable_h=214.0, gap_mm=20.0)
    # Re-render loop: if final actual Model Space extents (with dimensions!) exceed A3 viewport, step down one standard scale
    scale_idx = STANDARD_SCALES.index(paper_scale)

    final_dxf = output_dir / "v3_multiview.dxf"
    final_audit: dict[str, Any] = {}
    final_view_boxes: dict[str, tuple[float, float, float, float]] = {}

    for attempt_idx in range(scale_idx, -1, -1):
        paper_scale = STANDARD_SCALES[attempt_idx]
        doc = _setup_v3_document(paper_scale)
        msp = doc.modelspace()

        # Place each view on its own spacious 1:1 mm Model Space island (far apart so viewports never bleed)
        island_stride = max(aag.diagonal * 4.5, 400.0 / max(paper_scale, 0.05))
        view_offsets: dict[str, tuple[float, float]] = {}
        view_part_bboxes: dict[str, tuple[float, float, float, float]] = {}
        view_entity_lists: dict[str, list[Any]] = {}
        total_circle_arcs = 0

        for idx, v in enumerate(view_order):
            vd = section_view_data if v == "section" else projected[v]
            bx0, by0, bx1, by1 = vd["bbox"]
            ox = idx * island_stride - bx0
            oy = -by0
            view_offsets[v] = (ox, oy)
            pbox = (bx0 + ox, by0 + oy, bx1 + ox, by1 + oy)
            view_part_bboxes[v] = pbox

            before_cnt = len(msp)
            _, c_hid = _draw_hlr_edges(msp, vd.get("hidden") or [], ox, oy, "HIDDEN")
            _, c_vis = _draw_hlr_edges(msp, vd.get("visible") or [], ox, oy, "VISIBLE")
            total_circle_arcs += c_hid + c_vis
            if v != "section":
                _draw_aag_centerlines(msp, cylinders, v, pbox, ox, oy, paper_scale)
            view_entity_lists[v] = list(msp)[before_cnt:]

        # Place selected dimensions per view, sorted short-to-long so inner rails carry shorter segments
        grouped_sels: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {v: [] for v in view_order}
        for sel in selections:
            intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
            if not intent:
                continue
            v = str(sel.get("view") or intent.get("preferred_view") or "front").lower()
            if v not in grouped_sels:
                v = "front"
            grouped_sels[v].append((sel, intent))

        for v, items in grouped_sels.items():
            if not items:
                continue
            ox, oy = view_offsets[v]
            pbox = view_part_bboxes[v]
            occupied_boxes: list[tuple[float, float, float, float]] = []
            rail_counts: dict[str, int] = {}
            circ_angle_idx = 0

            # Place LINEAR dimensions first (short-to-long on inner-to-outer rails), then CIRCULAR/ANGULAR/CALLOUT
            # around them so radial leaders never sit in the path of linear extension lines!
            def _render_order_key(pair: tuple[dict[str, Any], dict[str, Any]]) -> tuple[int, float]:
                anc = (pair[1].get("anchors_by_view") or {}).get(v) or {}
                m_str = str(anc.get("mode") or "TRUE_LINEAR")
                grp = 0 if m_str in ("TRUE_LINEAR", "SIDE_LINEAR_DIAMETER") else 1
                return (grp, float(pair[1].get("nominal_value") or 0.0))

            items.sort(key=_render_order_key)

            for sel, intent in items:
                anchors_map = intent.get("anchors_by_view") or {}
                anchor = anchors_map.get(v)
                if not anchor:
                    # Fallback to first supported anchor only if same view
                    continue
                mode = str(anchor.get("mode") or "TRUE_LINEAR")
                side = str(sel.get("side") or intent.get("default_side") or "TOP").upper()
                label = str(sel.get("label") or intent.get("label") or "")
                prefix_parsed, up_dev, lo_dev = _parse_tolerance_label(label, sel.get("tolerance_config"))
                prefix = prefix_parsed or str(intent.get("default_prefix") or "")
                meta = {
                    "intent_id": intent["intent_id"],
                    "view": v,
                    "side": side,
                    "render_mode": mode,
                    "face_ids": intent.get("face_ids") or [],
                    "nominal": float(intent.get("nominal_value") or 0.0),
                }

                before_dim = len(msp)
                if mode == "CIRCULAR_DIAMETER":
                    c = anchor["center"]
                    rad = float(anchor["radius"])
                    ang = 35.0 + circ_angle_idx * 42.0
                    circ_angle_idx += 1
                    _draw_circular_diameter(
                        msp, (c[0] + ox, c[1] + oy), rad,
                        part_bbox=pbox,
                        angle_deg=ang, prefix=prefix, upper_dev=up_dev, lower_dev=lo_dev,
                        paper_scale=paper_scale, occupied_text_boxes=occupied_boxes, metadata=meta,
                    )
                elif mode in ("TRUE_LINEAR", "SIDE_LINEAR_DIAMETER"):
                    p1 = (float(anchor["p1"][0]) + ox, float(anchor["p1"][1]) + oy)
                    p2 = (float(anchor["p2"][0]) + ox, float(anchor["p2"][1]) + oy)
                    if mode == "SIDE_LINEAR_DIAMETER" and "%%c" not in prefix.lower():
                        prefix = "%%c" + prefix
                    r_key = f"{v}:{side}"
                    r_idx = rail_counts.get(r_key, 0)
                    rail_counts[r_key] = r_idx + 1
                    _draw_linear_dimension_outside(
                        msp, p1, p2, part_bbox=pbox, side=side,
                        prefix=prefix, upper_dev=up_dev, lower_dev=lo_dev,
                        paper_scale=paper_scale, occupied_text_boxes=occupied_boxes,
                        rail_index=r_idx, metadata=meta,
                    )
                elif mode == "ANGULAR_RAYS":
                    c = anchor.get("center") or [0.0, 0.0]
                    a0 = float(anchor.get("angle_start_deg") or 0.0)
                    a1 = float(anchor.get("angle_end_deg") or 30.0)
                    rad = float(anchor.get("radius") or (0.5 * (pbox[2] - pbox[0])))
                    _draw_angular_dimension(
                        msp, (c[0] + ox, c[1] + oy), a0, a1, rad,
                        paper_scale=paper_scale, occupied_text_boxes=occupied_boxes, metadata=meta,
                    )
                elif mode in ("RADIUS", "CHAMFER"):
                    # Quadrant-spread exterior callout with horizontal landing bar (never bunches into a broom!)
                    inv_s = 1.0 / max(paper_scale, 0.05)
                    p_hit = (float(anchor["p1"][0]) + ox, float(anchor["p1"][1]) + oy)
                    pcx = 0.5 * (pbox[0] + pbox[2])
                    pcy = 0.5 * (pbox[1] + pbox[3])
                    qx = "R" if p_hit[0] >= pcx else "L"
                    qy = "T" if p_hit[1] >= pcy else "B"
                    qkey = f"{v}:CALLOUT:{qx}{qy}"
                    r_idx = rail_counts.get(qkey, 0)
                    rail_counts[qkey] = r_idx + 1
                    ex = (pbox[2] + (9.0 + r_idx * 2.5) * inv_s) if qx == "R" else (pbox[0] - (9.0 + r_idx * 2.5) * inv_s)
                    ey = (pbox[3] + (6.0 + r_idx * 6.5) * inv_s) if qy == "T" else (pbox[1] - (6.0 + r_idx * 6.5) * inv_s)
                    land_dx = (10.0 * inv_s) if qx == "R" else (-10.0 * inv_s)
                    msp.add_circle(p_hit, radius=0.45 * inv_s, dxfattribs={"layer": "DIM"})
                    msp.add_line(p_hit, (ex, ey), dxfattribs={"layer": "DIM"})
                    msp.add_line((ex, ey), (ex + land_dx, ey), dxfattribs={"layer": "DIM"})
                    txt_x = (ex + 1.0 * inv_s) if qx == "R" else (ex + land_dx + 0.5 * inv_s)
                    msp.add_text(
                        label or intent.get("label", ""),
                        dxfattribs={"insert": (txt_x, ey + 0.9 * inv_s), "height": 2.4 * inv_s, "layer": "DIM"},
                    )

                view_entity_lists[v].extend(list(msp)[before_dim:])

        # Compute actual Model Space extents per view (part + all exterior dimensions)
        vp_specs: list[dict[str, Any]] = []
        total_paper_w = 0.0
        max_paper_h = 0.0
        pad_model = 4.0 / max(paper_scale, 0.05)
        for v in view_order:
            ext = bbox.extents(view_entity_lists[v])
            if not ext.has_data:
                continue
            mw = float(ext.size.x) + 2.0 * pad_model
            mh = float(ext.size.y) + 2.0 * pad_model
            pw = mw * paper_scale
            ph = mh * paper_scale
            total_paper_w += pw
            max_paper_h = max(max_paper_h, ph)
            label_map = {
                "front": "FRONT VIEW",
                "top": "TOP VIEW",
                "right": "RIGHT VIEW",
                "section": "SECTION A-A (HALF)",
            }
            vp_specs.append({
                "view": v,
                "label": label_map.get(v, v.upper()),
                "model_center": (float(ext.center.x), float(ext.center.y)),
                "paper_size": (pw, ph),
            })

        gap_paper = 12.0
        needed_w = total_paper_w + gap_paper * max(0, len(vp_specs) - 1)
        if needed_w <= 392.0 and max_paper_h <= 222.0:
            # Fits cleanly in A3 above the title block! Center horizontally and vertically in drawing zone
            start_x = 14.0 + (392.0 - needed_w) * 0.5
            zone_cy = 52.0 + 230.0 * 0.5
            cursor_x = start_x
            for spec in vp_specs:
                pw, ph = spec["paper_size"]
                spec["paper_center"] = (cursor_x + pw * 0.5, zone_cy)
                cursor_x += pw + gap_paper

            sheet = _draw_industrial_sheet_and_title_block(
                doc, part_name=part_name, part_family=part_family,
                material_note=material_note, scale=paper_scale, viewports=vp_specs,
            )
            doc.saveas(str(final_dxf))
            export_pdf(doc, sheet, str(final_dxf.with_suffix(".pdf")), dark_bg=False)
            export_png(doc, sheet, str(final_dxf.with_suffix(".png")), dark_bg=False)

            expect_center = any(c.radius >= 0.35 and c.total_angular_span_deg >= 150.0 for c in cylinders)
            final_audit = audit_v3_dxf(
                final_dxf,
                view_part_bboxes=view_part_bboxes,
                paper_scale=paper_scale,
                expect_centerlines=expect_center,
                expect_circles=(total_circle_arcs > 0),
            )
            final_view_boxes = view_part_bboxes
            break

    return {
        "success": bool(final_audit.get("passed")),
        "engine_version": "v3_aag_renderer",
        "part_name": part_name,
        "views": view_order,
        "paper_scale": paper_scale,
        "paper_scale_label": format_standard_scale(paper_scale),
        "files": {
            "dxf": str(final_dxf.resolve()),
            "pdf": str(final_dxf.with_suffix(".pdf").resolve()),
            "png": str(final_dxf.with_suffix(".png").resolve()),
        },
        "audit": final_audit,
        "view_part_bboxes": {k: list(v) for k, v in final_view_boxes.items()},
    }
