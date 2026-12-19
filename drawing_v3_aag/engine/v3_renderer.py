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

import datetime
import json
import math
import re
import shutil
from pathlib import Path
from typing import Any, Sequence

import ezdxf
from ezdxf import bbox
from ezdxf.addons.drawing import Frontend, RenderContext, config as ez_draw_config, layout as ez_draw_layout
from ezdxf.addons.drawing.svg import SVGBackend
from ezdxf.math import ConstructionArc

from auto_2d_drawing.config import VIEW_CONFIG as _BASE_VIEW_CONFIG
from auto_2d_drawing.drawing_projection import project_point as _base_project_point, view_basis as _base_view_basis
from auto_2d_drawing.pdf_exporter import export_pdf, export_png
from auto_2d_drawing.view_projector import ViewProjector

from .brep_aag import BRepAAG, _dot, _unit
from .cjk_dxf_font_fix import (
    decode_autocad_mif,
    ensure_cjk_note_style,
    normalize_dxf_doc_for_cjk_render,
)
from .primitive_extractors import LogicalCylinder, merge_logical_cylinders
from .quality_audit import (
    APPID,
    STANDARD_SCALES,
    _point_to_segment_dist,
    audit_v3_dxf,
    format_standard_scale,
)


CANONICAL_ORTHO_VIEWS: tuple[str, ...] = ("front", "back", "top", "bottom", "left", "right")
CANONICAL_VIEWS: tuple[str, ...] = ("front", "back", "top", "bottom", "left", "right", "section")

_VIEW_CONFIG_6: dict[str, dict[str, Any]] = {
    **_BASE_VIEW_CONFIG,
    "bottom": {
        "direction": (0, -1, 0),
        "up": (0, 0, -1),
        "label": "BOTTOM VIEW",
    },
}


def _view_basis_6(view_name: str) -> dict[str, tuple[float, float, float]]:
    """Right-handed OpenCASCADE gp_Ax2 basis for all 6 ISO/CNS orthographic views (matches intent_builder.py)."""
    vn = str(view_name or "front").lower()
    if vn == "bottom":
        return {
            "right": (0.0, 0.0, -1.0),
            "up": (1.0, 0.0, 0.0),
            "normal": (0.0, -1.0, 0.0),
        }
    return _base_view_basis(vn)


def _project_point_6(point: Sequence[float], view_name: str) -> tuple[float, float]:
    """Project a 3D world point onto any of the 6 standard orthographic views."""
    vn = str(view_name or "front").lower()
    if vn == "bottom":
        basis = _view_basis_6("bottom")
        xyz = (float(point[0]), float(point[1]), float(point[2]))
        return (
            xyz[0] * basis["right"][0] + xyz[1] * basis["right"][1] + xyz[2] * basis["right"][2],
            xyz[0] * basis["up"][0] + xyz[1] * basis["up"][1] + xyz[2] * basis["up"][2],
        )
    return _base_project_point(point, vn)


class V3ViewProjector(ViewProjector):
    """6-face ISO/CNS orthographic HLR projector extending legacy ViewProjector with ``bottom`` & ``left``."""

    def project(self, shape: Any, view_name: str):
        vn = str(view_name or "front").lower()
        if vn not in _BASE_VIEW_CONFIG and vn in _VIEW_CONFIG_6:
            from OCC.Core.HLRAlgo import HLRAlgo_Projector
            from OCC.Core.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
            from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

            cfg = _VIEW_CONFIG_6[vn]
            ax2 = gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(*cfg["direction"]), gp_Dir(*cfg["up"]))
            hlr = HLRBRep_Algo()
            hlr.Add(shape)
            hlr.Projector(HLRAlgo_Projector(ax2))
            hlr.Update()
            hlr.Hide()
            hs = HLRBRep_HLRToShape(hlr)
            vis = hs.VCompound()
            hid = hs.HCompound()
            try:
                outline_v = hs.OutLineVCompound()
                outline_h = hs.OutLineHCompound()
            except Exception:
                outline_v = None
                outline_h = None
            return vis, hid, outline_v, outline_h
        return super().project(shape, vn)

    def project_all_views(self, shape: Any, view_names: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
        names = list(view_names) if view_names else ["front", "top", "right"]
        results: dict[str, dict[str, Any]] = {}
        for vn in names:
            try:
                vis_c, hid_c, ov_c, oh_c = self.project(shape, vn)
                vis_edges = self.extract_edges(vis_c) + self.extract_edges(ov_c)
                hid_edges = self.extract_edges(hid_c) + self.extract_edges(oh_c)
                all_edges = vis_edges + hid_edges
                x0, y0, x1, y1 = self.get_edges_bbox(all_edges) if all_edges else (0.0, 0.0, 0.01, 0.01)
                results[vn] = {
                    "visible": vis_edges,
                    "hidden": hid_edges,
                    "bbox": (x0, y0, x1, y1),
                    "size": (max(x1 - x0, 0.01), max(y1 - y0, 0.01)),
                }
            except Exception:
                results[vn] = {
                    "visible": [],
                    "hidden": [],
                    "bbox": (0.0, 0.0, 0.01, 0.01),
                    "size": (0.01, 0.01),
                }
        return results


# Keep module-level aliases pointing to 6-face implementations
view_basis = _view_basis_6
project_point = _project_point_6


_DARK_THEME_PALETTE: dict[str, str] = {
    "VISIBLE": "#f1f5f9",
    "HIDDEN": "#64748b",
    "CENTER": "#ef4444",
    "CUTLINE": "#e879f9",
    "SECTION_HATCH": "#d946ef",
    "DIM": "#22c55e",
    "BORDER": "#38bdf8",
    "TITLE": "#38bdf8",
    "NOTES": "#facc15",
    "CPK_SYMBOL": "#facc15",
    "CALLOUT": "#fde047",
    "0": "#e2e8f0",
}

_LIGHT_THEME_PALETTE: dict[str, str] = {
    "VISIBLE": "#111827",
    "HIDDEN": "#64748b",
    "CENTER": "#dc2626",
    "CUTLINE": "#9333ea",
    "SECTION_HATCH": "#64748b",
    "DIM": "#1d4ed8",
    "BORDER": "#0f172a",
    "TITLE": "#1e293b",
    "NOTES": "#1e293b",
    "CPK_SYMBOL": "#b45309",
    "CALLOUT": "#0f766e",
    "0": "#111827",
}


class _ThemedRenderContext(RenderContext):
    """Per-layer true-color RenderContext for authentic CAD dark & crisp light exports without mutating DXF."""

    def __init__(self, doc: ezdxf.document.Drawing, palette: dict[str, str]):
        super().__init__(doc)
        self._palette = palette

    def resolve_all(self, entity: Any, *, state: Any = None):
        props = super().resolve_all(entity)
        lyr = str(getattr(props, "layer", "") or "").upper()
        if lyr in self._palette:
            props.color = self._palette[lyr]
        return props


def _export_themed_artifacts(
    doc: ezdxf.document.Drawing,
    sheet: Any,
    svg_path: Path,
    pdf_path: Path,
    png_path: Path,
    *,
    theme: str = "dark",
    dpi: int = 150,
) -> bool:
    """Render PaperSpace sheet with authentic CAD dark or light palette to SVG -> vector PDF -> high-DPI PNG."""
    is_dark = str(theme or "dark").strip().lower() != "light"
    bg_hex = "#0b0f14" if is_dark else "#ffffff"
    palette = _DARK_THEME_PALETTE if is_dark else _LIGHT_THEME_PALETTE

    try:
        ctx = _ThemedRenderContext(doc, palette)
        cfg = ez_draw_config.Configuration(
            background_policy=ez_draw_config.BackgroundPolicy.CUSTOM,
            custom_bg_color=bg_hex,
        )
        backend = SVGBackend()
        Frontend(ctx, backend, config=cfg).draw_layout(sheet, finalize=True)
        svg_str = backend.get_string(ez_draw_layout.Page(0, 0))
        svg_path.parent.mkdir(parents=True, exist_ok=True)
        svg_path.write_text(svg_str, encoding="utf-8")
    except Exception:
        return False

    # SVG -> vector PDF via svglib + reportlab
    pdf_ok = False
    try:
        from reportlab.graphics import renderPDF
        from svglib.svglib import svg2rlg

        drawing = svg2rlg(str(svg_path))
        if drawing is not None:
            renderPDF.drawToFile(drawing, str(pdf_path))
            pdf_ok = pdf_path.is_file()
    except Exception:
        pdf_ok = False

    if not pdf_ok:
        export_pdf(doc, sheet, str(pdf_path), dark_bg=is_dark)
        pdf_ok = pdf_path.is_file()

    # PDF -> crisp PNG via pypdfium2
    png_ok = False
    if pdf_ok:
        try:
            import pypdfium2 as pdfium

            pdf = pdfium.PdfDocument(str(pdf_path))
            if len(pdf) > 0:
                page = pdf[0]
                scale_factor = max(1.6, dpi / 72.0)
                pil_image = page.render(scale=scale_factor).to_pil()
                pil_image.save(str(png_path), format="PNG")
                png_ok = png_path.is_file()
            pdf.close()
        except Exception:
            png_ok = False

    if not png_ok:
        export_png(doc, sheet, str(png_path), dpi=dpi, dark_bg=is_dark)
        png_ok = png_path.is_file()
    return png_ok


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

    # Industrial CAD layers (ACI colors for AutoCAD + themed true-color overrides for PNG/PDF exports)
    layer_specs = [
        ("VISIBLE", 7, "CONTINUOUS", 35),
        ("HIDDEN", 8, "V3_DASHED", 18),
        ("CENTER", 1, "V3_CENTER", 18),
        ("CUTLINE", 6, "V3_CENTER", 35),
        ("DIM", 3, "CONTINUOUS", 18),
        ("SECTION_HATCH", 6, "CONTINUOUS", 13),
        ("BORDER", 4, "CONTINUOUS", 35),
        ("TITLE", 4, "CONTINUOUS", 18),
        ("NOTES", 2, "CONTINUOUS", 18),
        ("CPK_SYMBOL", 2, "CONTINUOUS", 20),
        ("CALLOUT", 2, "CONTINUOUS", 18),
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
            # Guard against HLR partial fillet/cutout arcs misflagged as is_arc=False (which caused phantom 360° circles!)
            truly_full_circle = (r > 1e-4) and (not is_arc)
            if truly_full_circle and len(pts) >= 3:
                end_gap = math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1])
                angs = [math.degrees(math.atan2(p[1] - cy, p[0] - cx)) for p in pts]
                unwrapped = [angs[0]]
                for a_cur in angs[1:]:
                    da = ((a_cur - unwrapped[-1] + 180.0) % 360.0) - 180.0
                    unwrapped.append(unwrapped[-1] + da)
                span_deg = abs(max(unwrapped) - min(unwrapped))
                if end_gap > max(0.35, r * 0.08) or span_deg < 325.0:
                    truly_full_circle = False
            if truly_full_circle:
                msp.add_circle((cx + ox, cy + oy), r, dxfattribs={"layer": layer})
                circle_arcs += 1
                total += 1
            elif r > 1e-4 and len(pts) >= 3:
                try:
                    p_start = (pts[0][0] + ox, pts[0][1] + oy)
                    p_mid = (pts[len(pts) // 2][0] + ox, pts[len(pts) // 2][1] + oy)
                    p_end = (pts[-1][0] + ox, pts[-1][1] + oy)
                    # Measure sampled polyline angular span so we NEVER accept a flipped complementary reflex arc!
                    angs_p = [math.degrees(math.atan2(p[1] - cy, p[0] - cx)) for p in pts]
                    unw_p = [angs_p[0]]
                    for a_c in angs_p[1:]:
                        unw_p.append(unw_p[-1] + (((a_c - unw_p[-1] + 180.0) % 360.0) - 180.0))
                    pts_span = abs(max(unw_p) - min(unw_p))
                    arc = ConstructionArc.from_3p(p_start, p_end, p_mid)
                    arc_sweep = (arc.end_angle - arc.start_angle) % 360.0
                    if (
                        abs(arc.radius - r) <= max(0.08, r * 0.05)
                        and abs(arc_sweep - pts_span) <= 18.0
                        and pts_span < 350.0
                    ):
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


def _draw_aag_tangent_transition_edges(
    msp: Any,
    aag: BRepAAG,
    view_name: str,
    ox: float,
    oy: float,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Draw crisp G1 smooth tangent transition lines (e.g. cone-to-fillet / fillet-to-cylinder circles)
    on side views of revolved features, matching Creo/SolidWorks tangent-edge conventions.

    Returns the list of drawn 2D segments (in model-space view coords) so silhouette snapping can anchor onto them.
    """
    cfg = _VIEW_CONFIG_6.get(str(view_name or "").lower())
    if not cfg:
        return []
    vdir = _unit(cfg["direction"])
    drawn_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    seen_keys: list[tuple[float, float, float]] = []

    for edge in getattr(aag, "edges", ()):
        if edge.curve_type != "CIRCLE" or edge.circle_center is None or not edge.circle_radius:
            continue
        fa = aag.faces.get(edge.face_a)
        fb = aag.faces.get(edge.face_b)
        if fa is None or fb is None:
            continue
        types = {fa.surface_type, fb.surface_type}
        if "TORUS" not in types or not (types & {"CONE", "CYLINDER"}):
            continue
        ax = fa.axis_dir or fb.axis_dir
        if ax is None:
            continue
        # Only draw on side views where the revolution axis is perpendicular to the viewing ray
        if abs(_dot(_unit(ax), vdir)) > 0.15:
            continue
        r = float(edge.circle_radius)
        if r < 0.15:
            continue
        c3 = edge.circle_center
        c2 = project_point(c3, view_name)
        ax_u = _unit(ax)
        p_ax2 = project_point((c3[0] + ax_u[0], c3[1] + ax_u[1], c3[2] + ax_u[2]), view_name)
        adx, ady = p_ax2[0] - c2[0], p_ax2[1] - c2[1]
        alen = math.hypot(adx, ady)
        if alen < 1e-4:
            continue
        # Perpendicular radial direction in 2D view plane
        rx, ry = -ady / alen, adx / alen
        cx, cy = c2[0] + ox, c2[1] + oy
        # Dedupe split 180° seam halves of the same tangent circle
        if any(math.hypot(cx - sx, cy - sy) < 0.04 and abs(r - sr) < 0.04 for sx, sy, sr in seen_keys):
            continue
        seen_keys.append((cx, cy, r))
        p_a = (cx - rx * r, cy - ry * r)
        p_b = (cx + rx * r, cy + ry * r)
        msp.add_line(p_a, p_b, dxfattribs={"layer": "VISIBLE"})
        drawn_segs.append((p_a, p_b))
    return drawn_segs


def _collect_view_silhouette_geom(
    visible_edges: Sequence[dict[str, Any]],
    ox: float,
    oy: float,
    extra_segments: Sequence[tuple[tuple[float, float], tuple[float, float]]] = (),
) -> dict[str, Any]:
    """Collect analytical 2D visible segments, circles, and sample points for exact silhouette snapping."""
    pts: list[tuple[float, float]] = []
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    circles: list[tuple[float, float, float]] = []
    for e in visible_edges:
        et = e.get("type")
        if et == "line":
            s = e.get("p1") or e.get("start")
            en = e.get("p2") or e.get("end")
            if s and en:
                pa = (float(s[0]) + ox, float(s[1]) + oy)
                pb = (float(en[0]) + ox, float(en[1]) + oy)
                segs.append((pa, pb))
                pts.append(pa)
                pts.append(pb)
        elif et in ("circle", "arc"):
            raw_pts = e.get("points") or ()
            if bool(e.get("is_arc")) and raw_pts:
                rpts = [(float(p[0]) + ox, float(p[1]) + oy) for p in raw_pts]
                pts.extend(rpts)
                for k in range(len(rpts) - 1):
                    segs.append((rpts[k], rpts[k + 1]))
            else:
                c = e.get("center")
                r = float(e.get("radius") or 0.0)
                if c and r > 1e-4:
                    cx, cy = float(c[0]) + ox, float(c[1]) + oy
                    circles.append((cx, cy, r))
                    for k in range(16):
                        ang = 2.0 * math.pi * k / 16.0
                        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
        elif et in ("spline", "polyline") or e.get("points"):
            rpts = [(float(p[0]) + ox, float(p[1]) + oy) for p in (e.get("points") or ())]
            pts.extend(rpts)
            for k in range(len(rpts) - 1):
                segs.append((rpts[k], rpts[k + 1]))
    for p_a, p_b in extra_segments:
        segs.append((p_a, p_b))
        pts.append(p_a)
        pts.append(p_b)
    return {"points": pts, "segments": segs, "circles": circles}


def _snap_linear_pair_to_silhouette(
    p1: tuple[float, float],
    p2: tuple[float, float],
    side: str,
    silhouette_geom: dict[str, Any] | Sequence[tuple[float, float]],
    part_bbox: tuple[float, float, float, float],
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Snap interior/centerline linear dimension endpoints orthogonally onto the visible outer silhouette
    facing `side` analytically (segments + circles + points) WITHOUT altering the measured span along (p2 - p1)."""
    if not silhouette_geom:
        return p1, p2
    if isinstance(silhouette_geom, dict):
        silhouette_pts = silhouette_geom.get("points") or ()
        silhouette_segs = silhouette_geom.get("segments") or ()
        silhouette_circles = silhouette_geom.get("circles") or ()
    else:
        silhouette_pts = silhouette_geom
        silhouette_segs = ()
        silhouette_circles = ()
    if not (silhouette_pts or silhouette_segs or silhouette_circles):
        return p1, p2
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    span = math.hypot(dx, dy)
    if span < 1e-5:
        return p1, p2
    ux, uy = dx / span, dy / span
    nx, ny = -uy, ux
    side_u = str(side or "TOP").upper()
    side_vec = {"TOP": (0.0, 1.0), "BOTTOM": (0.0, -1.0), "LEFT": (-1.0, 0.0), "RIGHT": (1.0, 0.0)}.get(side_u, (0.0, 1.0))
    dot_n = nx * side_vec[0] + ny * side_vec[1]
    if abs(dot_n) < 0.25:
        target_dir = ((0.0, 1.0) if side_u == "RIGHT" else (0.0, -1.0)) if abs(dx) >= abs(dy) else ((1.0, 0.0) if side_u == "TOP" else (-1.0, 0.0))
        if nx * target_dir[0] + ny * target_dir[1] < 0:
            nx, ny = -nx, -ny
    elif dot_n < 0:
        nx, ny = -nx, -ny

    v_span = max(part_bbox[2] - part_bbox[0], part_bbox[3] - part_bbox[1], 1.0)
    u_tol = max(0.08, min(0.30, v_span * 0.006))

    def _snap_one(pt: tuple[float, float]) -> tuple[float, float]:
        best_n_proj: float | None = None
        # 1. Exact analytical intersection with every continuous visible segment
        for pa, pb in silhouette_segs:
            ua = (pa[0] - pt[0]) * ux + (pa[1] - pt[1]) * uy
            ub = (pb[0] - pt[0]) * ux + (pb[1] - pt[1]) * uy
            if min(ua, ub) - u_tol <= 0.0 <= max(ua, ub) + u_tol:
                if abs(ub - ua) < 1e-7:
                    na = (pa[0] - pt[0]) * nx + (pa[1] - pt[1]) * ny
                    nb = (pb[0] - pt[0]) * nx + (pb[1] - pt[1]) * ny
                    dn = max(na, nb)
                else:
                    t = max(0.0, min(1.0, -ua / (ub - ua)))
                    qx = pa[0] + t * (pb[0] - pa[0])
                    qy = pa[1] + t * (pb[1] - pa[1])
                    dn = (qx - pt[0]) * nx + (qy - pt[1]) * ny
                if best_n_proj is None or dn > best_n_proj:
                    best_n_proj = dn
        # 2. Exact analytical intersection with every visible circle
        for cx, cy, r in silhouette_circles:
            du = (cx - pt[0]) * ux + (cy - pt[1]) * uy
            if abs(du) <= r + u_tol:
                nc = (cx - pt[0]) * nx + (cy - pt[1]) * ny
                chord_half = math.sqrt(max(0.0, r * r - min(abs(du), r) ** 2))
                dn = nc + chord_half
                if best_n_proj is None or dn > best_n_proj:
                    best_n_proj = dn
        # 3. Fallback discrete silhouette points
        for sx, sy in silhouette_pts:
            du = (sx - pt[0]) * ux + (sy - pt[1]) * uy
            if abs(du) > u_tol:
                continue
            dn = (sx - pt[0]) * nx + (sy - pt[1]) * ny
            if best_n_proj is None or dn > best_n_proj:
                best_n_proj = dn
        if best_n_proj is not None:
            return (pt[0] + nx * best_n_proj, pt[1] + ny * best_n_proj)
        return pt

    return _snap_one(p1), _snap_one(p2)


def _find_surface_silhouette_hit(
    aag: BRepAAG,
    face_ids: Sequence[str],
    view_name: str,
    ox: float,
    oy: float,
    part_bbox: tuple[float, float, float, float],
    fallback_hit: tuple[float, float],
) -> tuple[float, float]:
    """Resolve a true 2D silhouette point ON the physical B-Rep fillet/chamfer surface (never on the centerline!)."""
    if not face_ids:
        return fallback_hit
    try:
        from OCC.Core.BRepAdaptor import BRepAdaptor_Surface
        from OCC.Core.BRepTools import breptools
    except Exception:
        return fallback_hit

    pcx = 0.5 * (part_bbox[0] + part_bbox[2])
    pcy = 0.5 * (part_bbox[1] + part_bbox[3])
    candidates: list[tuple[float, float]] = []

    for fid in face_ids:
        fnode = aag.faces.get(fid)
        if fnode is None or fnode.occ_face is None:
            continue
        try:
            u0, u1, v0, v1 = breptools.UVBounds(fnode.occ_face)
            if not all(math.isfinite(x) for x in (u0, u1, v0, v1)):
                continue
            surf = BRepAdaptor_Surface(fnode.occ_face, True)
            # Sample interior mid-band along minor arc (0.35..0.65) and full angular sweep so leader lands on curved arc
            nu = 13 if fnode.surface_type in ("TORUS", "CONE", "CYLINDER") else 5
            nv = 5
            for iu in range(nu):
                u = u0 + (u1 - u0) * (iu / max(nu - 1, 1))
                for iv in range(nv):
                    frac_v = 0.25 + 0.5 * (iv / max(nv - 1, 1))
                    v = v0 + (v1 - v0) * frac_v
                    p3 = surf.Value(u, v)
                    p2 = project_point((p3.X(), p3.Y(), p3.Z()), view_name)
                    candidates.append((p2[0] + ox, p2[1] + oy))
        except Exception:
            continue

    if not candidates:
        return fallback_hit
    # Prefer the outermost silhouette point (largest distance from view center, with gentle preference for upper silhouette)
    return max(
        candidates,
        key=lambda pt: (
            math.hypot(pt[0] - pcx, pt[1] - pcy) + 0.35 * (pt[1] - pcy),
            pt[1],
        ),
    )


def _rot90_ccw_pt(pt: Sequence[float]) -> tuple[float, float]:
    return (-float(pt[1]), float(pt[0]))


def _rot90_ccw_edge(edge: dict[str, Any]) -> dict[str, Any]:
    out = dict(edge)
    if out.get("p1") is not None:
        out["p1"] = list(_rot90_ccw_pt(out["p1"]))
    if out.get("p2") is not None:
        out["p2"] = list(_rot90_ccw_pt(out["p2"]))
    if out.get("center") is not None:
        out["center"] = list(_rot90_ccw_pt(out["center"]))
    if out.get("points"):
        out["points"] = [list(_rot90_ccw_pt(p)) for p in out["points"]]
    if out.get("type") == "arc":
        out["start_angle"] = (float(out.get("start_angle", 0.0)) + 90.0) % 360.0
        out["end_angle"] = (float(out.get("end_angle", 360.0)) + 90.0) % 360.0
    return out


def _rot90_ccw_anchor(anchor: dict[str, Any]) -> dict[str, Any]:
    out = dict(anchor)
    if out.get("p1") is not None:
        out["p1"] = list(_rot90_ccw_pt(out["p1"]))
    if out.get("p2") is not None:
        out["p2"] = list(_rot90_ccw_pt(out["p2"]))
    if out.get("center") is not None:
        out["center"] = list(_rot90_ccw_pt(out["center"]))
    if "angle_start_deg" in out:
        out["angle_start_deg"] = (float(out["angle_start_deg"]) + 90.0) % 360.0
    if "angle_end_deg" in out:
        out["angle_end_deg"] = (float(out["angle_end_deg"]) + 90.0) % 360.0
    return out


def _draw_aag_centerlines(
    msp: Any,
    cylinders: Sequence[LogicalCylinder],
    view_name: str,
    part_bbox: tuple[float, float, float, float],
    ox: float,
    oy: float,
    paper_scale: float,
    *,
    rotate_90_ccw: bool = False,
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
        if rotate_90_ccw:
            c2 = _rot90_ccw_pt(c2)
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
            if rotate_90_ccw:
                p0 = _rot90_ccw_pt(p0)
                p1 = _rot90_ccw_pt(p1)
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


def _project_views_safe(
    vp: ViewProjector,
    shape: Any,
    view_names: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Project views via exact HLR with automatic PolyHLR & direct-edge fallback so complex STEPs never return blank views."""
    projected = vp.project_all_views(shape, view_names=list(view_names))
    for vn in view_names:
        vd = projected.get(vn) or {}
        if len(vd.get("visible") or []) >= 2:
            continue
        # Fallback 1: OpenCASCADE HLRBRep_PolyAlgo (triangulated HLR) using exact VIEW_CONFIG ax2
        vis_edges: list[dict[str, Any]] = []
        hid_edges: list[dict[str, Any]] = []
        try:
            from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
            from OCC.Core.HLRAlgo import HLRAlgo_Projector
            from OCC.Core.HLRBRep import HLRBRep_PolyAlgo, HLRBRep_PolyHLRToShape
            from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

            cfg = _VIEW_CONFIG_6[vn]
            ax2 = gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(*cfg["direction"]), gp_Dir(*cfg["up"]))
            mesh = BRepMesh_IncrementalMesh(shape, 0.25, False, 0.5, True)
            mesh.Perform()
            poly = HLRBRep_PolyAlgo()
            poly.Load(shape)
            poly.Projector(HLRAlgo_Projector(ax2))
            poly.Update()
            hlr2s = HLRBRep_PolyHLRToShape()
            hlr2s.Update(poly)
            for comp in (hlr2s.VCompound(), hlr2s.OutLineVCompound()):
                if comp is not None and not comp.IsNull():
                    vis_edges.extend(vp.extract_edges(comp))
            for comp in (hlr2s.HCompound(), hlr2s.OutLineHCompound()):
                if comp is not None and not comp.IsNull():
                    hid_edges.extend(vp.extract_edges(comp))
        except Exception:
            vis_edges = []

        # Fallback 2: direct 2D B-Rep edge orthographic projection if even PolyHLR returned nothing
        if len(vis_edges) < 2:
            try:
                from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
                from OCC.Core.TopAbs import TopAbs_EDGE
                from OCC.Core.TopExp import TopExp_Explorer
                from OCC.Core.TopoDS import topods

                exp = TopExp_Explorer(shape, TopAbs_EDGE)
                while exp.More():
                    e = topods.Edge(exp.Current())
                    exp.Next()
                    try:
                        c = BRepAdaptor_Curve(e)
                        t0, t1 = c.FirstParameter(), c.LastParameter()
                        if not (math.isfinite(t0) and math.isfinite(t1)):
                            continue
                        pts2d = []
                        for k in range(9):
                            t = t0 + (t1 - t0) * k / 8.0
                            p = c.Value(t)
                            pts2d.append(project_point((p.X(), p.Y(), p.Z()), vn))
                        if len(pts2d) >= 2:
                            vis_edges.append({"type": "spline", "points": pts2d})
                    except Exception:
                        continue
            except Exception:
                pass

        if vis_edges:
            all_edges = vis_edges + hid_edges
            x0, y0, x1, y1 = vp.get_edges_bbox(all_edges)
            projected[vn] = {
                "visible": vis_edges,
                "hidden": hid_edges,
                "bbox": (x0, y0, x1, y1),
                "size": (max(x1 - x0, 0.01), max(y1 - y0, 0.01)),
                "projection_mode": "poly_hlr_fallback",
            }
    return projected


def _chain_segments_to_loops(
    segments: list[list[tuple[float, float]]],
    tol: float = 0.12,
) -> list[list[tuple[float, float]]]:
    """Chain 2D section edge polylines into closed polygon loops for ISO 45-deg hatching."""
    remaining = [list(s) for s in segments if len(s) >= 2]
    loops: list[list[tuple[float, float]]] = []
    while remaining:
        chain = remaining.pop(0)
        # Already closed single loop (e.g. circle/closed spline)
        if len(chain) >= 4 and math.hypot(chain[0][0] - chain[-1][0], chain[0][1] - chain[-1][1]) <= tol:
            loops.append(chain[:-1])
            continue
        changed = True
        while changed and remaining:
            changed = False
            p_end = chain[-1]
            best_i = -1
            best_rev = False
            best_d = tol
            for i, seg in enumerate(remaining):
                d0 = math.hypot(seg[0][0] - p_end[0], seg[0][1] - p_end[1])
                if d0 < best_d:
                    best_d, best_i, best_rev = d0, i, False
                d1 = math.hypot(seg[-1][0] - p_end[0], seg[-1][1] - p_end[1])
                if d1 < best_d:
                    best_d, best_i, best_rev = d1, i, True
            if best_i >= 0:
                seg = remaining.pop(best_i)
                if best_rev:
                    seg = list(reversed(seg))
                chain.extend(seg[1:])
                changed = True
                if len(chain) >= 4 and math.hypot(chain[0][0] - chain[-1][0], chain[0][1] - chain[-1][1]) <= tol:
                    loops.append(chain[:-1])
                    break
    # Filter degenerate tiny loops by shoelace area
    valid: list[list[tuple[float, float]]] = []
    for lp in loops:
        if len(lp) < 3:
            continue
        area2 = 0.0
        for i in range(len(lp)):
            x1, y1 = lp[i]
            x2, y2 = lp[(i + 1) % len(lp)]
            area2 += x1 * y2 - x2 * y1
        if abs(area2) * 0.5 >= 0.12:
            valid.append(lp)
    return valid


def _draw_polygon_hatch(
    msp: Any,
    loops: Sequence[Sequence[tuple[float, float]]],
    ox: float,
    oy: float,
    spacing: float = 1.4,
    angle_deg: float = 45.0,
    clip_x_band: tuple[float, float] | None = None,
) -> int:
    """Draw crisp ISO clipped cross-section hatch lines at ``angle_deg`` inside closed 2D loops (even-odd fill)."""
    if not loops:
        return 0
    shifted = [[(p[0] + ox, p[1] + oy) for p in lp] for lp in loops]
    # Rotate all polygons by -angle_deg so hatch lines become horizontal scanlines v = const
    rad = math.radians(float(angle_deg))
    cos_a = math.cos(rad)
    sin_a = math.sin(rad)
    rot_loops: list[list[tuple[float, float]]] = []
    ymin, ymax = float("inf"), float("-inf")
    for lp in shifted:
        rlp = []
        for x, y in lp:
            u = x * cos_a + y * sin_a
            v = -x * sin_a + y * cos_a
            rlp.append((u, v))
            ymin = min(ymin, v)
            ymax = max(ymax, v)
        rot_loops.append(rlp)
    if not (math.isfinite(ymin) and math.isfinite(ymax)) or ymax - ymin < spacing * 0.4:
        return 0

    count = 0
    step = max(0.55, float(spacing))
    v_cur = ymin + step * 0.5
    while v_cur < ymax:
        xs: list[float] = []
        for rlp in rot_loops:
            n = len(rlp)
            for i in range(n):
                u1, v1 = rlp[i]
                u2, v2 = rlp[(i + 1) % n]
                if (v1 <= v_cur < v2) or (v2 <= v_cur < v1):
                    t = (v_cur - v1) / (v2 - v1)
                    xs.append(u1 + t * (u2 - u1))
        xs.sort()
        for k in range(0, len(xs) - 1, 2):
            ua, ub = xs[k], xs[k + 1]
            if ub - ua < 0.15:
                continue
            # Rotate back by +angle_deg
            xa = ua * cos_a - v_cur * sin_a
            ya = ua * sin_a + v_cur * cos_a
            xb = ub * cos_a - v_cur * sin_a
            yb = ub * sin_a + v_cur * cos_a
            if clip_x_band is not None:
                xlo, xhi = clip_x_band[0] + ox, clip_x_band[1] + ox
                if xa > xb:
                    xa, ya, xb, yb = xb, yb, xa, ya
                if xb <= xlo or xa >= xhi:
                    continue
                if xa < xlo and xb > xa:
                    t0 = (xlo - xa) / (xb - xa)
                    xa, ya = xlo, ya + t0 * (yb - ya)
                if xb > xhi and xb > xa:
                    t1 = (xhi - xa) / (xb - xa)
                    xb, yb = xhi, ya + t1 * (yb - ya)
                if math.hypot(xb - xa, yb - ya) < 0.15:
                    continue
            msp.add_line((xa, ya), (xb, yb), dxfattribs={"layer": "SECTION_HATCH"})
            count += 1
        v_cur += step
    return count


def _draw_polygon_hatch_45(
    msp: Any,
    loops: Sequence[Sequence[tuple[float, float]]],
    ox: float,
    oy: float,
    spacing: float = 1.4,
    clip_x_band: tuple[float, float] | None = None,
) -> int:
    """Backwards-compatible 45-degree ISO hatch wrapper."""
    return _draw_polygon_hatch(msp, loops, ox, oy, spacing=spacing, angle_deg=45.0, clip_x_band=clip_x_band)


def _draw_cutting_plane_indicator(
    msp: Any,
    parent_view: str,
    cut_origin_3d: tuple[float, float, float],
    cut_normal_3d: tuple[float, float, float],
    parent_bbox: tuple[float, float, float, float],
    ox: float,
    oy: float,
    paper_scale: float,
    label: str = "A",
) -> None:
    """Draw ISO/CNS cutting-plane line (A — A) with bold arrows on the parent orthographic view."""
    inv_s = 1.0 / max(paper_scale, 0.05)
    pvb = view_basis(parent_view)
    p_norm = tuple(float(v) for v in pvb["normal"])
    # Direction of cutting plane line in 3D = cross(cut_normal, parent_normal)
    ld3 = (
        cut_normal_3d[1] * p_norm[2] - cut_normal_3d[2] * p_norm[1],
        cut_normal_3d[2] * p_norm[0] - cut_normal_3d[0] * p_norm[2],
        cut_normal_3d[0] * p_norm[1] - cut_normal_3d[1] * p_norm[0],
    )
    if math.sqrt(ld3[0] ** 2 + ld3[1] ** 2 + ld3[2] ** 2) < 1e-4:
        return
    u_dir = _dot(ld3, pvb["right"])
    v_dir = _dot(ld3, pvb["up"])
    l2 = math.hypot(u_dir, v_dir)
    if l2 < 1e-4:
        return
    ux, uy = u_dir / l2, v_dir / l2
    # Viewing direction arrow in parent view = -cut_normal projected onto parent view
    au = _dot((-cut_normal_3d[0], -cut_normal_3d[1], -cut_normal_3d[2]), pvb["right"])
    av = _dot((-cut_normal_3d[0], -cut_normal_3d[1], -cut_normal_3d[2]), pvb["up"])
    al = math.hypot(au, av)
    if al < 1e-4:
        ax_d, ay_d = -uy, ux
    else:
        ax_d, ay_d = au / al, av / al

    c2 = project_point(cut_origin_3d, parent_view)
    px, py = c2[0] + ox, c2[1] + oy
    x0, y0, x1, y1 = parent_bbox
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    ts = [(c[0] - px) * ux + (c[1] - py) * uy for c in corners]
    overhang = 6.5 * inv_s
    t_lo, t_hi = min(ts) - overhang, max(ts) + overhang
    p_start = (px + t_lo * ux, py + t_lo * uy)
    p_end = (px + t_hi * ux, py + t_hi * uy)
    msp.add_line(p_start, p_end, dxfattribs={"layer": "CUTLINE"})

    arrow_len = 5.5 * inv_s
    head = 1.9 * inv_s
    txt_h = 3.2 * inv_s
    for ep in (p_start, p_end):
        tip = (ep[0] + ax_d * arrow_len, ep[1] + ay_d * arrow_len)
        msp.add_line(ep, tip, dxfattribs={"layer": "CUTLINE"})
        # Crisp arrowhead wings
        w1 = (tip[0] - ax_d * head + ay_d * head * 0.45, tip[1] - ay_d * head - ax_d * head * 0.45)
        w2 = (tip[0] - ax_d * head - ay_d * head * 0.45, tip[1] - ay_d * head + ax_d * head * 0.45)
        msp.add_line(tip, w1, dxfattribs={"layer": "CUTLINE"})
        msp.add_line(tip, w2, dxfattribs={"layer": "CUTLINE"})
        lbl_pt = (tip[0] + ax_d * (1.8 * inv_s) - txt_h * 0.3, tip[1] + ay_d * (1.8 * inv_s) - txt_h * 0.3)
        msp.add_text(label, dxfattribs={"insert": lbl_pt, "height": txt_h, "layer": "CUTLINE"})


def _build_universal_section_view(
    vp: ViewProjector,
    shape: Any,
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
    classification: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Universal ISO/CNS full section view engine (axis-aligned cut, 45° solid hatch, no hidden lines,
    and ISO 128 symmetric revolved outer silhouette for bladed/spoked rotors).
    """
    try:
        from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
        from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Cut, BRepAlgoAPI_Section
        from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
        from OCC.Core.TopAbs import TopAbs_EDGE
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopoDS import topods
        from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pln, gp_Pnt

        primary_ax = (classification or {}).get("primary_axis")
        part_family = str((classification or {}).get("part_family") or "GENERAL").upper()
        is_rot_sym = bool((classification or {}).get("is_rotationally_symmetric"))

        ax_unit: tuple[float, float, float] | None = (
            _unit(primary_ax) if (primary_ax and len(primary_ax) == 3) else None
        )

        # 1. Align cutting plane strictly to the dominant coaxial cylinder cluster FIRST
        #    (so non-rotational parts with coaxial stepped bores like frames/flanges infer ax_unit
        #    dynamically BEFORE choosing sec_view / parent_view / needs_rot90!).
        hub_group: list[LogicalCylinder] = []
        best_hub_score: tuple[int, int, int, float] = (-1, -1, -1, -1.0)
        for cyl in cylinders:
            if ax_unit is not None and abs(_dot(cyl.axis_dir, ax_unit)) < 0.96:
                continue
            grp = [
                other for other in cylinders
                if abs(_dot(cyl.axis_dir, other.axis_dir)) >= 0.99
                and math.sqrt(
                    sum(
                        (other.axis_origin[k] - cyl.axis_origin[k] - _dot(
                            (other.axis_origin[0] - cyl.axis_origin[0], other.axis_origin[1] - cyl.axis_origin[1], other.axis_origin[2] - cyl.axis_origin[2]),
                            cyl.axis_dir,
                        ) * cyl.axis_dir[k]) ** 2
                        for k in range(3)
                    )
                ) <= 0.15
            ]
            if not grp:
                continue
            conc_g = [c for c in grp if c.is_concave]
            has_stepped_conc = 1 if (
                len(conc_g) >= 2 and (max(c.diameter for c in conc_g) - min(c.diameter for c in conc_g)) >= 0.5
            ) else 0
            has_conc = 1 if conc_g else 0
            # On non-rotational parts (ax_unit is None), prioritize coaxial stepped internal bore clusters
            # over isolated mounting holes; on rotational parts, prioritize the richest coaxial hub group.
            if ax_unit is None:
                score = (has_stepped_conc, has_conc, len(grp), sum(c.diameter for c in grp))
            else:
                score = (0, 0, len(grp), sum(c.diameter for c in grp))
            if score > best_hub_score:
                best_hub_score = score
                hub_group = grp

        if hub_group:
            top_hub = sorted(hub_group, key=lambda c: (-c.diameter, -c.axial_length))[:4]
            cut_origin = (
                sum(c.axis_origin[0] for c in top_hub) / len(top_hub),
                sum(c.axis_origin[1] for c in top_hub) / len(top_hub),
                sum(c.axis_origin[2] for c in top_hub) / len(top_hub),
            )
            if ax_unit is None:
                ax_unit = _unit(hub_group[0].axis_dir)
        else:
            cut_origin = aag.center

        # 2. Pick orthographic section projection view perpendicular to ax_unit + parent circular view.
        #    Prefer a perpendicular view whose paper vertical ("up") aligns with ax_unit so rotational
        #    discs/impellers/flanges lay horizontally (axial height vertical, wide OD horizontal).
        sec_view = "front"
        parent_view = "top"
        if ax_unit is not None:
            perp_candidates: list[tuple[float, str]] = []
            for vname in ("right", "front", "top"):
                vb = view_basis(vname)
                vn_n = tuple(float(v) for v in vb["normal"])
                if abs(_dot(ax_unit, vn_n)) < 0.15:
                    vn_up = tuple(float(v) for v in vb["up"])
                    perp_candidates.append((abs(_dot(ax_unit, vn_up)), vname))
            if perp_candidates:
                perp_candidates.sort(key=lambda item: -item[0])
                sec_view = perp_candidates[0][1]
            for vname in ("front", "top", "right"):
                vn_n = tuple(float(v) for v in view_basis(vname)["normal"])
                if abs(_dot(ax_unit, vn_n)) > 0.90:
                    parent_view = vname
                    break
        # If no standard orthographic view maps ax_unit to paper Y (e.g. world Y-axis parts where
        # OpenCASCADE front/right/left map world Y to paper X), rotate the 2D section 90° CCW
        # so the cross-section ALWAYS lays horizontally with ax_unit vertical!
        needs_rot90 = bool(
            ax_unit is not None
            and abs(_dot(ax_unit, tuple(float(v) for v in view_basis(sec_view)["up"]))) < 0.70
        )

        vnorm = tuple(float(v) for v in view_basis(sec_view)["normal"])
        xmin, ymin, zmin = aag.bbox_min
        xmax, ymax, zmax = aag.bbox_max
        cx, cy, cz = cut_origin
        pad = max(aag.diagonal * 0.25, 5.0)

        # 3. Check if this is a rotationally symmetric bladed/spoked part (e.g. impeller, rotor, gear)
        is_revolved_bladed = False
        revolved_profile_edges: list[dict[str, Any]] = []
        hub_max_r = max((c.radius for c in hub_group), default=0.0)
        target_for_cut = shape

        if hub_group and ax_unit is not None and (is_rot_sym or part_family == "IMPELLER_BLADE") and hub_max_r >= 2.0:
            # Sample all edges around (cut_origin, ax_unit) to measure outer radial envelope r(z)
            zr_pts: list[tuple[float, float]] = []
            exp = TopExp_Explorer(shape, TopAbs_EDGE)
            while exp.More():
                e = topods.Edge(exp.Current())
                exp.Next()
                try:
                    c = BRepAdaptor_Curve(e)
                    t0, t1 = c.FirstParameter(), c.LastParameter()
                    if not (math.isfinite(t0) and math.isfinite(t1)):
                        continue
                    for k in range(7):
                        t = t0 + (t1 - t0) * k / 6.0
                        p = c.Value(t)
                        dx, dy, dz = p.X() - cx, p.Y() - cy, p.Z() - cz
                        z_p = dx * ax_unit[0] + dy * ax_unit[1] + dz * ax_unit[2]
                        rx = dx - z_p * ax_unit[0]
                        ry = dy - z_p * ax_unit[1]
                        rz = dz - z_p * ax_unit[2]
                        zr_pts.append((z_p, math.sqrt(rx * rx + ry * ry + rz * rz)))
                except Exception:
                    continue

            r_global_max = max((r for _, r in zr_pts), default=0.0)
            # Exclude outer blade-tip shroud rings (radius >= 0.78 * r_global_max, e.g. Ø54.8 shroud on Ø56 blower!)
            # so hub_max_r reflects the TRUE central motor hub radius, not the outer blade shroud!
            inner_hub_cyls = [c for c in hub_group if c.radius < r_global_max * 0.78]
            if inner_hub_cyls:
                hub_max_r = max(c.radius for c in inner_hub_cyls)
            if r_global_max > hub_max_r * 1.15:
                is_revolved_bladed = True
                # Build ZERO-ZIGZAG smooth ISO 128 revolved blade silhouette using triangulated surface mesh
                # vertices projected into (r, z) + 2D Convex Hull (Andrew's monotone chain) for r >= hub_max_r!
                blade_rz_pts: list[tuple[float, float]] = [(r, z) for z, r in zr_pts if r >= hub_max_r * 0.98]
                try:
                    from OCC.Core.BRep import BRep_Tool
                    from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
                    from OCC.Core.TopAbs import TopAbs_FACE
                    from OCC.Core.TopLoc import TopLoc_Location

                    BRepMesh_IncrementalMesh(shape, 0.35, False, 0.5, True).Perform()
                    fexp = TopExp_Explorer(shape, TopAbs_FACE)
                    while fexp.More():
                        face = topods.Face(fexp.Current())
                        fexp.Next()
                        loc = TopLoc_Location()
                        tri = BRep_Tool.Triangulation(face, loc)
                        if tri is None:
                            continue
                        trsf = loc.Transformation()
                        n_nodes = tri.NbNodes()
                        step_n = max(1, n_nodes // 80)
                        for ni in range(1, n_nodes + 1, step_n):
                            p = tri.Node(ni).Transformed(trsf)
                            dx, dy, dz = p.X() - cx, p.Y() - cy, p.Z() - cz
                            z_p = dx * ax_unit[0] + dy * ax_unit[1] + dz * ax_unit[2]
                            rx = dx - z_p * ax_unit[0]
                            ry = dy - z_p * ax_unit[1]
                            rz = dz - z_p * ax_unit[2]
                            r_p = math.sqrt(rx * rx + ry * ry + rz * rz)
                            if r_p >= hub_max_r * 0.98:
                                blade_rz_pts.append((r_p, z_p))
                except Exception:
                    pass

                if len(blade_rz_pts) >= 4:
                    rad_dir = _unit((
                        ax_unit[1] * vnorm[2] - ax_unit[2] * vnorm[1],
                        ax_unit[2] * vnorm[0] - ax_unit[0] * vnorm[2],
                        ax_unit[0] * vnorm[1] - ax_unit[1] * vnorm[0],
                    ))
                    # Clamp inner r to hub_max_r and compute exact 2D convex hull in (r, z) space (100% smooth, ZERO zigzag!)
                    pts_norm = sorted({(round(max(hub_max_r, rv), 2), round(zv, 2)) for rv, zv in blade_rz_pts})

                    def _cross2(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
                        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

                    lower_h: list[tuple[float, float]] = []
                    for pt in pts_norm:
                        while len(lower_h) >= 2 and _cross2(lower_h[-2], lower_h[-1], pt) <= 0:
                            lower_h.pop()
                        lower_h.append(pt)
                    upper_h: list[tuple[float, float]] = []
                    for pt in reversed(pts_norm):
                        while len(upper_h) >= 2 and _cross2(upper_h[-2], upper_h[-1], pt) <= 0:
                            upper_h.pop()
                        upper_h.append(pt)
                    hull_rz = lower_h[:-1] + upper_h[:-1]
                    if len(hull_rz) >= 3:
                        for sign in (-1.0, 1.0):
                            pts_2d: list[tuple[float, float]] = []
                            for r_v, z_v in hull_rz:
                                pb = (
                                    cx + z_v * ax_unit[0] + sign * r_v * rad_dir[0],
                                    cy + z_v * ax_unit[1] + sign * r_v * rad_dir[1],
                                    cz + z_v * ax_unit[2] + sign * r_v * rad_dir[2],
                                )
                                pts_2d.append(project_point(pb, sec_view))
                            pts_2d.append(pts_2d[0])
                            for k in range(len(pts_2d) - 1):
                                # Skip inner vertical chord lying directly along the hub outer wall (hub wall already drawn!)
                                r_k = hull_rz[k % len(hull_rz)][0]
                                r_n = hull_rz[(k + 1) % len(hull_rz)][0]
                                if r_k <= hub_max_r + 0.05 and r_n <= hub_max_r + 0.05:
                                    continue
                                revolved_profile_edges.append({"type": "line", "p1": pts_2d[k], "p2": pts_2d[k + 1]})

                # Clip solid tightly to hub cylinder (hub_max_r + 0.08mm) so ZERO jagged blade stubs stick out of hub!
                # For high-face multi-blade blowers (> 400 faces, e.g. 88-blade NB blowers), pre-filter faces within
                # hub_max_r + 2.5mm BEFORE boolean cut so OpenCASCADE finishes in <0.5s instead of hanging on 88 BSpline blades!
                try:
                    z_all = [z for z, _ in zr_pts]
                    z_c0 = min(z_all) - 2.0
                    z_ch = (max(z_all) - min(z_all)) + 4.0
                    cyl_orig = gp_Pnt(cx + z_c0 * ax_unit[0], cy + z_c0 * ax_unit[1], cz + z_c0 * ax_unit[2])
                    hub_cyl = BRepPrimAPI_MakeCylinder(gp_Ax2(cyl_orig, gp_Dir(*ax_unit)), hub_max_r + 0.08, z_ch).Shape()
                    if len(aag.faces) > 400:
                        from OCC.Core.BRep import BRep_Builder
                        from OCC.Core.Bnd import Bnd_Box
                        from OCC.Core.BRepBndLib import brepbndlib
                        from OCC.Core.TopAbs import TopAbs_FACE
                        from OCC.Core.TopoDS import TopoDS_Compound

                        builder = BRep_Builder()
                        hub_comp = TopoDS_Compound()
                        builder.MakeCompound(hub_comp)
                        kept_f = 0
                        fexp2 = TopExp_Explorer(shape, TopAbs_FACE)
                        while fexp2.More():
                            fc = topods.Face(fexp2.Current())
                            fexp2.Next()
                            fb = Bnd_Box()
                            brepbndlib.Add(fc, fb)
                            if fb.IsVoid():
                                continue
                            fx0, fy0, fz0, fx1, fy1, fz1 = fb.Get()
                            fmx, fmy, fmz = 0.5 * (fx0 + fx1) - cx, 0.5 * (fy0 + fy1) - cy, 0.5 * (fz0 + fz1) - cz
                            fz_p = fmx * ax_unit[0] + fmy * ax_unit[1] + fmz * ax_unit[2]
                            fr_x = fmx - fz_p * ax_unit[0]
                            fr_y = fmy - fz_p * ax_unit[1]
                            fr_z = fmz - fz_p * ax_unit[2]
                            if math.sqrt(fr_x * fr_x + fr_y * fr_y + fr_z * fr_z) <= hub_max_r + 1.8:
                                builder.Add(hub_comp, fc)
                                kept_f += 1
                        target_for_cut = hub_comp if kept_f >= 6 else shape
                    else:
                        common = BRepAlgoAPI_Common(shape, hub_cyl)
                        common.Build()
                        if common.IsDone() and not common.Shape().IsNull():
                            target_for_cut = common.Shape()
                except Exception:
                    target_for_cut = shape

        # 4. Half-space cut strictly on the +vnorm (viewer-facing) side of the axis-aligned plane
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
        cut = BRepAlgoAPI_Cut(target_for_cut, cut_box)
        cut.Build()
        if not (cut.IsDone() and not cut.Shape().IsNull()):
            return None
        cut_shape = cut.Shape()

        # 5. Extract TRUE solid cross-section loops via BRepAlgoAPI_Section for ISO hatching
        #    (multi-solid assemblies get alternating 45° / 135° / 60° / 120° hatch angles & distinct spacing!)
        hatch_loops: list[list[tuple[float, float]]] = []
        hatch_groups: list[dict[str, Any]] = []
        try:
            from OCC.Core.TopAbs import TopAbs_SOLID

            cut_pln = gp_Pln(gp_Pnt(cx, cy, cz), gp_Dir(*vnorm))

            def _extract_hatch_loops(src_shape: Any, clip_hub_r: float | None = None) -> list[list[tuple[float, float]]]:
                sa = BRepAlgoAPI_Section(src_shape, cut_pln, False)
                sa.Approximation(True)
                sa.Build()
                if not (sa.IsDone() and not sa.Shape().IsNull()):
                    return []
                segs: list[list[tuple[float, float]]] = []
                exp_s = TopExp_Explorer(sa.Shape(), TopAbs_EDGE)
                while exp_s.More():
                    e_s = topods.Edge(exp_s.Current())
                    exp_s.Next()
                    try:
                        c_s = BRepAdaptor_Curve(e_s)
                        t0, t1 = c_s.FirstParameter(), c_s.LastParameter()
                        if not (math.isfinite(t0) and math.isfinite(t1)):
                            continue
                        n_s = 2 if abs(t1 - t0) < 1e-3 else 10
                        pts3d = [
                            (
                                c_s.Value(t0 + (t1 - t0) * k / max(1, n_s - 1)).X(),
                                c_s.Value(t0 + (t1 - t0) * k / max(1, n_s - 1)).Y(),
                                c_s.Value(t0 + (t1 - t0) * k / max(1, n_s - 1)).Z(),
                            )
                            for k in range(n_s)
                        ]
                        if clip_hub_r is not None and ax_unit is not None:
                            # Keep only cross-section segments inside the hub envelope (never hatch outer blades)
                            mid3 = pts3d[len(pts3d) // 2]
                            dx, dy, dz = mid3[0] - cx, mid3[1] - cy, mid3[2] - cz
                            zp = dx * ax_unit[0] + dy * ax_unit[1] + dz * ax_unit[2]
                            r_mid = math.sqrt((dx - zp * ax_unit[0]) ** 2 + (dy - zp * ax_unit[1]) ** 2 + (dz - zp * ax_unit[2]) ** 2)
                            if r_mid > clip_hub_r:
                                continue
                        pts2d = [project_point(p3, sec_view) for p3 in pts3d]
                        if len(pts2d) >= 2 and math.hypot(pts2d[0][0] - pts2d[-1][0], pts2d[0][1] - pts2d[-1][1]) > 1e-4:
                            segs.append(pts2d)
                    except Exception:
                        continue
                return _chain_segments_to_loops(segs, tol=0.14)

            # Collect individual solids for multi-solid alternating section hatch
            solids_list: list[Any] = []
            sexp = TopExp_Explorer(shape, TopAbs_SOLID)
            while sexp.More():
                solids_list.append(topods.Solid(sexp.Current()))
                sexp.Next()

            if len(solids_list) > 1:
                alt_angles = (45.0, 135.0, 60.0, 120.0)
                alt_spacings = (1.0, 0.85, 1.18, 0.92)
                for s_idx, sol in enumerate(solids_list[:12]):
                    # Extract full closed section loops per solid; hatch_clip_x_band clips hatch lines cleanly to hub!
                    s_loops = _extract_hatch_loops(sol, clip_hub_r=None)
                    if s_loops:
                        hatch_groups.append({
                            "solid_index": s_idx,
                            "angle_deg": alt_angles[s_idx % len(alt_angles)],
                            "spacing_mult": alt_spacings[s_idx % len(alt_spacings)],
                            "loops": s_loops,
                        })
                        hatch_loops.extend(s_loops)
            if not hatch_loops:
                hatch_loops = _extract_hatch_loops(target_for_cut)
                if not hatch_loops and target_for_cut is not shape:
                    hatch_loops = _extract_hatch_loops(shape)
        except Exception:
            hatch_loops = []
            hatch_groups = []

        # Compute optional 2D X clip band for hub-only hatching on revolved bladed parts
        hatch_clip_x_band: tuple[float, float] | None = None
        if is_revolved_bladed and hub_max_r > 2.0:
            c2d = project_point(cut_origin, sec_view)
            if needs_rot90:
                c2d = _rot90_ccw_pt(c2d)
            hatch_clip_x_band = (c2d[0] - hub_max_r - 0.15, c2d[0] + hub_max_r + 0.15)

        # 6. Project cut solid (with HIDDEN lines strictly suppressed per ISO/CNS section standard!)
        sec_proj = _project_views_safe(vp, cut_shape, [sec_view])
        vd = sec_proj.get(sec_view)
        if not vd or not vd.get("visible"):
            return None

        vis_all = list(vd["visible"]) + revolved_profile_edges
        if needs_rot90:
            vis_all = [_rot90_ccw_edge(e) for e in vis_all]
            hatch_loops = [[_rot90_ccw_pt(p) for p in loop] for loop in hatch_loops]
            for hg in hatch_groups:
                hg["loops"] = [[_rot90_ccw_pt(p) for p in loop] for loop in hg["loops"]]
        x0, y0, x1, y1 = vp.get_edges_bbox(vis_all)
        return {
            "visible": vis_all,
            "hidden": [],  # ISO/CNS section views suppress cluttered background hidden lines!
            "bbox": (x0, y0, x1, y1),
            "size": (max(x1 - x0, 0.01), max(y1 - y0, 0.01)),
            "sec_proj_view": sec_view,
            "parent_view": parent_view,
            "cut_origin": cut_origin,
            "cut_normal": vnorm,
            "section_axis": list(ax_unit) if ax_unit is not None else None,
            "hatch_loops": hatch_loops,
            "hatch_groups": hatch_groups,
            "hatch_clip_x_band": hatch_clip_x_band,
            "is_revolved_bladed": is_revolved_bladed,
            "rotate_90_ccw": needs_rot90,
        }
    except Exception:
        return None


def _layout_viewports_smart(
    sizes: list[tuple[float, float]],
    *,
    zone_x0: float = 13.0,
    zone_y0: float = 52.0,
    zone_x1: float = 407.0,
    zone_y1: float = 283.0,
    gap_x: float = 10.0,
    gap_y: float = 13.0,
    notes_box: tuple[float, float, float, float] | None = None,
    avoid_boxes: Sequence[tuple[float, float, float, float]] = (),
    view_names: Sequence[str] | None = None,
) -> tuple[str, list[tuple[float, float]]] | None:
    """Universal multi-layout A3 viewport packer for 1..7 views (unified scale, zero overlap).

    Supports 1-row, 2-row (2+1, 1+2, 3+1, 2x2, 3+2, 2+3, 3+3, 4+2, 4+3), 3-row (2+2+2, 3+2+2),
    2-column L-stack, and notes-aware right/below shifted bands, strictly avoiding top-left NOTES,
    top-right REVISIONS, bottom-left GENERAL TOLERANCE, and bottom-right TITLE BLOCK zones.
    """
    n = len(sizes)
    if n == 0:
        return ("EMPTY", [])

    all_avoid: list[tuple[float, float, float, float]] = list(avoid_boxes or ())
    if notes_box is not None:
        all_avoid.append(notes_box)

    def _hits_any_avoid(centers: list[tuple[float, float]]) -> bool:
        if not all_avoid:
            return False
        for idx_v, (cx, cy) in enumerate(centers):
            pw, ph = sizes[idx_v]
            # Reserve 6.0mm below each viewport for its view label text
            vx0, vy0, vx1, vy1 = cx - pw * 0.5, cy - ph * 0.5 - 6.0, cx + pw * 0.5, cy + ph * 0.5
            for ax0, ay0, ax1, ay1 in all_avoid:
                if min(vx1, ax1) > max(vx0, ax0) + 1e-4 and min(vy1, ay1) > max(vy0, ay0) + 1e-4:
                    return True
        return False

    def _eval_rows_in_rect(
        rows: list[list[int]],
        rx0: float,
        ry0: float,
        rx1: float,
        ry1: float,
        *,
        row0_x0_override: float | None = None,
        row0_x1_override: float | None = None,
    ) -> tuple[float, float, list[tuple[float, float]], float, float] | None:
        uw = rx1 - rx0
        uh = ry1 - ry0
        if uw <= 15.0 or uh <= 15.0:
            return None
        row_ws: list[float] = []
        row_hs: list[float] = []
        for r_idx, r in enumerate(rows):
            rw = sum(sizes[i][0] for i in r) + gap_x * max(0, len(r) - 1)
            rh = max(sizes[i][1] for i in r)
            eff_x0 = row0_x0_override if (r_idx == 0 and row0_x0_override is not None) else rx0
            eff_x1 = row0_x1_override if (r_idx == 0 and row0_x1_override is not None) else rx1
            if rw > (eff_x1 - eff_x0) + 1e-6:
                return None
            row_ws.append(rw)
            row_hs.append(rh)
        used_w = max(row_ws)
        used_h = sum(row_hs) + gap_y * max(0, len(rows) - 1)
        if used_h > uh + 1e-6:
            return None
        centers: list[tuple[float, float]] = [(0.0, 0.0)] * n
        top_y = ry0 + (uh + used_h) * 0.5
        cur_top = top_y
        for r_idx, r in enumerate(rows):
            rw = row_ws[r_idx]
            rh = row_hs[r_idx]
            eff_x0 = row0_x0_override if (r_idx == 0 and row0_x0_override is not None) else rx0
            eff_x1 = row0_x1_override if (r_idx == 0 and row0_x1_override is not None) else rx1
            cur_x = eff_x0 + ((eff_x1 - eff_x0) - rw) * 0.5
            cy = cur_top - rh * 0.5
            for i in r:
                pw, _ph = sizes[i]
                centers[i] = (cur_x + pw * 0.5, cy)
                cur_x += pw + gap_x
            cur_top -= rh + gap_y
        return (used_w, used_h, centers, uw - used_w, uh - used_h)

    def _eval_two_cols_in_rect(
        left_idxs: list[int],
        right_idxs: list[int],
        rx0: float,
        ry0: float,
        rx1: float,
        ry1: float,
    ) -> tuple[float, float, list[tuple[float, float]], float, float] | None:
        uw = rx1 - rx0
        uh = ry1 - ry0
        if uw <= 15.0 or uh <= 15.0:
            return None
        lw = max(sizes[i][0] for i in left_idxs)
        lh = sum(sizes[i][1] for i in left_idxs) + gap_y * max(0, len(left_idxs) - 1)
        rw = max(sizes[i][0] for i in right_idxs)
        rh = sum(sizes[i][1] for i in right_idxs) + gap_y * max(0, len(right_idxs) - 1)
        used_w = lw + gap_x + rw
        used_h = max(lh, rh)
        if used_w > uw + 1e-6 or used_h > uh + 1e-6:
            return None
        centers: list[tuple[float, float]] = [(0.0, 0.0)] * n
        start_x = rx0 + (uw - used_w) * 0.5
        for col_x, col_w, col_h, idxs in (
            (start_x, lw, lh, left_idxs),
            (start_x + lw + gap_x, rw, rh, right_idxs),
        ):
            cur_top = ry0 + (uh + col_h) * 0.5
            for i in idxs:
                _pw, ph = sizes[i]
                centers[i] = (col_x + col_w * 0.5, cur_top - ph * 0.5)
                cur_top -= ph + gap_y
        return (used_w, used_h, centers, uw - used_w, uh - used_h)

    # Build candidate row partitions tailored to 1..7 views
    vnames_l = [str(v).lower() for v in (view_names or ())]
    last_is_section = bool(vnames_l and len(vnames_l) == n and vnames_l[-1] == "section")

    row_partitions: list[tuple[str, float, list[list[int]]]] = []
    if n <= 4:
        row_partitions.append(("SINGLE_ROW", 4.0 if n <= 2 else (1.5 if n == 3 else 0.5), [list(range(n))]))
    if n == 2:
        row_partitions.append(("SINGLE_COL", 0.0, [[0], [1]]))
    elif n == 3:
        row_partitions.append(("TWO_ROW_2_1", 3.5 if last_is_section else 3.0, [[0, 1], [2]]))
        row_partitions.append(("TWO_ROW_1_2", 1.5, [[0], [1, 2]]))
    elif n == 4:
        # 3+1 places FRONT+RIGHT+BACK on top and wide SECTION A-A cleanly below!
        row_partitions.append(("TWO_ROW_3_1", 5.5 if last_is_section else 2.5, [[0, 1, 2], [3]]))
        row_partitions.append(("GRID_2X2", 3.2, [[0, 1], [2, 3]]))
    elif n == 5:
        row_partitions.append(("TWO_ROW_3_2", 3.5, [[0, 1, 2], [3, 4]]))
        row_partitions.append(("TWO_ROW_2_3", 2.0, [[0, 1], [2, 3, 4]]))
    elif n == 6:
        row_partitions.append(("GRID_2X3", 4.0, [[0, 1, 2], [3, 4, 5]]))
        row_partitions.append(("TWO_ROW_4_2", 3.6 if last_is_section else 2.8, [[0, 1, 2, 3], [4, 5]]))
        row_partitions.append(("GRID_3X2", 1.5, [[0, 1], [2, 3], [4, 5]]))
    else:
        split_top = (n + 1) // 2
        row_partitions.append(("TWO_ROW_TOP_HEAVY", 3.5, [list(range(0, split_top)), list(range(split_top, n))]))
        split_bot = n // 2
        if split_bot != split_top:
            row_partitions.append(("TWO_ROW_BOT_HEAVY", 2.2, [list(range(0, split_bot)), list(range(split_bot, n))]))
        c1 = (n + 2) // 3
        c2 = (n - c1 + 1) // 2
        row_partitions.append(("THREE_ROW_GRID", 2.0, [list(range(0, c1)), list(range(c1, c1 + c2)), list(range(c1 + c2, n))]))

    # Build clean candidate bounding rectangles respecting top-left NOTES and top-right REVISIONS
    rev_y_clear = 264.0
    rects: list[tuple[str, float, float, float, float, float, float | None, float | None]] = [
        ("", 0.0, zone_x0, zone_y0, zone_x1, zone_y1, None, None),
        ("_BELOW_REV", -0.2, zone_x0, zone_y0, zone_x1, min(zone_y1, rev_y_clear), None, None),
    ]
    if notes_box is not None:
        nx0, ny0, nx1, ny1 = notes_box
        # Top-left notes box: views can sit cleanly below notes OR right of notes (full or row-0 only)
        if ny0 > zone_y0 + 30.0:
            rects.append(("_BELOW_NOTES", -0.4, zone_x0, zone_y0, zone_x1, min(zone_y1, ny0 - 3.5, rev_y_clear), None, None))
            rects.append(("_BELOW_NOTES_FULLW", -0.3, zone_x0, zone_y0, zone_x1, min(zone_y1, ny0 - 3.5), None, None))
        if nx1 < zone_x1 - 60.0:
            rects.append(("_RIGHT_OF_NOTES", -0.5, max(zone_x0, nx1 + 4.0), zone_y0, zone_x1, min(zone_y1, rev_y_clear), None, None))
            rects.append(("_ROW0_RIGHT_NOTES", -0.1, zone_x0, zone_y0, zone_x1, min(zone_y1, rev_y_clear), max(zone_x0, nx1 + 4.0), None))
        if ny1 < zone_y1 - 30.0 and ny0 < zone_y0 + 80.0:
            # Backwards compatibility if a caller passes a bottom-left notes_box
            rects.append(("_ABOVE_NOTES", -0.3, zone_x0, max(zone_y0, ny1 + 5.0), zone_x1, min(zone_y1, rev_y_clear), None, None))

    best: tuple[float, str, list[tuple[float, float]]] | None = None
    for pname, pbonus, rows in row_partitions:
        for rsuf, rbonus, rx0, ry0, rx1, ry1, r0x0, r0x1 in rects:
            res = _eval_rows_in_rect(rows, rx0, ry0, rx1, ry1, row0_x0_override=r0x0, row0_x1_override=r0x1)
            if res is None:
                continue
            _uw, _uh, centers, mx, my = res
            if _hits_any_avoid(centers):
                continue
            score = min(mx, my) + 0.14 * (mx + my) + pbonus + rbonus
            if best is None or score > best[0]:
                best = (score, f"{pname}{rsuf}", centers)

    if n == 3:
        for cname, left_i, right_i in (("TWO_COL_RIGHT_STACK", [0], [1, 2]), ("TWO_COL_LEFT_STACK", [0, 1], [2])):
            for rsuf, rbonus, rx0, ry0, rx1, ry1, _r0x0, _r0x1 in rects[:4]:
                res = _eval_two_cols_in_rect(left_i, right_i, rx0, ry0, rx1, ry1)
                if res is None:
                    continue
                _uw, _uh, centers, mx, my = res
                if _hits_any_avoid(centers):
                    continue
                score = min(mx, my) + 0.14 * (mx + my) + 2.0 + rbonus
                if best is None or score > best[0]:
                    best = (score, f"{cname}{rsuf}", centers)

    if best is None:
        return None
    return (best[1], best[2])


def _pick_standard_scale(
    view_boxes: list[tuple[float, float]],
    *,
    usable_w: float = 394.0,
    usable_h: float = 212.0,
    gap_mm: float = 10.0,
    view_names: Sequence[str] | None = None,
) -> float:
    """Select the largest standard engineering scale that fits all views via smart multi-layout packing."""
    chosen = STANDARD_SCALES[0]
    for s in STANDARD_SCALES:
        scaled = [(w * s, h * s) for w, h in view_boxes]
        packed = _layout_viewports_smart(
            scaled,
            zone_x0=13.0,
            zone_y0=52.0,
            zone_x1=13.0 + usable_w,
            zone_y1=52.0 + usable_h,
            gap_x=gap_mm,
            gap_y=13.0,
            view_names=view_names,
        )
        if packed is not None:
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


def _needs_3_decimals(val: float) -> bool:
    """True only when the 3rd decimal digit is non-zero (e.g. 0.005, 0.025, -0.006 -> True; 0.10, 0.05 -> False)."""
    return abs(round(float(val), 3) - round(float(val), 2)) > 1e-4


def _format_adaptive_tol_value(val: float, dec: int) -> str:
    """Format a tolerance deviation cleanly: 0 -> '0', otherwise adaptive 2 or 3 decimal places."""
    if abs(float(val)) < 1e-9:
        return "0"
    return f"{float(val):+.{dec}f}"


def _apply_native_tolerance(
    prefix: str,
    upper_dev: float | None,
    lower_dev: float | None,
    override: dict[str, Any],
    inv_s: float,
    *,
    is_circular_diameter: bool = False,
    is_reference: bool = False,
) -> str:
    """Build native CAD <> dimension text + exact tolerance signs with adaptive 2-decimal precision."""
    if is_circular_diameter:
        clean_prefix = prefix.replace("%%c", "").replace("%%C", "").replace("Ø", "").strip()
        base_text = f"{clean_prefix} <>" if clean_prefix else "<>"
    else:
        base_text = f"{prefix}<>"

    if is_reference:
        override["dimtol"] = 0
        return f"({base_text})"

    if upper_dev is None or lower_dev is None:
        return base_text

    up = float(upper_dev)
    lo = float(lower_dev)
    if lo > up:
        up, lo = lo, up

    dec = 3 if (_needs_3_decimals(up) or _needs_3_decimals(lo)) else 2

    # Same-sign deviations (e.g. -0.006 / -0.009 or +0.05 / +0.02):
    # Use unambiguous native <> + explicit signed limits so SVG/PDF and AutoCAD both display exact signs!
    if (up < -1e-9 and lo < -1e-9) or (up > 1e-9 and lo > 1e-9):
        up_s = _format_adaptive_tol_value(up, dec)
        lo_s = _format_adaptive_tol_value(lo, dec)
        override["dimtol"] = 0
        override["dimgap"] = 1.2 * inv_s
        return f"{base_text} ({up_s}/{lo_s})"

    # Unilateral zero-bound tolerances (e.g. +0.15/0, 0/-0.20, +0.05/0): suppress trailing zeros on the 0 bound!
    has_zero_bound = (abs(up) < 1e-9) != (abs(lo) < 1e-9)
    override.update({
        "dimtol": 1,
        "dimtp": abs(up),
        "dimtm": abs(lo),
        "dimtdec": dec,
        "dimtzin": 8 if has_zero_bound else 0,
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
    is_reference: bool = False,
    occupied_dim_segments: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    silhouette_pts: Sequence[tuple[float, float]] | None = None,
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
    cad_text = _apply_native_tolerance(
        prefix, upper_dev, lower_dev, base_override, inv_s,
        is_circular_diameter=False, is_reference=is_reference,
    )

    # Estimated text half-width:
    # - Vertical dims rotate text along the dim line (calibrated compactly so wide spans like 17.75/23.10 center cleanly)
    # - Horizontal dims keep generous tolerance clearance so narrow stacked tolerances (e.g. 0.80 (+0.010/-0.040))
    #   shift completely past outer extension lines without straddling adjacent rails!
    has_long_tol = ("(" in cad_text and "/" in cad_text)
    ux, uy = dx / span, dy / span
    is_vertical_dim = abs(dy) > abs(dx) * 1.25
    if is_vertical_dim:
        est_half_w = txt_h * (4.8 if has_long_tol else (3.0 if upper_dev is not None else 1.75))
        is_narrow = span < max(txt_h * 3.0, est_half_w * 1.75)
    else:
        est_half_w = txt_h * (6.8 if has_long_tol else (5.0 if upper_dev is not None else 2.6))
        is_narrow = span < max(txt_h * 3.6, est_half_w * 2.1)
    from .quality_audit import _segments_intersect_box

    # Shift narrow horizontal spans rightward first:
    # - Near left end (x0): clears shared x0 datum extension line and left-side diameters
    # - Near right end (x1): shifts outward past x1, clearing inner nested spans (e.g. 3.10)!
    prefer_shift = 1.0

    # Try progressive exterior rails + lateral offsets on preferred side first; if blocked by cross-cut
    # (e.g. an outer span's extension line would slice through an inner dim text), automatically flip to the
    # opposite side (TOP<->BOTTOM, RIGHT<->LEFT) instead of exploding 12+ rails into outer space!
    opp_side_map = {"TOP": "BOTTOM", "BOTTOM": "TOP", "LEFT": "RIGHT", "RIGHT": "LEFT"}
    side_candidates = [side_u] if parallel else [side_u, opp_side_map.get(side_u, "BOTTOM")]
    is_axis_aligned = (abs(dy) < 1e-3) or (abs(dx) < 1e-3)
    dim_angle = 90.0 if abs(dx) < 1e-3 else 0.0
    dim_entity = None
    best_fallback: tuple[float, str, float, float, float, float, dict[str, Any], tuple[float, float], tuple[float, float], tuple[float, float]] | None = None

    for s_idx, cur_side in enumerate(side_candidates):
        cur_nx, cur_ny = -dy / span, dx / span
        c_vec = {"TOP": (0.0, 1.0), "BOTTOM": (0.0, -1.0), "LEFT": (-1.0, 0.0), "RIGHT": (1.0, 0.0)}.get(cur_side, (0.0, 1.0))
        c_dot = cur_nx * c_vec[0] + cur_ny * c_vec[1]
        if parallel:
            cur_nx, cur_ny = nx, ny
        elif c_dot < 0:
            cur_nx, cur_ny = -cur_nx, -cur_ny
        cur_max_proj = max((c[0] - p1[0]) * cur_nx + (c[1] - p1[1]) * cur_ny for c in corners)
        cur_rail_base = rail_index if s_idx == 0 else 0
        if silhouette_pts and is_axis_aligned:
            p1_use, p2_use = _snap_linear_pair_to_silhouette(p1, p2, cur_side, silhouette_pts, part_bbox)
        else:
            p1_use, p2_use = p1, p2

        for bump in range(14):
            rail_bump = bump // 2
            lateral_step = 0.0 if bump < 2 else (prefer_shift if bump % 2 == 0 else -prefer_shift) * ((bump // 2) * (est_half_w * 0.72))
            if not is_axis_aligned:
                # Keep oblique/non-orthogonal linear dims strictly OUTSIDE part_bbox on a compact exterior rail!
                dist = max(cur_max_proj, 0.0) + (6.0 + min(rail_bump, 3) * 2.2) * inv_s
            else:
                dist = max(cur_max_proj, 0.0) + base_margin + (cur_rail_base + rail_bump) * rail_step
            raw_nx, raw_ny = -dy / span, dx / span
            sign = 1.0 if (raw_nx * cur_nx + raw_ny * cur_ny) >= 0 else -1.0
            ov_use = dict(base_override)
            if is_vertical_dim:
                ov_use["dimtih"] = 0
                ov_use["dimtoh"] = 0
            dim_line_mid = (0.5 * (p1[0] + p2[0]) + cur_nx * dist, 0.5 * (p1[1] + p2[1]) + cur_ny * dist)
            if silhouette_pts and is_axis_aligned:
                dim = msp.add_linear_dim(
                    base=dim_line_mid,
                    p1=p1_use,
                    p2=p2_use,
                    angle=dim_angle,
                    text=cad_text,
                    dimstyle="EZDXF",
                    override=ov_use,
                    dxfattribs={"layer": "DIM"},
                )
            else:
                dim = msp.add_aligned_dim(
                    p1=p1,
                    p2=p2,
                    distance=sign * dist,
                    text=cad_text,
                    dimstyle="EZDXF",
                    override=ov_use,
                    dxfattribs={"layer": "DIM"},
                )
            above_shift = txt_h * (1.65 if upper_dev is not None else 1.35)
            deep_inside_tall_view = False
            if parallel:
                if cur_side == "RIGHT":
                    tx = x1 + est_half_w + 3.8 * inv_s + rail_bump * 3.0 * inv_s
                    ty = dim_line_mid[1] + above_shift + lateral_step * 0.35
                elif cur_side == "LEFT":
                    tx = x0 - est_half_w - 3.8 * inv_s - rail_bump * 3.0 * inv_s
                    ty = dim_line_mid[1] + above_shift + lateral_step * 0.35
                elif cur_side == "TOP":
                    tx = dim_line_mid[0] + above_shift + lateral_step * 0.35
                    ty = y1 + txt_h * 2.4 + 3.8 * inv_s + rail_bump * 3.0 * inv_s
                else:
                    tx = dim_line_mid[0] + above_shift + lateral_step * 0.35
                    ty = y0 - txt_h * 2.4 - 3.8 * inv_s - rail_bump * 3.0 * inv_s
                dim.set_location((tx, ty), leader=False, relative=False)
            elif is_vertical_dim:
                has_stacked_tol = (upper_dev is not None and lower_dev is not None and abs(upper_dev + lower_dev) > 1e-6)
                tx = dim_line_mid[0] + cur_nx * (txt_h * (1.75 if has_stacked_tol else 1.15))
                deep_inside_tall_view = (
                    is_narrow
                    and cur_rail_base == 0
                    and (y1 - p2[1]) > max(est_half_w * 2.2, 12.0 * inv_s)
                    and (p1[1] - y0) > max(est_half_w * 2.2, 12.0 * inv_s)
                )
                if (not is_narrow) and bump == 0:
                    ty = dim_line_mid[1]
                elif deep_inside_tall_view and bump == 0:
                    ty = p2[1] + est_half_w + 1.4 * inv_s
                elif deep_inside_tall_view and bump == 1:
                    ty = p1[1] - est_half_w - 1.4 * inv_s
                else:
                    up_dir = 1.0 if (bump % 2 == 0) else -1.0
                    tol_pad = txt_h * 1.5 if upper_dev is not None else 0.0
                    if up_dir > 0:
                        ty = max(p2[1], y1) + est_half_w + tol_pad + 2.2 * inv_s + (bump // 4) * (2.2 * inv_s)
                    else:
                        ty = min(p1[1], y0) - est_half_w - tol_pad - 2.2 * inv_s - (bump // 4) * (2.2 * inv_s)
                dim.set_location((tx, ty), leader=False, relative=False)
            elif is_narrow:
                shift_sign = prefer_shift if (bump % 2 == 0) else -prefer_shift
                extra_out = (est_half_w + 2.6 * inv_s) + (bump // 4) * (2.2 * inv_s)
                is_thin_edge_view = (abs(uy) < 0.25) and ((x1 - x0) <= 32.0 * inv_s)
                if (not is_thin_edge_view) or abs(uy) >= 0.25:
                    base_pt = p2 if shift_sign > 0 else p1
                    tx = base_pt[0] + cur_nx * (dist + above_shift) + ux * (shift_sign * extra_out)
                    ty = base_pt[1] + cur_ny * (dist + above_shift) + uy * (shift_sign * extra_out)
                else:
                    edge_x = max(p2[0], x1) if shift_sign > 0 else min(p1[0], x0)
                    tx = edge_x + shift_sign * extra_out
                    ty = dim_line_mid[1] + cur_ny * above_shift
                dim.set_location((tx, ty), leader=False, relative=False)
            else:
                tx = dim_line_mid[0] + cur_nx * above_shift + ux * lateral_step
                ty = dim_line_mid[1] + cur_ny * above_shift + uy * lateral_step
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
            col_cnt = sum(1 for ob in occupied_text_boxes if _boxes_overlap(tbox, ob, pad=pad))
            cx, cy = 0.5 * (tbox[0] + tbox[2]), 0.5 * (tbox[1] + tbox[3])
            inside_part = (x0 - 0.1 * inv_s < cx < x1 + 0.1 * inv_s) and (y0 - 0.1 * inv_s < cy < y1 + 0.1 * inv_s)
            virt_lines = [
                ((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)))
                for e in virt
                if e.dxftype() == "LINE"
            ]
            self_cut_cnt = sum(1 for s, en in virt_lines if _segments_intersect_box(s, en, tbox))
            cross_cut_cnt = sum(
                1 for s, en in virt_lines for ob in occupied_text_boxes if _segments_intersect_box(s, en, ob)
            )
            old_cut_cnt = sum(
                1 for s, en in (occupied_dim_segments or ()) if _segments_intersect_box(s, en, tbox)
            )
            if col_cnt == 0 and not inside_part and self_cut_cnt == 0 and cross_cut_cnt == 0 and old_cut_cnt == 0:
                occupied_text_boxes.append(tbox)
                if is_vertical_dim and deep_inside_tall_view and bump in (0, 1):
                    if bump == 0 and tbox[3] > p2[1] + 0.5 * inv_s:
                        msp.add_line((dim_line_mid[0], p2[1]), (dim_line_mid[0], tbox[3]), dxfattribs={"layer": "DIM"})
                    elif bump == 1 and tbox[1] < p1[1] - 0.5 * inv_s:
                        msp.add_line((dim_line_mid[0], p1[1]), (dim_line_mid[0], tbox[1]), dxfattribs={"layer": "DIM"})
                dim_entity = dim.dimension
                break
            # Track cleanest compact fallback (NEVER explode +12 rails!)
            if rail_bump <= 3:
                pen = (
                    (1000.0 if inside_part else 0.0)
                    + col_cnt * 120.0
                    + self_cut_cnt * 80.0
                    + (cross_cut_cnt + old_cut_cnt) * 40.0
                    + s_idx * 4.0
                    + rail_bump * 2.0
                )
                if best_fallback is None or pen < best_fallback[0]:
                    best_fallback = (pen, cur_side, sign * dist, tx, ty, 0.0, ov_use, dim_line_mid, p1_use, p2_use)
            msp.delete_entity(dim.dimension)
        if dim_entity is not None:
            break

    if dim_entity is None:
        if best_fallback is not None:
            _, _fs, f_signed_dist, f_tx, f_ty, _, f_ov, f_mid, f_p1, f_p2 = best_fallback
            if silhouette_pts and is_axis_aligned:
                dim = msp.add_linear_dim(
                    base=f_mid, p1=f_p1, p2=f_p2, angle=dim_angle, text=cad_text,
                    dimstyle="EZDXF", override=dict(f_ov), dxfattribs={"layer": "DIM"},
                )
            else:
                dim = msp.add_aligned_dim(
                    p1=p1, p2=p2, distance=f_signed_dist, text=cad_text,
                    dimstyle="EZDXF", override=dict(f_ov), dxfattribs={"layer": "DIM"},
                )
            dim.set_location((f_tx, f_ty), leader=False, relative=False)
        else:
            dist = max(max_part_proj, 0.0) + base_margin + min(rail_index + 3, 6) * rail_step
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


def _angle_in_wedge(ang_deg: float, a0_deg: float, a1_deg: float, pad_deg: float = 10.0) -> bool:
    """True if ``ang_deg`` falls inside the angular sector [a0_deg - pad, a1_deg + pad] (mod 360)."""
    a = ang_deg % 360.0
    s0 = a0_deg % 360.0
    sweep = (a1_deg - a0_deg) % 360.0
    if sweep > 180.0:
        # Handle reverse-ordered sector
        s0 = a1_deg % 360.0
        sweep = 360.0 - sweep
    rel = (a - (s0 - pad_deg)) % 360.0
    return rel <= (sweep + 2.0 * pad_deg)


def _parse_cpk_symbol(raw_symbol: str | None, *, is_critical_cpk: bool = False) -> tuple[str, str] | None:
    """Parse CPK/FAI symbol string into ``('HEX'|'CIRCLE', inner_text)``.

    Examples:
      '<A>' -> ('HEX', 'A'), '<01>' -> ('HEX', '01')
      '(B)' -> ('CIRCLE', 'B'), '(02)' -> ('CIRCLE', '02')
    """
    s = str(raw_symbol or "").strip()
    if not s:
        return None
    m_hex = re.fullmatch(r"<\s*([A-Za-z0-9]{1,3})\s*>", s)
    if m_hex:
        return ("HEX", m_hex.group(1).upper())
    m_cir = re.fullmatch(r"[(\（]\s*([A-Za-z0-9]{1,3})\s*[)\）]", s)
    if m_cir:
        return ("CIRCLE", m_cir.group(1).upper())
    if is_critical_cpk and re.fullmatch(r"[A-Za-z0-9]{1,3}", s):
        return ("HEX", s.upper())
    return None


def _draw_cpk_symbol_badge(
    msp: Any,
    text_box: tuple[float, float, float, float] | None,
    cpk_symbol: str | None,
    *,
    is_critical_cpk: bool = False,
    paper_scale: float,
    occupied_text_boxes: list[tuple[float, float, float, float]],
    occupied_dim_segments: Sequence[tuple[tuple[float, float], tuple[float, float]]] = (),
) -> list[Any]:
    """Draw a crisp vector CPK hexagon (<A>/<01>) or FAI circle ((B)/(02)) adjacent to a dimension text."""
    parsed = _parse_cpk_symbol(cpk_symbol, is_critical_cpk=is_critical_cpk)
    if parsed is None or text_box is None:
        return []
    kind, inner = parsed
    inv_s = 1.0 / max(paper_scale, 0.05)
    r = (2.35 if len(inner) <= 1 else 2.85) * inv_s
    x0, y0, x1, y1 = text_box
    cx_t = 0.5 * (x0 + x1)
    cy_t = 0.5 * (y0 + y1)
    gap = 2.2 * inv_s

    from .quality_audit import _segments_intersect_box

    candidates = [
        (x1 + r + gap, cy_t),
        (x0 - r - gap, cy_t),
        (cx_t, y1 + r + gap),
        (cx_t, y0 - r - gap),
        (x1 + r + gap, y1 + r * 0.6),
        (x0 - r - gap, y1 + r * 0.6),
    ]
    chosen_center = candidates[0]
    chosen_box = (chosen_center[0] - r, chosen_center[1] - r, chosen_center[0] + r, chosen_center[1] + r)
    best_pen = 1e9
    for idx_c, (bcx, bcy) in enumerate(candidates):
        bbox_c = (bcx - r, bcy - r, bcx + r, bcy + r)
        # Skip self box (last appended box may be this dimension's own text box)
        ov_cnt = sum(1 for ob in occupied_text_boxes if _boxes_overlap(bbox_c, ob, pad=0.35 * inv_s))
        seg_cnt = sum(1 for s0, s1 in occupied_dim_segments if _segments_intersect_box(s0, s1, bbox_c))
        pen = ov_cnt * 100.0 + seg_cnt * 30.0 + idx_c * 1.5
        if pen < best_pen:
            best_pen = pen
            chosen_center = (bcx, bcy)
            chosen_box = bbox_c
        if ov_cnt == 0 and seg_cnt == 0:
            break

    bcx, bcy = chosen_center
    created: list[Any] = []
    if kind == "HEX":
        hex_pts = [
            (bcx + r * math.cos(math.radians(a)), bcy + r * math.sin(math.radians(a)))
            for a in (0.0, 60.0, 120.0, 180.0, 240.0, 300.0)
        ]
        created.append(msp.add_lwpolyline(hex_pts, close=True, dxfattribs={"layer": "CPK_SYMBOL"}))
    else:
        created.append(msp.add_circle((bcx, bcy), radius=r, dxfattribs={"layer": "CPK_SYMBOL"}))

    th = (1.95 if len(inner) <= 1 else 1.65) * inv_s
    tw_est = len(inner) * th * 0.62
    created.append(
        msp.add_text(
            inner,
            dxfattribs={
                "insert": (bcx - 0.5 * tw_est, bcy - 0.45 * th),
                "height": th,
                "layer": "CPK_SYMBOL",
            },
        )
    )
    occupied_text_boxes.append(chosen_box)
    return created


def _draw_approved_process_callouts(
    msp: Any,
    callouts: Sequence[dict[str, Any]],
    view_order: Sequence[str],
    view_part_bboxes: dict[str, tuple[float, float, float, float]],
    view_occupied_boxes: dict[str, list[tuple[float, float, float, float]]],
    view_occupied_segs: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]],
    view_entity_lists: dict[str, list[Any]],
    *,
    paper_scale: float,
    cjk_style: str = "Standard",
    max_callouts: int = 4,
) -> int:
    """Render approved local process callouts cleanly anchored to each matching view's outer margin."""
    if not callouts or not view_order:
        return 0
    inv_s = 1.0 / max(paper_scale, 0.05)
    from .quality_audit import _segments_intersect_box

    drawn = 0
    seen_texts: set[str] = set()
    quad_cycle = (("R", "T"), ("L", "T"), ("R", "B"), ("L", "B"))
    for raw_c in callouts:
        if drawn >= max_callouts:
            break
        if isinstance(raw_c, str):
            raw_txt = raw_c
            v_req = view_order[0]
        elif isinstance(raw_c, dict):
            raw_txt = str(raw_c.get("text") or "")
            v_req = str(raw_c.get("view_type") or view_order[0]).strip().lower()
        else:
            continue
        txt = decode_autocad_mif(raw_txt).replace("\u2205", "Ø").replace("\u2300", "Ø")
        txt = " ".join("".join(ch for ch in txt if ord(ch) >= 32).split()).strip()
        txt = _truncate_cjk_line(txt, max_cols=40.0)
        if not txt or txt in seen_texts:
            continue
        seen_texts.add(txt)

        target_v = v_req if v_req in view_part_bboxes else view_order[0]
        pbox = view_part_bboxes[target_v]
        occ_boxes = view_occupied_boxes.setdefault(target_v, [])
        occ_segs = view_occupied_segs.setdefault(target_v, [])

        txt_h = 2.15 * inv_s
        txt_w = max(12.0, _display_cols_estimate(txt) * 1.38) * inv_s
        has_cjk = any(ord(ch) > 126 for ch in txt)
        use_style = cjk_style if has_cjk else "Standard"

        # Anchor cleanly onto an outer silhouette corner of the target view's body
        qx0, qy0 = quad_cycle[drawn % len(quad_cycle)]
        best_choice: tuple[float, tuple[float, float], tuple[float, float], tuple[float, float], float, tuple[float, float, float, float]] | None = None
        for q_idx in range(4):
            cqx, cqy = quad_cycle[(drawn + q_idx) % 4]
            hit_x = pbox[2] - 0.12 * (pbox[2] - pbox[0]) if cqx == "R" else pbox[0] + 0.12 * (pbox[2] - pbox[0])
            hit_y = pbox[3] - 0.12 * (pbox[3] - pbox[1]) if cqy == "T" else pbox[1] + 0.12 * (pbox[3] - pbox[1])
            p_hit = (hit_x, hit_y)
            c_land = (txt_w + 2.0 * inv_s) if cqx == "R" else -(txt_w + 2.0 * inv_s)
            for ring in range(5):
                ox_off = (9.5 + ring * 5.2) * inv_s
                oy_off = (8.5 + ring * 5.2) * inv_s
                ex = (pbox[2] + ox_off) if cqx == "R" else (pbox[0] - ox_off)
                ey = (pbox[3] + oy_off) if cqy == "T" else (pbox[1] - oy_off)
                tx = (ex + 1.0 * inv_s) if cqx == "R" else (ex + c_land + 1.0 * inv_s)
                cbox = (tx, ey + 0.4 * inv_s, tx + txt_w, ey + 0.9 * inv_s + txt_h)
                ep = (ex, ey)
                lp = (ex + c_land, ey)
                ov_b = sum(1 for ob in occ_boxes if _boxes_overlap(cbox, ob, pad=1.2 * inv_s))
                cut_l = sum(1 for ob in occ_boxes if _segments_intersect_box(p_hit, ep, ob) or _segments_intersect_box(ep, lp, ob))
                hit_s = sum(1 for s0, s1 in occ_segs if _segments_intersect_box(s0, s1, cbox))
                pen = ov_b * 100.0 + hit_s * 40.0 + cut_l * 20.0 + q_idx * 4.0 + ring * 2.0
                if best_choice is None or pen < best_choice[0]:
                    best_choice = (pen, p_hit, ep, (tx, ey + 0.8 * inv_s), c_land, cbox)
                if ov_b == 0 and hit_s == 0 and cut_l == 0:
                    break
            if best_choice is not None and best_choice[0] < 16.0:
                break

        if best_choice is None:
            continue
        _pen, p_hit, ep, t_ins, c_land, cbox = best_choice
        lp = (ep[0] + c_land, ep[1])
        before = len(msp)
        msp.add_circle(p_hit, radius=0.45 * inv_s, dxfattribs={"layer": "CALLOUT"})
        msp.add_line(p_hit, ep, dxfattribs={"layer": "CALLOUT"})
        msp.add_line(ep, lp, dxfattribs={"layer": "CALLOUT"})
        msp.add_text(
            txt,
            dxfattribs={"insert": t_ins, "height": txt_h, "layer": "CALLOUT", "style": use_style},
        )
        new_ents = list(msp)[before:]
        view_entity_lists.setdefault(target_v, []).extend(new_ents)
        occ_boxes.append(cbox)
        occ_segs.append((p_hit, ep))
        occ_segs.append((ep, lp))
        drawn += 1
    return drawn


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
    is_reference: bool = False,
    occupied_dim_segments: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    angular_wedges: Sequence[tuple[tuple[float, float], float, float]] = (),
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
    cad_text = _apply_native_tolerance(
        prefix, upper_dev, lower_dev, override, inv_s,
        is_circular_diameter=True, is_reference=is_reference,
    )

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
    dim_segs = occupied_dim_segments or []
    wedges = list(angular_wedges or ())
    for step_idx in range(24):
        ang = angle_deg + step_idx * 15.0
        # Exclude radial leader directions that would cut across any drawn angular-arc wedge sector!
        if wedges and any(
            math.hypot(wc[0] - center[0], wc[1] - center[1]) <= max(radius * 0.5, 12.0)
            and _angle_in_wedge(ang, wa0, wa1, pad_deg=11.0)
            for wc, wa0, wa1 in wedges
        ):
            continue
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
        out_r = outer_env_r + (7.8 + (step_idx // 3) * 3.4) * inv_s
        elbow_x = center[0] + out_r * cos_a
        elbow_y = center[1] + out_r * sin_a
        land_dir = 1.0 if cos_a >= 0 else -1.0
        # Widen landing offset for long dual-signed limits so Ø symbol never clips
        is_long_diam = "(" in cad_text and "/" in cad_text
        land_len = (18.5 if is_long_diam else 11.5) * inv_s
        tx = elbow_x + land_dir * (land_len * 0.52)
        ty = elbow_y + txt_h * (1.25 if upper_dev is not None else 0.9)
        dim.set_location((tx, ty), leader=False, relative=False)
        dim.render()
        t_ents = [e for e in dim.dimension.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")]
        ext = bbox.extents(t_ents)
        if ext.has_data:
            raw_x0, raw_y0, raw_x1, raw_y1 = float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y)
            # Guard against ezdxf glyph metric underestimating wide prefixes/dual-limits (e.g. 'Ø4.00 (+0.040/+0.030)' kissing '5x Ø2.20')
            vis_plain = re.sub(r"\\[A-Za-z0-9;]+|\{\\H[^;]*;|[{}]|%%[cC]", "", cad_text.replace("<>", f"{2.0 * radius:.2f}"))
            est_w = max(raw_x1 - raw_x0, len(vis_plain) * 0.72 * txt_h)
            mid_x = 0.5 * (raw_x0 + raw_x1)
            tbox = (min(raw_x0, mid_x - 0.52 * est_w), raw_y0, max(raw_x1, mid_x + 0.52 * est_w), raw_y1)
            from .quality_audit import _segments_intersect_box
            elbow_pt = (elbow_x, elbow_y)
            land_pt = (elbow_x + land_dir * land_len, elbow_y)
            leader_cuts = any(
                _segments_intersect_box(center, elbow_pt, ob)
                or _segments_intersect_box(mpoint, elbow_pt, ob)
                or _segments_intersect_box(elbow_pt, land_pt, ob)
                for ob in occupied_text_boxes
            )
            # Also ensure existing linear extension lines NEVER pass through this new diameter text box!
            tbox_hit_by_existing_line = any(
                _segments_intersect_box(s0, s1, tbox)
                for s0, s1 in dim_segs
            )
            if (
                not any(_boxes_overlap(tbox, ob, pad=1.6 * inv_s) for ob in occupied_text_boxes)
                and not leader_cuts
                and not tbox_hit_by_existing_line
            ):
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
        is_long_diam = "(" in cad_text and "/" in cad_text
        land_len = (18.5 if is_long_diam else 11.5) * inv_s
        msp.add_line(chosen_rim, chosen_elbow, dxfattribs={"layer": "DIM"})
        msp.add_line(chosen_elbow, (chosen_elbow[0] + chosen_cos * land_len, chosen_elbow[1]), dxfattribs={"layer": "DIM"})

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
    is_reference: bool = False,
    pattern_count: int = 1,
    part_bbox: tuple[float, float, float, float] | None = None,
    occupied_dim_segments: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    r_anchor: float | None = None,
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
        "dimexo": 0.4 * inv_s,
        "dimexe": 1.4 * inv_s,
        "dimtmove": 2,
        "dimtad": 1,
        "dimtih": 1,
        "dimtoh": 1,
        "dimclrd": 5,
        "dimclre": 5,
        "dimclrt": 7,
    }
    base_txt = f"{pattern_count}-<>" if pattern_count >= 2 else "<>"
    ang_txt = f"({base_txt})" if is_reference else base_txt
    from .quality_audit import _segments_intersect_box
    dim_segs = occupied_dim_segments or []
    span_deg = abs((angle_end_deg - angle_start_deg) % 360.0)
    if span_deg > 180.0:
        span_deg = 360.0 - span_deg
    is_narrow_angle = span_deg < 16.0
    # Step arc radius outward (and for narrow angles like 10°, also try clean outside-ray text placement)
    # until ZERO text collision, ZERO part overlap, ZERO self-cut, ZERO cross-cut, and ZERO old-line-cut.
    chosen_dim = None
    for step_r in range(20):
        r_arc = radius + (2.0 + (step_r // 2 if is_narrow_angle else step_r) * 4.8) * inv_s
        if r_anchor is not None and 0.5 < r_anchor < r_arc - 2.0 * inv_s:
            use_r = r_anchor
            use_dist = r_arc - r_anchor
        else:
            use_r = r_arc
            use_dist = 3.8 * inv_s
        dim = msp.add_angular_dim_cra(
            center=center,
            radius=use_r,
            start_angle=angle_start_deg,
            end_angle=angle_end_deg,
            distance=use_dist,
            text=ang_txt,
            dimstyle="EZDXF",
            override=dict(override),
            dxfattribs={"layer": "DIM"},
        )
        # For narrow angles (e.g. 10°), place text cleanly OUTSIDE the start ray with generous angular clearance
        # so it clears adjacent angular wall rays on step 0 without ever jumping inside!
        if is_narrow_angle:
            side_sign = -1.0 if (step_r % 2 == 0) else 1.0
            a_ref = angle_start_deg if side_sign < 0 else angle_end_deg
            ang_off = math.degrees((txt_h * 3.1 + 3.2 * inv_s) / max(r_arc, 10.0))
            a_txt = math.radians(a_ref + side_sign * ang_off)
            tx = center[0] + (r_arc + 1.2 * inv_s) * math.cos(a_txt)
            ty = center[1] + (r_arc + 1.2 * inv_s) * math.sin(a_txt)
            dim.set_location((tx, ty), leader=False, relative=False)
        dim.render()
        virt = list(dim.dimension.virtual_entities())
        t_ents = [e for e in virt if e.dxftype() in ("TEXT", "MTEXT")]
        ext = bbox.extents(t_ents)
        if ext.has_data:
            tbox = (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
            collides = any(_boxes_overlap(tbox, ob, pad=0.9 * inv_s) for ob in occupied_text_boxes)
            inside_part = False
            if part_bbox is not None:
                px0, py0, px1, py1 = part_bbox
                cx, cy = 0.5 * (tbox[0] + tbox[2]), 0.5 * (tbox[1] + tbox[3])
                inside_part = (px0 - 0.2 * inv_s < cx < px1 + 0.2 * inv_s) and (py0 - 0.2 * inv_s < cy < py1 + 0.2 * inv_s)
            virt_lines = [
                ((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)))
                for e in virt
                if e.dxftype() == "LINE"
            ]
            self_cut = any(_segments_intersect_box(s, en, tbox) for s, en in virt_lines)
            cross_cut = any(_segments_intersect_box(s, en, ob) for s, en in virt_lines for ob in occupied_text_boxes)
            old_line_cut = any(_segments_intersect_box(s, en, tbox) for s, en in dim_segs)
            if not collides and not inside_part and not self_cut and not cross_cut and not old_line_cut:
                occupied_text_boxes.append(tbox)
                chosen_dim = dim.dimension
                break
            msp.delete_entity(dim.dimension)
        else:
            chosen_dim = dim.dimension
            break
    if chosen_dim is None:
        r_arc_fb = radius + 14.0 * inv_s
        use_r_fb = r_anchor if (r_anchor is not None and 0.5 < r_anchor < r_arc_fb - 2.0 * inv_s) else r_arc_fb
        use_dist_fb = (r_arc_fb - r_anchor) if (r_anchor is not None and 0.5 < r_anchor < r_arc_fb - 2.0 * inv_s) else 5.5 * inv_s
        dim = msp.add_angular_dim_cra(
            center=center,
            radius=use_r_fb,
            start_angle=angle_start_deg,
            end_angle=angle_end_deg,
            distance=use_dist_fb,
            text=ang_txt,
            dimstyle="EZDXF",
            override=override,
            dxfattribs={"layer": "DIM"},
        )
        dim.render()
        chosen_dim = dim.dimension
    chosen_dim.set_xdata(APPID, [(1000, json.dumps(metadata, ensure_ascii=False))])
    return chosen_dim


def _is_intent_visible_in_hlr(
    intent_obj: dict[str, Any],
    view_name: str,
    vis_edges: Sequence[dict[str, Any]],
) -> bool:
    """Verify true OpenCASCADE HLR visibility before routing a feature to FRONT vs BACK vs SECTION.

    Supports DIAMETER, ANGULAR (ANGULAR_RAYS), and LINEAR/RADIUS/CHAMFER intents.
    Prevents ISO-128 violations where an internal blind cavity feature (e.g. cup-bottom boss/bore
    behind a solid closed back cap) has a back-half Z centroid yet is 100% occluded in BACK VIEW.
    """
    anc = (intent_obj.get("anchors_by_view") or {}).get(view_name)
    if not anc or not vis_edges:
        return False
    dt = str(intent_obj.get("dim_type") or "").upper()
    mode_u = str(anc.get("mode") or "").upper()
    if dt == "DIAMETER" and anc.get("center") and anc.get("radius"):
        cx, cy = float(anc["center"][0]), float(anc["center"][1])
        rad = float(anc["radius"])
        hits = 0
        for e in vis_edges:
            et = e.get("type")
            if et == "circle":
                ec = e["center"]
                er = float(e.get("radius") or 0.0)
                if math.hypot(ec[0] - cx, ec[1] - cy) <= 0.40 and abs(er - rad) <= 0.40:
                    return True
            else:
                pts = e.get("points") or ([e["p1"], e["p2"]] if et == "line" else [])
                for px, py in pts:
                    if abs(math.hypot(px - cx, py - cy) - rad) <= 0.30:
                        hits += 1
                        if hits >= 3:
                            return True
        return False

    if dt == "ANGULAR" or mode_u == "ANGULAR_RAYS":
        center = anc.get("center")
        if not center or len(center) < 2:
            return False
        cx, cy = float(center[0]), float(center[1])
        a0 = float(anc.get("angle_start_deg") or 0.0)
        a1 = float(anc.get("angle_end_deg") or 0.0)
        raw_r = float(anc.get("radius") or 0.0)
        r_anc_raw = anc.get("r_anchor")
        has_r_anchor = r_anc_raw is not None and float(r_anc_raw) > 0.5
        r_probe = float(r_anc_raw) if has_r_anchor else (0.5 * raw_r)
        if r_probe <= 0.25:
            return False
        mr_u = str(intent_obj.get("measurement_role") or "").upper()
        sl_u = str(intent_obj.get("source_layer") or "").upper()
        iid_u = str(intent_obj.get("intent_id") or "").upper()
        is_radial_slot = (sl_u == "LAYER_2B_RADIAL") or ("RADIAL" in mr_u)
        is_half_angle = ("HALF" in mr_u) or ("HALF" in iid_u)

        r_samples = (
            (max(0.5, 0.85 * r_probe), r_probe, 1.15 * r_probe)
            if has_r_anchor
            else (0.35 * raw_r, 0.50 * raw_r, 0.65 * raw_r)
        )

        def _ray_hits_visible(ang_deg: float) -> bool:
            rad_a = math.radians(ang_deg)
            ux, uy = math.cos(rad_a), math.sin(rad_a)
            sample_pts = [(cx + rs * ux, cy + rs * uy) for rs in r_samples]
            for e in vis_edges:
                et = e.get("type")
                if et == "line":
                    p1, p2 = e["p1"], e["p2"]
                    edx, edy = float(p2[0]) - float(p1[0]), float(p2[1]) - float(p1[1])
                    elen = math.hypot(edx, edy)
                    if elen < 0.20:
                        continue
                    radial_align = abs((edx / elen) * ux + (edy / elen) * uy)
                    if is_radial_slot and radial_align < 0.65:
                        continue
                    for sx, sy in sample_pts:
                        if _point_to_segment_dist(sx, sy, float(p1[0]), float(p1[1]), float(p2[0]), float(p2[1])) <= 1.0:
                            return True
                elif et == "circle":
                    if is_radial_slot:
                        continue
                    ec = e["center"]
                    er = float(e.get("radius") or 0.0)
                    for sx, sy in sample_pts:
                        dc = math.hypot(ec[0] - sx, ec[1] - sy)
                        if (dc <= 1.0 and er < 0.45 * r_probe) or abs(dc - er) <= 1.0:
                            return True
                else:
                    pts = e.get("points") or []
                    for k in range(len(pts) - 1):
                        p1, p2 = pts[k], pts[k + 1]
                        edx, edy = float(p2[0]) - float(p1[0]), float(p2[1]) - float(p1[1])
                        elen = math.hypot(edx, edy)
                        if elen < 0.15:
                            continue
                        radial_align = abs((edx / elen) * ux + (edy / elen) * uy)
                        if is_radial_slot and radial_align < 0.65:
                            continue
                        for sx, sy in sample_pts:
                            if _point_to_segment_dist(sx, sy, float(p1[0]), float(p1[1]), float(p2[0]), float(p2[1])) <= 1.0:
                                return True
            return False

        h0 = _ray_hits_visible(a0)
        h1 = _ray_hits_visible(a1)
        if is_half_angle:
            return h0 or h1
        if is_radial_slot and "WIDTH" in mr_u:
            return h0 and h1
        return h0 or h1

    pt_ref = anc.get("p1") or anc.get("point") or anc.get("center")
    if pt_ref and len(pt_ref) >= 2:
        ax_p, ay_p = float(pt_ref[0]), float(pt_ref[1])
        for e in vis_edges:
            et = e.get("type")
            if et == "circle":
                ec = e["center"]
                er = float(e.get("radius") or 0.0)
                if abs(math.hypot(ax_p - ec[0], ay_p - ec[1]) - er) <= 0.55:
                    return True
            elif et == "line":
                p1, p2 = e["p1"], e["p2"]
                if _point_to_segment_dist(ax_p, ay_p, float(p1[0]), float(p1[1]), float(p2[0]), float(p2[1])) <= 0.55:
                    return True
            else:
                pts = e.get("points") or []
                for px, py in pts:
                    if math.hypot(px - ax_p, py - ay_p) <= 0.55:
                        return True
        return False
    return True


def _display_cols_estimate(text: str) -> float:
    """Estimate visual column units (ASCII ~ 1.0, CJK fullwidth ~ 1.85)."""
    cols = 0.0
    for ch in text:
        cols += 1.85 if ord(ch) > 0x2E7F else 1.0
    return cols


def _truncate_cjk_line(text: str, max_cols: float = 72.0) -> str:
    out: list[str] = []
    cols = 0.0
    for ch in text:
        w = 1.85 if ord(ch) > 0x2E7F else 1.0
        if cols + w > max_cols:
            break
        out.append(ch)
        cols += w
    return "".join(out).strip()


def _prepare_clean_drawing_notes(
    drawing_notes: Sequence[str],
    *,
    max_lines: int = 18,
    max_cols: float = 64.0,
) -> list[str]:
    """Preserve Traditional/Simplified Chinese, English, and engineering symbols cleanly."""
    clean_notes: list[str] = []
    for raw in (drawing_notes or []):
        s = decode_autocad_mif(str(raw or ""))
        s = s.replace("\u2205", "Ø").replace("\u2300", "Ø")
        # Normalize whitespace and strip non-printable control characters only
        s = " ".join("".join(ch for ch in s if ord(ch) >= 32).split()).strip()
        if not s:
            continue
        s = _truncate_cjk_line(s, max_cols=max_cols)
        if s and s not in clean_notes:
            clean_notes.append(s)
        if len(clean_notes) >= max_lines:
            break
    return clean_notes


def _notes_layout_metrics(clean_notes: Sequence[str]) -> tuple[float, float, float]:
    """Return ``(font_h, line_h, est_width)`` sized cleanly for 1..18 lines in the top-left A3 zone."""
    n = len(clean_notes)
    if n <= 10:
        font_h, line_h = 2.0, 3.6
    elif n <= 14:
        font_h, line_h = 1.85, 3.25
    else:
        font_h, line_h = 1.75, 2.95
    max_cols = max((_display_cols_estimate(f"{i}. {ln}") for i, ln in enumerate(clean_notes, start=1)), default=20.0)
    est_w = max(56.0, min(126.0, max_cols * (font_h * 0.66) + 8.0))
    return font_h, line_h, est_w


def _estimate_notes_avoid_box(
    clean_notes: Sequence[str],
    *,
    tx0: float = 10.0,
    sheet_h: float = 297.0,
    margin: float = 10.0,
) -> tuple[float, float, float, float] | None:
    """Compute exact A3 paper-space avoidance box covering the TOP-LEFT NOTES block."""
    if not clean_notes:
        return None
    _font_h, line_h, est_w = _notes_layout_metrics(clean_notes)
    y_top = sheet_h - margin  # 287.0
    total_h = (len(clean_notes) + 1.3) * line_h + 4.0
    y_bot = max(margin + 46.0, y_top - total_h)
    return (tx0, y_bot, tx0 + est_w + 2.0, y_top)


def _resolve_general_tolerance_rows(
    general_tolerance_table: Sequence[dict[str, Any]] | None,
    material_note: str = "",
) -> list[tuple[str, str]]:
    """Build clean (range_label, tol_label) rows from DB/request metadata or accurate process defaults."""
    rows: list[tuple[str, str]] = []
    if general_tolerance_table:
        for item in general_tolerance_table:
            if not isinstance(item, dict):
                continue
            r_lbl = str(item.get("range_label") or item.get("range") or "").strip()
            t_lbl = str(item.get("tol_label") or item.get("tolerance") or "").strip()
            if not t_lbl and item.get("tol_mm") is not None:
                try:
                    t_lbl = f"±{float(item['tol_mm']):g}"
                except Exception:
                    t_lbl = ""
            if r_lbl and t_lbl:
                rows.append((r_lbl, t_lbl))
    if rows:
        return rows[:6]

    mat_u = str(material_note or "").upper()
    if any(k in mat_u for k in ("CNC", "MACHIN", "TURN", "SHAFT", "STEEL", "BRASS", "車削", "切削")):
        return [
            ("30 BELOW", "±0.05"),
            ("31~50", "±0.08"),
            ("51~100", "±0.10"),
            ("101~200", "±0.15"),
            ("201 ABOVE", "±0.20"),
        ]
    # Standard injection-molding / die-cast / general mechanical CAD tolerance table
    return [
        ("30 BELOW", "±0.1"),
        ("31~50", "±0.15"),
        ("51~100", "±0.2"),
        ("101~200", "±0.25"),
        ("201 ABOVE", "±0.3"),
    ]


def _draw_third_angle_projection_symbol(
    sheet: Any,
    x0: float,
    y0: float,
    cell_w: float,
    cell_h: float,
) -> None:
    """Draw a crisp vector ISO/CNS Third-Angle Projection symbol (truncated cone + concentric circles + centerlines)."""
    cy = y0 + cell_h * 0.56
    # Left side: truncated cone trapezoid (smaller end facing right toward concentric circles -> Third Angle!)
    r_big = min(cell_h * 0.24, 4.4)
    r_small = r_big * 0.52
    cone_len = r_big * 2.15
    cx_circ = x0 + cell_w * 0.72
    cone_x1 = cx_circ - r_big - 2.4
    cone_x0 = cone_x1 - cone_len

    # Concentric circles (right)
    sheet.add_circle((cx_circ, cy), radius=r_big, dxfattribs={"layer": "BORDER"})
    sheet.add_circle((cx_circ, cy), radius=r_small, dxfattribs={"layer": "BORDER"})
    # Truncated cone trapezoid (left, small edge facing right towards circles = ISO Third Angle)
    trap_pts = [
        (cone_x0, cy - r_big),
        (cone_x1, cy - r_small),
        (cone_x1, cy + r_small),
        (cone_x0, cy + r_big),
    ]
    sheet.add_lwpolyline(trap_pts, close=True, dxfattribs={"layer": "BORDER"})
    # Crisp centerlines (horizontal axis across both + vertical crosshair through circles)
    sheet.add_line((cone_x0 - 1.6, cy), (cx_circ + r_big + 1.6, cy), dxfattribs={"layer": "CENTER"})
    sheet.add_line((cx_circ, cy - r_big - 1.5), (cx_circ, cy + r_big + 1.5), dxfattribs={"layer": "CENTER"})
    sheet.add_text(
        "THIRD ANGLE",
        dxfattribs={"insert": (x0 + 3.2, y0 + 1.6), "height": 1.6, "layer": "TITLE"},
    )


def _cap_and_balance_thin_view_linears(
    items: list[tuple[dict[str, Any], dict[str, Any]]],
    anchor_lookup_v: str,
    pbox: tuple[float, float, float, float],
    *,
    max_per_side: int = 6,
    rotate_90_ccw: bool = False,
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], dict[int, str]]:
    """Balance linear dimensions across opposite sides on thin edge-on views (aspect < 0.25)
    and cap at <= ``max_per_side`` per side prioritized by:
      overall envelope > CPK > explicit tolerance > largest structural steps.
    """
    vw = max(pbox[2] - pbox[0], 1e-6)
    vh = max(pbox[3] - pbox[1], 1e-6)
    non_lin: list[tuple[int, tuple[dict[str, Any], dict[str, Any]]]] = []
    buckets: dict[str, list[dict[str, Any]]] = {"V": [], "H": []}

    for orig_idx, pair in enumerate(items):
        sel, intent = pair
        anc = (intent.get("anchors_by_view") or {}).get(anchor_lookup_v) or {}
        if rotate_90_ccw and anc:
            anc = _rot90_ccw_anchor(anc)
        mode_s = str(anc.get("mode") or "TRUE_LINEAR")
        if mode_s != "TRUE_LINEAR" or not anc.get("p1") or not anc.get("p2"):
            non_lin.append((orig_idx, pair))
            continue
        p1, p2 = anc["p1"], anc["p2"]
        dx = abs(float(p2[0]) - float(p1[0]))
        dy = abs(float(p2[1]) - float(p1[1]))
        if dy > dx * 1.25:
            orient = "V"
        elif dx > dy * 1.25:
            orient = "H"
        else:
            non_lin.append((orig_idx, pair))
            continue

        nom = float(intent.get("nominal_value") or 0.0)
        mr_u = str(intent.get("measurement_role") or "").upper()
        span_ref = vh if orient == "V" else vw
        is_overall = (
            mr_u.startswith("OVERALL_")
            or ("OVERALL" in mr_u)
            or (span_ref > 1.0 and abs(nom - span_ref) <= max(0.35, span_ref * 0.03))
        )
        is_cpk = bool(sel.get("is_critical_cpk"))
        lbl = str(sel.get("label") or intent.get("label") or "")
        tc = sel.get("tolerance_config") or {}
        _, up_d, lo_d = _parse_tolerance_label(lbl, tc)
        tol_sig = f"{round(up_d, 4) if up_d is not None else ''}/{round(lo_d, 4) if lo_d is not None else ''}"
        has_exp_tol = (
            (up_d is not None)
            or (lo_d is not None)
            or (str(tc.get("mode") or "NONE").upper() not in ("NONE", "REFERENCE", ""))
        )
        tier_rank = 3 if is_overall else (2 if is_cpk else (1 if has_exp_tol else 0))
        buckets[orient].append({
            "orig_idx": orig_idx,
            "pair": pair,
            "nom": nom,
            "tol_sig": tol_sig,
            "tier_rank": tier_rank,
            "priority": int(intent.get("priority") or 0),
            "mx": 0.5 * (float(p1[0]) + float(p2[0])),
            "my": 0.5 * (float(p1[1]) + float(p2[1])),
            "req_side": str(sel.get("side") or intent.get("default_side") or ("RIGHT" if orient == "V" else "TOP")).upper(),
        })

    kept_indexed: list[tuple[int, tuple[dict[str, Any], dict[str, Any]]]] = list(non_lin)
    side_overrides: dict[int, str] = {}

    for orient, side_low, side_high, coord_key in (
        ("V", "LEFT", "RIGHT", "mx"),
        ("H", "BOTTOM", "TOP", "my"),
    ):
        entries = buckets[orient]
        if not entries:
            continue
        # Rank highest engineering value first and dedupe identical (nom, tol_sig) before applying cap
        entries.sort(key=lambda e: (-e["tier_rank"], -e["priority"], -e["nom"]))
        deduped: list[dict[str, Any]] = []
        for e in entries:
            if any(abs(e["nom"] - d["nom"]) <= max(0.05, e["nom"] * 0.008) and e["tol_sig"] == d["tol_sig"] for d in deduped):
                continue
            deduped.append(e)
            if len(deduped) >= 2 * max_per_side:
                break

        # Balance across opposite sides (at most max_per_side per side)
        if len(deduped) >= 4:
            deduped_pos = sorted(deduped, key=lambda e: (e[coord_key], e["nom"]))
            n_low = min(max_per_side, len(deduped_pos) // 2)
            # Ensure high side also never exceeds max_per_side
            if len(deduped_pos) - n_low > max_per_side:
                n_low = len(deduped_pos) - max_per_side
            for idx_e, e in enumerate(deduped_pos):
                assigned = side_low if idx_e < n_low else side_high
                side_overrides[id(e["pair"][0])] = assigned
        for e in deduped:
            kept_indexed.append((e["orig_idx"], e["pair"]))

    kept_indexed.sort(key=lambda x: x[0])
    return [pair for _, pair in kept_indexed], side_overrides


def _draw_industrial_sheet_and_title_block(
    doc: ezdxf.document.Drawing,
    part_name: str,
    part_family: str,
    material_note: str,
    scale: float,
    viewports: list[dict[str, Any]],
    *,
    drawing_notes: Sequence[str] = (),
    general_tolerance_table: Sequence[dict[str, Any]] | None = None,
    width: float = 420.0,
    height: float = 297.0,
) -> Any:
    """Build corporate-grade A3 Paper Space engineering sheet (ISO 5457 zone grid, top-left Notes,
    bottom-left General Tolerance table, top-right Revisions table, bottom-right Corporate Title Block
    + ISO/CNS Third-Angle Projection symbol). Zero company names or PII.
    """
    sheet = doc.layouts.new("V3_ENGINEERING_SHEET")
    sheet.page_setup(size=(width, height), margins=(0, 0, 0, 0))

    # 1. Outer & inner A3 drawing border + ISO 5457 zone grid dividers & labels (A-D, 1-8)
    m = 10.0
    m_out = 4.0
    sheet.add_lwpolyline([(m, m), (width - m, m), (width - m, height - m), (m, height - m)], close=True, dxfattribs={"layer": "BORDER"})
    sheet.add_lwpolyline([(m_out, m_out), (width - m_out, m_out), (width - m_out, height - m_out), (m_out, height - m_out)], close=True, dxfattribs={"layer": "TITLE"})

    zone_w = (width - 2.0 * m) / 8.0
    zone_h = (height - 2.0 * m) / 4.0
    for i in range(1, 8):
        x = m + zone_w * i
        sheet.add_line((x, m_out), (x, m), dxfattribs={"layer": "TITLE"})
        sheet.add_line((x, height - m), (x, height - m_out), dxfattribs={"layer": "TITLE"})
    for i in range(8):
        zx = m + zone_w * (i + 0.5) - 1.0
        lbl_col = str(i + 1)
        sheet.add_text(lbl_col, dxfattribs={"insert": (zx, m_out + 1.5), "height": 2.4, "layer": "TITLE"})
        sheet.add_text(lbl_col, dxfattribs={"insert": (zx, height - m + 1.5), "height": 2.4, "layer": "TITLE"})

    for j in range(1, 4):
        y = m + zone_h * j
        sheet.add_line((m_out, y), (m, y), dxfattribs={"layer": "TITLE"})
        sheet.add_line((width - m, y), (width - m_out, y), dxfattribs={"layer": "TITLE"})
    row_letters = ("D", "C", "B", "A")  # Bottom-to-top -> A at top, D at bottom
    for j, r_lbl in enumerate(row_letters):
        zy = m + zone_h * (j + 0.5) - 1.2
        sheet.add_text(r_lbl, dxfattribs={"insert": (m_out + 1.6, zy), "height": 2.4, "layer": "TITLE"})
        sheet.add_text(r_lbl, dxfattribs={"insert": (width - m + 1.6, zy), "height": 2.4, "layer": "TITLE"})

    # 2. Top-Right REVISIONS Table (x in [292, 410], y in [269, 287])
    rev_x1, rev_y1 = width - m, height - m
    rev_w, rev_h = 118.0, 18.0
    rev_x0, rev_y0 = rev_x1 - rev_w, rev_y1 - rev_h
    sheet.add_lwpolyline([(rev_x0, rev_y0), (rev_x1, rev_y0), (rev_x1, rev_y1), (rev_x0, rev_y1)], close=True, dxfattribs={"layer": "BORDER"})
    # 3 rows: Title bar ("REVISIONS"), column headers, R00 entry
    rev_r_h = rev_h / 3.0
    sheet.add_line((rev_x0, rev_y1 - rev_r_h), (rev_x1, rev_y1 - rev_r_h), dxfattribs={"layer": "TITLE"})
    sheet.add_line((rev_x0, rev_y1 - 2.0 * rev_r_h), (rev_x1, rev_y1 - 2.0 * rev_r_h), dxfattribs={"layer": "TITLE"})
    sheet.add_text("REVISIONS", dxfattribs={"insert": (rev_x0 + 48.0, rev_y1 - rev_r_h + 1.6), "height": 2.1, "layer": "BORDER"})
    rev_cols = (
        (0.0, "REV"),
        (12.0, "DESCRIPTION"),
        (56.0, "DATE"),
        (78.0, "DESIGN"),
        (92.0, "CHK"),
        (105.0, "APPR."),
    )
    for c_off, c_hdr in rev_cols:
        if c_off > 0.0:
            sheet.add_line((rev_x0 + c_off, rev_y0), (rev_x0 + c_off, rev_y1 - rev_r_h), dxfattribs={"layer": "TITLE"})
        sheet.add_text(c_hdr, dxfattribs={"insert": (rev_x0 + c_off + 1.2, rev_y1 - 2.0 * rev_r_h + 1.6), "height": 1.65, "layer": "TITLE"})
    today_iso = datetime.date.today().isoformat()
    rev_vals = ((0.0, "R00"), (12.0, "Initial Release"), (56.0, today_iso), (78.0, "CAD"), (92.0, "-"), (105.0, "-"))
    for c_off, c_val in rev_vals:
        sheet.add_text(c_val, dxfattribs={"insert": (rev_x0 + c_off + 1.2, rev_y0 + 1.6), "height": 1.7, "layer": "TITLE"})

    # 3. Bottom-Left GENERAL TOLERANCE Table (process-accurate or DB-inherited)
    tx0, ty0 = m, m
    tw = 76.0
    tol_data = _resolve_general_tolerance_rows(general_tolerance_table, material_note=material_note)
    tol_rows = [("GENERAL TOLERANCE", "mm")] + tol_data
    row_h = min(5.4, 34.0 / max(len(tol_rows), 1))
    th = row_h * len(tol_rows)
    sheet.add_lwpolyline([(tx0, ty0), (tx0 + tw, ty0), (tx0 + tw, ty0 + th), (tx0, ty0 + th)], close=True, dxfattribs={"layer": "BORDER"})
    sheet.add_line((tx0 + 44.0, ty0), (tx0 + 44.0, ty0 + th), dxfattribs={"layer": "TITLE"})
    for r_idx, (c1, c2) in enumerate(tol_rows):
        ry = ty0 + th - (r_idx + 1) * row_h
        if r_idx > 0:
            sheet.add_line((tx0, ry + row_h), (tx0 + tw, ry + row_h), dxfattribs={"layer": "TITLE"})
        lyr_t = "BORDER" if r_idx == 0 else "TITLE"
        h_t = 1.75 if r_idx == 0 else 1.95
        sheet.add_text(c1, dxfattribs={"insert": (tx0 + 2.0, ry + 1.3), "height": h_t, "layer": lyr_t})
        sheet.add_text(c2, dxfattribs={"insert": (tx0 + 46.5, ry + 1.3), "height": h_t, "layer": lyr_t})

    # 4. Top-Left Engineering NOTES Zone (up to 18 lines, full CJK support, zero view/table overlap)
    clean_notes = _prepare_clean_drawing_notes(drawing_notes, max_lines=18)
    has_cjk_title = any(ord(ch) > 126 for ch in f"{part_name}{material_note}")
    cjk_style = ensure_cjk_note_style(doc) if (clean_notes or has_cjk_title) else "Standard"
    if clean_notes:
        font_h, line_h, _est_w = _notes_layout_metrics(clean_notes)
        ny_cur = height - m - 4.2
        sheet.add_text(
            "NOTES:",
            dxfattribs={"insert": (tx0 + 2.5, ny_cur), "height": font_h + 0.35, "layer": "NOTES", "style": cjk_style},
        )
        ny_cur -= line_h * 1.15
        for n_idx, n_txt in enumerate(clean_notes, start=1):
            if ny_cur <= ty0 + th + 4.0:
                break
            sheet.add_text(
                f"{n_idx}. {n_txt}",
                dxfattribs={"insert": (tx0 + 3.0, ny_cur), "height": font_h, "layer": "NOTES", "style": cjk_style},
            )
            ny_cur -= line_h

    # 5. Bottom-Right Corporate Title Block (180 x 38 mm) + ISO/CNS Third-Angle Projection Symbol
    bx1, by0 = width - m, m
    bw, bh = 180.0, 38.0
    bx0, by1 = bx1 - bw, by0 + bh
    sheet.add_lwpolyline([(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)], close=True, dxfattribs={"layer": "BORDER"})

    col1_x = bx0 + 34.0   # Third-angle icon + Scale/Units
    col2_x = bx0 + 124.0  # Part No / Material / Family
    sheet.add_line((col1_x, by0), (col1_x, by1), dxfattribs={"layer": "TITLE"})
    sheet.add_line((col2_x, by0), (col2_x, by1), dxfattribs={"layer": "TITLE"})

    # Left column (x in [bx0, col1_x]): Top = Third-Angle Projection Symbol, Bottom = Units + Scale
    sheet.add_line((bx0, by0 + 14.0), (col1_x, by0 + 14.0), dxfattribs={"layer": "TITLE"})
    _draw_third_angle_projection_symbol(sheet, bx0, by0 + 14.0, 34.0, 24.0)
    scale_txt = format_standard_scale(scale)
    sheet.add_text("SCALE", dxfattribs={"insert": (bx0 + 2.0, by0 + 10.6), "height": 1.5, "layer": "TITLE"})
    sheet.add_text(scale_txt, dxfattribs={"insert": (bx0 + 2.0, by0 + 6.2), "height": 2.3, "layer": "BORDER"})
    sheet.add_text("UNITS: mm", dxfattribs={"insert": (bx0 + 2.0, by0 + 1.8), "height": 1.6, "layer": "TITLE"})

    # Middle column (x in [col1_x, col2_x]): Part/Drawing No, Material/Process, Family/Sheet
    sheet.add_line((col1_x, by0 + 12.0), (col2_x, by0 + 12.0), dxfattribs={"layer": "TITLE"})
    sheet.add_line((col1_x, by0 + 24.5), (col2_x, by0 + 24.5), dxfattribs={"layer": "TITLE"})

    safe_part = str(part_name)[:32]
    safe_mat = str(material_note or "UNSPECIFIED")[:30]
    part_style = cjk_style if any(ord(ch) > 126 for ch in safe_part) else "Standard"
    mat_style = cjk_style if any(ord(ch) > 126 for ch in safe_mat) else "Standard"

    sheet.add_text("PART / DRAWING NO.", dxfattribs={"insert": (col1_x + 2.2, by0 + 34.4), "height": 1.55, "layer": "TITLE"})
    sheet.add_text(safe_part, dxfattribs={"insert": (col1_x + 2.2, by0 + 27.6), "height": 2.9, "layer": "BORDER", "style": part_style})

    sheet.add_text("MATERIAL / PROCESS", dxfattribs={"insert": (col1_x + 2.2, by0 + 21.0), "height": 1.55, "layer": "TITLE"})
    sheet.add_text(safe_mat, dxfattribs={"insert": (col1_x + 2.2, by0 + 14.8), "height": 2.2, "layer": "TITLE", "style": mat_style})

    sheet.add_text("PROJECTION / SHEET", dxfattribs={"insert": (col1_x + 2.2, by0 + 8.6), "height": 1.55, "layer": "TITLE"})
    clean_fam = str(part_family or "GENERAL")[:14].rstrip("_").strip()
    sheet.add_text(f"ISO 3RD ANGLE · {clean_fam} · SHEET 1 OF 1", dxfattribs={"insert": (col1_x + 2.2, by0 + 2.6), "height": 1.9, "layer": "TITLE"})

    # Right column (x in [col2_x, bx1]): DESIGN / CHECKED / APPROVAL / REV & SIZE
    sign_h = bh / 4.0
    for k in range(1, 4):
        sy = by0 + k * sign_h
        sheet.add_line((col2_x, sy), (bx1, sy), dxfattribs={"layer": "TITLE"})
    sheet.add_line((col2_x + 22.0, by0 + sign_h), (col2_x + 22.0, by1), dxfattribs={"layer": "TITLE"})
    sheet.add_line((col2_x + 28.0, by0), (col2_x + 28.0, by0 + sign_h), dxfattribs={"layer": "TITLE"})

    for row_i, lbl_s in ((3, "DESIGN"), (2, "CHECKED"), (1, "APPROVAL")):
        ry_b = by0 + row_i * sign_h
        sheet.add_text(lbl_s, dxfattribs={"insert": (col2_x + 2.0, ry_b + 3.2), "height": 1.75, "layer": "TITLE"})
    sheet.add_text("REV", dxfattribs={"insert": (col2_x + 2.0, by0 + 6.4), "height": 1.45, "layer": "TITLE"})
    sheet.add_text("R00", dxfattribs={"insert": (col2_x + 12.0, by0 + 2.4), "height": 2.3, "layer": "BORDER"})
    sheet.add_text("SIZE", dxfattribs={"insert": (col2_x + 30.0, by0 + 6.4), "height": 1.45, "layer": "TITLE"})
    sheet.add_text("A3", dxfattribs={"insert": (col2_x + 41.0, by0 + 2.4), "height": 2.3, "layer": "BORDER"})

    # 6. Add equal-scale viewports with crisp view labels strictly below each viewport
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
            dxfattribs={"insert": (cx - vw * 0.5 + 2.0, cy - vh * 0.5 - 4.8), "height": 2.45, "layer": "BORDER"},
        )

    return sheet


def _sel_explicit_views(sel: dict[str, Any]) -> list[str]:
    """Extract normalized canonical view list from selection ``views`` (multi-view) or ``view``."""
    raw_vs = sel.get("views")
    out: list[str] = []
    if isinstance(raw_vs, (list, tuple)) and len(raw_vs) > 0:
        for item in raw_vs:
            v = str(item or "").strip().lower()
            if v in CANONICAL_VIEWS and v not in out:
                out.append(v)
        if out:
            return out
    v_one = str(sel.get("view") or "").strip().lower()
    if v_one in CANONICAL_VIEWS:
        return [v_one]
    return []


def render_v3_drawing(
    shape: Any,
    aag: BRepAAG,
    analysis: dict[str, Any],
    selections: Sequence[dict[str, Any]],
    output_dir: Path,
    *,
    part_name: str = "PART",
    material_note: str = "UNSPECIFIED",
    drawing_notes: Sequence[str] = (),
    include_section: bool = False,
    simplified_views: bool = False,
    enabled_views: Sequence[str] | None = None,
    render_theme: str = "dark",
    general_tolerance_table: Sequence[dict[str, Any]] | None = None,
    approved_process_callouts: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Render a complete V3/V4 1:1 mm multiview DXF + PDF + Dual Dark/Light PNG and run strict audit.

    Supports all 7 canonical views (``front/back/top/bottom/left/right/section``),
    multi-view per feature (``selections[i]['views']``), CPK/FAI badges (``cpk_symbol``),
    approved process callouts, corporate A3 frame, real general tolerance table,
    and default CAD dark theme + light theme PNG exports.
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    eff_theme = "light" if str(render_theme or "dark").strip().lower() == "light" else "dark"

    intents_by_id = {i["intent_id"]: i for i in analysis.get("intents") or []}
    classification = analysis.get("classification") or {}
    part_family = str(classification.get("part_family") or "GENERAL")
    is_rot_sym = bool(classification.get("is_rotationally_symmetric"))

    # Collect views explicitly requested by selections (supports both `views: list[str]` and `view: str`)
    explicit_sel_views: set[str] = set()
    multi_view_requested: set[str] = set()
    for sel in selections:
        svs = _sel_explicit_views(sel)
        explicit_sel_views.update(svs)
        if isinstance(sel.get("views"), (list, tuple)) and len(svs) >= 2:
            multi_view_requested.update(svs)

    # Resolve enabled views & protected views (fixes BACK VIEW drop bug & Side+Section coexistence!)
    enabled_list: list[str] = []
    if enabled_views is not None:
        for v_raw in enabled_views:
            v_l = str(v_raw or "").strip().lower()
            if v_l in CANONICAL_VIEWS and v_l not in enabled_list:
                enabled_list.append(v_l)

    has_explicit_enabled = len(enabled_list) > 0
    if has_explicit_enabled:
        want_section = ("section" in enabled_list) or bool(include_section) or ("section" in multi_view_requested)
        active_views = [v for v in enabled_list if v != "section"]
        for mv in multi_view_requested:
            if mv != "section" and mv not in active_views:
                active_views.append(mv)
        if not active_views and not want_section:
            active_views = ["front"]
        protected_views: set[str] = set(active_views) | (multi_view_requested - {"section"})
    else:
        want_section = bool(include_section) or ("section" in explicit_sel_views)
        if simplified_views and is_rot_sym:
            active_views = ["front", "top"]
        else:
            active_views = ["front", "top", "right"]
        for sv in explicit_sel_views:
            if sv != "section" and sv not in active_views:
                active_views.append(sv)
        # Protect explicitly requested non-default views (back/left/bottom) and multi-view targets
        protected_views = {v for v in explicit_sel_views if v in ("back", "left", "bottom")} | (multi_view_requested - {"section"})

    back_explicitly_requested = ("back" in protected_views) or ("back" in explicit_sel_views) or ("back" in enabled_list)

    vp = V3ViewProjector()
    cylinders = merge_logical_cylinders(aag)

    section_view_data = None
    sec_proj_view = ""
    if want_section:
        section_view_data = _build_universal_section_view(
            vp, shape, aag, cylinders, classification=classification
        )
        if section_view_data is not None:
            sec_proj_view = str(section_view_data.get("sec_proj_view") or "right")

    # Universal Double-Sided Feature Detection (e.g. front+back impellers/housings with distinct blind features on both sides!)
    primary_ax_raw = classification.get("primary_axis")
    primary_ax_u = _unit(primary_ax_raw) if (primary_ax_raw and len(primary_ax_raw) == 3) else None
    if primary_ax_u is None and section_view_data is not None and section_view_data.get("section_axis"):
        primary_ax_u = _unit(section_view_data["section_axis"])

    # First decide which selected items auto-route onto SECTION A-A (only for items without explicit multi-view / explicit non-section target)
    section_routed_ids: set[str] = set()
    _SEC_ROUTE_ROLES = {
        "REVOLVED_ENVELOPE_OD",
        "ANNULAR_HEIGHT",
        "DATUM_STEP_SPAN",
        "STEP_HEIGHT",
        "SHAFT_OVERALL_LENGTH",
    }
    if section_view_data is not None and sec_proj_view:
        for sel in selections:
            intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
            if not intent:
                continue
            svs = _sel_explicit_views(sel)
            # Explicit multi-view or explicit source_view_type != section stays on its chosen view(s)!
            if isinstance(sel.get("views"), (list, tuple)) and len(svs) >= 1:
                continue
            src_vt_sel = str(sel.get("source_view_type") or "").strip().lower()
            if src_vt_sel and src_vt_sel != "section" and svs == [src_vt_sel]:
                continue
            mr = str(intent.get("measurement_role") or "").upper()
            ancs = intent.get("anchors_by_view") or {}
            it_ax = intent.get("axis_dir")
            is_axial_linear = (
                str(intent.get("dim_type") or "").upper() == "LINEAR"
                and primary_ax_u is not None
                and it_ax is not None
                and len(it_ax) == 3
                and abs(_dot(_unit(it_ax), primary_ax_u)) >= 0.92
            )
            can_sec = ("section" in ancs) or (sec_proj_view in ancs) or (mr == "REVOLVED_ENVELOPE_OD")
            if can_sec and (
                mr in _SEC_ROUTE_ROLES
                or is_axial_linear
                or (part_family == "CASING_RING" and mr in ("ANNULAR_WALL_THICKNESS", "FILLET_RADIUS", "PLANAR_SPAN_DISTANCE"))
                or (part_family == "IMPELLER_BLADE" and mr in ("ANNULAR_HEIGHT", "ANNULAR_OVERALL_HEIGHT", "PLANAR_WALL_THICKNESS", "PLANAR_SPAN_DISTANCE"))
                or str(sel.get("view") or "").lower() == "section"
            ):
                section_routed_ids.add(str(intent["intent_id"]))

    # Check if non-section selections split naturally across BOTH front (+Z) and back (-Z) faces!
    front_side_cnt = 0
    back_side_cnt = 0
    back_routed_ids: set[str] = set()
    for sel in selections:
        intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
        if not intent or str(intent["intent_id"]) in section_routed_ids:
            continue
        if "back" not in (intent.get("anchors_by_view") or {}):
            continue
        fside = str(intent.get("face_side") or "both").lower()
        if fside == "front":
            front_side_cnt += 1
        elif fside == "back":
            back_side_cnt += 1
    _sx, _sy, _sz = float(aag.size[0]), float(aag.size[1]), float(aag.size[2])
    _f_pts = [project_point((cx, cy, cz), "front") for cx in (0.0, _sx) for cy in (0.0, _sy) for cz in (0.0, _sz)]
    _f_w = max(max(p[0] for p in _f_pts) - min(p[0] for p in _f_pts), 1e-6)
    _f_h = max(max(p[1] for p in _f_pts) - min(p[1] for p in _f_pts), 1e-6)
    _front_is_broad = (min(_f_w, _f_h) / max(_f_w, _f_h)) >= 0.35
    use_double_sided_back = back_explicitly_requested or (
        not simplified_views
        and _front_is_broad
        and front_side_cnt >= 2
        and back_side_cnt >= 2
        and "front" in active_views
    )
    if use_double_sided_back:
        if "back" not in active_views:
            if "front" in active_views:
                f_idx = active_views.index("front")
                active_views.insert(f_idx + 1, "back")
            else:
                active_views.append("back")

    projected = _project_views_safe(vp, shape, view_names=list(active_views))

    # Filter auto-detected back_routed_ids by TRUE HLR visibility (NEVER drop BACK VIEW if back_explicitly_requested!)
    if use_double_sided_back and "back" in projected and "front" in projected:
        vis_front = projected["front"].get("visible") or []
        vis_back = projected["back"].get("visible") or []
        for sel in selections:
            intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
            if not intent or str(intent["intent_id"]) in section_routed_ids:
                continue
            svs = _sel_explicit_views(sel)
            if "back" in svs:
                back_routed_ids.add(str(intent["intent_id"]))
                continue
            if svs and svs[0] != "front":
                continue
            fside = str(intent.get("face_side") or "").lower()
            if fside == "back" and "back" in (intent.get("anchors_by_view") or {}):
                in_front = _is_intent_visible_in_hlr(intent, "front", vis_front)
                in_back = _is_intent_visible_in_hlr(intent, "back", vis_back)
                is_explicit_back_only_feature = (
                    str(intent.get("source_layer") or "").upper() == "LAYER_2B_RADIAL"
                    and fside == "back"
                )
                if in_back and (not in_front or is_explicit_back_only_feature):
                    back_routed_ids.add(str(intent["intent_id"]))
        if (not back_explicitly_requested) and len(back_routed_ids) < 2:
            back_routed_ids.clear()
            use_double_sided_back = False
            if "back" in active_views:
                active_views.remove("back")
                projected.pop("back", None)

    # P1-1C: Auto-route occluded internal coaxial bores / sleeves / counterbores onto SECTION A-A
    if section_view_data is not None and sec_proj_view and primary_ax_u is not None:
        parent_v_sec = str(section_view_data.get("parent_view") or "front").lower()
        vis_parent_sec = (projected.get(parent_v_sec) or {}).get("visible") or []
        vis_back_sec = (projected.get("back") or {}).get("visible") or []
        cut_orig_sec = section_view_data.get("cut_origin")
        for sel in selections:
            intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
            if not intent:
                continue
            if isinstance(sel.get("views"), (list, tuple)) and len(_sel_explicit_views(sel)) >= 1:
                continue
            iid_s = str(intent["intent_id"])
            if iid_s in section_routed_ids or iid_s in back_routed_ids:
                continue
            if str(intent.get("dim_type") or "").upper() != "DIAMETER":
                continue
            mr_u = str(intent.get("measurement_role") or "").upper()
            if ("PCD" in mr_u) or ("PATTERN" in mr_u) or (mr_u == "REVOLVED_ENVELOPE_OD"):
                continue
            ancs_i = intent.get("anchors_by_view") or {}
            if ("section" not in ancs_i) and (sec_proj_view not in ancs_i):
                continue
            it_ax = intent.get("axis_dir")
            if not (it_ax and len(it_ax) == 3 and abs(_dot(_unit(it_ax), primary_ax_u)) >= 0.92):
                continue
            c3_i = intent.get("center_3d")
            if c3_i and len(c3_i) == 3 and cut_orig_sec and len(cut_orig_sec) == 3:
                d_c = (
                    float(c3_i[0]) - float(cut_orig_sec[0]),
                    float(c3_i[1]) - float(cut_orig_sec[1]),
                    float(c3_i[2]) - float(cut_orig_sec[2]),
                )
                proj_c = _dot(d_c, primary_ax_u)
                perp_c = math.sqrt(
                    (d_c[0] - proj_c * primary_ax_u[0]) ** 2
                    + (d_c[1] - proj_c * primary_ax_u[1]) ** 2
                    + (d_c[2] - proj_c * primary_ax_u[2]) ** 2
                )
                if perp_c > 1.0:
                    continue
            in_parent_hlr = (
                _is_intent_visible_in_hlr(intent, parent_v_sec, vis_parent_sec)
                if parent_v_sec in projected
                else False
            )
            in_back_hlr = (
                _is_intent_visible_in_hlr(intent, "back", vis_back_sec)
                if "back" in projected
                else False
            )
            if (not in_parent_hlr) and (not in_back_hlr):
                section_routed_ids.add(iid_s)
            elif (not in_parent_hlr) and in_back_hlr and (iid_s not in back_routed_ids):
                section_routed_ids.add(iid_s)

    # Prune ONLY unrequested/unprotected 0-dim auto views; NEVER drop views in protected_views (Side+Section coexist!)
    effective_views = list(active_views)
    dims_per_orth: dict[str, int] = {v: 0 for v in effective_views}
    for sel in selections:
        intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
        if not intent:
            continue
        svs = _sel_explicit_views(sel)
        if svs:
            for sv in svs:
                if sv in dims_per_orth:
                    dims_per_orth[sv] += 1
            continue
        iid_s = str(intent["intent_id"])
        if iid_s in section_routed_ids:
            continue
        v = "back" if iid_s in back_routed_ids else str(intent.get("preferred_view") or "front").lower()
        if v in dims_per_orth:
            dims_per_orth[v] += 1

    if not has_explicit_enabled:
        if section_view_data is not None and sec_proj_view:
            parent_v = str(section_view_data.get("parent_view") or "front")
            for drop_cand in (sec_proj_view, "right", "top", "front"):
                if (
                    drop_cand != parent_v
                    and drop_cand not in protected_views
                    and drop_cand in effective_views
                    and dims_per_orth.get(drop_cand, 0) == 0
                ):
                    if len(effective_views) > 1 or section_view_data is not None:
                        effective_views.remove(drop_cand)
        elif len(effective_views) >= 3:
            broadest_v = max(
                effective_views,
                key=lambda vn: (projected[vn]["bbox"][2] - projected[vn]["bbox"][0]) * (projected[vn]["bbox"][3] - projected[vn]["bbox"][1]),
            )
            for drop_cand in ("right", "back", "top", "front"):
                if (
                    len(effective_views) > 2
                    and drop_cand != broadest_v
                    and drop_cand not in protected_views
                    and drop_cand in effective_views
                    and dims_per_orth.get(drop_cand, 0) == 0
                ):
                    effective_views.remove(drop_cand)

            thin_views: list[str] = []
            for v_nm in effective_views:
                if v_nm in protected_views:
                    continue
                bx0, by0, bx1, by1 = projected[v_nm]["bbox"]
                vw_p, vh_p = max(bx1 - bx0, 1e-6), max(by1 - by0, 1e-6)
                if (min(vw_p, vh_p) / max(vw_p, vh_p)) < 0.25:
                    thin_views.append(v_nm)
            if len(thin_views) >= 2 and len(effective_views) > 2:
                primary_thin = max(thin_views, key=lambda vn: (dims_per_orth.get(vn, 0), vn == "front"))
                for v_nm in list(thin_views):
                    if v_nm == primary_thin or len(effective_views) <= 2:
                        continue
                    cnt_v = dims_per_orth.get(v_nm, 0)
                    if cnt_v == 0 or (cnt_v <= 2 and dims_per_orth.get(primary_thin, 0) >= max(2, cnt_v)):
                        effective_views.remove(v_nm)
                        for sel in selections:
                            intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
                            if not intent or str(intent["intent_id"]) in section_routed_ids:
                                continue
                            cur_v = str(sel.get("view") or intent.get("preferred_view") or "front").lower()
                            if cur_v == v_nm and not sel.get("views"):
                                ancs_i = intent.get("anchors_by_view") or {}
                                if primary_thin in ancs_i:
                                    sel["view"] = primary_thin
                                elif broadest_v in ancs_i:
                                    sel["view"] = broadest_v

    # Assemble final view order (1..7 views)
    view_order = list(effective_views) + (["section"] if section_view_data is not None else [])
    if not view_order:
        view_order = ["front"]

    def _intent_supports_view(intent_obj: dict[str, Any], vname: str) -> bool:
        ancs = intent_obj.get("anchors_by_view") or {}
        if vname == "section":
            return (
                "section" in ancs
                or (bool(sec_proj_view) and sec_proj_view in ancs)
                or str(intent_obj.get("measurement_role") or "").upper() == "REVOLVED_ENVELOPE_OD"
            )
        return vname in ancs

    def _resolve_selection_target_views(sel: dict[str, Any], intent_obj: dict[str, Any]) -> list[str]:
        """Resolve 1+ target views for a selection (supports GAP-17 multi-view per feature & accurate routing)."""
        iid_s = str(intent_obj["intent_id"])
        req_vs = _sel_explicit_views(sel)
        # Case 1: Explicit multi-view list `sel["views"]`
        if isinstance(sel.get("views"), (list, tuple)) and len(req_vs) > 0:
            valid = [v for v in req_vs if v in view_order and _intent_supports_view(intent_obj, v)]
            if valid:
                return valid
        # Case 2: Explicit single view matching source_view_type, back/left/bottom/section, or enabled_views
        if len(req_vs) == 1:
            rv = req_vs[0]
            src_vt_s = str(sel.get("source_view_type") or "").strip().lower()
            is_authoritative = (
                (src_vt_s and rv == src_vt_s)
                or rv in ("back", "left", "bottom", "section")
                or has_explicit_enabled
            )
            if is_authoritative and rv in view_order and _intent_supports_view(intent_obj, rv):
                return [rv]
        # Case 3: Smart automatic routing (section -> back -> preferred -> fallback)
        if iid_s in section_routed_ids and "section" in view_order and _intent_supports_view(intent_obj, "section"):
            return ["section"]
        if iid_s in back_routed_ids and "back" in view_order and _intent_supports_view(intent_obj, "back"):
            return ["back"]
        pref = str(sel.get("view") or intent_obj.get("preferred_view") or "front").lower()
        if pref in view_order and _intent_supports_view(intent_obj, pref):
            return [pref]
        for cand_v in view_order:
            if _intent_supports_view(intent_obj, cand_v):
                return [cand_v]
        return [view_order[0]]

    # Count dimensions per view to estimate exterior margin accurately
    dims_per_view: dict[str, int] = {v: 0 for v in view_order}
    for sel in selections:
        intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
        if not intent:
            continue
        for tv in _resolve_selection_target_views(sel, intent):
            if tv in dims_per_view:
                dims_per_view[tv] += 1

    # Estimate scale conservatively using part size + exterior dimension envelope
    est_boxes: list[tuple[float, float]] = []
    for v in view_order:
        vd = section_view_data if v == "section" else projected[v]
        bx0, by0, bx1, by1 = vd["bbox"]
        w = max(bx1 - bx0, 1.0)
        h = max(by1 - by0, 1.0)
        pad_factor = 1.46 if dims_per_view.get(v, 0) >= 4 else (1.30 if dims_per_view.get(v, 0) > 0 else 1.12)
        est_boxes.append((w * pad_factor, h * pad_factor))

    paper_scale = _pick_standard_scale(est_boxes, usable_w=394.0, usable_h=212.0, gap_mm=10.0, view_names=view_order)
    scale_idx = min(STANDARD_SCALES.index(paper_scale) + 1, len(STANDARD_SCALES) - 1)

    final_dxf = output_dir / "v3_multiview.dxf"
    final_pdf = output_dir / "v3_multiview.pdf"
    final_svg = output_dir / "v3_multiview.svg"
    final_png = output_dir / "v3_multiview.png"
    dark_svg = output_dir / "v3_multiview_dark.svg"
    dark_pdf = output_dir / "v3_multiview_dark.pdf"
    dark_png = output_dir / "v3_multiview_dark.png"
    light_svg = output_dir / "v3_multiview_light.svg"
    light_pdf = output_dir / "v3_multiview_light.pdf"
    light_png = output_dir / "v3_multiview_light.png"

    final_audit: dict[str, Any] = {}
    final_view_boxes: dict[str, tuple[float, float, float, float]] = {}
    final_layout_strategy = "SINGLE_ROW"

    clean_notes_for_layout = _prepare_clean_drawing_notes(drawing_notes, max_lines=18)
    notes_avoid_box = _estimate_notes_avoid_box(clean_notes_for_layout)
    fixed_avoid_boxes: list[tuple[float, float, float, float]] = [
        (290.0, 267.0, 410.0, 287.0),  # Top-right REVISIONS table
        (10.0, 10.0, 88.0, 46.0),      # Bottom-left GENERAL TOLERANCE table
        (228.0, 10.0, 410.0, 50.0),    # Bottom-right CORPORATE TITLE BLOCK
    ]

    for attempt_idx in range(scale_idx, -1, -1):
        paper_scale = STANDARD_SCALES[attempt_idx]
        doc = _setup_v3_document(paper_scale)
        msp = doc.modelspace()

        # Place each view on its own spacious 1:1 mm Model Space island (far apart so viewports never bleed)
        island_stride = max(aag.diagonal * 4.5, 420.0 / max(paper_scale, 0.05))
        view_offsets: dict[str, tuple[float, float]] = {}
        view_part_bboxes: dict[str, tuple[float, float, float, float]] = {}
        view_entity_lists: dict[str, list[Any]] = {}
        view_silhouette_geom: dict[str, dict[str, Any]] = {}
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
            tan_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
            if v == "section" and section_view_data is not None:
                h_spacing = max(0.85, min(2.4, max(pbox[2] - pbox[0], pbox[3] - pbox[1]) / 34.0))
                h_groups = section_view_data.get("hatch_groups") or []
                if len(h_groups) > 1:
                    for grp in h_groups:
                        _draw_polygon_hatch(
                            msp,
                            grp.get("loops") or [],
                            ox,
                            oy,
                            spacing=h_spacing * float(grp.get("spacing_mult") or 1.0),
                            angle_deg=float(grp.get("angle_deg") or 45.0),
                            clip_x_band=section_view_data.get("hatch_clip_x_band"),
                        )
                else:
                    h_loops = section_view_data.get("hatch_loops") or []
                    if h_loops:
                        _draw_polygon_hatch_45(
                            msp,
                            h_loops,
                            ox,
                            oy,
                            spacing=h_spacing,
                            clip_x_band=section_view_data.get("hatch_clip_x_band"),
                        )
                _, c_vis = _draw_hlr_edges(msp, vd.get("visible") or [], ox, oy, "VISIBLE")
                total_circle_arcs += c_vis
                _draw_aag_centerlines(
                    msp, cylinders, sec_proj_view or "right", pbox, ox, oy, paper_scale,
                    rotate_90_ccw=bool(section_view_data.get("rotate_90_ccw")),
                )
            else:
                if not (use_double_sided_back and v in ("front", "back")):
                    _, c_hid = _draw_hlr_edges(msp, vd.get("hidden") or [], ox, oy, "HIDDEN")
                    total_circle_arcs += c_hid
                _, c_vis = _draw_hlr_edges(msp, vd.get("visible") or [], ox, oy, "VISIBLE")
                total_circle_arcs += c_vis
                tan_segs = _draw_aag_tangent_transition_edges(msp, aag, v, ox, oy)
                _draw_aag_centerlines(msp, cylinders, v, pbox, ox, oy, paper_scale)
                if section_view_data is not None and v == section_view_data.get("parent_view"):
                    _draw_cutting_plane_indicator(
                        msp, v,
                        section_view_data["cut_origin"],
                        section_view_data["cut_normal"],
                        pbox, ox, oy, paper_scale, label="A",
                    )
            view_silhouette_geom[v] = _collect_view_silhouette_geom(vd.get("visible") or [], ox, oy, tan_segs)
            view_entity_lists[v] = list(msp)[before_cnt:]

        # Place selected dimensions per view (supports multi-view per feature!)
        grouped_sels: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {v: [] for v in view_order}
        for sel in selections:
            intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
            if not intent:
                continue
            for tv in _resolve_selection_target_views(sel, intent):
                if tv in grouped_sels:
                    grouped_sels[tv].append((sel, intent))

        view_occupied_boxes: dict[str, list[tuple[float, float, float, float]]] = {}
        view_occupied_segs: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]] = {}
        for v, items in grouped_sels.items():
            if not items:
                continue
            ox, oy = view_offsets[v]
            pbox = view_part_bboxes[v]
            occupied_boxes: list[tuple[float, float, float, float]] = []
            view_occupied_boxes[v] = occupied_boxes
            occupied_dim_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
            view_occupied_segs[v] = occupied_dim_segs
            angular_wedges: list[tuple[tuple[float, float], float, float]] = []
            rail_counts: dict[str, int] = {}
            circ_angle_idx = 0
            anchor_lookup_v = (sec_proj_view or "right") if v == "section" else v
            sec_rot90 = bool(v == "section" and section_view_data is not None and section_view_data.get("rotate_90_ccw"))

            def _get_view_anchor(intent_obj: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
                ancs_m = intent_obj.get("anchors_by_view") or {}
                if v == "section":
                    sec_anc = ancs_m.get("section")
                    if (
                        isinstance(sec_anc, dict)
                        and sec_anc.get("section_source_view") == anchor_lookup_v
                        and bool(sec_anc.get("rotate_90_ccw")) == sec_rot90
                    ):
                        return sec_anc, False  # Already rotated by intent_builder if sec_rot90!
                    raw_a = ancs_m.get(anchor_lookup_v) or sec_anc
                    if raw_a is None:
                        return None, False
                    already_r = (raw_a is sec_anc) and bool(raw_a.get("rotate_90_ccw"))
                    return raw_a, (sec_rot90 and not already_r)
                return ancs_m.get(v), False

            def _render_order_key(pair: tuple[dict[str, Any], dict[str, Any]]) -> tuple[int, float]:
                anc, _ = _get_view_anchor(pair[1])
                anc = anc or {}
                m_str = str(anc.get("mode") or "TRUE_LINEAR")
                nom = float(pair[1].get("nominal_value") or 0.0)
                if m_str == "ANGULAR_RAYS":
                    return (0, -nom)
                if m_str in ("TRUE_LINEAR", "SIDE_LINEAR_DIAMETER"):
                    return (1, nom)
                return (2, nom)

            items.sort(key=_render_order_key)
            thin_side_overrides: dict[int, str] = {}
            _vw_cur = max(pbox[2] - pbox[0], 1e-6)
            _vh_cur = max(pbox[3] - pbox[1], 1e-6)
            is_thin_edge_view = (min(_vw_cur, _vh_cur) / max(_vw_cur, _vh_cur)) < 0.25
            if is_thin_edge_view:
                items, thin_side_overrides = _cap_and_balance_thin_view_linears(
                    items, anchor_lookup_v, pbox, max_per_side=6, rotate_90_ccw=sec_rot90
                )
            sec_vert_idx = 0
            sec_vert_total = 0
            if v == "section":
                for _s, _it in items:
                    _anc, _need_r = _get_view_anchor(_it)
                    if _need_r and _anc:
                        _anc = _rot90_ccw_anchor(_anc)
                    if _anc and str(_anc.get("mode") or "") == "TRUE_LINEAR" and _anc.get("p1") and _anc.get("p2"):
                        if abs(float(_anc["p2"][1]) - float(_anc["p1"][1])) > abs(float(_anc["p2"][0]) - float(_anc["p1"][0])) * 1.25:
                            sec_vert_total += 1

            drawn_diam_sigs: list[tuple[float, str]] = []
            drawn_linear_sigs: list[tuple[str, float, float, float, str, str, str]] = []
            thin_side_placed: dict[str, int] = {}
            v_span_max = max(pbox[2] - pbox[0], pbox[3] - pbox[1], 1.0)

            for sel, intent in items:
                anchor, need_rot = _get_view_anchor(intent)
                if v == "section" and str(intent.get("measurement_role") or "").upper() == "REVOLVED_ENVELOPE_OD":
                    c3 = intent.get("center_3d")
                    rad_v = float(intent.get("radius") or 0.0)
                    ax3 = intent.get("axis_dir")
                    if c3 and rad_v > 0.5 and ax3 and section_view_data is not None:
                        vnorm_s = section_view_data["cut_normal"]
                        rad_d = _unit((
                            ax3[1] * vnorm_s[2] - ax3[2] * vnorm_s[1],
                            ax3[2] * vnorm_s[0] - ax3[0] * vnorm_s[2],
                            ax3[0] * vnorm_s[1] - ax3[1] * vnorm_s[0],
                        ))
                        p_a = (c3[0] - rad_v * rad_d[0], c3[1] - rad_v * rad_d[1], c3[2] - rad_v * rad_d[2])
                        p_b = (c3[0] + rad_v * rad_d[0], c3[1] + rad_v * rad_d[1], c3[2] + rad_v * rad_d[2])
                        anchor = {
                            "mode": "SIDE_LINEAR_DIAMETER",
                            "p1": list(project_point(p_a, anchor_lookup_v)),
                            "p2": list(project_point(p_b, anchor_lookup_v)),
                        }
                        need_rot = sec_rot90
                if not anchor:
                    continue
                if need_rot:
                    anchor = _rot90_ccw_anchor(anchor)
                mode = str(anchor.get("mode") or "TRUE_LINEAR")

                # GAP-13 guard: never draw wide radial-band angle arcs across non-rotational rectangular parts
                if (
                    mode == "ANGULAR_RAYS"
                    and str(intent.get("source_layer") or "").upper() == "LAYER_2B_RADIAL"
                    and (not is_rot_sym)
                    and part_family.upper() not in ("IMPELLER_BLADE", "CASING_RING")
                ):
                    continue

                nom_val_r = round(float(intent.get("nominal_value") or 0.0), 2)
                _lbl_chk = str(sel.get("label") or intent.get("label") or "")
                _tc_chk = sel.get("tolerance_config") or {}
                _, _u_chk, _l_chk = _parse_tolerance_label(_lbl_chk, _tc_chk)
                _tol_sig = f"{round(_u_chk, 4) if _u_chk is not None else ''}/{round(_l_chk, 4) if _l_chk is not None else ''}"
                if mode in ("CIRCULAR_DIAMETER", "SIDE_LINEAR_DIAMETER"):
                    if any(abs(nom_val_r - dn) <= 0.05 and dt_s == _tol_sig for dn, dt_s in drawn_diam_sigs):
                        continue
                    drawn_diam_sigs.append((nom_val_r, _tol_sig))
                elif mode == "TRUE_LINEAR" and anchor.get("p1") and anchor.get("p2"):
                    _dx = abs(float(anchor["p2"][0]) - float(anchor["p1"][0]))
                    _dy = abs(float(anchor["p2"][1]) - float(anchor["p1"][1]))
                    _orient = "H" if _dx >= _dy * 1.35 else ("V" if _dy >= _dx * 1.35 else "O")
                    _mx = 0.5 * (float(anchor["p1"][0]) + float(anchor["p2"][0]))
                    _my = 0.5 * (float(anchor["p1"][1]) + float(anchor["p2"][1]))
                    _cur_iid = str(intent.get("intent_id") or "")
                    _cur_side = str(sel.get("side") or intent.get("default_side") or "TOP").upper()
                    _is_dup_lin = any(
                        so == _orient and st_s == _tol_sig and abs(sn - nom_val_r) <= max(0.05, nom_val_r * 0.008)
                        and (siid != _cur_iid or sside == _cur_side)
                        and (math.hypot(_mx - smx, _my - smy) <= 0.35 * v_span_max or nom_val_r >= 0.85 * v_span_max)
                        for so, sn, smx, smy, st_s, siid, sside in drawn_linear_sigs
                    )
                    if _is_dup_lin:
                        continue
                    drawn_linear_sigs.append((_orient, nom_val_r, _mx, _my, _tol_sig, _cur_iid, _cur_side))

                side = thin_side_overrides.get(id(sel)) or str(sel.get("side") or intent.get("default_side") or "TOP").upper()
                if sec_rot90 and id(sel) not in thin_side_overrides:
                    side = {"RIGHT": "TOP", "LEFT": "BOTTOM", "TOP": "LEFT", "BOTTOM": "RIGHT"}.get(side, side)
                if v == "section" and str(intent.get("measurement_role") or "").upper() == "REVOLVED_ENVELOPE_OD":
                    side = "BOTTOM" if intent.get("revolved_tag") == "bot_tip" else "TOP"
                elif v == "section" and mode == "SIDE_LINEAR_DIAMETER" and anchor.get("p1") and anchor.get("p2"):
                    my_sec = 0.5 * (float(anchor["p1"][1]) + float(anchor["p2"][1])) + oy
                    pcy_sec = 0.5 * (pbox[1] + pbox[3])
                    side = "TOP" if my_sec >= pcy_sec else "BOTTOM"
                elif v == "section" and mode == "TRUE_LINEAR" and sec_vert_total >= 4 and (not is_thin_edge_view) and anchor.get("p1") and anchor.get("p2"):
                    if abs(float(anchor["p2"][1]) - float(anchor["p1"][1])) > abs(float(anchor["p2"][0]) - float(anchor["p1"][0])) * 1.25:
                        side = "LEFT" if sec_vert_idx < (sec_vert_total // 2) else "RIGHT"
                        sec_vert_idx += 1
                if is_thin_edge_view and mode == "TRUE_LINEAR":
                    if thin_side_placed.get(side, 0) >= 6:
                        continue
                    thin_side_placed[side] = thin_side_placed.get(side, 0) + 1

                label = str(sel.get("label") or intent.get("label") or "")
                tol_cfg_sel = sel.get("tolerance_config") or {}
                is_ref_dim = bool(sel.get("is_reference") or str(tol_cfg_sel.get("mode") or "").upper() == "REFERENCE")
                pat_cnt = int(sel.get("pattern_count") or intent.get("pattern_count") or 1)
                cpk_sym = str(sel.get("cpk_symbol") or "").strip() or None
                is_crit_cpk = bool(sel.get("is_critical_cpk") or bool(cpk_sym))
                prefix_parsed, up_dev, lo_dev = _parse_tolerance_label(label, tol_cfg_sel)
                prefix = prefix_parsed or str(intent.get("default_prefix") or "")
                if pat_cnt >= 2 and not re.match(r"^\d+\s*[xX×-]", prefix):
                    if mode in ("CIRCULAR_DIAMETER", "SIDE_LINEAR_DIAMETER"):
                        prefix = f"{pat_cnt}x " + (prefix or "%%c")
                    elif mode == "TRUE_LINEAR":
                        prefix = f"{pat_cnt}-" + prefix
                meta = {
                    "intent_id": intent["intent_id"],
                    "view": v,
                    "side": side,
                    "render_mode": mode,
                    "is_reference": is_ref_dim,
                    "pattern_count": pat_cnt,
                    "cpk_symbol": cpk_sym,
                    "is_critical_cpk": is_crit_cpk,
                    "face_ids": intent.get("face_ids") or [],
                    "nominal": float(intent.get("nominal_value") or 0.0),
                }

                before_dim = len(msp)
                prev_occ_len = len(occupied_boxes)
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
                        is_reference=is_ref_dim, occupied_dim_segments=occupied_dim_segs,
                        angular_wedges=angular_wedges,
                    )
                elif mode in ("TRUE_LINEAR", "SIDE_LINEAR_DIAMETER"):
                    p1 = (float(anchor["p1"][0]) + ox, float(anchor["p1"][1]) + oy)
                    p2 = (float(anchor["p2"][0]) + ox, float(anchor["p2"][1]) + oy)
                    if mode == "SIDE_LINEAR_DIAMETER" and "%%c" not in prefix.lower():
                        prefix = "%%c" + prefix
                    r_key = f"{v}:{side}"
                    r_idx = rail_counts.get(r_key, 0)
                    rail_counts[r_key] = r_idx + 1
                    is_revolved_od_sec = (
                        mode == "SIDE_LINEAR_DIAMETER"
                        and str(intent.get("measurement_role") or "").upper() == "REVOLVED_ENVELOPE_OD"
                    )
                    _draw_linear_dimension_outside(
                        msp, p1, p2, part_bbox=pbox, side=side,
                        prefix=prefix, upper_dev=up_dev, lower_dev=lo_dev,
                        paper_scale=paper_scale, occupied_text_boxes=occupied_boxes,
                        rail_index=r_idx, metadata=meta,
                        is_reference=is_ref_dim,
                        occupied_dim_segments=occupied_dim_segs,
                        silhouette_pts=(view_silhouette_geom.get(v) if (mode == "TRUE_LINEAR" or is_revolved_od_sec) else None),
                    )
                elif mode == "ANGULAR_RAYS":
                    c = anchor.get("center") or [0.0, 0.0]
                    a0 = float(anchor.get("angle_start_deg") or 0.0)
                    a1 = float(anchor.get("angle_end_deg") or 30.0)
                    rad = float(anchor.get("radius") or (0.5 * (pbox[2] - pbox[0])))
                    r_anc = float(anchor["r_anchor"]) if anchor.get("r_anchor") is not None else None
                    c_xy = (c[0] + ox, c[1] + oy)
                    _draw_angular_dimension(
                        msp, c_xy, a0, a1, rad,
                        paper_scale=paper_scale, occupied_text_boxes=occupied_boxes, metadata=meta,
                        is_reference=is_ref_dim, pattern_count=pat_cnt,
                        part_bbox=pbox, occupied_dim_segments=occupied_dim_segs,
                        r_anchor=r_anc,
                    )
                    angular_wedges.append((c_xy, a0, a1))
                elif mode in ("RADIUS", "CHAMFER"):
                    inv_s = 1.0 / max(paper_scale, 0.05)
                    raw_hit = (float(anchor["p1"][0]) + ox, float(anchor["p1"][1]) + oy)
                    p_hit = _find_surface_silhouette_hit(
                        aag, intent.get("face_ids") or (), anchor_lookup_v, ox, oy, pbox, raw_hit,
                    )
                    if sec_rot90 and v == "section":
                        # Keep fallback aligned in rotated section space
                        p_hit = raw_hit
                    pcx = 0.5 * (pbox[0] + pbox[2])
                    pcy = 0.5 * (pbox[1] + pbox[3])
                    qx = "R" if p_hit[0] >= pcx else "L"
                    qy = "T" if p_hit[1] >= pcy else "B"
                    qkey = f"{v}:CALLOUT:{qx}{qy}"
                    r_idx = rail_counts.get(qkey, 0)
                    rail_counts[qkey] = r_idx + 1
                    txt_str = label or intent.get("label", "")
                    if pat_cnt >= 2 and not re.match(r"^\d+\s*[xX×-]", txt_str):
                        txt_str = f"{pat_cnt}-{txt_str}"
                    if is_ref_dim and not (txt_str.startswith("(") and txt_str.endswith(")")):
                        txt_str = f"({txt_str})"
                    txt_h = 2.4 * inv_s
                    txt_w = max(8.0, len(txt_str) * 1.9) * inv_s
                    land_dx = (10.0 * inv_s) if qx == "R" else (-10.0 * inv_s)
                    from .quality_audit import _segments_intersect_box
                    quad_order = [
                        (qx, qy),
                        ("L" if qx == "R" else "R", qy),
                        (qx, "B" if qy == "T" else "T"),
                        ("L" if qx == "R" else "R", "B" if qy == "T" else "T"),
                    ]
                    chosen_ex, chosen_ey, chosen_tx, chosen_land_dx = 0.0, 0.0, 0.0, land_dx
                    chosen_cbox: tuple[float, float, float, float] | None = None
                    best_penalty = 1e9
                    for q_i, (cqx, cqy) in enumerate(quad_order):
                        c_land = (10.0 * inv_s) if cqx == "R" else (-10.0 * inv_s)
                        for ring in range(4):
                            ox_off = (7.5 + ring * 3.8) * inv_s
                            oy_off = (6.5 + ring * 4.2) * inv_s
                            ex = (pbox[2] + ox_off) if cqx == "R" else (pbox[0] - ox_off)
                            ey = (pbox[3] + oy_off) if cqy == "T" else (pbox[1] - oy_off)
                            tx = (ex + 1.0 * inv_s) if cqx == "R" else (ex + c_land + 0.5 * inv_s)
                            cbox = (tx, ey + 0.6 * inv_s, tx + txt_w, ey + 0.9 * inv_s + txt_h)
                            ep = (ex, ey)
                            lp = (ex + c_land, ey)
                            box_ov = sum(1 for ob in occupied_boxes if _boxes_overlap(cbox, ob, pad=0.9 * inv_s))
                            ldr_cut = sum(
                                1 for ob in occupied_boxes
                                if _segments_intersect_box(p_hit, ep, ob) or _segments_intersect_box(ep, lp, ob)
                            )
                            txt_hit = sum(1 for s0, s1 in occupied_dim_segs if _segments_intersect_box(s0, s1, cbox))
                            pen = box_ov * 100.0 + txt_hit * 40.0 + ldr_cut * 20.0 + q_i * 3.0 + ring * 1.5
                            if pen < best_penalty:
                                best_penalty = pen
                                chosen_ex, chosen_ey, chosen_tx, chosen_land_dx = ex, ey, tx, c_land
                                chosen_cbox = cbox
                            if box_ov == 0 and ldr_cut == 0 and txt_hit == 0:
                                break
                        if best_penalty < 15.0:
                            break
                    if chosen_cbox is not None:
                        occupied_boxes.append(chosen_cbox)
                    msp.add_circle(p_hit, radius=0.45 * inv_s, dxfattribs={"layer": "DIM"})
                    msp.add_line(p_hit, (chosen_ex, chosen_ey), dxfattribs={"layer": "DIM"})
                    msp.add_line((chosen_ex, chosen_ey), (chosen_ex + chosen_land_dx, chosen_ey), dxfattribs={"layer": "DIM"})
                    msp.add_text(
                        txt_str,
                        dxfattribs={"insert": (chosen_tx, chosen_ey + 0.9 * inv_s), "height": txt_h, "layer": "DIM"},
                    )

                new_ents = list(msp)[before_dim:]
                view_entity_lists[v].extend(new_ents)
                for ne in new_ents:
                    if ne.dxftype() == "LINE":
                        occupied_dim_segs.append(((float(ne.dxf.start.x), float(ne.dxf.start.y)), (float(ne.dxf.end.x), float(ne.dxf.end.y))))
                    elif ne.dxftype() == "DIMENSION":
                        try:
                            for ve in ne.virtual_entities():
                                if ve.dxftype() == "LINE":
                                    occupied_dim_segs.append(((float(ve.dxf.start.x), float(ve.dxf.start.y)), (float(ve.dxf.end.x), float(ve.dxf.end.y))))
                        except Exception:
                            pass

                # GAP-11: Draw CPK hexagon (<A>/<01>) or FAI circle ((B)/(02)) cleanly adjacent to dimension text!
                if cpk_sym:
                    dim_tbox = occupied_boxes[-1] if len(occupied_boxes) > prev_occ_len else None
                    if dim_tbox is None:
                        for ne in new_ents:
                            if ne.dxftype() == "DIMENSION":
                                try:
                                    t_e = [ve for ve in ne.virtual_entities() if ve.dxftype() in ("TEXT", "MTEXT")]
                                    te_ext = bbox.extents(t_e)
                                    if te_ext.has_data:
                                        dim_tbox = (
                                            float(te_ext.extmin.x), float(te_ext.extmin.y),
                                            float(te_ext.extmax.x), float(te_ext.extmax.y),
                                        )
                                        break
                                except Exception:
                                    pass
                    badge_ents = _draw_cpk_symbol_badge(
                        msp,
                        dim_tbox,
                        cpk_sym,
                        is_critical_cpk=is_crit_cpk,
                        paper_scale=paper_scale,
                        occupied_text_boxes=occupied_boxes,
                        occupied_dim_segments=occupied_dim_segs,
                    )
                    if badge_ents:
                        view_entity_lists[v].extend(badge_ents)

        # GAP-11: Draw approved local process callouts on matching views without colliding with dimensions
        if approved_process_callouts:
            callout_cjk_style = ensure_cjk_note_style(doc)
            _draw_approved_process_callouts(
                msp,
                approved_process_callouts,
                view_order,
                view_part_bboxes,
                view_occupied_boxes,
                view_occupied_segs,
                view_entity_lists,
                paper_scale=paper_scale,
                cjk_style=callout_cjk_style,
                max_callouts=4,
            )

        # Compute actual Model Space extents per view (part + all exterior dimensions + CPK badges + callouts)
        vp_specs: list[dict[str, Any]] = []
        pad_model = 7.5 / max(paper_scale, 0.05)
        label_map = {
            "front": "FRONT VIEW",
            "back": "BACK VIEW",
            "top": "TOP VIEW",
            "bottom": "BOTTOM VIEW",
            "left": "LEFT VIEW",
            "right": "RIGHT VIEW",
            "section": "SECTION A-A",
        }
        for v in view_order:
            ext = bbox.extents(view_entity_lists[v])
            if not ext.has_data:
                continue
            ex0, ey0, ex1, ey1 = float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y)
            for ob in view_occupied_boxes.get(v) or ():
                ex0 = min(ex0, ob[0])
                ey0 = min(ey0, ob[1])
                ex1 = max(ex1, ob[2])
                ey1 = max(ey1, ob[3])
            mw = (ex1 - ex0) + 2.0 * pad_model
            mh = (ey1 - ey0) + 2.0 * pad_model
            pw = mw * paper_scale
            ph = mh * paper_scale
            vp_specs.append({
                "view": v,
                "label": label_map.get(v, v.upper()),
                "model_center": (0.5 * (ex0 + ex1), 0.5 * (ey0 + ey1)),
                "paper_size": (pw, ph),
            })

        packed = _layout_viewports_smart(
            [spec["paper_size"] for spec in vp_specs],
            zone_x0=13.0,
            zone_y0=52.0,
            zone_x1=407.0,
            zone_y1=283.0,
            gap_x=10.0,
            gap_y=13.0,
            notes_box=notes_avoid_box,
            avoid_boxes=fixed_avoid_boxes,
            view_names=[s["view"] for s in vp_specs],
        )
        # Fallback: at lowest standard scale, guarantee placement cleanly inside A3 inner frame
        if packed is None and attempt_idx == 0:
            packed = _layout_viewports_smart(
                [spec["paper_size"] for spec in vp_specs],
                zone_x0=13.0,
                zone_y0=52.0,
                zone_x1=407.0,
                zone_y1=265.0,
                gap_x=6.0,
                gap_y=8.0,
                notes_box=None,
                avoid_boxes=fixed_avoid_boxes,
                view_names=[s["view"] for s in vp_specs],
            )
            if packed is None:
                tot_w = sum(s["paper_size"][0] for s in vp_specs) + 8.0 * max(0, len(vp_specs) - 1)
                max_h = max((s["paper_size"][1] for s in vp_specs), default=1.0)
                k = min(388.0 / max(tot_w, 1.0), 205.0 / max(max_h, 1.0), 1.0)
                paper_scale = paper_scale * k
                for s in vp_specs:
                    s["paper_size"] = (s["paper_size"][0] * k, s["paper_size"][1] * k)
                packed = _layout_viewports_smart(
                    [s["paper_size"] for s in vp_specs],
                    zone_x0=13.0, zone_y0=52.0, zone_x1=407.0, zone_y1=265.0,
                    gap_x=6.0, gap_y=8.0, notes_box=None, avoid_boxes=fixed_avoid_boxes,
                    view_names=[s["view"] for s in vp_specs],
                )
        if packed is not None:
            layout_name, paper_centers = packed
            final_layout_strategy = layout_name
            for spec, p_center in zip(vp_specs, paper_centers):
                spec["paper_center"] = p_center

            sheet = _draw_industrial_sheet_and_title_block(
                doc,
                part_name=part_name,
                part_family=part_family,
                material_note=material_note,
                scale=paper_scale,
                viewports=vp_specs,
                drawing_notes=drawing_notes,
                general_tolerance_table=general_tolerance_table,
            )
            normalize_dxf_doc_for_cjk_render(doc)
            doc.saveas(str(final_dxf))

            # Dual Dark + Light Theme Export (default render_theme="dark"!)
            _export_themed_artifacts(doc, sheet, dark_svg, dark_pdf, dark_png, theme="dark", dpi=150)
            _export_themed_artifacts(doc, sheet, light_svg, light_pdf, light_png, theme="light", dpi=150)

            src_png = dark_png if eff_theme == "dark" else light_png
            src_svg = dark_svg if eff_theme == "dark" else light_svg
            src_pdf = light_pdf if light_pdf.is_file() else dark_pdf
            if src_png.is_file():
                shutil.copyfile(src_png, final_png)
            if src_svg.is_file():
                shutil.copyfile(src_svg, final_svg)
            if src_pdf.is_file():
                shutil.copyfile(src_pdf, final_pdf)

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

    rendered_views = list(view_order)
    files_dict: dict[str, str] = {
        "dxf": str(final_dxf.resolve()),
        "svg": str(final_svg.resolve()),
        "pdf": str(final_pdf.resolve()),
        "png": str(final_png.resolve()),
        "png_dark": str(dark_png.resolve()),
        "png_light": str(light_png.resolve()),
    }
    return {
        "success": bool(final_audit.get("passed")),
        "engine_version": "v3_aag_renderer",
        "layout_strategy": final_layout_strategy,
        "part_name": part_name,
        "render_theme": eff_theme,
        "rendered_views": rendered_views,
        "views": rendered_views,
        "paper_scale": paper_scale,
        "paper_scale_label": format_standard_scale(paper_scale),
        "files": files_dict,
        "audit": final_audit,
        "view_part_bboxes": {k: list(v) for k, v in final_view_boxes.items()},
    }
