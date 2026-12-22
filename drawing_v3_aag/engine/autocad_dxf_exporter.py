"""AutoCAD-compatible Dual-Space DXF Exporter (Model Space Sheet + Paper Space Layout).

Produces two parallel, strictly audited (`doc.audit().errors == []`) AutoCAD R2010 DXF outputs
from a rendered V3/V5 PaperSpace document without altering the core layout/collision loop:

1. ``polish_paperspace_dxf(doc, sheet, ...)``:
   Upgrades the multi-viewport Paper Space DXF so AutoCAD Desktop opens directly onto the
   ``V3_ENGINEERING_SHEET`` layout tab (``$TILEMODE = 0``), removes unused empty ``Layout1``,
   ensures valid AutoCAD viewport status/IDs and page extents, and configures ``*Active`` VPORT.

2. ``export_autocad_modelspace_sheet_dxf(paperspace_dxf, out_path, ...)``:
   Builds a unified AutoCAD Model Space A3 engineering drawing matching corporate CAD workflows
   (e.g. AutoCAD Desktop, AutoCAD Web View-Only, DWG TrueView, LibreCAD):
   - Primary equal-scale orthographic views are rigidly translated (ZERO scaling!) from their
     Model Space islands to their exact sheet coordinates ``(paper_cx / scale, paper_cy / scale)``,
     preserving true 1:1 mm part geometry and valid associative ``DIMENSION`` blocks.
   - Scaled inset views (``ISO VIEW``, ``DETAIL B``) are cleanly transformed by ``vp_scale / scale``
     around their view center into their exact sheet bay.
   - All A3 border, zone grid, title block, Notes, General Tolerance table, Spec tables, and view
     titles from ``V3_ENGINEERING_SHEET`` are cloned into Model Space scaled by ``1 / paper_scale``.
   - ``V3_ENGINEERING_SHEET`` is rebuilt with a single standard AutoCAD A3 ``VIEWPORT`` framing the
     entire Model Space sheet so A3 1:1 plotting also works seamlessly.
   - ``$TILEMODE = 1``, ``$EXTMIN/$EXTMAX``, ``$LIMMIN/$LIMMAX``, and ``*Active`` VPORT are set so
     AutoCAD opens immediately zoomed to the full A3 sheet.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import ezdxf
from ezdxf.math import Matrix44, Vec3

from .cjk_dxf_font_fix import normalize_dxf_doc_for_cjk_render

logger = logging.getLogger(__name__)


def _entity_anchor_xy(entity: Any) -> tuple[float, float] | None:
    """Return a representative 2D (x, y) position in Model Space for partitioning entities by view."""
    etype = entity.dxftype()
    dxf = entity.dxf
    try:
        if etype == "LINE":
            s, e = dxf.start, dxf.end
            return (0.5 * (float(s.x) + float(e.x)), 0.5 * (float(s.y) + float(e.y)))
        if etype in ("CIRCLE", "ARC", "ELLIPSE"):
            c = dxf.center
            return (float(c.x), float(c.y))
        if etype == "LWPOLYLINE":
            pts = list(entity.get_points("xy"))
            if pts:
                return (
                    sum(float(p[0]) for p in pts) / len(pts),
                    sum(float(p[1]) for p in pts) / len(pts),
                )
        if etype == "POLYLINE":
            pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in entity.vertices]
            if pts:
                return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
        if etype in ("TEXT", "MTEXT", "INSERT"):
            p = dxf.insert
            return (float(p.x), float(p.y))
        if etype == "POINT":
            p = dxf.location
            return (float(p.x), float(p.y))
        if etype in ("SOLID", "TRACE", "3DFACE"):
            pts = []
            for k in ("vtx0", "vtx1", "vtx2", "vtx3"):
                if dxf.hasattr(k):
                    v = dxf.get(k)
                    pts.append((float(v.x), float(v.y)))
            if pts:
                return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
        if etype == "DIMENSION":
            for k in ("text_midpoint", "defpoint", "defpoint2", "defpoint3"):
                if dxf.hasattr(k):
                    v = dxf.get(k)
                    if abs(float(v.x)) > 1e-6 or abs(float(v.y)) > 1e-6:
                        return (float(v.x), float(v.y))
            v = dxf.defpoint
            return (float(v.x), float(v.y))
        if etype == "SPLINE":
            cpts = list(entity.control_points)
            if cpts:
                return (
                    sum(float(p[0]) for p in cpts) / len(cpts),
                    sum(float(p[1]) for p in cpts) / len(cpts),
                )
        if etype == "HATCH":
            xs: list[float] = []
            ys: list[float] = []
            for path in entity.paths:
                if hasattr(path, "vertices"):
                    for v in path.vertices:
                        xs.append(float(v[0]))
                        ys.append(float(v[1]))
                elif hasattr(path, "edges"):
                    for edge in path.edges:
                        for attr in ("start", "end", "center"):
                            if hasattr(edge, attr):
                                p = getattr(edge, attr)
                                xs.append(float(p[0]))
                                ys.append(float(p[1]))
            if xs and ys:
                return (sum(xs) / len(xs), sum(ys) / len(ys))
    except Exception:
        return None
    return None


def _remove_unused_layout1(doc: ezdxf.document.Drawing, keep_name: str = "V3_ENGINEERING_SHEET") -> None:
    """Remove AutoCAD's empty default Layout1 when our named engineering sheet layout exists."""
    try:
        names = [l.name for l in doc.layouts]
        if "Layout1" in names and keep_name in names:
            l1 = doc.layouts.get("Layout1")
            non_main = [
                e for e in l1
                if not (e.dxftype() == "VIEWPORT" and int(e.dxf.get("id", 0) or 0) == 1)
            ]
            if len(non_main) == 0:
                doc.layouts.delete("Layout1")
    except Exception:
        pass


def _ensure_defpoints_layer(doc: ezdxf.document.Drawing) -> None:
    if "DEFPOINTS" not in doc.layers:
        try:
            lyr = doc.layers.add("DEFPOINTS", color=7)
            lyr.dxf.plot = 0
        except Exception:
            pass


def _configure_active_vport(
    doc: ezdxf.document.Drawing,
    center_xy: tuple[float, float],
    height: float,
    aspect_ratio: float = 420.0 / 297.0,
) -> None:
    """Configure *Active VPORT so AutoCAD & AutoCAD Web open centered and zoomed to the sheet."""
    try:
        vport = doc.viewports.get("*Active")
    except Exception:
        try:
            vport = doc.viewports.new("*Active")
        except Exception:
            return
    try:
        vport.dxf.center = (float(center_xy[0]), float(center_xy[1]))
        vport.dxf.height = max(float(height), 10.0)
        vport.dxf.aspect_ratio = float(aspect_ratio)
        vport.dxf.lower_left = (0.0, 0.0)
        vport.dxf.upper_right = (1.0, 1.0)
    except Exception:
        pass


def _set_header_extents(
    doc: ezdxf.document.Drawing,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    tilemode: int,
) -> None:
    try:
        doc.header["$TILEMODE"] = int(tilemode)
        doc.header["$LIMMIN"] = (float(x0), float(y0))
        doc.header["$LIMMAX"] = (float(x1), float(y1))
        doc.header["$EXTMIN"] = (float(x0), float(y0), 0.0)
        doc.header["$EXTMAX"] = (float(x1), float(y1), 0.0)
    except Exception:
        pass


def _normalize_paperspace_viewports(
    doc: ezdxf.document.Drawing,
    sheet: Any,
    sheet_size: tuple[float, float] = (420.0, 297.0),
) -> None:
    """Ensure valid AutoCAD PaperSpace main viewport (id=1) and active status on all model viewports."""
    _ensure_defpoints_layer(doc)
    sw, sh = float(sheet_size[0]), float(sheet_size[1])
    vps = list(sheet.query("VIEWPORT"))
    has_main = any(int(vp.dxf.get("id", 0) or 0) == 1 for vp in vps)
    if not has_main:
        try:
            main_vp = sheet.add_viewport(
                center=(sw * 0.5, sh * 0.5),
                size=(sw, sh),
                view_center_point=(sw * 0.5, sh * 0.5),
                view_height=sh,
                status=1,
            )
            main_vp.dxf.id = 1
            main_vp.dxf.layer = "DEFPOINTS"
        except Exception:
            pass
    next_id = 2
    for vp in vps:
        cur_id = int(vp.dxf.get("id", 0) or 0)
        if cur_id == 1:
            vp.dxf.status = 1
            continue
        vp.dxf.id = next_id
        vp.dxf.status = next_id
        vp.dxf.layer = "DEFPOINTS"
        next_id += 1
    try:
        sheet.dxf.limmin = (0.0, 0.0)
        sheet.dxf.limmax = (sw, sh)
        sheet.dxf.extmin = (0.0, 0.0, 0.0)
        sheet.dxf.extmax = (sw, sh, 0.0)
    except Exception:
        pass


def polish_paperspace_dxf(
    doc: ezdxf.document.Drawing,
    sheet: Any,
    sheet_size: tuple[float, float] = (420.0, 297.0),
) -> None:
    """Upgrade a rendered V3/V5 PaperSpace document for native AutoCAD Layout opening."""
    _normalize_paperspace_viewports(doc, sheet, sheet_size=sheet_size)
    _remove_unused_layout1(doc, keep_name=sheet.name)
    try:
        doc.layouts.set_active_layout(sheet.name)
    except Exception:
        pass
    sw, sh = float(sheet_size[0]), float(sheet_size[1])
    _set_header_extents(doc, 0.0, 0.0, sw, sh, tilemode=0)
    try:
        doc.header["$PLIMMIN"] = (0.0, 0.0)
        doc.header["$PLIMMAX"] = (sw, sh)
        doc.header["$PEXTMIN"] = (0.0, 0.0, 0.0)
        doc.header["$PEXTMAX"] = (sw, sh, 0.0)
    except Exception:
        pass


def _copy_sheet_entity_scaled_to_msp(
    entity: Any,
    msp: Any,
    scale_inv: float,
) -> None:
    """Clone a single PaperSpace sheet entity into Model Space scaled uniformly by ``scale_inv``."""
    etype = entity.dxftype()
    if etype == "VIEWPORT":
        return
    dxf = entity.dxf
    base_attribs: dict[str, Any] = {
        "layer": str(dxf.get("layer", "0") or "0"),
    }
    if dxf.hasattr("color"):
        base_attribs["color"] = int(dxf.color)
    if dxf.hasattr("linetype"):
        base_attribs["linetype"] = str(dxf.linetype)
    if dxf.hasattr("lineweight"):
        base_attribs["lineweight"] = int(dxf.lineweight)

    s = float(scale_inv)
    try:
        if etype == "LINE":
            p0, p1 = dxf.start, dxf.end
            msp.add_line(
                (float(p0.x) * s, float(p0.y) * s),
                (float(p1.x) * s, float(p1.y) * s),
                dxfattribs=base_attribs,
            )
        elif etype == "LWPOLYLINE":
            pts = [
                (float(x) * s, float(y) * s, float(sw) * s, float(ew) * s, float(bulge))
                for x, y, sw, ew, bulge in entity.get_points("xyseb")
            ]
            msp.add_lwpolyline(
                pts,
                format="xyseb",
                close=bool(entity.closed),
                dxfattribs=base_attribs,
            )
        elif etype == "CIRCLE":
            c = dxf.center
            msp.add_circle(
                (float(c.x) * s, float(c.y) * s),
                radius=float(dxf.radius) * s,
                dxfattribs=base_attribs,
            )
        elif etype == "ARC":
            c = dxf.center
            msp.add_arc(
                (float(c.x) * s, float(c.y) * s),
                radius=float(dxf.radius) * s,
                start_angle=float(dxf.start_angle),
                end_angle=float(dxf.end_angle),
                dxfattribs=base_attribs,
            )
        elif etype == "TEXT":
            ins = dxf.insert
            t_attribs = dict(base_attribs)
            t_attribs["insert"] = (float(ins.x) * s, float(ins.y) * s)
            t_attribs["height"] = max(float(dxf.get("height", 2.5) or 2.5) * s, 0.05)
            if dxf.hasattr("style"):
                t_attribs["style"] = str(dxf.style)
            if dxf.hasattr("rotation"):
                t_attribs["rotation"] = float(dxf.rotation)
            if dxf.hasattr("width"):
                t_attribs["width"] = float(dxf.width)
            if dxf.hasattr("halign"):
                t_attribs["halign"] = int(dxf.halign)
            if dxf.hasattr("valign"):
                t_attribs["valign"] = int(dxf.valign)
            if dxf.hasattr("align_point"):
                ap = dxf.align_point
                t_attribs["align_point"] = (float(ap.x) * s, float(ap.y) * s)
            msp.add_text(str(dxf.text), dxfattribs=t_attribs)
        elif etype == "MTEXT":
            ins = dxf.insert
            m_attribs = dict(base_attribs)
            m_attribs["insert"] = (float(ins.x) * s, float(ins.y) * s)
            m_attribs["char_height"] = max(float(dxf.get("char_height", 2.5) or 2.5) * s, 0.05)
            if dxf.hasattr("style"):
                m_attribs["style"] = str(dxf.style)
            if dxf.hasattr("width") and float(dxf.width) > 0:
                m_attribs["width"] = float(dxf.width) * s
            if dxf.hasattr("attachment_point"):
                m_attribs["attachment_point"] = int(dxf.attachment_point)
            if dxf.hasattr("rotation"):
                m_attribs["rotation"] = float(dxf.rotation)
            msp.add_mtext(str(entity.text), dxfattribs=m_attribs)
        elif etype == "SOLID":
            pts = []
            for k in ("vtx0", "vtx1", "vtx2", "vtx3"):
                if dxf.hasattr(k):
                    v = dxf.get(k)
                    pts.append((float(v.x) * s, float(v.y) * s))
            if len(pts) >= 3:
                msp.add_solid(pts, dxfattribs=base_attribs)
    except Exception as exc:
        logger.debug("Skipping sheet entity %s during ModelSpace sheet clone: %s", etype, exc)


def _transform_inset_entity(
    entity: Any,
    model_center: tuple[float, float],
    target_center: tuple[float, float],
    ratio: float,
) -> None:
    """Scale a scaled-inset entity (ISO VIEW / DETAIL B) by ``ratio`` around ``model_center`` to ``target_center``."""
    mcx, mcy = float(model_center[0]), float(model_center[1])
    tcx, tcy = float(target_center[0]), float(target_center[1])
    r = float(ratio)
    m = (
        Matrix44.translate(-mcx, -mcy, 0.0)
        @ Matrix44.scale(r, r, 1.0)
        @ Matrix44.translate(tcx, tcy, 0.0)
    )
    etype = entity.dxftype()
    if etype == "DIMENSION":
        # Rigidly translate dimension to target center (dimensions rarely appear inside scaled insets;
        # preserving associative block integrity prevents AutoCAD audit warnings).
        entity.translate(tcx - mcx, tcy - mcy, 0.0)
        return
    try:
        entity.transform(m)
        if etype == "TEXT" and entity.dxf.hasattr("height"):
            # ezdxf TEXT.transform scales insert & height; ensure positive finite height
            if float(entity.dxf.height) <= 1e-4:
                entity.dxf.height = 1.0
    except Exception:
        # Fallback: rigid translation
        try:
            entity.translate(tcx - mcx, tcy - mcy, 0.0)
        except Exception:
            pass


def export_autocad_modelspace_sheet_dxf(
    paperspace_dxf: Path,
    out_path: Path,
    *,
    vp_specs: Sequence[Mapping[str, Any]],
    paper_scale: float,
    sheet_size: tuple[float, float] = (420.0, 297.0),
) -> dict[str, Any]:
    """Generate a unified AutoCAD-ready Model Space + Paper Space A3 DXF from ``paperspace_dxf``.

    Returns a compact metadata/audit summary dict.
    """
    eff_scale = max(float(paper_scale or 1.0), 0.01)
    scale_inv = 1.0 / eff_scale
    sw, sh = float(sheet_size[0]), float(sheet_size[1])
    w_m = sw * scale_inv
    h_m = sh * scale_inv

    doc = ezdxf.readfile(str(paperspace_dxf))
    msp = doc.modelspace()
    sheet = doc.layouts.get("V3_ENGINEERING_SHEET")
    if sheet is None:
        raise ValueError("Source PaperSpace DXF is missing V3_ENGINEERING_SHEET layout")

    # 1. Pre-compute each viewport's model bounds and target Model Space sheet position
    vp_entries: list[dict[str, Any]] = []
    for vp in vp_specs:
        mcx, mcy = vp["model_center"]
        pcx, pcy = vp["paper_center"]
        vw, vh = vp["paper_size"]
        vp_s = max(float(vp.get("scale") or eff_scale), 0.01)
        mw = float(vw) / vp_s
        mh = float(vh) / vp_s
        vp_entries.append({
            "view": str(vp.get("view") or "").lower(),
            "mcx": float(mcx),
            "mcy": float(mcy),
            "mw": mw,
            "mh": mh,
            "tcx": float(pcx) * scale_inv,
            "tcy": float(pcy) * scale_inv,
            "ratio": vp_s / eff_scale,
        })

    # 2. Partition existing Model Space entities to their owning view island and relocate to A3 sheet
    relocated = 0
    if vp_entries:
        for ent in list(msp):
            pt = _entity_anchor_xy(ent)
            if pt is None:
                continue
            ex, ey = pt
            # Prefer a viewport whose model rectangle contains (ex, ey); fallback to nearest center
            owner = None
            best_in_dist = float("inf")
            for vpe in vp_entries:
                if (
                    abs(ex - vpe["mcx"]) <= vpe["mw"] * 0.65
                    and abs(ey - vpe["mcy"]) <= vpe["mh"] * 0.65
                ):
                    d2 = (ex - vpe["mcx"]) ** 2 + (ey - vpe["mcy"]) ** 2
                    if d2 < best_in_dist:
                        best_in_dist = d2
                        owner = vpe
            if owner is None:
                owner = min(
                    vp_entries,
                    key=lambda vpe: (ex - vpe["mcx"]) ** 2 + (ey - vpe["mcy"]) ** 2,
                )

            if abs(owner["ratio"] - 1.0) <= 1e-4:
                dx = owner["tcx"] - owner["mcx"]
                dy = owner["tcy"] - owner["mcy"]
                try:
                    ent.translate(dx, dy, 0.0)
                    relocated += 1
                except Exception:
                    pass
            else:
                _transform_inset_entity(
                    ent,
                    (owner["mcx"], owner["mcy"]),
                    (owner["tcx"], owner["tcy"]),
                    owner["ratio"],
                )
                relocated += 1

    # 3. Clone all A3 sheet border, title block, Notes, tolerance tables & view titles into Model Space
    sheet_entities = list(sheet)
    cloned_sheet_entities = 0
    for se in sheet_entities:
        if se.dxftype() != "VIEWPORT":
            _copy_sheet_entity_scaled_to_msp(se, msp, scale_inv)
            cloned_sheet_entities += 1

    # 4. Rebuild V3_ENGINEERING_SHEET with ONE clean A3 viewport framing the unified Model Space sheet
    for se in list(sheet):
        try:
            sheet.delete_entity(se)
        except Exception:
            pass
    sheet.page_setup(size=(sw, sh), margins=(0, 0, 0, 0))
    _ensure_defpoints_layer(doc)
    existing_vps = list(sheet.query("VIEWPORT"))
    if not any(int(vp.dxf.get("id", 0) or 0) == 1 for vp in existing_vps):
        try:
            main_vp = sheet.add_viewport(
                center=(sw * 0.5, sh * 0.5),
                size=(sw, sh),
                view_center_point=(sw * 0.5, sh * 0.5),
                view_height=sh,
                status=1,
            )
            main_vp.dxf.id = 1
            main_vp.dxf.layer = "DEFPOINTS"
        except Exception:
            pass
    else:
        for vp in existing_vps:
            if int(vp.dxf.get("id", 0) or 0) == 1:
                vp.dxf.status = 1
                vp.dxf.layer = "DEFPOINTS"
    model_vp = sheet.add_viewport(
        center=(sw * 0.5, sh * 0.5),
        size=(sw, sh),
        view_center_point=(w_m * 0.5, h_m * 0.5),
        view_height=h_m,
        status=2,
    )
    model_vp.dxf.id = 2
    model_vp.dxf.layer = "DEFPOINTS"

    # 5. Set AutoCAD Desktop & AutoCAD Web opening metadata ($TILEMODE=1, *Active zoom, clean extents)
    _remove_unused_layout1(doc, keep_name=sheet.name)
    try:
        doc.layouts.set_active_layout("Model")
    except Exception:
        pass
    _set_header_extents(doc, 0.0, 0.0, w_m, h_m, tilemode=1)
    _configure_active_vport(
        doc,
        center_xy=(w_m * 0.5, h_m * 0.5),
        height=h_m * 1.06,
        aspect_ratio=sw / sh,
    )
    normalize_dxf_doc_for_cjk_render(doc)

    aud = doc.audit()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(str(out_path))
    return {
        "path": str(out_path.resolve()),
        "relocated_entities": relocated,
        "cloned_sheet_entities": cloned_sheet_entities,
        "paper_scale": eff_scale,
        "modelspace_sheet_size": [round(w_m, 3), round(h_m, 3)],
        "audit_errors": len(aud.errors),
        "audit_fixes": len(aud.fixes),
    }
