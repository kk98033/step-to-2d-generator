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
from typing import Any, Mapping, Sequence

import ezdxf
from ezdxf import bbox
from ezdxf.addons.drawing import Frontend, RenderContext, config as ez_draw_config, layout as ez_draw_layout
from ezdxf.addons.drawing.svg import SVGBackend
from ezdxf.math import ConstructionArc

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
from .view_alignment import (
    DEFAULT_CANONICAL_FRAME,
    _frame_axes,
    apply_frame_rotation,
    canonical_view_basis,
    canonical_view_basis_dict,
    compute_canonical_frame,
    project_point_canonical,
)


CANONICAL_ORTHO_VIEWS: tuple[str, ...] = ("front", "back", "top", "bottom", "left", "right")
CANONICAL_VIEWS: tuple[str, ...] = ("front", "back", "top", "bottom", "left", "right", "section")


def _view_basis_6(
    view_name: str,
    canonical_frame: Mapping[str, Any] | None = None,
) -> dict[str, tuple[float, float, float]]:
    """Right-handed ISO/CNS third-angle OpenCASCADE gp_Ax2 basis for all 6 canonical views.

    Delegates directly to ``view_alignment.canonical_view_basis_dict`` as the single source of truth
    so ``top``/``bottom`` share horizontal width with ``front`` and ``left``/``right`` share vertical height.
    """
    return canonical_view_basis_dict(canonical_frame or DEFAULT_CANONICAL_FRAME, view_name)


def _project_point_6(
    point: Sequence[float],
    view_name: str,
    canonical_frame: Mapping[str, Any] | None = None,
) -> tuple[float, float]:
    """Project a 3D world point onto any of the 6 canonical orthographic views."""
    return project_point_canonical(point, canonical_frame or DEFAULT_CANONICAL_FRAME, view_name)


def _resolve_active_frame(
    shape: Any,
    aag: BRepAAG,
    analysis: Mapping[str, Any] | None,
    view_alignment_plan: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Resolve ``(base_frame, active_frame, effective_plan)`` without EVER double-applying rotation.

    ``view_alignment.align_3d_to_reference_views()`` returns ``canonical_axes`` ALREADY rotated by
    ``flip_front_back`` and ``front_rot_deg``. When ``canonical_axes`` is present we use it directly;
    only when a caller supplies ``flip_front_back``/``front_rot_deg`` WITHOUT ``canonical_axes`` do
    we apply ``apply_frame_rotation()`` onto ``base_frame``.
    """
    ana = analysis if isinstance(analysis, Mapping) else {}
    classification = ana.get("classification") if isinstance(ana.get("classification"), Mapping) else None
    raw_base = ana.get("canonical_frame")
    if isinstance(raw_base, Mapping) and all(k in raw_base for k in ("ex", "ey", "ez")):
        base_frame = dict(raw_base)
    else:
        base_frame = compute_canonical_frame(shape, aag, classification)

    raw_plan = view_alignment_plan if isinstance(view_alignment_plan, Mapping) else ana.get("view_alignment_plan")
    eff_plan = dict(raw_plan) if isinstance(raw_plan, Mapping) else {}

    canon_axes = eff_plan.get("canonical_axes")
    if isinstance(canon_axes, Mapping) and all(k in canon_axes for k in ("ex", "ey", "ez")):
        active_frame = dict(base_frame)
        active_frame["ex"] = list(canon_axes["ex"])
        active_frame["ey"] = list(canon_axes["ey"])
        active_frame["ez"] = list(canon_axes["ez"])
        if canon_axes.get("origin") is not None:
            active_frame["origin"] = list(canon_axes["origin"])
        if eff_plan.get("orientation_kind"):
            active_frame["orientation_kind"] = eff_plan["orientation_kind"]
    elif eff_plan and (bool(eff_plan.get("flip_front_back")) or int(eff_plan.get("front_rot_deg") or 0) % 360 != 0):
        active_frame = apply_frame_rotation(
            base_frame,
            flip_front_back=bool(eff_plan.get("flip_front_back")),
            front_rot_deg=int(eff_plan.get("front_rot_deg") or 0),
        )
    else:
        active_frame = dict(base_frame)

    return base_frame, active_frame, eff_plan


def _frames_differ(frame_a: Mapping[str, Any], frame_b: Mapping[str, Any]) -> bool:
    ax_a = _frame_axes(frame_a)
    ax_b = _frame_axes(frame_b)
    for k in range(4):
        for j in range(3):
            if abs(ax_a[k][j] - ax_b[k][j]) > 1e-4:
                return True
    return False


def _reproject_intent_for_frame(
    intent: Mapping[str, Any],
    base_frame: Mapping[str, Any],
    active_frame: Mapping[str, Any],
) -> dict[str, Any]:
    """Return a shallow copy of ``intent`` whose ``anchors_by_view`` are 0.000 mm exact in ``active_frame``.

    - Intents with 3D anchors (``center_3d``/``axis_dir``/``radius`` or ``p1_3d``/``p2_3d``) are
      re-projected directly from 3D via ``project_point_canonical(pt3d, active_frame, view_name)``.
    - 2D-only intents (e.g. ``LAYER_2B_RADIAL`` or ``PLANAR_DIHEDRAL``) are mapped via the exact
      orthogonal 2D basis transform between matching view planes of ``base_frame`` and ``active_frame``.
    """
    out = dict(intent)
    orig_ancs = dict(intent.get("anchors_by_view") or {})
    if not _frames_differ(base_frame, active_frame):
        return out

    dt = str(intent.get("dim_type") or "").upper()
    nom = float(intent.get("nominal_value") or 0.0)
    c3 = intent.get("center_3d")
    ax3 = intent.get("axis_dir")
    rad = intent.get("radius")
    p1_3 = intent.get("p1_3d")
    p2_3 = intent.get("p2_3d")

    new_ancs: dict[str, dict[str, Any]] = {}

    if dt == "DIAMETER" and c3 is not None and ax3 is not None and rad is not None and float(rad) > 1e-5:
        r_f = float(rad)
        ax_u = _unit((float(ax3[0]), float(ax3[1]), float(ax3[2])))
        c3_t = (float(c3[0]), float(c3[1]), float(c3[2]))
        for vn in CANONICAL_ORTHO_VIEWS:
            vdir, _ur, _vu = canonical_view_basis(active_frame, vn)
            align = abs(_dot(ax_u, vdir))
            c2 = project_point_canonical(c3_t, active_frame, vn)
            if align >= 0.995:
                new_ancs[vn] = {
                    "mode": "CIRCULAR_DIAMETER",
                    "center": [c2[0], c2[1]],
                    "radius": r_f,
                    "p1": [c2[0] - r_f, c2[1]],
                    "p2": [c2[0] + r_f, c2[1]],
                    "projected_length": 2.0 * r_f,
                }
            elif align <= 0.08:
                ax_end = (c3_t[0] + ax_u[0], c3_t[1] + ax_u[1], c3_t[2] + ax_u[2])
                p_ax = project_point_canonical(ax_end, active_frame, vn)
                dx, dy = p_ax[0] - c2[0], p_ax[1] - c2[1]
                ax_len = math.hypot(dx, dy)
                if ax_len > 1e-6:
                    px, py = -dy / ax_len, dx / ax_len
                    new_ancs[vn] = {
                        "mode": "SIDE_LINEAR_DIAMETER",
                        "center": [c2[0], c2[1]],
                        "radius": r_f,
                        "p1": [c2[0] - r_f * px, c2[1] - r_f * py],
                        "p2": [c2[0] + r_f * px, c2[1] + r_f * py],
                        "projected_length": 2.0 * r_f,
                    }
    elif dt in ("LINEAR", "RADIUS", "CHAMFER") and p1_3 is not None and p2_3 is not None:
        p1_t = (float(p1_3[0]), float(p1_3[1]), float(p1_3[2]))
        p2_t = (float(p2_3[0]), float(p2_3[1]), float(p2_3[2]))
        for vn in CANONICAL_ORTHO_VIEWS:
            q1 = project_point_canonical(p1_t, active_frame, vn)
            q2 = project_point_canonical(p2_t, active_frame, vn)
            proj_len = math.hypot(q2[0] - q1[0], q2[1] - q1[1])
            if dt in ("RADIUS", "CHAMFER"):
                if nom > 1e-6:
                    new_ancs[vn] = {
                        "mode": dt,
                        "p1": [q1[0], q1[1]],
                        "p2": [q2[0], q2[1]],
                        "projected_length": proj_len,
                    }
            elif nom > 1e-6 and abs(proj_len - nom) <= max(0.04, nom * 0.018):
                new_ancs[vn] = {
                    "mode": "TRUE_LINEAR",
                    "p1": [q1[0], q1[1]],
                    "p2": [q2[0], q2[1]],
                    "projected_length": proj_len,
                }
        # Preserve explicit axis-locked HOLE_PATTERN_SPAN restriction if intent only allowed hole-axis views
        if str(intent.get("measurement_role") or "").upper() == "HOLE_PATTERN_SPAN" and ax3 is not None:
            ax_u = _unit((float(ax3[0]), float(ax3[1]), float(ax3[2])))
            new_ancs = {
                vn: anc for vn, anc in new_ancs.items()
                if abs(_dot(ax_u, canonical_view_basis(active_frame, vn)[0])) >= 0.90
            }
    else:
        # Exact 2D plane-basis transform for 2D-anchored intents (ANGULAR_RAYS / radial patterns / dihedral)
        _, _, _, orig_b = _frame_axes(base_frame)
        _, _, _, orig_a = _frame_axes(active_frame)
        dp_o = (orig_b[0] - orig_a[0], orig_b[1] - orig_a[1], orig_b[2] - orig_a[2])
        for vn_a in CANONICAL_ORTHO_VIEWS:
            vdir_a, u_a, v_a = canonical_view_basis(active_frame, vn_a)
            matched_b: tuple[str, tuple[float, float, float], tuple[float, float, float], bool] | None = None
            for vn_b, anc_b in orig_ancs.items():
                if vn_b not in CANONICAL_ORTHO_VIEWS or not isinstance(anc_b, Mapping):
                    continue
                vdir_b, u_b, v_b = canonical_view_basis(base_frame, vn_b)
                d_n = _dot(vdir_b, vdir_a)
                if d_n > 0.99:
                    matched_b = (vn_b, u_b, v_b, False)
                    break
                if d_n < -0.99 and matched_b is None:
                    matched_b = (vn_b, u_b, v_b, True)
            if matched_b is None:
                continue
            vn_b, u_b, v_b, is_mirrored = matched_b
            anc_b = orig_ancs[vn_b]
            m00, m01 = _dot(u_b, u_a), _dot(v_b, u_a)
            m10, m11 = _dot(u_b, v_a), _dot(v_b, v_a)
            tu, tv = _dot(dp_o, u_a), _dot(dp_o, v_a)

            def _xform_pt(pt: Sequence[float]) -> list[float]:
                ub, vb = float(pt[0]), float(pt[1])
                return [tu + m00 * ub + m01 * vb, tv + m10 * ub + m11 * vb]

            def _xform_ang(deg: float) -> float:
                r = math.radians(deg)
                dx_b, dy_b = math.cos(r), math.sin(r)
                return math.degrees(math.atan2(m10 * dx_b + m11 * dy_b, m00 * dx_b + m01 * dy_b)) % 360.0

            anc_new = dict(anc_b)
            if anc_new.get("center") is not None:
                anc_new["center"] = _xform_pt(anc_new["center"])
            if anc_new.get("p1") is not None:
                anc_new["p1"] = _xform_pt(anc_new["p1"])
            if anc_new.get("p2") is not None:
                anc_new["p2"] = _xform_pt(anc_new["p2"])
            if "angle_start_deg" in anc_new and "angle_end_deg" in anc_new:
                a0_new = _xform_ang(float(anc_new["angle_start_deg"]))
                a1_new = _xform_ang(float(anc_new["angle_end_deg"]))
                if is_mirrored:
                    a0_new, a1_new = a1_new, a0_new
                sweep = (a1_new - a0_new) % 360.0
                anc_new["angle_start_deg"] = round(a0_new, 3)
                anc_new["angle_end_deg"] = round(a0_new + sweep, 3)
            new_ancs[vn_a] = anc_new

    if new_ancs:
        out["anchors_by_view"] = new_ancs
        out["supported_views"] = list(new_ancs.keys())
        out["available_views"] = list(new_ancs.keys())
        # Keep front/back face_side consistent if front/back flipped
        _, _, ez_b, _ = _frame_axes(base_frame)
        _, _, ez_a, _ = _frame_axes(active_frame)
        if _dot(ez_b, ez_a) < -0.5:
            fs = str(out.get("face_side") or "").lower()
            if fs == "front":
                out["face_side"] = "back"
            elif fs == "back":
                out["face_side"] = "front"
    return out


class V3ViewProjector(ViewProjector):
    """6-face ISO/CNS third-angle canonical HLR projector driven by ``view_alignment.canonical_view_basis``."""

    def __init__(self, canonical_frame: Mapping[str, Any] | None = None):
        self.canonical_frame: dict[str, Any] = (
            dict(canonical_frame) if isinstance(canonical_frame, Mapping) else dict(DEFAULT_CANONICAL_FRAME)
        )

    def project(self, shape: Any, view_name: str):
        from OCC.Core.HLRAlgo import HLRAlgo_Projector
        from OCC.Core.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
        from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

        vn = str(view_name or "front").lower()
        vdir, uright, _vup = canonical_view_basis(self.canonical_frame, vn)
        _, _, _, origin = _frame_axes(self.canonical_frame)
        ax2 = gp_Ax2(gp_Pnt(*origin), gp_Dir(*vdir), gp_Dir(*uright))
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


# Keep module-level aliases pointing to 6-face canonical implementations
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


def _is_full_circle_hlr_edge(edge: Mapping[str, Any]) -> tuple[bool, float]:
    """Return ``(truly_full_circle, angular_span_deg)`` for an HLR ``circle`` edge dict."""
    r = float(edge.get("radius") or 0.0)
    if r <= 1e-4:
        return False, 0.0
    cx, cy = edge["center"]
    is_arc = bool(edge.get("is_arc"))
    pts = edge.get("points") or []
    span_deg = 360.0 if not is_arc else 0.0
    if len(pts) >= 3:
        angs = [math.degrees(math.atan2(p[1] - cy, p[0] - cx)) for p in pts]
        unwrapped = [angs[0]]
        for a_cur in angs[1:]:
            da = ((a_cur - unwrapped[-1] + 180.0) % 360.0) - 180.0
            unwrapped.append(unwrapped[-1] + da)
        span_deg = abs(max(unwrapped) - min(unwrapped))
        end_gap = math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1])
        truly_full = (not is_arc) and end_gap <= max(0.35, r * 0.08) and span_deg >= 325.0
        return truly_full, span_deg
    return (not is_arc), span_deg


def _clean_hlr_edges(
    edges: Sequence[dict[str, Any]],
    *,
    part_max_dim: float | None = None,
    chain_tol: float = 0.18,
    dedupe_tol: float = 0.05,
) -> list[dict[str, Any]]:
    """Universal HLR micro-speckle & duplicate cleaner with continuous polyline chaining.

    1. Preserves all valid closed circles (never drops small holes) and deduplicates coincident ones.
    2. Deduplicates coincident open segments within ``dedupe_tol`` (0.05 mm).
    3. Chains contiguous open ``line``/``spline``/micro-arc fragments whose endpoints are within
       ``chain_tol`` (0.18 mm) into continuous polylines so genuine tessellated curves stay unbroken.
    4. Drops isolated non-closed micro-speckle fragments whose total length AND bounding diagonal
       are both ``< max(0.35, 0.004 * part_max_dim)`` (plus degenerate <0.22 mm HLR speck loops).
    """
    if not edges:
        return []

    if part_max_dim is None or part_max_dim <= 1e-4:
        xs: list[float] = []
        ys: list[float] = []
        for e in edges:
            et = e.get("type")
            if et == "line" and e.get("p1") and e.get("p2"):
                xs.extend((float(e["p1"][0]), float(e["p2"][0])))
                ys.extend((float(e["p1"][1]), float(e["p2"][1])))
            elif et == "circle" and e.get("center"):
                cx, cy = float(e["center"][0]), float(e["center"][1])
                r = float(e.get("radius") or 0.0)
                xs.extend((cx - r, cx + r))
                ys.extend((cy - r, cy + r))
            elif e.get("points"):
                for p in e["points"]:
                    xs.append(float(p[0]))
                    ys.append(float(p[1]))
        part_max_dim = max(
            (max(xs) - min(xs)) if xs else 10.0,
            (max(ys) - min(ys)) if ys else 10.0,
            1.0,
        )

    min_frag_len = max(0.35, min(0.75, 0.004 * float(part_max_dim)))

    kept_circles: list[dict[str, Any]] = []
    seen_full_circles: list[tuple[float, float, float]] = []
    kept_arcs: list[dict[str, Any]] = []
    arc_end_buckets: dict[tuple[int, int], list[tuple[float, float]]] = {}
    raw_frags: list[list[tuple[float, float]]] = []

    def _add_arc_end(pt: tuple[float, float]) -> None:
        gx, gy = int(math.floor(pt[0] / 0.25)), int(math.floor(pt[1] / 0.25))
        arc_end_buckets.setdefault((gx, gy), []).append(pt)

    def _near_kept_arc_end(pt: tuple[float, float], tol: float = 0.20) -> bool:
        gx, gy = int(math.floor(pt[0] / 0.25)), int(math.floor(pt[1] / 0.25))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for ap in arc_end_buckets.get((gx + dx, gy + dy), ()):
                    if math.hypot(pt[0] - ap[0], pt[1] - ap[1]) <= tol:
                        return True
        return False

    for edge in edges:
        et = edge.get("type")
        if et == "circle":
            r = float(edge.get("radius") or 0.0)
            if r <= 1e-4:
                continue
            cx, cy = float(edge["center"][0]), float(edge["center"][1])
            truly_full, span_deg = _is_full_circle_hlr_edge(edge)
            if truly_full:
                if any(
                    math.hypot(cx - scx, cy - scy) <= dedupe_tol and abs(r - sr) <= dedupe_tol
                    for scx, scy, sr in seen_full_circles
                ):
                    continue
                seen_full_circles.append((cx, cy, r))
                kept_circles.append(edge)
            else:
                pts = [(float(p[0]), float(p[1])) for p in (edge.get("points") or [])]
                arc_len = (
                    sum(math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1]) for k in range(len(pts) - 1))
                    if len(pts) >= 2
                    else r * math.radians(span_deg)
                )
                if len(pts) >= 3 and arc_len >= min_frag_len:
                    kept_arcs.append(edge)
                    _add_arc_end(pts[0])
                    _add_arc_end(pts[-1])
                elif len(pts) >= 2 and arc_len > 1e-4:
                    # Feed tiny partial arc fragments into polyline chaining so connected fillets stay whole
                    # while isolated micro-arc speckles are cleanly dropped.
                    raw_frags.append(pts)
        elif et == "line":
            p1, p2 = edge.get("p1"), edge.get("p2")
            if p1 is not None and p2 is not None:
                a = (float(p1[0]), float(p1[1]))
                b = (float(p2[0]), float(p2[1]))
                if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-4:
                    raw_frags.append([a, b])
        elif et == "spline":
            pts = [(float(p[0]), float(p[1])) for p in (edge.get("points") or [])]
            if len(pts) >= 2:
                # Strip consecutive identical vertices
                clean_pts = [pts[0]]
                for p in pts[1:]:
                    if math.hypot(p[0] - clean_pts[-1][0], p[1] - clean_pts[-1][1]) > 1e-4:
                        clean_pts.append(p)
                if len(clean_pts) >= 2:
                    raw_frags.append(clean_pts)

    # Step 1: O(N) spatial-hash deduplication of coincident open fragments within dedupe_tol (0.05 mm)
    deduped_frags: list[list[tuple[float, float]]] = []
    seg_buckets: dict[tuple[int, int], list[tuple[tuple[float, float], tuple[float, float], tuple[float, float], float]]] = {}
    cell_d = max(dedupe_tol * 2.5, 0.12)
    for pts in raw_frags:
        p_s, p_e = pts[0], pts[-1]
        p_m = pts[len(pts) // 2]
        fl = sum(math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1]) for k in range(len(pts) - 1))
        if fl <= 1e-4:
            continue
        mx, my = 0.5 * (p_s[0] + p_e[0]), 0.5 * (p_s[1] + p_e[1])
        gx, gy = int(math.floor(mx / cell_d)), int(math.floor(my / cell_d))
        is_dup = False
        for dx in (-1, 0, 1):
            if is_dup:
                break
            for dy in (-1, 0, 1):
                for os_, oe_, om_, ol_ in seg_buckets.get((gx + dx, gy + dy), ()):
                    if abs(fl - ol_) > max(dedupe_tol * 1.5, 0.02 * fl):
                        continue
                    same_dir = (
                        math.hypot(p_s[0] - os_[0], p_s[1] - os_[1]) <= dedupe_tol
                        and math.hypot(p_e[0] - oe_[0], p_e[1] - oe_[1]) <= dedupe_tol
                    )
                    rev_dir = (
                        math.hypot(p_s[0] - oe_[0], p_s[1] - oe_[1]) <= dedupe_tol
                        and math.hypot(p_e[0] - os_[0], p_e[1] - os_[1]) <= dedupe_tol
                    )
                    if (same_dir or rev_dir) and math.hypot(p_m[0] - om_[0], p_m[1] - om_[1]) <= max(dedupe_tol * 2.0, 0.12):
                        is_dup = True
                        break
        if not is_dup:
            seg_buckets.setdefault((gx, gy), []).append((p_s, p_e, p_m, fl))
            deduped_frags.append(pts)

    # Step 2: O(N) spatial-hash endpoint chaining of contiguous open fragments within chain_tol (0.18 mm)
    n_f = len(deduped_frags)
    cell_c = max(chain_tol * 1.2, 0.22)
    ep_grid: dict[tuple[int, int], list[tuple[int, int]]] = {}  # (frag_idx, end_id: 0=start, 1=end)

    def _is_frag_closed(pts: list[tuple[float, float]]) -> bool:
        return len(pts) >= 3 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= max(chain_tol, 0.22)

    for idx_f, pts in enumerate(deduped_frags):
        if _is_frag_closed(pts):
            continue
        for end_id, ep in ((0, pts[0]), (1, pts[-1])):
            gx, gy = int(math.floor(ep[0] / cell_c)), int(math.floor(ep[1] / cell_c))
            ep_grid.setdefault((gx, gy), []).append((idx_f, end_id))

    used = [False] * n_f
    chained_polys: list[list[tuple[float, float]]] = []

    def _find_next(pt: tuple[float, float], prev_pt: tuple[float, float]) -> tuple[int, int] | None:
        gx, gy = int(math.floor(pt[0] / cell_c)), int(math.floor(pt[1] / cell_c))
        tdx, tdy = pt[0] - prev_pt[0], pt[1] - prev_pt[1]
        tlen = math.hypot(tdx, tdy)
        best: tuple[float, int, int] | None = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for fi, eid in ep_grid.get((gx + dx, gy + dy), ()):
                    if used[fi]:
                        continue
                    fpts = deduped_frags[fi]
                    ep = fpts[0] if eid == 0 else fpts[-1]
                    d = math.hypot(ep[0] - pt[0], ep[1] - pt[1])
                    if d > chain_tol:
                        continue
                    # Prefer closest endpoint, breaking near-ties by smooth tangent alignment
                    ang_pen = 0.0
                    if tlen > 1e-5:
                        nxt = fpts[1] if eid == 0 else fpts[-2]
                        ndx, ndy = nxt[0] - ep[0], nxt[1] - ep[1]
                        nlen = math.hypot(ndx, ndy)
                        if nlen > 1e-5:
                            cos_t = (tdx * ndx + tdy * ndy) / (tlen * nlen)
                            ang_pen = (1.0 - cos_t) * 0.03
                    score = d + ang_pen
                    if best is None or score < best[0]:
                        best = (score, fi, eid)
        return (best[1], best[2]) if best is not None else None

    for i in range(n_f):
        if used[i]:
            continue
        used[i] = True
        chain = list(deduped_frags[i])
        if _is_frag_closed(chain):
            chained_polys.append(chain)
            continue
        # Extend forward from chain[-1]
        while len(chain) >= 2:
            if _is_frag_closed(chain):
                break
            hit = _find_next(chain[-1], chain[-2])
            if hit is None:
                break
            fi, eid = hit
            used[fi] = True
            seg = deduped_frags[fi]
            if eid == 1:
                seg = list(reversed(seg))
            if math.hypot(chain[-1][0] - seg[0][0], chain[-1][1] - seg[0][1]) <= 1e-3:
                chain.extend(seg[1:])
            else:
                chain.extend(seg)
        # Extend backward from chain[0]
        while len(chain) >= 2 and not _is_frag_closed(chain):
            hit = _find_next(chain[0], chain[1])
            if hit is None:
                break
            fi, eid = hit
            used[fi] = True
            seg = deduped_frags[fi]
            if eid == 0:
                seg = list(reversed(seg))
            if math.hypot(chain[0][0] - seg[-1][0], chain[0][1] - seg[-1][1]) <= 1e-3:
                chain = seg[:-1] + chain
            else:
                chain = seg + chain
        chained_polys.append(chain)

    # Step 3: Drop isolated non-closed micro-speckle fragments & tiny degenerate closed HLR specks
    min_closed_diag = max(0.22, 0.002 * float(part_max_dim))
    min_closed_len = max(0.55, 0.005 * float(part_max_dim))

    cleaned: list[dict[str, Any]] = []
    cleaned.extend(kept_circles)
    cleaned.extend(kept_arcs)
    for pts in chained_polys:
        if len(pts) < 2:
            continue
        l_poly = sum(math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1]) for k in range(len(pts) - 1))
        xs_p = [p[0] for p in pts]
        ys_p = [p[1] for p in pts]
        diag_poly = math.hypot(max(xs_p) - min(xs_p), max(ys_p) - min(ys_p))
        is_closed = _is_frag_closed(pts)
        if not is_closed:
            if l_poly < min_frag_len and diag_poly < min_frag_len:
                # Keep ONLY if it forms a genuine bridge touching kept arcs at BOTH ends
                if not (_near_kept_arc_end(pts[0]) and _near_kept_arc_end(pts[-1])):
                    continue
        else:
            if diag_poly < min_closed_diag and l_poly < min_closed_len:
                continue
        if len(pts) == 2:
            cleaned.append({"type": "line", "p1": pts[0], "p2": pts[1]})
        else:
            cleaned.append({"type": "spline", "points": pts})
    return cleaned


def _draw_hlr_edges(
    msp: Any,
    edges: Sequence[dict[str, Any]],
    ox: float,
    oy: float,
    layer: str,
    *,
    part_max_dim: float | None = None,
) -> tuple[int, int]:
    """Draw cleaned projected HLR edges in 1:1 mm preserving native CIRCLE and ARC entities."""
    cleaned_edges = _clean_hlr_edges(edges, part_max_dim=part_max_dim)
    circle_arcs = 0
    total = 0
    for edge in cleaned_edges:
        etype = edge.get("type")
        if etype == "line":
            p1, p2 = edge["p1"], edge["p2"]
            if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-4:
                msp.add_line((p1[0] + ox, p1[1] + oy), (p2[0] + ox, p2[1] + oy), dxfattribs={"layer": layer})
                total += 1
        elif etype == "circle":
            r = float(edge.get("radius") or 0.0)
            cx, cy = edge["center"]
            pts = edge.get("points") or []
            truly_full_circle, pts_span = _is_full_circle_hlr_edge(edge)
            if truly_full_circle:
                msp.add_circle((cx + ox, cy + oy), r, dxfattribs={"layer": layer})
                circle_arcs += 1
                total += 1
            elif r > 1e-4 and len(pts) >= 3:
                try:
                    p_start = (pts[0][0] + ox, pts[0][1] + oy)
                    p_mid = (pts[len(pts) // 2][0] + ox, pts[len(pts) // 2][1] + oy)
                    p_end = (pts[-1][0] + ox, pts[-1][1] + oy)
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
    *,
    canonical_frame: Mapping[str, Any] | None = None,
    visible_edges: Sequence[dict[str, Any]] = (),
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Draw ONLY sharp/conical fillet transitions (``CONE-TORUS``) on side views of revolved parts,
    strictly hiding smooth G1 ``CYLINDER-TORUS`` tangent lines (matching AutoCAD/SolidWorks drafting)
    and suppressing any duplicate transverse line within ``<= max(0.25, 0.015 * axial_len)``.
    """
    vb = _view_basis_6(view_name, canonical_frame)
    vdir = _unit(vb["normal"])
    drawn_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    drawn_stations: list[tuple[tuple[float, float], float, float]] = []  # (ax2_u, axial_coord, radius)

    # Precompute 3D bbox corners for exact axial length along each candidate axis
    b0, b1 = aag.bbox_min, aag.bbox_max
    bbox_corners = [
        (x, y, z)
        for x in (b0[0], b1[0])
        for y in (b0[1], b1[1])
        for z in (b0[2], b1[2])
    ]

    for edge in getattr(aag, "edges", ()):
        if edge.curve_type != "CIRCLE" or edge.circle_center is None or not edge.circle_radius:
            continue
        fa = aag.faces.get(edge.face_a)
        fb = aag.faces.get(edge.face_b)
        if fa is None or fb is None:
            continue
        types = {fa.surface_type, fb.surface_type}
        # Strictly suppress smooth G1 CYLINDER-TORUS tangent circles (HLR silhouette already shows fillet!)
        if types != {"TORUS", "CONE"}:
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
        c2 = _project_point_6(c3, view_name, canonical_frame)
        ax_u = _unit(ax)
        p_ax2 = _project_point_6((c3[0] + ax_u[0], c3[1] + ax_u[1], c3[2] + ax_u[2]), view_name, canonical_frame)
        adx, ady = p_ax2[0] - c2[0], p_ax2[1] - c2[1]
        alen = math.hypot(adx, ady)
        if alen < 1e-4:
            continue
        ax2_u = (adx / alen, ady / alen)
        # Perpendicular radial direction in 2D view plane
        rx, ry = -ax2_u[1], ax2_u[0]
        cx, cy = c2[0] + ox, c2[1] + oy

        # Compute axial extent of part along ax_u for universal proximity suppression threshold
        ax_vals = [_dot(corner, ax_u) for corner in bbox_corners]
        axial_len = max(max(ax_vals) - min(ax_vals), 1.0)
        min_sep = max(0.25, 0.015 * axial_len)
        cand_station = c2[0] * ax2_u[0] + c2[1] * ax2_u[1]

        # Dedupe split 180° seam halves or nearby transitions along the same axis
        if any(
            abs(ax2_u[0] * pax[0] + ax2_u[1] * pax[1]) >= 0.96
            and abs(cand_station - pst) <= min_sep
            for pax, pst, _pr in drawn_stations
        ):
            continue

        # Suppress if an existing HLR transverse edge already sits within <= min_sep at this axial station
        near_existing_hlr = False
        for he in visible_edges:
            if he.get("type") != "line" or not he.get("p1") or not he.get("p2"):
                continue
            hp1, hp2 = he["p1"], he["p2"]
            hdx, hdy = float(hp2[0]) - float(hp1[0]), float(hp2[1]) - float(hp1[1])
            hlen = math.hypot(hdx, hdy)
            if hlen < max(0.30, r * 0.45):
                continue
            # Check if segment is transverse (perpendicular to projected revolution axis)
            if abs((hdx / hlen) * ax2_u[0] + (hdy / hlen) * ax2_u[1]) > 0.22:
                continue
            h_mid_x, h_mid_y = 0.5 * (float(hp1[0]) + float(hp2[0])), 0.5 * (float(hp1[1]) + float(hp2[1]))
            h_st = h_mid_x * ax2_u[0] + h_mid_y * ax2_u[1]
            # Check transverse proximity to axis centerline too
            perp_d = abs((h_mid_x - c2[0]) * rx + (h_mid_y - c2[1]) * ry)
            if abs(h_st - cand_station) <= min_sep and perp_d <= max(r * 1.25, 1.0):
                near_existing_hlr = True
                break
        if near_existing_hlr:
            continue

        drawn_stations.append((ax2_u, cand_station, r))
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
    *,
    canonical_frame: Mapping[str, Any] | None = None,
    rotate_90_ccw: bool = False,
    flip_y: bool = False,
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
                    p2 = _project_point_6((p3.X(), p3.Y(), p3.Z()), view_name, canonical_frame)
                    if rotate_90_ccw:
                        p2 = _rot90_ccw_pt(p2)
                    if flip_y:
                        p2 = _flip_y_pt(p2)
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


def _flip_y_pt(pt: Sequence[float]) -> tuple[float, float]:
    return (float(pt[0]), -float(pt[1]))


def _flip_y_edge(edge: dict[str, Any]) -> dict[str, Any]:
    out = dict(edge)
    if out.get("p1") is not None:
        out["p1"] = list(_flip_y_pt(out["p1"]))
    if out.get("p2") is not None:
        out["p2"] = list(_flip_y_pt(out["p2"]))
    if out.get("center") is not None:
        out["center"] = list(_flip_y_pt(out["center"]))
    if out.get("points"):
        pts_f = [list(_flip_y_pt(p)) for p in out["points"]]
        if out.get("type") == "circle":
            pts_f = list(reversed(pts_f))
        out["points"] = pts_f
    if out.get("type") == "arc":
        a0 = float(out.get("start_angle", 0.0))
        a1 = float(out.get("end_angle", 360.0))
        out["start_angle"] = (-a1) % 360.0
        out["end_angle"] = (-a0) % 360.0
    return out


def _flip_y_anchor(anchor: dict[str, Any]) -> dict[str, Any]:
    out = dict(anchor)
    if out.get("p1") is not None:
        out["p1"] = list(_flip_y_pt(out["p1"]))
    if out.get("p2") is not None:
        out["p2"] = list(_flip_y_pt(out["p2"]))
    if out.get("center") is not None:
        out["center"] = list(_flip_y_pt(out["center"]))
    if "angle_start_deg" in out and "angle_end_deg" in out:
        a0 = float(out["angle_start_deg"])
        a1 = float(out["angle_end_deg"])
        out["angle_start_deg"] = (-a1) % 360.0
        out["angle_end_deg"] = (-a0) % 360.0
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
    flip_y: bool = False,
    canonical_frame: Mapping[str, Any] | None = None,
) -> int:
    """Draw engineering dash-dot centerlines & crosshairs driven strictly by AAG cylinders."""
    basis = _view_basis_6(view_name, canonical_frame)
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
        c2 = _project_point_6(cyl.center, view_name, canonical_frame)
        if rotate_90_ccw:
            c2 = _rot90_ccw_pt(c2)
        if flip_y:
            c2 = _flip_y_pt(c2)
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
            p0 = _project_point_6(cyl.endpoint_3d(cyl.axial_min), view_name, canonical_frame)
            p1 = _project_point_6(cyl.endpoint_3d(cyl.axial_max), view_name, canonical_frame)
            if rotate_90_ccw:
                p0 = _rot90_ccw_pt(p0)
                p1 = _rot90_ccw_pt(p1)
            if flip_y:
                p0 = _flip_y_pt(p0)
                p1 = _flip_y_pt(p1)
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
    """Project views via exact canonical HLR with automatic PolyHLR & direct-edge fallback."""
    frame = getattr(vp, "canonical_frame", None) or DEFAULT_CANONICAL_FRAME
    projected = vp.project_all_views(shape, view_names=list(view_names))
    for vn in view_names:
        vd = projected.get(vn) or {}
        if len(vd.get("visible") or []) >= 2:
            continue
        # Fallback 1: OpenCASCADE HLRBRep_PolyAlgo (triangulated HLR) using exact canonical gp_Ax2
        vis_edges: list[dict[str, Any]] = []
        hid_edges: list[dict[str, Any]] = []
        try:
            from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
            from OCC.Core.HLRAlgo import HLRAlgo_Projector
            from OCC.Core.HLRBRep import HLRBRep_PolyAlgo, HLRBRep_PolyHLRToShape
            from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

            vdir, uright, _vup = canonical_view_basis(frame, vn)
            _, _, _, origin = _frame_axes(frame)
            ax2 = gp_Ax2(gp_Pnt(*origin), gp_Dir(*vdir), gp_Dir(*uright))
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
                            pts2d.append(_project_point_6((p.X(), p.Y(), p.Z()), vn, frame))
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


def _subtract_boxes_from_segment(
    p1: tuple[float, float],
    p2: tuple[float, float],
    boxes: Sequence[tuple[float, float, float, float]],
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Subtract axis-aligned exclusion boxes (e.g. unhatched ISO 128 solid shafts) from a 2D hatch segment."""
    if not boxes:
        return [(p1, p2)]
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    blocked: list[tuple[float, float]] = []
    for bx0, by0, bx1, by1 in boxes:
        t0, t1 = 0.0, 1.0
        hit = True
        for p, q in (
            (-dx, p1[0] - bx0),
            (dx, bx1 - p1[0]),
            (-dy, p1[1] - by0),
            (dy, by1 - p1[1]),
        ):
            if abs(p) < 1e-12:
                if q < 0.0:
                    hit = False
                    break
            else:
                r = q / p
                if p < 0.0:
                    if r > t1:
                        hit = False
                        break
                    if r > t0:
                        t0 = r
                else:
                    if r < t0:
                        hit = False
                        break
                    if r < t1:
                        t1 = r
        if hit and t1 > t0 + 1e-6:
            blocked.append((max(0.0, t0), min(1.0, t1)))
    if not blocked:
        return [(p1, p2)]
    blocked.sort()
    merged: list[tuple[float, float]] = []
    for a, b in blocked:
        if not merged or a > merged[-1][1]:
            merged.append((a, b))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
    out: list[tuple[tuple[float, float], tuple[float, float]]] = []
    cur = 0.0
    for a, b in merged:
        if a > cur + 1e-5:
            out.append(((p1[0] + cur * dx, p1[1] + cur * dy), (p1[0] + a * dx, p1[1] + a * dy)))
        cur = max(cur, b)
    if cur < 1.0 - 1e-5:
        out.append(((p1[0] + cur * dx, p1[1] + cur * dy), p2))
    return out


def _draw_polygon_hatch(
    msp: Any,
    loops: Sequence[Sequence[tuple[float, float]]],
    ox: float,
    oy: float,
    spacing: float = 1.4,
    angle_deg: float = 45.0,
    clip_x_band: tuple[float, float] | None = None,
    clip_y_band: tuple[float, float] | None = None,
    exclude_boxes: Sequence[tuple[float, float, float, float]] = (),
) -> int:
    """Draw crisp ISO clipped cross-section hatch lines at ``angle_deg`` inside closed 2D loops (even-odd fill)."""
    if not loops:
        return 0
    shifted = [[(p[0] + ox, p[1] + oy) for p in lp] for lp in loops]
    shifted_excl = [
        (b[0] + ox, b[1] + oy, b[2] + ox, b[3] + oy)
        for b in (exclude_boxes or ())
    ]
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
            if clip_y_band is not None:
                ylo, yhi = clip_y_band[0] + oy, clip_y_band[1] + oy
                if ya > yb:
                    xa, ya, xb, yb = xb, yb, xa, ya
                if yb <= ylo or ya >= yhi:
                    continue
                if ya < ylo and yb > ya:
                    t0 = (ylo - ya) / (yb - ya)
                    xa, ya = xa + t0 * (xb - xa), ylo
                if yb > yhi and yb > ya:
                    t1 = (yhi - ya) / (yb - ya)
                    xb, yb = xa + t1 * (xb - xa), yhi
                if math.hypot(xb - xa, yb - ya) < 0.15:
                    continue
            for sp1, sp2 in _subtract_boxes_from_segment((xa, ya), (xb, yb), shifted_excl):
                if math.hypot(sp2[0] - sp1[0], sp2[1] - sp1[1]) >= 0.15:
                    msp.add_line(sp1, sp2, dxfattribs={"layer": "SECTION_HATCH"})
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
    clip_y_band: tuple[float, float] | None = None,
    exclude_boxes: Sequence[tuple[float, float, float, float]] = (),
) -> int:
    """Backwards-compatible 45-degree ISO hatch wrapper."""
    return _draw_polygon_hatch(
        msp, loops, ox, oy, spacing=spacing, angle_deg=45.0,
        clip_x_band=clip_x_band, clip_y_band=clip_y_band, exclude_boxes=exclude_boxes,
    )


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
    *,
    canonical_frame: Mapping[str, Any] | None = None,
) -> None:
    """Draw ISO/CNS cutting-plane line (A — A) with bold arrows on the parent orthographic view."""
    inv_s = 1.0 / max(paper_scale, 0.05)
    pvb = _view_basis_6(parent_view, canonical_frame)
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

    c2 = _project_point_6(cut_origin_3d, parent_view, canonical_frame)
    px, py = c2[0] + ox, c2[1] + oy
    x0, y0, x1, y1 = parent_bbox
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    ts = [(c[0] - px) * ux + (c[1] - py) * uy for c in corners]
    overhang = 5.5 * inv_s
    t_lo, t_hi = min(ts) - overhang, max(ts) + overhang
    p_start = (px + t_lo * ux, py + t_lo * uy)
    p_end = (px + t_hi * ux, py + t_hi * uy)
    msp.add_line(p_start, p_end, dxfattribs={"layer": "CUTLINE"})

    arrow_len = 5.0 * inv_s
    head = 1.8 * inv_s
    txt_h = 3.0 * inv_s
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


def _is_longitudinal_solid_shaft(
    solid: Any,
    cut_normal: tuple[float, float, float],
    assembly_max_dim: float,
) -> bool:
    """Universal ISO 128 detector for longitudinal solid shafts/pins in multi-solid assemblies.

    Returns True iff the solid:
      1. Is elongated along the section cutting plane (``L / D >= 2.2`` and ``D <= 0.25 * assembly_max_dim``),
      2. Has cylindrical faces coaxial with its long axis covering ``>= 50%`` of its total surface area, and
      3. Has NO internal through-bore hole (solid bar, NOT a hollow sleeve/bearing cup!).
    """
    try:
        sol_aag = BRepAAG(solid)
    except Exception:
        return False
    faces = list(sol_aag.faces.values())
    if not faces:
        return False
    tot_area = sum(max(float(f.area), 0.0) for f in faces)
    if tot_area <= 1e-5:
        return False

    # Cluster cylindrical faces by axis direction (area-weighted)
    cyl_faces = [f for f in faces if f.surface_type == "CYLINDER" and f.axis_dir is not None and f.area > 1e-6]
    if not cyl_faces:
        return False
    clusters: list[dict[str, Any]] = []
    for f in cyl_faces:
        u = _unit(f.axis_dir)
        placed = False
        for cl in clusters:
            d = _dot(u, cl["axis"])
            if abs(d) >= 0.96:
                sgn = 1.0 if d >= 0.0 else -1.0
                cl["vec"] = (
                    cl["vec"][0] + sgn * u[0] * f.area,
                    cl["vec"][1] + sgn * u[1] * f.area,
                    cl["vec"][2] + sgn * u[2] * f.area,
                )
                cl["area"] += float(f.area)
                cl["axis"] = _unit(cl["vec"])
                cl["faces"].append(f)
                placed = True
                break
        if not placed:
            clusters.append({
                "vec": (u[0] * f.area, u[1] * f.area, u[2] * f.area),
                "axis": u,
                "area": float(f.area),
                "faces": [f],
            })
    winner = max(clusters, key=lambda c: c["area"])
    s_ax = winner["axis"]
    if (winner["area"] / tot_area) < 0.50:
        return False
    # Axis must lie longitudinally IN the section plane (perpendicular to cut_normal)
    if abs(_dot(s_ax, cut_normal)) > 0.22:
        return False

    # Measure solid extent L along s_ax and max perpendicular diameter D
    b0, b1 = sol_aag.bbox_min, sol_aag.bbox_max
    corners = [
        (x, y, z)
        for x in (b0[0], b1[0])
        for y in (b0[1], b1[1])
        for z in (b0[2], b1[2])
    ]
    ax_vals = [_dot(c, s_ax) for c in corners]
    length_l = max(ax_vals) - min(ax_vals)
    # Perpendicular basis
    ref_v = (1.0, 0.0, 0.0) if abs(s_ax[0]) < 0.8 else (0.0, 1.0, 0.0)
    p1 = _unit((
        ref_v[0] - _dot(ref_v, s_ax) * s_ax[0],
        ref_v[1] - _dot(ref_v, s_ax) * s_ax[1],
        ref_v[2] - _dot(ref_v, s_ax) * s_ax[2],
    ))
    p2 = _unit((
        s_ax[1] * p1[2] - s_ax[2] * p1[1],
        s_ax[2] * p1[0] - s_ax[0] * p1[2],
        s_ax[0] * p1[1] - s_ax[1] * p1[0],
    ))
    d1 = max(_dot(c, p1) for c in corners) - min(_dot(c, p1) for c in corners)
    d2 = max(_dot(c, p2) for c in corners) - min(_dot(c, p2) for c in corners)
    diam_d = max(d1, d2, 1e-6)

    if (length_l / diam_d) < 2.2:
        return False
    if assembly_max_dim > 1e-3 and diam_d > 0.25 * assembly_max_dim:
        return False

    # Reject hollow tubes / bearing sleeves: check for internal concave coaxial bores
    conc_area = sum(
        float(f.area)
        for f in winner["faces"]
        if f.is_concave and (f.radius is not None) and (2.0 * float(f.radius) < 0.96 * diam_d)
    )
    if conc_area > 0.08 * tot_area:
        return False
    return True


def _filter_clean_axisymmetric_hub_faces(
    src_shape: Any,
    cut_origin: tuple[float, float, float],
    ax_unit: tuple[float, float, float],
    hub_max_r: float,
) -> Any | None:
    """Keep ONLY clean coaxial cylindrical/conical/toroidal & axial-planar hub faces (excluding
    swept BSpline/blade-root faces that tilt out of the axisymmetric plane and clutter section hatch).
    """
    from OCC.Core.BRep import BRep_Builder
    from OCC.Core.BRepAdaptor import BRepAdaptor_Surface
    from OCC.Core.BRepBndLib import brepbndlib
    from OCC.Core.Bnd import Bnd_Box
    from OCC.Core.GeomAbs import (
        GeomAbs_Cone,
        GeomAbs_Cylinder,
        GeomAbs_Plane,
        GeomAbs_Torus,
    )
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopoDS import TopoDS_Compound, topods

    cx, cy, cz = cut_origin
    r_lim = hub_max_r + 0.35
    cos_20 = math.cos(math.radians(20.0))

    builder = BRep_Builder()
    hub_comp = TopoDS_Compound()
    builder.MakeCompound(hub_comp)
    kept_f = 0

    fexp = TopExp_Explorer(src_shape, TopAbs_FACE)
    while fexp.More():
        fc = topods.Face(fexp.Current())
        fexp.Next()
        try:
            surf = BRepAdaptor_Surface(fc, True)
            stype = surf.GetType()
            if stype not in (GeomAbs_Plane, GeomAbs_Cylinder, GeomAbs_Cone, GeomAbs_Torus):
                # Strictly exclude GeomAbs_BSplineSurface / Bezier / swept blade faces!
                continue
            fb = Bnd_Box()
            brepbndlib.Add(fc, fb)
            if fb.IsVoid():
                continue
            fx0, fy0, fz0, fx1, fy1, fz1 = fb.Get()
            # Measure radial distance of bbox midpoint and nearest corner to hub axis
            fmx, fmy, fmz = 0.5 * (fx0 + fx1) - cx, 0.5 * (fy0 + fy1) - cy, 0.5 * (fz0 + fz1) - cz
            fz_p = fmx * ax_unit[0] + fmy * ax_unit[1] + fmz * ax_unit[2]
            fr_mid = math.sqrt((fmx - fz_p * ax_unit[0]) ** 2 + (fmy - fz_p * ax_unit[1]) ** 2 + (fmz - fz_p * ax_unit[2]) ** 2)
            if fr_mid > r_lim:
                continue

            if stype == GeomAbs_Plane:
                n_dir = surf.Plane().Axis().Direction()
                n_v = (float(n_dir.X()), float(n_dir.Y()), float(n_dir.Z()))
                # Keep axial horizontal planes (top cap, floor, internal steps); reject angled blade-root planes
                if abs(_dot(n_v, ax_unit)) < cos_20:
                    continue
                # Also reject large outer blade shroud flats extending far outside hub_max_r
                max_corner_r = max(
                    math.sqrt(
                        ((x - cx) - ((x - cx) * ax_unit[0] + (y - cy) * ax_unit[1] + (z - cz) * ax_unit[2]) * ax_unit[0]) ** 2
                        + ((y - cy) - ((x - cx) * ax_unit[0] + (y - cy) * ax_unit[1] + (z - cz) * ax_unit[2]) * ax_unit[1]) ** 2
                        + ((z - cz) - ((x - cx) * ax_unit[0] + (y - cy) * ax_unit[1] + (z - cz) * ax_unit[2]) * ax_unit[2]) ** 2
                    )
                    for x in (fx0, fx1) for y in (fy0, fy1) for z in (fz0, fz1)
                )
                if max_corner_r > hub_max_r * 1.48 + 1.0:
                    continue
            else:
                if stype == GeomAbs_Cylinder:
                    ax_s = surf.Cylinder().Axis()
                    r_surf = float(surf.Cylinder().Radius())
                elif stype == GeomAbs_Cone:
                    ax_s = surf.Cone().Axis()
                    r_surf = float(surf.Cone().RefRadius())
                else:
                    ax_s = surf.Torus().Axis()
                    r_surf = float(surf.Torus().MajorRadius()) + float(surf.Torus().MinorRadius())
                ad = ax_s.Direction()
                a_v = (float(ad.X()), float(ad.Y()), float(ad.Z()))
                if abs(_dot(a_v, ax_unit)) < cos_20:
                    continue
                ao = ax_s.Location()
                d_o = (float(ao.X()) - cx, float(ao.Y()) - cy, float(ao.Z()) - cz)
                p_o = _dot(d_o, ax_unit)
                ecc = math.sqrt((d_o[0] - p_o * ax_unit[0]) ** 2 + (d_o[1] - p_o * ax_unit[1]) ** 2 + (d_o[2] - p_o * ax_unit[2]) ** 2)
                if ecc > 1.5 or r_surf > hub_max_r + 1.2:
                    continue

            builder.Add(hub_comp, fc)
            kept_f += 1
        except Exception:
            continue
    return hub_comp if kept_f >= 4 else None


def _build_universal_section_view(
    vp: ViewProjector,
    shape: Any,
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
    classification: dict[str, Any] | None = None,
    *,
    canonical_frame: Mapping[str, Any] | None = None,
    section_orientation: str | None = None,
    section_flip_vertical: bool = False,
) -> dict[str, Any] | None:
    """Universal ISO 128 full section view engine:
      - Canonical & alignment-plan aware (vertical vs horizontal section, vertical polarity flip),
      - ISO 128 unhatched longitudinal solid shafts/pins in multi-solid assemblies,
      - Alternating 45° / 135° cross-hatching per distinct solid cleanly clipped to cut loops,
      - Clean axisymmetric hub section + smooth revolved blade silhouette (zero BSpline blade clutter).
    """
    try:
        from OCC.Core.BRep import BRep_Builder
        from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
        from OCC.Core.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Cut, BRepAlgoAPI_Section
        from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
        from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SOLID
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopoDS import TopoDS_Compound, topods
        from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pln, gp_Pnt

        frame = canonical_frame or getattr(vp, "canonical_frame", None) or DEFAULT_CANONICAL_FRAME
        ex_f, ey_f, ez_f, _org_f = _frame_axes(frame)
        primary_ax = (classification or {}).get("primary_axis")
        part_family = str((classification or {}).get("part_family") or "GENERAL").upper()
        is_rot_sym = bool((classification or {}).get("is_rotationally_symmetric"))

        ax_unit: tuple[float, float, float] | None = (
            _unit(primary_ax) if (primary_ax and len(primary_ax) == 3) else None
        )

        # 1. Align cutting plane strictly to the dominant coaxial cylinder cluster FIRST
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

        # 2. Resolve section projection view honoring canonical_frame + view_alignment_plan.section_orientation
        sec_ori_l = str(section_orientation or "").strip().lower()
        sec_view = "top"
        parent_view = "front"
        needs_rot90 = False
        if sec_ori_l == "vertical":
            # Vertical section (D x H, e.g. 14.9 x 39.2 cup) matches canonical "right" view!
            sec_view = "right"
            parent_view = "front"
            needs_rot90 = False
        elif sec_ori_l == "horizontal":
            # Horizontal section (W x D, e.g. 111 x 22 impeller, 120 x 25 housing) matches canonical "top" view!
            sec_view = "top"
            parent_view = "front"
            needs_rot90 = False
        elif ax_unit is not None and abs(_dot(ax_unit, ez_f)) >= 0.90:
            sec_view = "top"
            parent_view = "front"
            needs_rot90 = False
        elif ax_unit is not None:
            perp_candidates: list[tuple[float, str]] = []
            for vname in ("top", "right", "front"):
                vb = _view_basis_6(vname, frame)
                vn_n = tuple(float(v) for v in vb["normal"])
                if abs(_dot(ax_unit, vn_n)) < 0.15:
                    vn_up = tuple(float(v) for v in vb["up"])
                    perp_candidates.append((abs(_dot(ax_unit, vn_up)), vname))
            if perp_candidates:
                perp_candidates.sort(key=lambda item: -item[0])
                sec_view = perp_candidates[0][1]
            for vname in ("front", "top", "right"):
                vn_n = tuple(float(v) for v in _view_basis_6(vname, frame)["normal"])
                if abs(_dot(ax_unit, vn_n)) > 0.90:
                    parent_view = vname
                    break
            needs_rot90 = bool(
                abs(_dot(ax_unit, tuple(float(v) for v in _view_basis_6(sec_view, frame)["up"]))) < 0.70
            )

        vb_sec = _view_basis_6(sec_view, frame)
        vnorm = tuple(float(v) for v in vb_sec["normal"])
        uright_s = tuple(float(v) for v in vb_sec["right"])
        vup_s = tuple(float(v) for v in vb_sec["up"])
        cx, cy, cz = cut_origin
        span_box = max(aag.diagonal * 1.6, 20.0)
        assembly_max_dim = max(float(s) for s in aag.size) if aag.size else aag.diagonal

        # 3. Collect individual solids and detect ISO 128 longitudinal solid shafts (NEVER cut or hatched!)
        solids_list: list[Any] = []
        sexp = TopExp_Explorer(shape, TopAbs_SOLID)
        while sexp.More():
            solids_list.append(topods.Solid(sexp.Current()))
            sexp.Next()

        unhatched_shaft_solids: list[Any] = []
        cut_solids: list[Any] = []
        if len(solids_list) > 1:
            for sol in solids_list:
                if _is_longitudinal_solid_shaft(sol, vnorm, assembly_max_dim):
                    unhatched_shaft_solids.append(sol)
                else:
                    cut_solids.append(sol)
            if not cut_solids:
                # Never leave section empty if every solid was flagged
                cut_solids = list(solids_list)
                unhatched_shaft_solids = []
        else:
            cut_solids = list(solids_list)

        # 4. Check if this is a rotationally symmetric bladed/spoked part (e.g. impeller, rotor, gear)
        is_revolved_bladed = False
        revolved_profile_edges: list[dict[str, Any]] = []
        hub_max_r = max((c.radius for c in hub_group), default=0.0)

        if hub_group and ax_unit is not None and (is_rot_sym or part_family == "IMPELLER_BLADE") and hub_max_r >= 2.0:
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
            inner_hub_cyls = [c for c in hub_group if c.radius < r_global_max * 0.78]
            if inner_hub_cyls:
                hub_max_r = max(c.radius for c in inner_hub_cyls)
            if r_global_max > hub_max_r * 1.15:
                is_revolved_bladed = True
                blade_rz_pts: list[tuple[float, float]] = [(r, z) for z, r in zr_pts if r >= hub_max_r * 0.98]
                try:
                    from OCC.Core.BRep import BRep_Tool
                    from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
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
                                pts_2d.append(_project_point_6(pb, sec_view, frame))
                            pts_2d.append(pts_2d[0])
                            for k in range(len(pts_2d) - 1):
                                r_k = hull_rz[k % len(hull_rz)][0]
                                r_n = hull_rz[(k + 1) % len(hull_rz)][0]
                                if r_k <= hub_max_r + 0.05 and r_n <= hub_max_r + 0.05:
                                    continue
                                revolved_profile_edges.append({"type": "line", "p1": pts_2d[k], "p2": pts_2d[k + 1]})

        # 5. Build arbitrary-orientation half-space cutting box on the +vnorm (viewer-facing) side of cut_origin
        half_s = span_box
        box_origin = gp_Pnt(
            cx - half_s * uright_s[0] - half_s * vup_s[0],
            cy - half_s * uright_s[1] - half_s * vup_s[1],
            cz - half_s * uright_s[2] - half_s * vup_s[2],
        )
        cut_box = BRepPrimAPI_MakeBox(
            gp_Ax2(box_origin, gp_Dir(*vnorm), gp_Dir(*uright_s)),
            2.0 * half_s,
            2.0 * half_s,
            half_s,
        ).Shape()

        # 6. Extract TRUE solid cross-section wires & loops via BRepAlgoAPI_Section for ISO hatching
        cut_pln = gp_Pln(gp_Pnt(cx, cy, cz), gp_Dir(*vnorm))
        section_cut_outline_edges: list[dict[str, Any]] = []

        def _extract_section_segs_and_loops(
            src_shape: Any,
            clip_hub_r: float | None = None,
            collect_outline: bool = False,
        ) -> list[list[tuple[float, float]]]:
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
                        mid3 = pts3d[len(pts3d) // 2]
                        dx, dy, dz = mid3[0] - cx, mid3[1] - cy, mid3[2] - cz
                        zp = dx * ax_unit[0] + dy * ax_unit[1] + dz * ax_unit[2]
                        r_mid = math.sqrt((dx - zp * ax_unit[0]) ** 2 + (dy - zp * ax_unit[1]) ** 2 + (dz - zp * ax_unit[2]) ** 2)
                        if r_mid > clip_hub_r:
                            continue
                    pts2d = [_project_point_6(p3, sec_view, frame) for p3 in pts3d]
                    if len(pts2d) >= 2 and math.hypot(pts2d[0][0] - pts2d[-1][0], pts2d[0][1] - pts2d[-1][1]) > 1e-4:
                        segs.append(pts2d)
                        if collect_outline:
                            if len(pts2d) == 2:
                                section_cut_outline_edges.append({"type": "line", "p1": pts2d[0], "p2": pts2d[1]})
                            else:
                                section_cut_outline_edges.append({"type": "spline", "points": pts2d})
                except Exception:
                    continue
            return _chain_segments_to_loops(segs, tol=0.14)

        hatch_loops: list[list[tuple[float, float]]] = []
        hatch_groups: list[dict[str, Any]] = []

        # Build clean cut target per solid (never cutting unhatched shafts, never leaking blade BSplines into hub!)
        cut_vis_edges: list[dict[str, Any]] = []
        alt_angles = (45.0, 135.0, 60.0, 120.0)
        alt_spacings = (1.0, 0.85, 1.18, 0.92)

        def _count_faces(sh_obj: Any) -> int:
            cnt_f = 0
            fe = TopExp_Explorer(sh_obj, TopAbs_FACE)
            while fe.More():
                cnt_f += 1
                fe.Next()
            return cnt_f

        hub_cyl_shape = None
        if is_revolved_bladed and ax_unit is not None and hub_max_r > 2.0:
            try:
                b0_s, b1_s = aag.bbox_min, aag.bbox_max
                c_all = [(x, y, z) for x in (b0_s[0], b1_s[0]) for y in (b0_s[1], b1_s[1]) for z in (b0_s[2], b1_s[2])]
                z_vals_c = [_dot((p[0] - cx, p[1] - cy, p[2] - cz), ax_unit) for p in c_all]
                z_c0 = min(z_vals_c) - 2.0
                z_ch = (max(z_vals_c) - min(z_vals_c)) + 4.0
                cyl_orig = gp_Pnt(cx + z_c0 * ax_unit[0], cy + z_c0 * ax_unit[1], cz + z_c0 * ax_unit[2])
                hub_cyl_shape = BRepPrimAPI_MakeCylinder(gp_Ax2(cyl_orig, gp_Dir(*ax_unit)), hub_max_r + 0.08, z_ch).Shape()
            except Exception:
                hub_cyl_shape = None

        targets_to_process = cut_solids if cut_solids else [shape]
        for s_idx, sol_src in enumerate(targets_to_process[:12]):
            n_sol_faces = _count_faces(sol_src)
            sol_for_cut = sol_src
            is_high_face_bladed = bool(is_revolved_bladed and ax_unit is not None and n_sol_faces > 120)
            if is_high_face_bladed:
                # Filter strictly to clean axisymmetric hub faces (ZERO BSpline/swept blade curves inside hatch!)
                hub_only = _filter_clean_axisymmetric_hub_faces(sol_src, cut_origin, ax_unit, hub_max_r)
                if hub_only is not None:
                    sol_for_cut = hub_only
            elif is_revolved_bladed and hub_cyl_shape is not None:
                try:
                    common = BRepAlgoAPI_Common(sol_src, hub_cyl_shape)
                    common.Build()
                    if common.IsDone() and not common.Shape().IsNull():
                        sol_for_cut = common.Shape()
                except Exception:
                    pass

            # Extract hatch loops from true closed solid (or filtered hub) and collect crisp cut-plane outline wires!
            s_loops = _extract_section_segs_and_loops(
                sol_src,
                clip_hub_r=(hub_max_r + 0.20) if is_high_face_bladed else None,
                collect_outline=is_high_face_bladed,
            )
            if not s_loops and is_high_face_bladed:
                s_loops = _extract_section_segs_and_loops(sol_src, clip_hub_r=None, collect_outline=False)
            if s_loops:
                hatch_groups.append({
                    "solid_index": s_idx,
                    "angle_deg": alt_angles[s_idx % len(alt_angles)],
                    "spacing_mult": alt_spacings[s_idx % len(alt_spacings)],
                    "loops": s_loops,
                })
                hatch_loops.extend(s_loops)

            # Boolean half-space cut & HLR projection of this solid
            try:
                cut_api = BRepAlgoAPI_Cut(sol_for_cut, cut_box)
                cut_api.Build()
                if cut_api.IsDone() and not cut_api.Shape().IsNull():
                    sp = _project_views_safe(vp, cut_api.Shape(), [sec_view])
                    sv = (sp.get(sec_view) or {}).get("visible") or []
                    cut_vis_edges.extend(sv)
            except Exception:
                continue

        # 7. Project ISO 128 unhatched solid shafts uncut (clean exterior silhouette + bbox exclusion from hatch!)
        unhatched_shaft_edges: list[dict[str, Any]] = []
        unhatched_shaft_bboxes: list[tuple[float, float, float, float]] = []
        for sh_sol in unhatched_shaft_solids:
            try:
                sh_proj = _project_views_safe(vp, sh_sol, [sec_view])
                sh_vd = sh_proj.get(sec_view) or {}
                sh_vis = sh_vd.get("visible") or []
                if sh_vis:
                    unhatched_shaft_edges.extend(sh_vis)
                    sbx0, sby0, sbx1, sby1 = vp.get_edges_bbox(sh_vis)
                    if sbx1 > sbx0 + 0.1 and sby1 > sby0 + 0.1:
                        unhatched_shaft_bboxes.append((float(sbx0), float(sby0), float(sbx1), float(sby1)))
            except Exception:
                continue

        vis_all = list(cut_vis_edges) + section_cut_outline_edges + unhatched_shaft_edges + revolved_profile_edges
        if not vis_all:
            return None

        # Compute optional 2D hub clip band for revolved bladed parts
        hatch_clip_x_band: tuple[float, float] | None = None
        hatch_clip_y_band: tuple[float, float] | None = None
        if is_revolved_bladed and hub_max_r > 2.0:
            c2d = _project_point_6(cut_origin, sec_view, frame)
            if needs_rot90:
                c2d = _rot90_ccw_pt(c2d)
            if section_flip_vertical:
                c2d = _flip_y_pt(c2d)
            if sec_ori_l == "vertical":
                hatch_clip_y_band = (c2d[1] - hub_max_r - 0.15, c2d[1] + hub_max_r + 0.15)
            else:
                hatch_clip_x_band = (c2d[0] - hub_max_r - 0.15, c2d[0] + hub_max_r + 0.15)

        if needs_rot90:
            vis_all = [_rot90_ccw_edge(e) for e in vis_all]
            hatch_loops = [[_rot90_ccw_pt(p) for p in loop] for loop in hatch_loops]
            for hg in hatch_groups:
                hg["loops"] = [[_rot90_ccw_pt(p) for p in loop] for loop in hg["loops"]]
            rot_sboxes: list[tuple[float, float, float, float]] = []
            for sx0, sy0, sx1, sy1 in unhatched_shaft_bboxes:
                pts_r = [_rot90_ccw_pt((x, y)) for x in (sx0, sx1) for y in (sy0, sy1)]
                rot_sboxes.append((
                    min(p[0] for p in pts_r), min(p[1] for p in pts_r),
                    max(p[0] for p in pts_r), max(p[1] for p in pts_r),
                ))
            unhatched_shaft_bboxes = rot_sboxes

        if section_flip_vertical:
            vis_all = [_flip_y_edge(e) for e in vis_all]
            hatch_loops = [[_flip_y_pt(p) for p in loop] for loop in hatch_loops]
            for hg in hatch_groups:
                hg["loops"] = [[_flip_y_pt(p) for p in loop] for loop in hg["loops"]]
            unhatched_shaft_bboxes = [
                (sx0, -sy1, sx1, -sy0)
                for sx0, sy0, sx1, sy1 in unhatched_shaft_bboxes
            ]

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
            "hatch_clip_y_band": hatch_clip_y_band,
            "unhatched_shaft_bboxes": unhatched_shaft_bboxes,
            "is_revolved_bladed": is_revolved_bladed,
            "rotate_90_ccw": needs_rot90,
            "flip_vertical": bool(section_flip_vertical),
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
    gap_x: float = 7.0,
    gap_y: float = 9.5,
    notes_box: tuple[float, float, float, float] | None = None,
    avoid_boxes: Sequence[tuple[float, float, float, float]] = (),
    view_names: Sequence[str] | None = None,
) -> tuple[str, list[tuple[float, float]]] | None:
    """Universal compact A3 polygonal free-zone & skyline viewport packer for 1..7 views.

    Tries structured ISO row/column grids AND a 2D skyline/shelf packer across the full
    non-avoid A3 polygon (including the bottom-middle open bay ``x in [90, 226], y in [14, 52]``
    between General Tolerance and Title Block when clean!), strictly avoiding top-left NOTES,
    top-right REVISIONS, bottom-left GENERAL TOLERANCE, and bottom-right TITLE BLOCK zones.
    """
    n = len(sizes)
    if n == 0:
        return ("EMPTY", [])

    label_pad = 4.8
    all_avoid: list[tuple[float, float, float, float]] = list(avoid_boxes or ())
    if notes_box is not None:
        all_avoid.append(notes_box)

    def _vp_rect(cx: float, cy: float, pw: float, ph: float) -> tuple[float, float, float, float]:
        return (cx - pw * 0.5, cy - ph * 0.5 - label_pad, cx + pw * 0.5, cy + ph * 0.5)

    def _hits_any_avoid(centers: list[tuple[float, float]]) -> bool:
        for idx_v, (cx, cy) in enumerate(centers):
            pw, ph = sizes[idx_v]
            vx0, vy0, vx1, vy1 = _vp_rect(cx, cy, pw, ph)
            if vx0 < zone_x0 - 0.5 or vx1 > zone_x1 + 0.5 or vy0 < 12.0 or vy1 > zone_y1 + 0.5:
                return True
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
        last_row_x0_override: float | None = None,
        last_row_x1_override: float | None = None,
    ) -> tuple[float, float, list[tuple[float, float]], float, float] | None:
        uw = rx1 - rx0
        uh = ry1 - ry0
        if uw <= 15.0 or uh <= 15.0:
            return None
        row_ws: list[float] = []
        row_hs: list[float] = []
        last_r = len(rows) - 1
        for r_idx, r in enumerate(rows):
            rw = sum(sizes[i][0] for i in r) + gap_x * max(0, len(r) - 1)
            rh = max(sizes[i][1] for i in r)
            eff_x0 = rx0
            eff_x1 = rx1
            if r_idx == 0 and row0_x0_override is not None:
                eff_x0 = row0_x0_override
            if r_idx == 0 and row0_x1_override is not None:
                eff_x1 = row0_x1_override
            if r_idx == last_r and last_r > 0 and last_row_x0_override is not None:
                eff_x0 = last_row_x0_override
            if r_idx == last_r and last_r > 0 and last_row_x1_override is not None:
                eff_x1 = last_row_x1_override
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
            eff_x0 = rx0
            eff_x1 = rx1
            if r_idx == 0 and row0_x0_override is not None:
                eff_x0 = row0_x0_override
            if r_idx == 0 and row0_x1_override is not None:
                eff_x1 = row0_x1_override
            if r_idx == last_r and last_r > 0 and last_row_x0_override is not None:
                eff_x0 = last_row_x0_override
            if r_idx == last_r and last_r > 0 and last_row_x1_override is not None:
                eff_x1 = last_row_x1_override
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

    def _eval_skyline_in_poly(order: list[int], allow_bottom_bay: bool = True) -> list[tuple[float, float]] | None:
        """2D top-down polygonal bin packer respecting all A3 avoid zones & pairwise clearance."""
        placed_rects: list[tuple[float, float, float, float]] = []
        centers: list[tuple[float, float]] = [(0.0, 0.0)] * n
        y_floor = 13.5 if allow_bottom_bay else zone_y0

        # Candidate anchor coordinates generated dynamically from borders, avoid boxes, and placed viewports
        for idx in order:
            pw, ph = sizes[idx]
            cand_ys = {zone_y1 - ph * 0.5, 265.0 - ph * 0.5}
            cand_xs = {zone_x0 + pw * 0.5, 90.0 + pw * 0.5}
            for ax0, ay0, ax1, ay1 in all_avoid:
                cand_ys.add(ay0 - 2.0 - ph * 0.5)
                cand_ys.add(ay1 + label_pad + 2.0 + ph * 0.5)
                cand_xs.add(ax1 + 3.0 + pw * 0.5)
                cand_xs.add(ax0 - 3.0 - pw * 0.5)
            for px0, py0, px1, py1 in placed_rects:
                cand_ys.add(py1 - ph * 0.5)
                cand_ys.add(py0 - gap_y + label_pad - ph * 0.5)
                cand_xs.add(px0 + pw * 0.5)
                cand_xs.add(px1 + gap_x + pw * 0.5)
            cand_ys.add(y_floor + label_pad + ph * 0.5)

            best_pos: tuple[float, float, float] | None = None
            for cy in sorted(cand_ys, reverse=True):
                vy0 = cy - ph * 0.5 - label_pad
                vy1 = cy + ph * 0.5
                if vy0 < y_floor - 0.1 or vy1 > zone_y1 + 0.1:
                    continue
                for cx in sorted(cand_xs):
                    vx0 = cx - pw * 0.5
                    vx1 = cx + pw * 0.5
                    if vx0 < zone_x0 - 0.1 or vx1 > zone_x1 + 0.1:
                        continue
                    rect = (vx0, vy0, vx1, vy1)
                    if any(
                        min(vx1, ax1) > max(vx0, ax0) + 1e-4 and min(vy1, ay1) > max(vy0, ay0) + 1e-4
                        for ax0, ay0, ax1, ay1 in all_avoid
                    ):
                        continue
                    if any(
                        min(vx1 + gap_x * 0.5, px1 + gap_x * 0.5) > max(vx0 - gap_x * 0.5, px0 - gap_x * 0.5) + 1e-4
                        and min(vy1 + (gap_y - label_pad) * 0.5, py1 + (gap_y - label_pad) * 0.5)
                        > max(vy0 - (gap_y - label_pad) * 0.5, py0 - (gap_y - label_pad) * 0.5) + 1e-4
                        for px0, py0, px1, py1 in placed_rects
                    ):
                        continue
                    # Prefer higher Y (top-down) and tighter left X
                    key = -(cy * 1.15 - cx * 0.12)
                    if best_pos is None or key < best_pos[0]:
                        best_pos = (key, cx, cy)
            if best_pos is None:
                return None
            _, bcx, bcy = best_pos
            centers[idx] = (bcx, bcy)
            placed_rects.append(_vp_rect(bcx, bcy, pw, ph))

        # Gently recenter the entire placed block inside the main free span if it doesn't hit any avoid box
        if placed_rects:
            bx0 = min(r[0] for r in placed_rects)
            bx1 = max(r[2] for r in placed_rects)
            shift_x = 0.5 * ((zone_x0 + zone_x1) - (bx0 + bx1))
            if abs(shift_x) > 1.0:
                shifted = [(c[0] + shift_x, c[1]) for c in centers]
                if not _hits_any_avoid(shifted):
                    centers = shifted
        return centers if not _hits_any_avoid(centers) else None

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
        row_partitions.append(("TWO_ROW_3_1", 5.5 if last_is_section else 2.5, [[0, 1, 2], [3]]))
        row_partitions.append(("GRID_2X2", 3.2, [[0, 1], [2, 3]]))
        row_partitions.append(("TWO_ROW_1_3", 1.2, [[0], [1, 2, 3]]))
    elif n == 5:
        row_partitions.append(("TWO_ROW_3_2", 3.5, [[0, 1, 2], [3, 4]]))
        row_partitions.append(("TWO_ROW_2_3", 2.0, [[0, 1], [2, 3, 4]]))
        row_partitions.append(("TWO_ROW_4_1", 2.2 if last_is_section else 1.2, [[0, 1, 2, 3], [4]]))
    elif n == 6:
        row_partitions.append(("GRID_2X3", 4.0, [[0, 1, 2], [3, 4, 5]]))
        row_partitions.append(("TWO_ROW_4_2", 3.8 if last_is_section else 2.8, [[0, 1, 2, 3], [4, 5]]))
        row_partitions.append(("TWO_ROW_2_4", 2.0, [[0, 1], [2, 3, 4, 5]]))
        row_partitions.append(("GRID_3X2", 1.5, [[0, 1], [2, 3], [4, 5]]))
    elif n >= 7:
        split_top = (n + 1) // 2
        row_partitions.append(("TWO_ROW_TOP_HEAVY", 3.8, [list(range(0, split_top)), list(range(split_top, n))]))
        split_bot = n // 2
        if split_bot != split_top:
            row_partitions.append(("TWO_ROW_BOT_HEAVY", 2.4, [list(range(0, split_bot)), list(range(split_bot, n))]))
        c1 = (n + 2) // 3
        c2 = (n - c1 + 1) // 2
        row_partitions.append(("THREE_ROW_GRID", 2.2, [list(range(0, c1)), list(range(c1, c1 + c2)), list(range(c1 + c2, n))]))
        if n == 7:
            row_partitions.append(("THREE_ROW_2_3_2", 2.0, [[0, 1], [2, 3, 4], [5, 6]]))
            row_partitions.append(("THREE_ROW_3_3_1", 2.6 if last_is_section else 1.8, [[0, 1, 2], [3, 4, 5], [6]]))

    # Build clean candidate bounding rectangles respecting top-left NOTES, top-right REVISIONS,
    # AND optionally unlocking the bottom-middle A3 open bay x in [90, 226], y in [14, 52]!
    rev_y_clear = 265.0
    rects: list[tuple[str, float, float, float, float, float, float | None, float | None, float | None, float | None]] = [
        ("", 0.0, zone_x0, zone_y0, zone_x1, zone_y1, None, None, None, None),
        ("_BELOW_REV", -0.2, zone_x0, zone_y0, zone_x1, min(zone_y1, rev_y_clear), None, None, None, None),
        ("_ROW0_LEFT_REV", -0.1, zone_x0, zone_y0, zone_x1, zone_y1, None, 288.0, None, None),
        ("_BOT_BAY", -0.35, zone_x0, 16.0, zone_x1, zone_y1, None, 288.0, 90.0, 226.0),
        ("_BOT_BAY_LOWREV", -0.4, zone_x0, 16.0, zone_x1, min(zone_y1, rev_y_clear), None, None, 90.0, 226.0),
    ]
    if notes_box is not None:
        nx0, ny0, nx1, ny1 = notes_box
        if ny0 > zone_y0 + 30.0:
            rects.append(("_BELOW_NOTES", -0.4, zone_x0, zone_y0, zone_x1, min(zone_y1, ny0 - 3.5, rev_y_clear), None, None, None, None))
            rects.append(("_BELOW_NOTES_FULLW", -0.3, zone_x0, zone_y0, zone_x1, min(zone_y1, ny0 - 3.5), None, None, None, None))
        if nx1 < zone_x1 - 60.0:
            rects.append(("_RIGHT_OF_NOTES", -0.5, max(zone_x0, nx1 + 4.0), zone_y0, zone_x1, min(zone_y1, rev_y_clear), None, None, None, None))
            rects.append(("_ROW0_RIGHT_NOTES", -0.1, zone_x0, zone_y0, zone_x1, min(zone_y1, rev_y_clear), max(zone_x0, nx1 + 4.0), None, None, None))
            rects.append(("_ROW0_MID_NOTES_REV", -0.15, zone_x0, zone_y0, zone_x1, zone_y1, max(zone_x0, nx1 + 4.0), 288.0, None, None))
        if ny1 < zone_y1 - 30.0 and ny0 < zone_y0 + 80.0:
            rects.append(("_ABOVE_NOTES", -0.3, zone_x0, max(zone_y0, ny1 + 5.0), zone_x1, min(zone_y1, rev_y_clear), None, None, None, None))

    best: tuple[float, str, list[tuple[float, float]]] | None = None
    for pname, pbonus, rows in row_partitions:
        for rsuf, rbonus, rx0, ry0, rx1, ry1, r0x0, r0x1, lrx0, lrx1 in rects:
            res = _eval_rows_in_rect(
                rows, rx0, ry0, rx1, ry1,
                row0_x0_override=r0x0, row0_x1_override=r0x1,
                last_row_x0_override=lrx0, last_row_x1_override=lrx1,
            )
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
            for rsuf, rbonus, rx0, ry0, rx1, ry1, _r0x0, _r0x1, _lrx0, _lrx1 in rects[:4]:
                res = _eval_two_cols_in_rect(left_i, right_i, rx0, ry0, rx1, ry1)
                if res is None:
                    continue
                _uw, _uh, centers, mx, my = res
                if _hits_any_avoid(centers):
                    continue
                score = min(mx, my) + 0.14 * (mx + my) + 2.0 + rbonus
                if best is None or score > best[0]:
                    best = (score, f"{cname}{rsuf}", centers)

    # 2D Polygonal Skyline fallback (enables much larger magnification on 4..7 mixed-aspect views!)
    if best is None and n >= 2:
        orders = [
            ("SKYLINE_ORDERED", list(range(n))),
            ("SKYLINE_BY_HEIGHT", sorted(range(n), key=lambda i: (-sizes[i][1], -sizes[i][0]))),
            ("SKYLINE_BY_AREA", sorted(range(n), key=lambda i: -(sizes[i][0] * sizes[i][1]))),
        ]
        for sname, ord_i in orders:
            for allow_bay in (False, True):
                scenters = _eval_skyline_in_poly(ord_i, allow_bottom_bay=allow_bay)
                if scenters is not None:
                    return (f"{sname}{'_BAY' if allow_bay else ''}", scenters)

    if best is None:
        return None
    return (best[1], best[2])


def _pick_standard_scale(
    view_boxes: list[tuple[float, float]],
    *,
    usable_w: float = 394.0,
    usable_h: float = 228.0,
    gap_mm: float = 7.0,
    view_names: Sequence[str] | None = None,
) -> float:
    """Select the largest standard engineering scale that fits all views via smart polygonal packing."""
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
            gap_y=9.5,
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
    future_ext_coords: Mapping[str, Sequence[tuple[float, float]]] | None = None,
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
    txt_h = 2.5 * inv_s
    asz = 2.0 * inv_s
    base_margin = 5.8 * inv_s
    rail_step = 5.0 * inv_s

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
        "dimgap": 0.65 * inv_s,
        "dimexo": 0.7 * inv_s,
        "dimexe": 1.3 * inv_s,
        "dimtmove": 2,  # Move text freely; we draw crisp orthogonal shoulder lines when shifted outside span!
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
    has_long_tol = ("(" in cad_text and "/" in cad_text)
    ux, uy = dx / span, dy / span
    is_vertical_dim = abs(dy) > abs(dx) * 1.25
    if is_vertical_dim:
        est_half_w = txt_h * (4.4 if has_long_tol else (2.75 if upper_dev is not None else 1.65))
        is_narrow = span < max(txt_h * 2.8, est_half_w * 1.65)
    else:
        est_half_w = txt_h * (6.2 if has_long_tol else (4.4 if upper_dev is not None else 2.4))
        is_narrow = span < max(txt_h * 3.2, est_half_w * 1.95)
    from .quality_audit import _segments_intersect_box

    def _compute_connecting_shoulder(
        tbox_c: tuple[float, float, float, float],
        dl_mid: tuple[float, float],
        c_nx: float,
        c_ny: float,
        p1_ref: tuple[float, float],
        p2_ref: tuple[float, float],
    ) -> list[tuple[tuple[float, float], tuple[float, float]]]:
        """Return crisp DIM connecting shoulder segment(s) whenever text sits outside [p1, p2] span.

        Keeps the shoulder strictly along the dimension-line rail beside the text box so:
          - ZERO dimension text ever floats detached in empty space (floating_text_count == 0), AND
          - ZERO shoulder line ever slices through the text box (leader_text_intersection_count == 0).
        """
        segs_out: list[tuple[tuple[float, float], tuple[float, float]]] = []
        if is_vertical_dim:
            rail_x = dl_mid[0]
            y_lo = min(p1_ref[1], p2_ref[1])
            y_hi = max(p1_ref[1], p2_ref[1])
            # Only draw if text box doesn't straddle rail_x horizontally
            if tbox_c[0] <= rail_x <= tbox_c[2]:
                # Horizontal stub from rail_x to nearest side of tbox if detached
                cy_t = 0.5 * (tbox_c[1] + tbox_c[3])
                if cy_t > y_hi + 0.4 * inv_s:
                    segs_out.append(((rail_x, y_hi), (rail_x, max(y_hi, tbox_c[1] - 0.35 * inv_s))))
                elif cy_t < y_lo - 0.4 * inv_s:
                    segs_out.append(((rail_x, y_lo), (rail_x, min(y_lo, tbox_c[3] + 0.35 * inv_s))))
            else:
                if tbox_c[3] > y_hi + 0.5 * inv_s:
                    segs_out.append(((rail_x, y_hi), (rail_x, tbox_c[3])))
                elif tbox_c[1] < y_lo - 0.5 * inv_s:
                    segs_out.append(((rail_x, y_lo), (rail_x, tbox_c[1])))
        elif abs(dy) < 1e-3:
            rail_y = dl_mid[1]
            x_lo = min(p1_ref[0], p2_ref[0])
            x_hi = max(p1_ref[0], p2_ref[0])
            if not (tbox_c[1] <= rail_y <= tbox_c[3]):
                if tbox_c[2] > x_hi + 0.5 * inv_s:
                    segs_out.append(((x_hi, rail_y), (tbox_c[2], rail_y)))
                elif tbox_c[0] < x_lo - 0.5 * inv_s:
                    segs_out.append(((x_lo, rail_y), (tbox_c[0], rail_y)))
            else:
                cx_t = 0.5 * (tbox_c[0] + tbox_c[2])
                if cx_t > x_hi + 0.5 * inv_s:
                    segs_out.append(((x_hi, rail_y), (max(x_hi, tbox_c[0] - 0.35 * inv_s), rail_y)))
                elif cx_t < x_lo - 0.5 * inv_s:
                    segs_out.append(((x_lo, rail_y), (min(x_lo, tbox_c[2] + 0.35 * inv_s), rail_y)))
        return [s for s in segs_out if math.hypot(s[1][0] - s[0][0], s[1][1] - s[0][1]) > 0.35 * inv_s]

    prefer_shift = 1.0

    opp_side_map = {"TOP": "BOTTOM", "BOTTOM": "TOP", "LEFT": "RIGHT", "RIGHT": "LEFT"}
    side_candidates = [side_u] if parallel else [side_u, opp_side_map.get(side_u, "BOTTOM")]
    is_axis_aligned = (abs(dy) < 1e-3) or (abs(dx) < 1e-3)
    dim_angle = 90.0 if abs(dx) < 1e-3 else 0.0
    dim_entity = None
    best_fallback: tuple[float, str, float, float, float, float, dict[str, Any], tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]] | None = None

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
            lateral_step = 0.0 if bump < 2 else (prefer_shift if bump % 2 == 0 else -prefer_shift) * ((bump // 2) * (est_half_w * 0.68))
            if not is_axis_aligned:
                dist = max(cur_max_proj, 0.0) + (4.8 + min(rail_bump, 3) * 2.0) * inv_s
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
            # Tight text gap hugging the dimension line (zero floating AND zero self-cut on stacked tolerances!)
            if upper_dev is not None:
                above_shift = txt_h * (1.55 if cur_ny < -0.25 else 1.38)
            else:
                above_shift = txt_h * (1.12 if cur_ny < -0.25 else 1.00)
            if parallel:
                if cur_side == "RIGHT":
                    tx = x1 + est_half_w + 2.8 * inv_s + rail_bump * 2.5 * inv_s
                    ty = dim_line_mid[1] + cur_ny * above_shift + lateral_step * 0.30
                elif cur_side == "LEFT":
                    tx = x0 - est_half_w - 2.8 * inv_s - rail_bump * 2.5 * inv_s
                    ty = dim_line_mid[1] + cur_ny * above_shift + lateral_step * 0.30
                elif cur_side == "TOP":
                    tx = dim_line_mid[0] + cur_nx * above_shift + lateral_step * 0.30
                    ty = y1 + txt_h * 1.8 + 2.8 * inv_s + rail_bump * 2.5 * inv_s
                else:
                    tx = dim_line_mid[0] + cur_nx * above_shift + lateral_step * 0.30
                    ty = y0 - txt_h * 1.8 - 2.8 * inv_s - rail_bump * 2.5 * inv_s
                dim.set_location((tx, ty), leader=False, relative=False)
            elif is_vertical_dim:
                has_stacked_tol = (upper_dev is not None and lower_dev is not None and abs(upper_dev + lower_dev) > 1e-6)
                tx = dim_line_mid[0] + cur_nx * (txt_h * (1.42 if has_stacked_tol else 0.96))
                # On short horizontal views (e.g. thin sections where part height <= 28mm paper),
                # placing narrow vertical dim text strictly ABOVE y1 or BELOW y0 keeps it 100% clear
                # of ALL horizontal extension lines of taller outer vertical dims on the same side!
                is_short_horiz_view = (y1 - y0) <= 28.0 * inv_s
                if (not is_narrow) and bump == 0:
                    ty = dim_line_mid[1]
                elif (not is_short_horiz_view) and bump < 4:
                    up_dir = 1.0 if (bump % 2 == 0) else -1.0
                    step_extra = (bump // 2) * (est_half_w * 0.72 + 1.4 * inv_s)
                    if up_dir > 0:
                        ty = p2[1] + est_half_w * 0.85 + 1.3 * inv_s + step_extra
                    else:
                        ty = p1[1] - est_half_w * 0.85 - 1.3 * inv_s - step_extra
                else:
                    up_dir = 1.0 if (bump % 2 == 0) else -1.0
                    tol_pad = txt_h * 0.85 if upper_dev is not None else 0.0
                    extra_b = (bump // 2) * (1.8 * inv_s)
                    if up_dir > 0:
                        ty = max(p2[1], y1) + est_half_w * 0.90 + tol_pad + 1.8 * inv_s + extra_b
                    else:
                        ty = min(p1[1], y0) - est_half_w * 0.90 - tol_pad - 1.8 * inv_s - extra_b
                dim.set_location((tx, ty), leader=False, relative=False)
            elif is_narrow:
                shift_sign = prefer_shift if (bump % 2 == 0) else -prefer_shift
                # Progressive lateral shift (allows narrow inner bores to clear wider outer extension lines cleanly!)
                extra_out = (est_half_w + 1.8 * inv_s) + (bump // 2) * (est_half_w * 0.85 + 2.2 * inv_s)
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
            shoulder_segs = _compute_connecting_shoulder(tbox, dim_line_mid, cur_nx, cur_ny, p1, p2)
            pad = 0.8 * inv_s
            col_cnt = sum(1 for ob in occupied_text_boxes if _boxes_overlap(tbox, ob, pad=pad))
            cx, cy = 0.5 * (tbox[0] + tbox[2]), 0.5 * (tbox[1] + tbox[3])
            inside_part = (x0 - 0.1 * inv_s < cx < x1 + 0.1 * inv_s) and (y0 - 0.1 * inv_s < cy < y1 + 0.1 * inv_s)
            virt_lines = [
                ((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)))
                for e in virt
                if e.dxftype() == "LINE"
            ] + shoulder_segs
            self_cut_cnt = sum(1 for s, en in virt_lines if _segments_intersect_box(s, en, tbox))
            cross_cut_cnt = sum(
                1 for s, en in virt_lines for ob in occupied_text_boxes if _segments_intersect_box(s, en, ob)
            )
            old_cut_cnt = sum(
                1 for s, en in (occupied_dim_segments or ()) if _segments_intersect_box(s, en, tbox)
            )
            # Check if ANY pending WIDER outer dimension on the same side will shoot an extension line through tbox!
            future_cut_cnt = 0
            if future_ext_coords and cur_side in future_ext_coords:
                m_pad = 0.45 * inv_s
                if not is_vertical_dim and abs(dy) < 1e-3:
                    for f_coord, f_span in future_ext_coords[cur_side]:
                        if f_span > span + 0.5 and (tbox[0] - m_pad <= f_coord <= tbox[2] + m_pad):
                            future_cut_cnt += 1
                elif is_vertical_dim:
                    for f_coord, f_span in future_ext_coords[cur_side]:
                        if f_span > span + 0.5 and (tbox[1] - m_pad <= f_coord <= tbox[3] + m_pad):
                            future_cut_cnt += 1
            if (
                col_cnt == 0
                and not inside_part
                and self_cut_cnt == 0
                and cross_cut_cnt == 0
                and old_cut_cnt == 0
                and future_cut_cnt == 0
            ):
                occupied_text_boxes.append(tbox)
                for sh_p1, sh_p2 in shoulder_segs:
                    msp.add_line(sh_p1, sh_p2, dxfattribs={"layer": "DIM"})
                dim_entity = dim.dimension
                break
            # Track cleanest compact fallback (penalize cross-cuts strongly so leader_hits -> 0!)
            if rail_bump <= 6:
                pen = (
                    (1000.0 if inside_part else 0.0)
                    + col_cnt * 150.0
                    + self_cut_cnt * 120.0
                    + (cross_cut_cnt + old_cut_cnt) * 90.0
                    + future_cut_cnt * 45.0
                    + s_idx * 4.0
                    + rail_bump * 1.5
                )
                if best_fallback is None or pen < best_fallback[0]:
                    best_fallback = (pen, cur_side, sign * dist, tx, ty, 0.0, ov_use, dim_line_mid, p1_use, p2_use, (cur_nx, cur_ny))
            msp.delete_entity(dim.dimension)
        if dim_entity is not None:
            break

    if dim_entity is None:
        fb_mid = (0.5 * (p1[0] + p2[0]) + nx * (max(max_part_proj, 0.0) + base_margin), 0.5 * (p1[1] + p2[1]) + ny * (max(max_part_proj, 0.0) + base_margin))
        fb_n = (nx, ny)
        if best_fallback is not None:
            _, _fs, f_signed_dist, f_tx, f_ty, _, f_ov, f_mid, f_p1, f_p2, fb_n = best_fallback
            fb_mid = f_mid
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
            above_shift = txt_h * (1.20 if upper_dev is not None else 0.90)
            fb_mid = (0.5 * (p1[0] + p2[0]) + nx * dist, 0.5 * (p1[1] + p2[1]) + ny * dist)
            dim.set_location((fb_mid[0] + nx * above_shift, fb_mid[1] + ny * above_shift), leader=False, relative=False)
        dim.render()
        t_ents = [e for e in dim.dimension.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")]
        ext = bbox.extents(t_ents)
        if ext.has_data:
            ftbox = (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
            occupied_text_boxes.append(ftbox)
            for sh_p1, sh_p2 in _compute_connecting_shoulder(ftbox, fb_mid, fb_n[0], fb_n[1], p1, p2):
                if not _segments_intersect_box(sh_p1, sh_p2, ftbox):
                    msp.add_line(sh_p1, sh_p2, dxfattribs={"layer": "DIM"})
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
    max_callouts: int = 6,
) -> int:
    """Render approved local process callouts honoring normalized ``rel_tip`` / ``rel_pos``."""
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
        rel_pos = None
        rel_tip = None
        if isinstance(raw_c, str):
            raw_txt = raw_c
            v_req = view_order[0]
        elif isinstance(raw_c, dict):
            raw_txt = str(raw_c.get("text") or "")
            v_req = str(raw_c.get("view_type") or view_order[0]).strip().lower()
            rp = raw_c.get("rel_pos")
            if isinstance(rp, (list, tuple)) and len(rp) >= 2 and rp[0] is not None and rp[1] is not None:
                rel_pos = (float(rp[0]), float(rp[1]))
            rt = raw_c.get("rel_tip")
            if isinstance(rt, (list, tuple)) and len(rt) >= 2 and rt[0] is not None and rt[1] is not None:
                rel_tip = (float(rt[0]), float(rt[1]))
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
        pw_b = max(pbox[2] - pbox[0], 1e-3)
        ph_b = max(pbox[3] - pbox[1], 1e-3)
        occ_boxes = view_occupied_boxes.setdefault(target_v, [])
        occ_segs = view_occupied_segs.setdefault(target_v, [])

        txt_h = 2.05 * inv_s
        txt_w = max(11.0, _display_cols_estimate(txt) * 1.32) * inv_s
        has_cjk = any(ord(ch) > 126 for ch in txt)
        use_style = cjk_style if has_cjk else "Standard"

        # Map normalized rel_tip -> exact 2D anchor inside the view's part bbox when provided!
        fixed_hit: tuple[float, float] | None = None
        if rel_tip is not None:
            tx_n = min(0.98, max(0.02, rel_tip[0]))
            ty_n = min(0.98, max(0.02, rel_tip[1]))
            fixed_hit = (pbox[0] + tx_n * pw_b, pbox[1] + ty_n * ph_b)

        # Build preferred quadrant order from rel_pos (if provided) so callout sits in GT direction FIRST!
        if rel_pos is not None:
            pref_qx = "R" if rel_pos[0] >= 0.5 else "L"
            pref_qy = "T" if rel_pos[1] >= 0.5 else "B"
            alt_qx = "L" if pref_qx == "R" else "R"
            alt_qy = "B" if pref_qy == "T" else "T"
            q_order = [(pref_qx, pref_qy), (alt_qx, pref_qy), (pref_qx, alt_qy), (alt_qx, alt_qy)]
        else:
            q_order = [quad_cycle[(drawn + k) % 4] for k in range(4)]

        best_choice: tuple[float, tuple[float, float], tuple[float, float], tuple[float, float], float, tuple[float, float, float, float]] | None = None
        for q_idx, (cqx, cqy) in enumerate(q_order):
            if fixed_hit is not None:
                p_hit = fixed_hit
            else:
                hit_x = pbox[2] - 0.12 * pw_b if cqx == "R" else pbox[0] + 0.12 * pw_b
                hit_y = pbox[3] - 0.12 * ph_b if cqy == "T" else pbox[1] + 0.12 * ph_b
                p_hit = (hit_x, hit_y)
            c_land = (txt_w + 1.8 * inv_s) if cqx == "R" else -(txt_w + 1.8 * inv_s)
            for ring in range(6):
                ox_off = (6.8 + ring * 4.4) * inv_s
                oy_off = (6.2 + ring * 4.4) * inv_s
                if q_idx == 0 and rel_pos is not None and ring < 3:
                    # Honor exact rel_pos direction first: if rel_pos lies cleanly above/below part span,
                    # preserve its horizontal X position instead of pushing it past pbox[0]/pbox[2]!
                    raw_ex = pbox[0] + rel_pos[0] * pw_b
                    raw_ey = pbox[1] + rel_pos[1] * ph_b
                    if rel_pos[1] > 1.02 or rel_pos[1] < -0.02:
                        ex = max(pbox[0] - 12.0 * inv_s, min(pbox[2] + 12.0 * inv_s, raw_ex))
                        ey = (
                            max(raw_ey, pbox[3] + (5.2 + ring * 4.2) * inv_s)
                            if cqy == "T"
                            else min(raw_ey, pbox[1] - (5.2 + ring * 4.2) * inv_s)
                        )
                        ey = min(ey, pbox[3] + (16.0 + ring * 4.0) * inv_s) if cqy == "T" else max(ey, pbox[1] - (16.0 + ring * 4.0) * inv_s)
                    else:
                        ex = max(raw_ex, pbox[2] + (5.5 + ring * 4.0) * inv_s) if cqx == "R" else min(raw_ex, pbox[0] - (5.5 + ring * 4.0) * inv_s)
                        ey = max(raw_ey, pbox[3] + (5.0 + ring * 4.0) * inv_s) if cqy == "T" else min(raw_ey, pbox[1] - (5.0 + ring * 4.0) * inv_s)
                        ex = min(ex, pbox[2] + 18.0 * inv_s) if cqx == "R" else max(ex, pbox[0] - 18.0 * inv_s)
                        ey = min(ey, pbox[3] + 18.0 * inv_s) if cqy == "T" else max(ey, pbox[1] - 18.0 * inv_s)
                else:
                    ex = (pbox[2] + ox_off) if cqx == "R" else (pbox[0] - ox_off)
                    ey = (pbox[3] + oy_off) if cqy == "T" else (pbox[1] - oy_off)
                tx = (ex + 0.9 * inv_s) if cqx == "R" else (ex + c_land + 0.9 * inv_s)
                cbox = (tx, ey + 0.35 * inv_s, tx + txt_w, ey + 0.85 * inv_s + txt_h)
                ep = (ex, ey)
                lp = (ex + c_land, ey)
                ov_b = sum(1 for ob in occ_boxes if _boxes_overlap(cbox, ob, pad=1.0 * inv_s))
                cut_l = sum(1 for ob in occ_boxes if _segments_intersect_box(p_hit, ep, ob) or _segments_intersect_box(ep, lp, ob))
                hit_s = sum(1 for s0, s1 in occ_segs if _segments_intersect_box(s0, s1, cbox))
                pen = ov_b * 100.0 + hit_s * 40.0 + cut_l * 20.0 + q_idx * 4.0 + ring * 1.8
                if best_choice is None or pen < best_choice[0]:
                    best_choice = (pen, p_hit, ep, (tx, ey + 0.7 * inv_s), c_land, cbox)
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
    # Try exact clock_angle_deg FIRST, then step symmetrically (+/-15, +/-30, ...) so GT quadrant is preserved!
    angle_deltas = [0.0]
    for k_d in range(1, 13):
        angle_deltas.append(k_d * 15.0)
        if k_d < 12:
            angle_deltas.append(-k_d * 15.0)
    for step_idx, delta_ang in enumerate(angle_deltas):
        ang = angle_deg + delta_ang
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
        out_r = outer_env_r + (5.8 + (step_idx // 4) * 2.8) * inv_s
        elbow_x = center[0] + out_r * cos_a
        elbow_y = center[1] + out_r * sin_a
        land_dir = 1.0 if cos_a >= 0 else -1.0
        # Widen landing offset for long dual-signed limits so Ø symbol never clips
        is_long_diam = "(" in cad_text and "/" in cad_text
        land_len = (16.5 if is_long_diam else 10.5) * inv_s
        tx = elbow_x + land_dir * (land_len * 0.52)
        ty = elbow_y + txt_h * (1.10 if upper_dev is not None else 0.85)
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
        land_len = (16.5 if is_long_diam else 10.5) * inv_s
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
        raw_ps_b = str(sel.get("placement_side") or "").strip().upper()
        has_ref_ps = raw_ps_b in ("TOP", "BOTTOM", "LEFT", "RIGHT")
        buckets[orient].append({
            "orig_idx": orig_idx,
            "pair": pair,
            "nom": nom,
            "tol_sig": tol_sig,
            "tier_rank": tier_rank,
            "priority": int(intent.get("priority") or 0),
            "mx": 0.5 * (float(p1[0]) + float(p2[0])),
            "my": 0.5 * (float(p1[1]) + float(p2[1])),
            "req_side": raw_ps_b if has_ref_ps else str(sel.get("side") or intent.get("default_side") or ("RIGHT" if orient == "V" else "TOP")).upper(),
            "has_ref_ps": has_ref_ps,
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

        # Balance ONLY entries without an explicit reference placement_side (never flip GT BOTTOM -> TOP!)
        free_entries = [e for e in deduped if not e["has_ref_ps"]]
        if len(free_entries) >= 4:
            deduped_pos = sorted(free_entries, key=lambda e: (e[coord_key], e["nom"]))
            n_low = min(max_per_side, len(deduped_pos) // 2)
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

    # 6. Add viewports (main equal-scale + optional magnified DETAIL B inset) with crisp labels below each
    for vp in viewports:
        cx, cy = vp["paper_center"]
        vw, vh = vp["paper_size"]
        vp_scale = float(vp.get("scale") or scale)
        sheet.add_viewport(
            center=(cx, cy),
            size=(vw, vh),
            view_center_point=vp["model_center"],
            view_height=vh / max(vp_scale, 0.05),
        )
        sheet.add_text(
            vp["label"],
            dxfattribs={"insert": (cx - vw * 0.5 + 2.0, cy - vh * 0.5 - 4.4), "height": 2.35, "layer": "BORDER"},
        )

    return sheet


def _clip_segment_to_circle(
    p1: tuple[float, float],
    p2: tuple[float, float],
    center: tuple[float, float],
    radius: float,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """Exact parametric clipping of a 2D line segment to a circle ``(center, radius)``."""
    cx, cy = center
    x1, y1 = p1[0] - cx, p1[1] - cy
    x2, y2 = p2[0] - cx, p2[1] - cy
    dx, dy = x2 - x1, y2 - y1
    a = dx * dx + dy * dy
    if a <= 1e-10:
        return (p1, p2) if (x1 * x1 + y1 * y1 <= radius * radius) else None
    b = 2.0 * (x1 * dx + y1 * dy)
    c = x1 * x1 + y1 * y1 - radius * radius
    disc = b * b - 4.0 * a * c
    if disc < 0.0:
        return None
    sq = math.sqrt(disc)
    t_lo = max(0.0, (-b - sq) / (2.0 * a))
    t_hi = min(1.0, (-b + sq) / (2.0 * a))
    if t_hi <= t_lo + 1e-5:
        return None
    return (
        (p1[0] + t_lo * dx, p1[1] + t_lo * dy),
        (p1[0] + t_hi * dx, p1[1] + t_hi * dy),
    )


def _maybe_build_detail_b_inset(
    msp: Any,
    vp_specs: list[dict[str, Any]],
    view_order: Sequence[str],
    grouped_sels: Mapping[str, Sequence[tuple[dict[str, Any], dict[str, Any]]]],
    view_offsets: Mapping[str, tuple[float, float]],
    view_part_bboxes: Mapping[str, tuple[float, float, float, float]],
    view_entity_lists: Mapping[str, Sequence[Any]],
    view_occupied_boxes: Mapping[str, list[tuple[float, float, float, float]]],
    *,
    paper_scale: float,
    island_stride: float,
    fixed_avoid_boxes: Sequence[tuple[float, float, float, float]],
    notes_avoid_box: tuple[float, float, float, float] | None,
    sec_proj_view: str = "",
    sec_rot90: bool = False,
    sec_flip_y: bool = False,
) -> dict[str, Any] | None:
    """Automatically build a magnified ``DETAIL B`` inset viewport when a reduced-scale main view
    (``paper_scale <= 0.85``) contains a dense micro-feature cluster AND a clean free A3 bay
    (``>= 52 x 46 mm``) is available WITHOUT shrinking the main drawing scale.
    """
    if paper_scale > 0.85 or not vp_specs:
        return None

    # 1. Search for a dense micro-feature cluster (>= 3 small dims/radii in tight circular ROI)
    parent_order = (["section"] if "section" in view_order else []) + [v for v in view_order if v != "section"]
    best_cluster: tuple[int, float, str, tuple[float, float], float] | None = None
    for pv in parent_order:
        pbox = view_part_bboxes.get(pv)
        ox_oy = view_offsets.get(pv)
        items_pv = grouped_sels.get(pv) or ()
        if not pbox or not ox_oy or len(items_pv) < 3:
            continue
        ox, oy = ox_oy
        p_span = max(pbox[2] - pbox[0], pbox[3] - pbox[1], 1.0)
        roi_max = max(5.5, min(14.0, 0.18 * p_span))
        micro_pts: list[tuple[float, float]] = []
        lookup_v = (sec_proj_view or "right") if pv == "section" else pv
        for _sel, it in items_pv:
            nom = float(it.get("nominal_value") or 0.0)
            dt = str(it.get("dim_type") or "").upper()
            if not (nom <= 4.5 or (dt in ("RADIUS", "CHAMFER") and nom <= 2.5)):
                continue
            ancs = it.get("anchors_by_view") or {}
            anc = ancs.get(lookup_v) or ancs.get(pv)
            if not anc:
                continue
            if pv == "section":
                if sec_rot90:
                    anc = _rot90_ccw_anchor(anc)
                if sec_flip_y:
                    anc = _flip_y_anchor(anc)
            if anc.get("p1") and anc.get("p2"):
                mx = 0.5 * (float(anc["p1"][0]) + float(anc["p2"][0])) + ox
                my = 0.5 * (float(anc["p1"][1]) + float(anc["p2"][1])) + oy
                micro_pts.append((mx, my))
            elif anc.get("center"):
                micro_pts.append((float(anc["center"][0]) + ox, float(anc["center"][1]) + oy))
        if len(micro_pts) < 3:
            continue
        for pt_c in micro_pts:
            nbrs = [p for p in micro_pts if math.hypot(p[0] - pt_c[0], p[1] - pt_c[1]) <= roi_max]
            if len(nbrs) >= 3:
                cx_m = sum(p[0] for p in nbrs) / len(nbrs)
                cy_m = sum(p[1] for p in nbrs) / len(nbrs)
                r_req = max(
                    4.5,
                    min(roi_max, max(math.hypot(p[0] - cx_m, p[1] - cy_m) for p in nbrs) + 3.2),
                )
                cand = (len(nbrs), -r_req, pv, (cx_m, cy_m), r_req)
                if best_cluster is None or cand[:2] > best_cluster[:2]:
                    best_cluster = cand

    if best_cluster is None:
        return None
    _cnt, _neg_r, pv, roi_center, r_roi = best_cluster

    # 2. Find a clean free A3 paper-space rectangle (>= 52 x 46 mm) colliding with NOTHING!
    occupied_paper: list[tuple[float, float, float, float]] = list(fixed_avoid_boxes)
    if notes_avoid_box is not None:
        occupied_paper.append(notes_avoid_box)
    for spec in vp_specs:
        pcx, pcy = spec["paper_center"]
        pw, ph = spec["paper_size"]
        occupied_paper.append((pcx - pw * 0.5 - 4.0, pcy - ph * 0.5 - 8.5, pcx + pw * 0.5 + 4.0, pcy + ph * 0.5 + 4.0))

    free_box: tuple[float, float, float, float] | None = None
    # Try target box sizes from comfortable (64x52) down to compact (52x46)
    for target_w, target_h in ((64.0, 52.0), (56.0, 48.0), (52.0, 46.0)):
        # Candidate locations: bottom-middle open bay FIRST, then right/left/top open zones
        cand_centers: list[tuple[float, float]] = [
            (158.0, 14.0 + target_h * 0.5 + 5.0),
            (130.0, 14.0 + target_h * 0.5 + 5.0),
            (186.0, 14.0 + target_h * 0.5 + 5.0),
        ]
        for gx in range(42, 376, 22):
            for gy in range(82, 240, 22):
                cand_centers.append((float(gx), float(gy)))
        for fcx, fcy in cand_centers:
            rx0, ry0 = fcx - target_w * 0.5, fcy - target_h * 0.5 - 5.0
            rx1, ry1 = fcx + target_w * 0.5, fcy + target_h * 0.5
            if rx0 < 13.5 or rx1 > 406.5 or ry0 < 12.5 or ry1 > 283.0:
                continue
            if not any(
                min(rx1, ox1) > max(rx0, ox0) + 1e-4 and min(ry1, oy1) > max(ry0, oy0) + 1e-4
                for ox0, oy0, ox1, oy1 in occupied_paper
            ):
                free_box = (fcx, fcy, target_w, target_h)
                break
        if free_box is not None:
            break

    if free_box is None:
        return None
    fcx, fcy, fw, fh = free_box

    # 3. Pick largest standard detail scale >= 2x main scale fitting cleanly inside (fw, fh)
    min_det_scale = max(paper_scale * 2.0, 1.5)
    max_fit_scale = min((fw - 6.0) / max(2.2 * r_roi, 1.0), (fh - 6.0) / max(2.2 * r_roi, 1.0))
    det_scale = None
    for s in STANDARD_SCALES:
        if s >= min_det_scale - 1e-4 and s <= max_fit_scale + 1e-4:
            det_scale = s
    if det_scale is None:
        return None

    # 4. Clip parent view's VISIBLE & SECTION_HATCH geometry inside r_roi onto a dedicated Model Space island
    det_island_x = (len(view_order) + 2) * island_stride
    det_island_y = 0.0
    dx_shift = det_island_x - roi_center[0]
    dy_shift = det_island_y - roi_center[1]
    clip_r = r_roi * 1.02

    copied_cnt = 0
    for ent in view_entity_lists.get(pv) or ():
        lyr = str(getattr(ent.dxf, "layer", "") or "").upper()
        if lyr not in ("VISIBLE", "SECTION_HATCH", "CENTER"):
            continue
        et = ent.dxftype()
        if et == "LINE":
            p1 = (float(ent.dxf.start.x), float(ent.dxf.start.y))
            p2 = (float(ent.dxf.end.x), float(ent.dxf.end.y))
            clipped = _clip_segment_to_circle(p1, p2, roi_center, clip_r)
            if clipped is not None:
                msp.add_line(
                    (clipped[0][0] + dx_shift, clipped[0][1] + dy_shift),
                    (clipped[1][0] + dx_shift, clipped[1][1] + dy_shift),
                    dxfattribs={"layer": lyr},
                )
                copied_cnt += 1
        elif et == "LWPOLYLINE":
            pts = [(float(pt[0]), float(pt[1])) for pt in ent.get_points("xy")]
            # Keep consecutive clipped segments grouped as continuous LWPOLYLINEs (no micro-segment fragmentation!)
            cur_chain: list[tuple[float, float]] = []
            for k in range(len(pts) - 1):
                clipped = _clip_segment_to_circle(pts[k], pts[k + 1], roi_center, clip_r)
                if clipped is not None:
                    a_s = (clipped[0][0] + dx_shift, clipped[0][1] + dy_shift)
                    b_s = (clipped[1][0] + dx_shift, clipped[1][1] + dy_shift)
                    if not cur_chain:
                        cur_chain = [a_s, b_s]
                    elif math.hypot(cur_chain[-1][0] - a_s[0], cur_chain[-1][1] - a_s[1]) <= 0.05:
                        cur_chain.append(b_s)
                    else:
                        if len(cur_chain) >= 2:
                            msp.add_lwpolyline(cur_chain, dxfattribs={"layer": lyr})
                            copied_cnt += 1
                        cur_chain = [a_s, b_s]
                else:
                    if len(cur_chain) >= 2:
                        msp.add_lwpolyline(cur_chain, dxfattribs={"layer": lyr})
                        copied_cnt += 1
                    cur_chain = []
            if len(cur_chain) >= 2:
                msp.add_lwpolyline(cur_chain, dxfattribs={"layer": lyr})
                copied_cnt += 1
        elif et == "CIRCLE":
            c = ent.dxf.center
            r_e = float(ent.dxf.radius)
            if math.hypot(float(c.x) - roi_center[0], float(c.y) - roi_center[1]) + r_e <= clip_r:
                msp.add_circle((float(c.x) + dx_shift, float(c.y) + dy_shift), r_e, dxfattribs={"layer": lyr})
                copied_cnt += 1
        elif et == "ARC":
            c = ent.dxf.center
            r_e = float(ent.dxf.radius)
            a0 = float(ent.dxf.start_angle)
            a1 = float(ent.dxf.end_angle)
            sweep = (a1 - a0) % 360.0 or 360.0
            n_seg = max(8, int(math.ceil(sweep / 10.0)))
            prev_pt = (
                float(c.x) + r_e * math.cos(math.radians(a0)),
                float(c.y) + r_e * math.sin(math.radians(a0)),
            )
            arc_chain: list[tuple[float, float]] = []
            for k in range(1, n_seg + 1):
                ak = math.radians(a0 + sweep * (k / n_seg))
                cur_pt = (float(c.x) + r_e * math.cos(ak), float(c.y) + r_e * math.sin(ak))
                clipped = _clip_segment_to_circle(prev_pt, cur_pt, roi_center, clip_r)
                if clipped is not None:
                    a_s = (clipped[0][0] + dx_shift, clipped[0][1] + dy_shift)
                    b_s = (clipped[1][0] + dx_shift, clipped[1][1] + dy_shift)
                    if not arc_chain:
                        arc_chain = [a_s, b_s]
                    elif math.hypot(arc_chain[-1][0] - a_s[0], arc_chain[-1][1] - a_s[1]) <= 0.05:
                        arc_chain.append(b_s)
                    else:
                        if len(arc_chain) >= 2:
                            msp.add_lwpolyline(arc_chain, dxfattribs={"layer": lyr})
                            copied_cnt += 1
                        arc_chain = [a_s, b_s]
                else:
                    if len(arc_chain) >= 2:
                        msp.add_lwpolyline(arc_chain, dxfattribs={"layer": lyr})
                        copied_cnt += 1
                    arc_chain = []
                prev_pt = cur_pt
            if len(arc_chain) >= 2:
                msp.add_lwpolyline(arc_chain, dxfattribs={"layer": lyr})
                copied_cnt += 1

    if copied_cnt < 3:
        return None

    # Crisp circular boundary on magnified DETAIL B island
    msp.add_circle((det_island_x, det_island_y), clip_r, dxfattribs={"layer": "CUTLINE"})

    # 5. Draw dashed circular ROI + "DETAIL B" callout strictly OUTSIDE parent view part body!
    inv_s = 1.0 / max(paper_scale, 0.05)
    msp.add_circle(roi_center, r_roi, dxfattribs={"layer": "CUTLINE"})
    occ_pv = view_occupied_boxes.get(pv) or []
    pbox_pv = view_part_bboxes.get(pv)
    txt_h_b = 2.2 * inv_s
    lbl_b = "DETAIL B"
    lbl_w_b = len(lbl_b) * 1.45 * inv_s
    for ang_b in (55.0, 125.0, -55.0, -125.0, 35.0, 145.0):
        ra = math.radians(ang_b)
        cos_b, sin_b = math.cos(ra), math.sin(ra)
        p_rim = (roi_center[0] + r_roi * cos_b, roi_center[1] + r_roi * sin_b)
        min_r_out = r_roi + 5.5 * inv_s
        if pbox_pv is not None:
            # Push elbow cleanly outside the vertical span of pbox so "DETAIL B" never overlaps part lines!
            if sin_b > 0.2:
                dy_need = max(0.0, (pbox_pv[3] + 3.2 * inv_s) - roi_center[1])
                min_r_out = max(min_r_out, dy_need / sin_b)
            elif sin_b < -0.2:
                dy_need = max(0.0, roi_center[1] - (pbox_pv[1] - 3.2 * inv_s))
                min_r_out = max(min_r_out, dy_need / abs(sin_b))
        p_elb = (roi_center[0] + min_r_out * cos_b, roi_center[1] + min_r_out * sin_b)
        s_dir = 1.0 if cos_b >= 0.0 else -1.0
        tx_b = p_elb[0] + (0.8 * inv_s if s_dir > 0 else -(lbl_w_b + 0.8 * inv_s))
        ty_b = p_elb[1] + 0.45 * inv_s
        b_box = (tx_b, ty_b, tx_b + lbl_w_b, ty_b + txt_h_b)
        if not any(_boxes_overlap(b_box, ob, pad=0.8 * inv_s) for ob in occ_pv):
            msp.add_line(p_rim, p_elb, dxfattribs={"layer": "CUTLINE"})
            msp.add_line(p_elb, (p_elb[0] + s_dir * (lbl_w_b + 1.4 * inv_s), p_elb[1]), dxfattribs={"layer": "CUTLINE"})
            msp.add_text(lbl_b, dxfattribs={"insert": (tx_b, ty_b), "height": txt_h_b, "layer": "CUTLINE"})
            break

    det_pw = min(fw, (2.2 * clip_r) * det_scale + 4.0)
    det_ph = min(fh, (2.2 * clip_r) * det_scale + 4.0)
    return {
        "view": "detail_b",
        "label": f"DETAIL B ({format_standard_scale(det_scale)})",
        "scale": det_scale,
        "model_center": (det_island_x, det_island_y),
        "paper_center": (fcx, fcy),
        "paper_size": (det_pw, det_ph),
    }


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
    view_alignment_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Render a complete V3/V4 1:1 mm multiview DXF + PDF + Dual Dark/Light PNG and run strict audit.

    Supports all 7 canonical views (``front/back/top/bottom/left/right/section``) driven by
    universal 3D canonical & reference-aligned frames (``view_alignment_plan``), ISO 128 section
    cuts with unhatched solid shafts, HLR micro-speckle cleaning, compact A3 polygonal/skyline
    magnification + automatic ``DETAIL B`` inset, reference ``placement_side`` / ``clock_angle_deg``
    / ``rel_pos`` / ``rel_tip`` alignment, CPK/FAI badges, and dual Dark/Light PNG exports.
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    eff_theme = "light" if str(render_theme or "dark").strip().lower() == "light" else "dark"

    classification = analysis.get("classification") or {}
    part_family = str(classification.get("part_family") or "GENERAL")
    is_rot_sym = bool(classification.get("is_rotationally_symmetric"))

    # Phase G3 Task 1: Resolve canonical + aligned rendering frame (zero double-rotation!)
    # and re-project every intent's anchors to be 0.000 mm exact in active_frame!
    base_frame, active_frame, eff_alignment_plan = _resolve_active_frame(
        shape, aag, analysis, view_alignment_plan
    )
    intents_by_id: dict[str, dict[str, Any]] = {}
    for raw_it in (analysis.get("intents") or []):
        if isinstance(raw_it, dict) and raw_it.get("intent_id"):
            intents_by_id[str(raw_it["intent_id"])] = _reproject_intent_for_frame(
                raw_it, base_frame, active_frame
            )

    def _get_aligned_intent(sel_obj: dict[str, Any]) -> dict[str, Any] | None:
        iid_k = sel_obj.get("intent_id")
        if iid_k and str(iid_k) in intents_by_id:
            return intents_by_id[str(iid_k)]
        inline_it = sel_obj.get("intent")
        if isinstance(inline_it, dict):
            reproj = _reproject_intent_for_frame(inline_it, base_frame, active_frame)
            if reproj.get("intent_id"):
                intents_by_id[str(reproj["intent_id"])] = reproj
            return reproj
        return None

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

    vp = V3ViewProjector(canonical_frame=active_frame)
    cylinders = merge_logical_cylinders(aag)

    section_view_data = None
    sec_proj_view = ""
    if want_section:
        section_view_data = _build_universal_section_view(
            vp,
            shape,
            aag,
            cylinders,
            classification=classification,
            canonical_frame=active_frame,
            section_orientation=eff_alignment_plan.get("section_orientation"),
            section_flip_vertical=bool(eff_alignment_plan.get("section_flip_vertical")),
        )
        if section_view_data is not None:
            sec_proj_view = str(section_view_data.get("sec_proj_view") or "top")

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
    _b0, _b1 = aag.bbox_min, aag.bbox_max
    _f_pts = [
        _project_point_6((cx, cy, cz), "front", active_frame)
        for cx in (_b0[0], _b1[0])
        for cy in (_b0[1], _b1[1])
        for cz in (_b0[2], _b1[2])
    ]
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

    # Estimate scale using part size + compact exterior dimension envelope
    est_boxes: list[tuple[float, float]] = []
    for v in view_order:
        vd = section_view_data if v == "section" else projected[v]
        bx0, by0, bx1, by1 = vd["bbox"]
        w = max(bx1 - bx0, 1.0)
        h = max(by1 - by0, 1.0)
        pad_factor = 1.32 if dims_per_view.get(v, 0) >= 4 else (1.22 if dims_per_view.get(v, 0) > 0 else 1.08)
        est_boxes.append((w * pad_factor, h * pad_factor))

    paper_scale = _pick_standard_scale(est_boxes, usable_w=394.0, usable_h=228.0, gap_mm=7.0, view_names=view_order)
    scale_idx = min(STANDARD_SCALES.index(paper_scale) + 2, len(STANDARD_SCALES) - 1)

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
            part_max_dim_v = max(pbox[2] - pbox[0], pbox[3] - pbox[1], 1.0)
            if v == "section" and section_view_data is not None:
                h_spacing = max(0.85, min(2.4, part_max_dim_v / 34.0))
                h_groups = section_view_data.get("hatch_groups") or []
                sec_excl_boxes = section_view_data.get("unhatched_shaft_bboxes") or ()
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
                            clip_y_band=section_view_data.get("hatch_clip_y_band"),
                            exclude_boxes=sec_excl_boxes,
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
                            clip_y_band=section_view_data.get("hatch_clip_y_band"),
                            exclude_boxes=sec_excl_boxes,
                        )
                _, c_vis = _draw_hlr_edges(
                    msp, vd.get("visible") or [], ox, oy, "VISIBLE", part_max_dim=part_max_dim_v
                )
                total_circle_arcs += c_vis
                _draw_aag_centerlines(
                    msp,
                    cylinders,
                    sec_proj_view or "top",
                    pbox,
                    ox,
                    oy,
                    paper_scale,
                    rotate_90_ccw=bool(section_view_data.get("rotate_90_ccw")),
                    flip_y=bool(section_view_data.get("flip_vertical")),
                    canonical_frame=active_frame,
                )
            else:
                if not (use_double_sided_back and v in ("front", "back")):
                    _, c_hid = _draw_hlr_edges(
                        msp, vd.get("hidden") or [], ox, oy, "HIDDEN", part_max_dim=part_max_dim_v
                    )
                    total_circle_arcs += c_hid
                _, c_vis = _draw_hlr_edges(
                    msp, vd.get("visible") or [], ox, oy, "VISIBLE", part_max_dim=part_max_dim_v
                )
                total_circle_arcs += c_vis
                tan_segs = _draw_aag_tangent_transition_edges(
                    msp,
                    aag,
                    v,
                    ox,
                    oy,
                    canonical_frame=active_frame,
                    visible_edges=vd.get("visible") or (),
                )
                _draw_aag_centerlines(
                    msp, cylinders, v, pbox, ox, oy, paper_scale, canonical_frame=active_frame
                )
                if section_view_data is not None and v == section_view_data.get("parent_view"):
                    _draw_cutting_plane_indicator(
                        msp,
                        v,
                        section_view_data["cut_origin"],
                        section_view_data["cut_normal"],
                        pbox,
                        ox,
                        oy,
                        paper_scale,
                        label="A",
                        canonical_frame=active_frame,
                    )
            view_silhouette_geom[v] = _collect_view_silhouette_geom(vd.get("visible") or [], ox, oy, tan_segs)
            view_entity_lists[v] = list(msp)[before_cnt:]

        # Place selected dimensions per view (supports multi-view per feature!)
        grouped_sels: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {v: [] for v in view_order}
        for sel in selections:
            intent = _get_aligned_intent(sel)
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
            anchor_lookup_v = (sec_proj_view or "top") if v == "section" else v
            sec_rot90 = bool(v == "section" and section_view_data is not None and section_view_data.get("rotate_90_ccw"))
            sec_flip_y = bool(v == "section" and section_view_data is not None and section_view_data.get("flip_vertical"))

            def _get_view_anchor(intent_obj: dict[str, Any]) -> tuple[dict[str, Any] | None, bool, bool]:
                ancs_m = intent_obj.get("anchors_by_view") or {}
                if v == "section":
                    # Always prefer exact anchor_lookup_v in active_frame so flip/rot/orientation match 0.000 mm!
                    if anchor_lookup_v in ancs_m:
                        return ancs_m[anchor_lookup_v], sec_rot90, sec_flip_y
                    sec_anc = ancs_m.get("section")
                    if isinstance(sec_anc, dict):
                        already_r = bool(sec_anc.get("rotate_90_ccw"))
                        return sec_anc, (sec_rot90 and not already_r), sec_flip_y
                    return None, False, False
                return ancs_m.get(v), False, False

            def _render_order_key(pair: tuple[dict[str, Any], dict[str, Any]]) -> tuple[int, float]:
                anc, _, _ = _get_view_anchor(pair[1])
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
                    _anc, _need_r, _need_fy = _get_view_anchor(_it)
                    if _anc and _need_r:
                        _anc = _rot90_ccw_anchor(_anc)
                    if _anc and _need_fy:
                        _anc = _flip_y_anchor(_anc)
                    if _anc and str(_anc.get("mode") or "") == "TRUE_LINEAR" and _anc.get("p1") and _anc.get("p2"):
                        if abs(float(_anc["p2"][1]) - float(_anc["p1"][1])) > abs(float(_anc["p2"][0]) - float(_anc["p1"][0])) * 1.25:
                            sec_vert_total += 1

            drawn_diam_sigs: list[tuple[float, str]] = []
            drawn_linear_sigs: list[tuple[str, float, float, float, str, str, str]] = []
            thin_side_placed: dict[str, int] = {}
            v_span_max = max(pbox[2] - pbox[0], pbox[3] - pbox[1], 1.0)

            # Precompute pending linear/side-diam extension-line coordinates per side so narrow inner
            # dims automatically shift clear of wider outer dims' extension lines (0 leader-text hits!)
            future_ext_coords_v: dict[str, list[tuple[float, float]]] = {
                "TOP": [], "BOTTOM": [], "LEFT": [], "RIGHT": [],
            }
            for _fs, _fi in items:
                _fa, _fnr, _fnfy = _get_view_anchor(_fi)
                if not _fa:
                    continue
                if _fnr:
                    _fa = _rot90_ccw_anchor(_fa)
                if _fnfy:
                    _fa = _flip_y_anchor(_fa)
                _fm = str(_fa.get("mode") or "TRUE_LINEAR")
                if _fm in ("TRUE_LINEAR", "SIDE_LINEAR_DIAMETER") and _fa.get("p1") and _fa.get("p2"):
                    _fp1 = (float(_fa["p1"][0]) + ox, float(_fa["p1"][1]) + oy)
                    _fp2 = (float(_fa["p2"][0]) + ox, float(_fa["p2"][1]) + oy)
                    _fspan = math.hypot(_fp2[0] - _fp1[0], _fp2[1] - _fp1[1])
                    _fdx, _fdy = abs(_fp2[0] - _fp1[0]), abs(_fp2[1] - _fp1[1])
                    if _fdx >= _fdy * 1.25:
                        for _sk in ("TOP", "BOTTOM"):
                            future_ext_coords_v[_sk].append((_fp1[0], _fspan))
                            future_ext_coords_v[_sk].append((_fp2[0], _fspan))
                    elif _fdy >= _fdx * 1.25:
                        for _sk in ("LEFT", "RIGHT"):
                            future_ext_coords_v[_sk].append((_fp1[1], _fspan))
                            future_ext_coords_v[_sk].append((_fp2[1], _fspan))

            for sel, intent in items:
                anchor, need_rot, need_fy = _get_view_anchor(intent)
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
                            "p1": list(_project_point_6(p_a, anchor_lookup_v, active_frame)),
                            "p2": list(_project_point_6(p_b, anchor_lookup_v, active_frame)),
                        }
                        need_rot = sec_rot90
                        need_fy = sec_flip_y
                if not anchor:
                    continue
                if need_rot:
                    anchor = _rot90_ccw_anchor(anchor)
                if need_fy:
                    anchor = _flip_y_anchor(anchor)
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
                    _cur_side = str(sel.get("placement_side") or sel.get("side") or intent.get("default_side") or "TOP").upper()
                    _is_dup_lin = any(
                        so == _orient and st_s == _tol_sig and abs(sn - nom_val_r) <= max(0.05, nom_val_r * 0.008)
                        and (siid != _cur_iid or sside == _cur_side)
                        and (math.hypot(_mx - smx, _my - smy) <= 0.35 * v_span_max or nom_val_r >= 0.85 * v_span_max)
                        for so, sn, smx, smy, st_s, siid, sside in drawn_linear_sigs
                    )
                    if _is_dup_lin:
                        continue
                    drawn_linear_sigs.append((_orient, nom_val_r, _mx, _my, _tol_sig, _cur_iid, _cur_side))

                # Phase G3 Task 6: Honor explicit reference placement_side FIRST (never blindly flip GT side!)
                raw_ref_pside = str(sel.get("placement_side") or "").strip().upper()
                has_ref_pside = raw_ref_pside in ("TOP", "BOTTOM", "LEFT", "RIGHT")
                raw_clk_sel = sel.get("clock_angle_deg")
                ref_clock_deg: float | None = None
                if raw_clk_sel is not None:
                    try:
                        val_clk = float(raw_clk_sel)
                        if math.isfinite(val_clk):
                            ref_clock_deg = val_clk % 360.0
                    except Exception:
                        ref_clock_deg = None

                if has_ref_pside:
                    side = raw_ref_pside
                else:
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
                    if ref_clock_deg is not None:
                        ang = ref_clock_deg
                    else:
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
                        future_ext_coords=future_ext_coords_v,
                    )
                elif mode == "ANGULAR_RAYS":
                    c = anchor.get("center") or [0.0, 0.0]
                    a0 = float(anchor.get("angle_start_deg") or 0.0)
                    a1 = float(anchor.get("angle_end_deg") or 30.0)
                    span_a = (a1 - a0) % 360.0
                    if span_a <= 1e-3 or span_a > 180.0:
                        span_a = float(intent.get("nominal_value") or 30.0)
                    # Phase G3 Task 6: Align angular arc wedge to reference clock_angle_deg cleanly!
                    if ref_clock_deg is not None and str(intent.get("source_layer") or "").upper() == "LAYER_2B_RADIAL":
                        mid0 = (a0 + 0.5 * span_a) % 360.0
                        # Determine natural periodic step of radial band so wedge stays locked onto physical rays
                        step_deg: float | None = None
                        if pat_cnt >= 3 and abs(pat_cnt * span_a - 360.0) <= 8.0:
                            step_deg = 360.0 / pat_cnt
                        elif span_a >= 15.0 and abs((360.0 / span_a) - round(360.0 / span_a)) <= 0.12:
                            step_deg = span_a
                        if step_deg is not None and step_deg > 1.0:
                            delta_c = ((ref_clock_deg - mid0 + 180.0) % 360.0) - 180.0
                            k_shift = round(delta_c / step_deg)
                            a0_cand = (a0 + k_shift * step_deg) % 360.0
                            mid_cand = (a0_cand + 0.5 * span_a) % 360.0
                            err_cand = abs(((mid_cand - ref_clock_deg + 180.0) % 360.0) - 180.0)
                            if err_cand <= max(0.55 * step_deg, 22.0):
                                a0 = a0_cand
                                a1 = a0 + span_a
                            else:
                                a0 = (ref_clock_deg - 0.5 * span_a) % 360.0
                                a1 = a0 + span_a
                        else:
                            a0 = (ref_clock_deg - 0.5 * span_a) % 360.0
                            a1 = a0 + span_a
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
                        aag,
                        intent.get("face_ids") or (),
                        anchor_lookup_v,
                        ox,
                        oy,
                        pbox,
                        raw_hit,
                        canonical_frame=active_frame,
                        rotate_90_ccw=(sec_rot90 and v == "section"),
                        flip_y=(sec_flip_y and v == "section"),
                    )
                    pcx = 0.5 * (pbox[0] + pbox[2])
                    pcy = 0.5 * (pbox[1] + pbox[3])
                    qx = "R" if p_hit[0] >= pcx else "L"
                    qy = "T" if p_hit[1] >= pcy else "B"
                    # Honor reference clock_angle_deg / placement_side for radius/chamfer quadrant FIRST
                    if ref_clock_deg is not None:
                        qx = "R" if math.cos(math.radians(ref_clock_deg)) >= 0.0 else "L"
                        qy = "T" if math.sin(math.radians(ref_clock_deg)) >= 0.0 else "B"
                    elif has_ref_pside:
                        if raw_ref_pside in ("LEFT", "RIGHT"):
                            qx = "L" if raw_ref_pside == "LEFT" else "R"
                        elif raw_ref_pside in ("TOP", "BOTTOM"):
                            qy = "T" if raw_ref_pside == "TOP" else "B"
                    qkey = f"{v}:CALLOUT:{qx}{qy}"
                    r_idx = rail_counts.get(qkey, 0)
                    rail_counts[qkey] = r_idx + 1
                    txt_str = label or intent.get("label", "")
                    if pat_cnt >= 2 and not re.match(r"^\d+\s*[xX×-]", txt_str):
                        txt_str = f"{pat_cnt}-{txt_str}"
                    if is_ref_dim and not (txt_str.startswith("(") and txt_str.endswith(")")):
                        txt_str = f"({txt_str})"
                    txt_h = 2.35 * inv_s
                    txt_w = max(8.0, len(txt_str) * 1.85) * inv_s
                    land_dx = (9.5 * inv_s) if qx == "R" else (-9.5 * inv_s)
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
                        c_land = (9.5 * inv_s) if cqx == "R" else (-9.5 * inv_s)
                        for ring in range(4):
                            ox_off = (5.8 + ring * 3.5) * inv_s
                            oy_off = (5.2 + ring * 3.8) * inv_s
                            ex = (pbox[2] + ox_off) if cqx == "R" else (pbox[0] - ox_off)
                            ey = (pbox[3] + oy_off) if cqy == "T" else (pbox[1] - oy_off)
                            tx = (ex + 0.9 * inv_s) if cqx == "R" else (ex + c_land + 0.5 * inv_s)
                            cbox = (tx, ey + 0.5 * inv_s, tx + txt_w, ey + 0.85 * inv_s + txt_h)
                            ep = (ex, ey)
                            lp = (ex + c_land, ey)
                            box_ov = sum(1 for ob in occupied_boxes if _boxes_overlap(cbox, ob, pad=0.8 * inv_s))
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
                        dxfattribs={"insert": (chosen_tx, chosen_ey + 0.8 * inv_s), "height": txt_h, "layer": "DIM"},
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

        # GAP-11 + Phase G3 Task 6: Draw approved local process callouts honoring rel_pos / rel_tip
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
                max_callouts=6,
            )

        # Compute actual Model Space extents per view with compact paper-space padding (3.2 mm!)
        vp_specs: list[dict[str, Any]] = []
        pad_model = 3.2 / max(paper_scale, 0.05)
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
            gap_x=7.0,
            gap_y=9.5,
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
                gap_x=5.5,
                gap_y=7.5,
                notes_box=None,
                avoid_boxes=fixed_avoid_boxes,
                view_names=[s["view"] for s in vp_specs],
            )
            if packed is None:
                tot_w = sum(s["paper_size"][0] for s in vp_specs) + 6.0 * max(0, len(vp_specs) - 1)
                max_h = max((s["paper_size"][1] for s in vp_specs), default=1.0)
                k = min(388.0 / max(tot_w, 1.0), 205.0 / max(max_h, 1.0), 1.0)
                paper_scale = paper_scale * k
                for s in vp_specs:
                    s["paper_size"] = (s["paper_size"][0] * k, s["paper_size"][1] * k)
                packed = _layout_viewports_smart(
                    [s["paper_size"] for s in vp_specs],
                    zone_x0=13.0, zone_y0=52.0, zone_x1=407.0, zone_y1=265.0,
                    gap_x=5.5, gap_y=7.5, notes_box=None, avoid_boxes=fixed_avoid_boxes,
                    view_names=[s["view"] for s in vp_specs],
                )
        if packed is not None:
            layout_name, paper_centers = packed
            final_layout_strategy = layout_name
            for spec, p_center in zip(vp_specs, paper_centers):
                spec["paper_center"] = p_center

            # Phase G3 Task 5: Optional magnified DETAIL B inset in free A3 bay (never shrinks main scale!)
            detail_vp = _maybe_build_detail_b_inset(
                msp,
                vp_specs,
                view_order,
                grouped_sels,
                view_offsets,
                view_part_bboxes,
                view_entity_lists,
                view_occupied_boxes,
                paper_scale=paper_scale,
                island_stride=island_stride,
                fixed_avoid_boxes=fixed_avoid_boxes,
                notes_avoid_box=notes_avoid_box,
                sec_proj_view=sec_proj_view,
                sec_rot90=bool(section_view_data and section_view_data.get("rotate_90_ccw")),
                sec_flip_y=bool(section_view_data and section_view_data.get("flip_vertical")),
            )
            if detail_vp is not None:
                vp_specs.append(detail_vp)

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
            shifted_shaft_boxes: list[tuple[float, float, float, float]] = []
            if section_view_data is not None and "section" in view_offsets:
                sox, soy = view_offsets["section"]
                for sb in (section_view_data.get("unhatched_shaft_bboxes") or ()):
                    shifted_shaft_boxes.append((sb[0] + sox, sb[1] + soy, sb[2] + sox, sb[3] + soy))
            final_audit = audit_v3_dxf(
                final_dxf,
                view_part_bboxes=view_part_bboxes,
                paper_scale=paper_scale,
                expect_centerlines=expect_center,
                expect_circles=(total_circle_arcs > 0),
                unhatched_shaft_bboxes=shifted_shaft_boxes,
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
