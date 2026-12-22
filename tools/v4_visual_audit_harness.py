"""Persistent 4-Tier Fine-Grained Visual Audit Harness for V4 CAD Drawing Engine.

Generates a permanent, self-contained visual inspection archive (outside Git,
inside the caller-specified sandbox directory) with:
  - Tier 0: 300 DPI dark & light full-sheet renders from generated vector PDFs
  - Tier 1: Full-sheet 3-way comparison (Baseline Before | Current After | Reference GT)
  - Tier 2: Exact per-view 350%-400% crops from DXF view_bboxes (+ Notes/GenTol/Title block)
  - Tier 3: 500%-600% hotspot micro-zoom crops (extension origins, dense clusters, angular/detail, flags)
  - Tier 4: Diagnostic audit overlay PNG (all annotation boxes, leaders, near-misses, violations)
  - Interactive offline HTML review portal (index.html) + AUDIT_REPORT.md + audit_manifest.json
    embedding per-image Proof-of-Read pixel observations from sharded independent reviewers.

Zero hardcoded dataset paths or proprietary identifiers; all inputs come via CLI flags.
"""
from __future__ import annotations

import argparse
import html
import json
import math
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import ezdxf
from ezdxf import bbox as dxf_bbox
import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# PDF / DXF Rendering & Exact Coordinate Mapping
# ---------------------------------------------------------------------------


def _render_pdf_to_png(pdf_path: Path, png_path: Path, dpi: int = 300) -> Tuple[int, int]:
    """Render a vector PDF to crisp high-DPI PNG via pypdfium2."""
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        page = doc[0]
        scale = max(1.0, float(dpi) / 72.0)
        bmp = page.render(scale=scale)
        pil_img = bmp.to_pil().convert("RGB")
        pil_img.save(png_path, format="PNG", optimize=False)
        return pil_img.size
    finally:
        doc.close()


def _dxf_sheet_extents(dxf_path: Path) -> Tuple[float, float, float, float]:
    """Return exact outer sheet frame (xmin, ymin, xmax, ymax) in DXF coordinates."""
    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()
    # Prefer BORDER / TITLEBLOCK extents if available, else full modelspace extents
    border_ents = [
        e for e in msp
        if str(getattr(e.dxf, "layer", "") or "").upper() in ("BORDER", "TITLEBLOCK", "FRAME")
    ]
    ext = dxf_bbox.extents(border_ents, fast=True) if border_ents else dxf_bbox.extents(msp, fast=True)
    if not ext.has_data:
        ext = dxf_bbox.extents(msp, fast=True)
    if not ext.has_data:
        return (0.0, 0.0, 420.0, 297.0)
    return (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))


def _detect_content_pixel_bounds(img: Image.Image, bg_tol: int = 16) -> Tuple[int, int, int, int]:
    """Detect exact pixel bounding box of the outer sheet border inside a rendered PNG."""
    w, h = img.size
    # Sample corner background color
    bg = img.getpixel((2, 2))
    px = img.load()

    def _is_fg(c: Tuple[int, int, int]) -> bool:
        return (abs(c[0] - bg[0]) + abs(c[1] - bg[1]) + abs(c[2] - bg[2])) > bg_tol

    # Fast stride scan then refine
    step = max(1, min(w, h) // 400)
    x0, y0, x1, y1 = w - 1, h - 1, 0, 0
    for y in range(0, h, step):
        for x in range(0, w, step):
            if _is_fg(px[x, y]):
                if x < x0:
                    x0 = x
                if x > x1:
                    x1 = x
                if y < y0:
                    y0 = y
                if y > y1:
                    y1 = y
    if x1 <= x0 or y1 <= y0:
        return (0, 0, w - 1, h - 1)
    # Refine 1px within +/- step
    rx0 = max(0, x0 - step)
    for x in range(rx0, min(w, x0 + step + 1)):
        if any(_is_fg(px[x, y]) for y in range(max(0, y0), min(h, y1 + 1), max(1, step))):
            x0 = x
            break
    rx1 = min(w - 1, x1 + step)
    for x in range(rx1, max(-1, x1 - step - 1), -1):
        if any(_is_fg(px[x, y]) for y in range(max(0, y0), min(h, y1 + 1), max(1, step))):
            x1 = x
            break
    ry0 = max(0, y0 - step)
    for y in range(ry0, min(h, y0 + step + 1)):
        if any(_is_fg(px[x, y]) for x in range(max(0, x0), min(w, x1 + 1), max(1, step))):
            y0 = y
            break
    ry1 = min(h - 1, y1 + step)
    for y in range(ry1, max(-1, y1 - step - 1), -1):
        if any(_is_fg(px[x, y]) for x in range(max(0, x0), min(w, x1 + 1), max(1, step))):
            y1 = y
            break
    return (x0, y0, x1, y1)


def _extract_paperspace_viewports(
    dxf_path: Path,
) -> Tuple[Tuple[float, float, float, float], List[Dict[str, float]]]:
    """Read exact V3_ENGINEERING_SHEET PaperSpace extents and all VIEWPORT transforms."""
    doc = ezdxf.readfile(str(dxf_path))
    sheet = None
    for ln in doc.layout_names():
        if ln.upper() == "V3_ENGINEERING_SHEET":
            sheet = doc.layouts.get(ln)
            break
    if sheet is None:
        for ln in doc.layout_names():
            if ln.lower() != "model":
                cand = doc.layouts.get(ln)
                if cand is not None and len(list(cand.query("VIEWPORT"))) > 1:
                    sheet = cand
                    break
    if sheet is None:
        return (_dxf_sheet_extents(dxf_path), [])

    non_vp = [e for e in sheet if e.dxftype() != "VIEWPORT"]
    ext = dxf_bbox.extents(non_vp, fast=True) if non_vp else dxf_bbox.extents(sheet, fast=True)
    sheet_ext = (
        (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
        if ext.has_data
        else (4.0, 4.0, 416.0, 293.0)
    )
    vps: List[Dict[str, float]] = []
    for vp in sheet.query("VIEWPORT"):
        if int(getattr(vp.dxf, "id", 0) or 0) == 1:
            continue
        pw = float(getattr(vp.dxf, "width", 0.0) or 0.0)
        ph = float(getattr(vp.dxf, "height", 0.0) or 0.0)
        vh = float(getattr(vp.dxf, "view_height", 0.0) or 0.0)
        if pw <= 1e-4 or ph <= 1e-4 or vh <= 1e-4:
            continue
        pcx = float(vp.dxf.center.x)
        pcy = float(vp.dxf.center.y)
        vcx = float(vp.dxf.view_center_point.x)
        vcy = float(vp.dxf.view_center_point.y)
        vw = vh * (pw / ph)
        vps.append({
            "pcx": pcx,
            "pcy": pcy,
            "pw": pw,
            "ph": ph,
            "vcx": vcx,
            "vcy": vcy,
            "vw": vw,
            "vh": vh,
            "scale": ph / vh,
            "ms_x0": vcx - 0.5 * vw,
            "ms_y0": vcy - 0.5 * vh,
            "ms_x1": vcx + 0.5 * vw,
            "ms_y1": vcy + 0.5 * vh,
        })
    return (sheet_ext, vps)


class SheetCoordMapper:
    """Maps ModelSpace coordinates (through exact PaperSpace VIEWPORTs) or direct DXF coords onto PNG pixels."""

    def __init__(
        self,
        dxf_ext: Tuple[float, float, float, float],
        px_bounds: Tuple[int, int, int, int],
        img_size: Tuple[int, int],
        viewports: Optional[List[Dict[str, float]]] = None,
    ) -> None:
        self.dxf_ext = dxf_ext
        self.px_bounds = px_bounds
        self.img_w, self.img_h = img_size
        self.viewports = list(viewports or [])
        dx0, dy0, dx1, dy1 = dxf_ext
        px0, py0, px1, py1 = px_bounds
        self.dx0 = dx0
        self.dy0 = dy0
        self.dw = max(1e-6, dx1 - dx0)
        self.dh = max(1e-6, dy1 - dy0)
        self.px0 = float(px0)
        self.py0 = float(py0)
        self.pw = max(1.0, float(px1 - px0))
        self.ph = max(1.0, float(py1 - py0))
        sx = self.pw / self.dw
        sy = self.ph / self.dh
        self.scale = 0.5 * (sx + sy) if abs(sx - sy) / max(sx, sy) < 0.05 else min(sx, sy)
        self.ox = self.px0 + 0.5 * (self.pw - self.dw * self.scale)
        self.oy = self.py0 + 0.5 * (self.ph - self.dh * self.scale)

    def _find_vp(self, mx: float, my: float) -> Optional[Dict[str, float]]:
        if not self.viewports:
            return None
        best = None
        best_d = 1e18
        for vp in self.viewports:
            dx = max(vp["ms_x0"] - mx, 0.0, mx - vp["ms_x1"])
            dy = max(vp["ms_y0"] - my, 0.0, my - vp["ms_y1"])
            d = math.hypot(dx, dy)
            if d < best_d:
                best_d = d
                best = vp
        return best

    def paper_pt(self, sx: float, sy: float) -> Tuple[float, float]:
        px = self.ox + (sx - self.dx0) * self.scale
        py = self.oy + (self.dh - (sy - self.dy0)) * self.scale
        return (px, py)

    def pt(self, x: float, y: float, vp: Optional[Dict[str, float]] = None) -> Tuple[float, float]:
        if self.viewports:
            tvp = vp or self._find_vp(x, y)
            if tvp is not None:
                sx = tvp["pcx"] + (x - tvp["vcx"]) * tvp["scale"]
                sy = tvp["pcy"] + (y - tvp["vcy"]) * tvp["scale"]
                return self.paper_pt(sx, sy)
        return self.paper_pt(x, y)

    def box(self, b: Sequence[float], pad_px: int = 0) -> Tuple[int, int, int, int]:
        cx = 0.5 * (float(b[0]) + float(b[2]))
        cy = 0.5 * (float(b[1]) + float(b[3]))
        tvp = self._find_vp(cx, cy) if self.viewports else None
        p_bl = self.pt(float(b[0]), float(b[1]), vp=tvp)
        p_tr = self.pt(float(b[2]), float(b[3]), vp=tvp)
        x0 = max(0, int(math.floor(min(p_bl[0], p_tr[0]))) - pad_px)
        y0 = max(0, int(math.floor(min(p_bl[1], p_tr[1]))) - pad_px)
        x1 = min(self.img_w, int(math.ceil(max(p_bl[0], p_tr[0]))) + pad_px)
        y1 = min(self.img_h, int(math.ceil(max(p_bl[1], p_tr[1]))) + pad_px)
        return (x0, y0, max(x0 + 4, x1), max(y0 + 4, y1))


# ---------------------------------------------------------------------------
# Crop & Composite Builders (Tier 1, Tier 2, Tier 3, Tier 4)
# ---------------------------------------------------------------------------


def _load_font(size: int = 18) -> ImageFont.ImageFont:
    for cand in (
        "C:/Windows/Fonts/msjh.ttc",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/arial.ttf",
        "DejaVuSans.ttf",
    ):
        if Path(cand).exists():
            try:
                return ImageFont.truetype(cand, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _crop_and_scale(
    img: Image.Image,
    crop_box: Tuple[int, int, int, int],
    target_min_side: int = 960,
    target_max_side: int = 1800,
) -> Image.Image:
    cropped = img.crop(crop_box)
    cw, ch = cropped.size
    if cw < 4 or ch < 4:
        return cropped
    scale = 1.0
    if max(cw, ch) < target_min_side:
        scale = min(3.0, float(target_min_side) / float(max(cw, ch)))
    elif max(cw, ch) > target_max_side:
        scale = float(target_max_side) / float(max(cw, ch))
    if abs(scale - 1.0) > 0.04:
        nw = max(4, int(round(cw * scale)))
        nh = max(4, int(round(ch * scale)))
        cropped = cropped.resize((nw, nh), Image.Resampling.LANCZOS)
    return cropped


def _compose_strip(
    panels: Sequence[Tuple[str, Image.Image, Tuple[int, int, int]]],
    out_path: Path,
    target_h: int = 920,
) -> None:
    """Compose labeled horizontal side-by-side strip (e.g., Before | After | GT)."""
    resized: List[Tuple[str, Image.Image, Tuple[int, int, int]]] = []
    for title, im, col in panels:
        if im.height <= 0 or im.width <= 0:
            continue
        r = float(target_h) / float(im.height)
        nw = max(120, int(round(im.width * r)))
        resized.append((title, im.resize((nw, target_h), Image.Resampling.LANCZOS), col))
    if not resized:
        return
    pad = 16
    hdr = 42
    total_w = sum(im.width for _, im, _ in resized) + pad * (len(resized) + 1)
    canvas = Image.new("RGB", (total_w, target_h + hdr + pad), (15, 19, 25))
    draw = ImageDraw.Draw(canvas)
    font = _load_font(20)
    x = pad
    for title, im, col in resized:
        draw.rectangle([x, 6, x + im.width, hdr - 4], fill=(24, 30, 40), outline=(45, 55, 72))
        draw.text((x + 10, 11), title, fill=col, font=font)
        canvas.paste(im, (x, hdr))
        draw.rectangle([x, hdr, x + im.width - 1, hdr + target_h - 1], outline=(50, 60, 75))
        x += im.width + pad
    canvas.save(out_path, format="PNG")


def _draw_audit_overlay(
    base_img: Image.Image,
    mapper: SheetCoordMapper,
    geom_snap: Dict[str, Any],
    audit: Dict[str, Any],
    out_path: Path,
) -> None:
    """Render Tier 4 diagnostic overlay showing all views, annotations, leaders & flags."""
    ov = base_img.convert("RGBA")
    layer = Image.new("RGBA", ov.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    font = _load_font(20)

    # 1. View bounding boxes (cyan dashed/solid)
    for vname, vb in (geom_snap.get("view_bboxes") or {}).items():
        if len(vb) == 4:
            bx = mapper.box(vb, pad_px=4)
            draw.rectangle(bx, outline=(56, 189, 248, 200), width=3)
            draw.rectangle([bx[0], max(0, bx[1] - 26), bx[0] + 190, bx[1]], fill=(14, 32, 52, 210))
            draw.text((bx[0] + 6, max(0, bx[1] - 24)), f"VIEW: {vname}", fill=(125, 211, 252, 255), font=font)

    # 2. All leader / shoulder segments (subtle lime)
    for seg in (geom_snap.get("leader_segments") or []):
        p1 = seg.get("p1")
        p2 = seg.get("p2")
        if p1 and p2:
            q1 = mapper.pt(p1[0], p1[1])
            q2 = mapper.pt(p2[0], p2[1])
            draw.line([q1, q2], fill=(132, 204, 22, 95), width=2)

    # 3. All annotation boxes color-coded by kind
    kind_colors = {
        "DIM": (250, 204, 21, 185),             # yellow
        "RADIUS_CHAMFER": (251, 146, 60, 210),  # orange
        "CALLOUT": (249, 115, 22, 220),         # deep orange
        "CPK_SYMBOL": (192, 132, 252, 230),     # purple
        "CUTLINE": (45, 212, 191, 200),         # teal
    }
    box_by_id: Dict[str, List[float]] = {}
    for ab in (geom_snap.get("annotation_boxes") or []):
        bb = ab.get("bbox")
        if not bb or len(bb) != 4:
            continue
        box_by_id[str(ab.get("id"))] = bb
        col = kind_colors.get(str(ab.get("kind")), (226, 232, 240, 170))
        pb = mapper.box(bb, pad_px=2)
        draw.rectangle(pb, outline=col, width=2)

    # 4. Near-miss pairs (magenta outline)
    for nm in (geom_snap.get("near_miss_pairs") or []):
        for key in ("h1", "h2", "a", "b"):
            hid = nm.get(key)
            if hid and str(hid) in box_by_id:
                pb = mapper.box(box_by_id[str(hid)], pad_px=6)
                draw.rectangle(pb, outline=(232, 121, 249, 235), width=4)

    # 5. Hard violations in thick bright red
    for cp in (geom_snap.get("collision_pairs") or []):
        ids = cp if isinstance(cp, (list, tuple)) else [cp.get("h1"), cp.get("h2")]
        for hid in ids:
            if hid and str(hid) in box_by_id:
                pb = mapper.box(box_by_id[str(hid)], pad_px=8)
                draw.rectangle(pb, fill=(239, 68, 68, 70), outline=(239, 68, 68, 255), width=6)

    for lh in (geom_snap.get("leader_hits") or []):
        hid = lh.get("text_handle") or lh.get("handle") if isinstance(lh, dict) else None
        if hid and str(hid) in box_by_id:
            pb = mapper.box(box_by_id[str(hid)], pad_px=8)
            draw.rectangle(pb, fill=(239, 68, 68, 60), outline=(239, 68, 68, 255), width=5)

    for ll in (geom_snap.get("long_leaders") or []):
        p1 = ll.get("p1")
        p2 = ll.get("p2")
        if p1 and p2:
            q1 = mapper.pt(p1[0], p1[1])
            q2 = mapper.pt(p2[0], p2[1])
            draw.line([q1, q2], fill=(239, 68, 68, 255), width=6)

    # Legend banner at top-left
    status_str = "PASS" if audit.get("passed") else "FAIL"
    summary_txt = (
        f"AUDIT OVERLAY [{status_str}] | "
        f"Col={len(audit.get('text_collision_pairs') or [])} | "
        f"LdrHit={audit.get('leader_text_intersection_count', 0)} | "
        f"InBody={audit.get('dimensions_inside_body_count', 0)} | "
        f"CPKBody={audit.get('cpk_on_body_count', 0)} | "
        f"VPClip={audit.get('viewport_clipped_count', 0)} | "
        f"EmptySec={audit.get('empty_section_views', 0)} | "
        f"Flt={audit.get('floating_text_count', 0)} | "
        f"Shldr={audit.get('max_shoulder_len_mm', 0)}mm | "
        f"Ldr={audit.get('max_leader_len_mm', 0)}mm"
    )
    draw.rectangle([12, 12, min(ov.width - 12, 2300), 54], fill=(15, 23, 42, 235), outline=(59, 130, 246, 255), width=2)
    draw.text((22, 20), summary_txt, fill=(248, 250, 252, 255), font=font)

    merged = Image.alpha_composite(ov, layer).convert("RGB")
    # Save crisp readable resolution (max width 2600px) so it is sharp and manageable
    if merged.width > 2600:
        r = 2600.0 / float(merged.width)
        merged = merged.resize((2600, int(round(merged.height * r))), Image.Resampling.LANCZOS)
    merged.save(out_path, format="PNG")


def _build_hotspot_crops(
    dark_img: Image.Image,
    mapper: SheetCoordMapper,
    geom_snap: Dict[str, Any],
    dxf_path: Path,
    hotspots_dir: Path,
) -> List[Dict[str, str]]:
    """Generate Tier 3 500%-600% issue-centric micro-zoom crops."""
    hotspots_dir.mkdir(parents=True, exist_ok=True)
    created: List[Dict[str, str]] = []
    vb_map = geom_snap.get("view_bboxes") or {}
    ann_boxes = geom_snap.get("annotation_boxes") or []
    paper_scale = float(geom_snap.get("paper_scale") or 1.0)
    inv_s = 1.0 / max(paper_scale, 0.05)

    def _save_hs(fname: str, title: str, dxf_box: Tuple[float, float, float, float], pad_mm: float = 8.0) -> None:
        pad_dxf = pad_mm * inv_s
        pb = mapper.box(
            [dxf_box[0] - pad_dxf, dxf_box[1] - pad_dxf, dxf_box[2] + pad_dxf, dxf_box[3] + pad_dxf],
            pad_px=24,
        )
        im = _crop_and_scale(dark_img, pb, target_min_side=1150, target_max_side=1650)
        out = hotspots_dir / fname
        im.save(out, format="PNG")
        created.append({"file": f"hotspots/{fname}", "title": title})

    # Hotspot 1: Extension-line origins on section view (or primary linear dim anchor cluster)
    sec_box = vb_map.get("section")
    if sec_box and len(sec_box) == 4:
        sec_anns = [a for a in ann_boxes if a.get("view") == "section" and len(a.get("bbox") or []) == 4]
        xs = [sec_box[0], sec_box[2]] + [x for a in sec_anns for x in (a["bbox"][0], a["bbox"][2])]
        ys = [sec_box[1], sec_box[3]] + [y for a in sec_anns for y in (a["bbox"][1], a["bbox"][3])]
        # Focus on left-to-center hub/step region (where extension lines originate from hub walls)
        lx0 = min(xs)
        lx1 = sec_box[0] + 0.62 * (sec_box[2] - sec_box[0])
        _save_hs("hs_01_ext_line_origin.png", "500% Extension-Line Origin & Section Hub Steps", (lx0, min(ys), max(lx1, sec_box[0] + 5 * inv_s), max(ys)), pad_mm=6.0)
    elif vb_map:
        first_v = next(iter(vb_map.values()))
        _save_hs("hs_01_ext_line_origin.png", "500% Primary View Extension-Line Anchors", (first_v[0], first_v[1], first_v[2], first_v[3]), pad_mm=10.0)

    # Hotspot 2: Densest cluster of annotation boxes / balloons / callouts
    if len(ann_boxes) >= 2:
        radius_dxf = 22.0 * inv_s
        best_cluster: List[Dict[str, Any]] = []
        for a in ann_boxes:
            ba = a.get("bbox")
            if not ba or len(ba) != 4:
                continue
            ca = (0.5 * (ba[0] + ba[2]), 0.5 * (ba[1] + ba[3]))
            nbrs = []
            for b in ann_boxes:
                bb = b.get("bbox")
                if not bb or len(bb) != 4:
                    continue
                cb = (0.5 * (bb[0] + bb[2]), 0.5 * (bb[1] + bb[3]))
                if math.hypot(ca[0] - cb[0], ca[1] - cb[1]) <= radius_dxf:
                    nbrs.append(b)
            # Prioritize clusters containing CALLOUT / CPK_SYMBOL / RADIUS_CHAMFER
            score_cur = len(nbrs) + sum(1.5 for n in nbrs if n.get("kind") in ("CPK_SYMBOL", "CALLOUT", "RADIUS_CHAMFER"))
            score_best = len(best_cluster) + sum(1.5 for n in best_cluster if n.get("kind") in ("CPK_SYMBOL", "CALLOUT", "RADIUS_CHAMFER"))
            if score_cur > score_best:
                best_cluster = nbrs
        if best_cluster:
            xs = [x for a in best_cluster for x in (a["bbox"][0], a["bbox"][2])]
            ys = [y for a in best_cluster for y in (a["bbox"][1], a["bbox"][3])]
            _save_hs("hs_02_dense_cluster.png", f"500% Densest Annotation/Balloon Cluster ({len(best_cluster)} items)", (min(xs), min(ys), max(xs), max(ys)), pad_mm=9.0)

    # Hotspot 3: Angular arcs / radial slot pattern OR DETAIL B inset
    detail_box = vb_map.get("detail_b") or vb_map.get("detail")
    if detail_box and len(detail_box) == 4:
        _save_hs("hs_03_detail_or_angular.png", "500% DETAIL B Micro-Feature Inset", (detail_box[0], detail_box[1], detail_box[2], detail_box[3]), pad_mm=10.0)
    else:
        ang_anns = [a for a in ann_boxes if "°" in str(a.get("text") or "") or "deg" in str(a.get("text") or "").lower()]
        if ang_anns:
            xs = [x for a in ang_anns for x in (a["bbox"][0], a["bbox"][2])]
            ys = [y for a in ang_anns for y in (a["bbox"][1], a["bbox"][3])]
            v_ang = ang_anns[0].get("view")
            if v_ang and v_ang in vb_map:
                vb = vb_map[v_ang]
                xs.extend([vb[0], vb[2]])
                ys.extend([vb[1], vb[3]])
            _save_hs("hs_03_detail_or_angular.png", "500% Angular & Radial Pattern Cluster", (min(xs), min(ys), max(xs), max(ys)), pad_mm=7.0)

    # Hotspot 4: Any audit flags (collisions, leader hits, long leaders, or tightest near-miss)
    box_by_id = {str(a.get("id")): a.get("bbox") for a in ann_boxes if a.get("bbox")}
    flag_pts: List[Tuple[float, float]] = []
    flag_label = ""
    for cp in (geom_snap.get("collision_pairs") or [])[:3]:
        ids = cp if isinstance(cp, (list, tuple)) else [cp.get("h1"), cp.get("h2")]
        for hid in ids:
            b = box_by_id.get(str(hid))
            if b:
                flag_pts.extend([(b[0], b[1]), (b[2], b[3])])
                flag_label = "500% FLAGGED COLLISION"
    if not flag_pts:
        for ll in (geom_snap.get("long_leaders") or [])[:2]:
            if ll.get("p1") and ll.get("p2"):
                flag_pts.extend([tuple(ll["p1"]), tuple(ll["p2"])])
                oid = str(ll.get("owner_id") or "")
                if oid and oid in box_by_id:
                    ob = box_by_id[oid]
                    flag_pts.extend([(ob[0], ob[1]), (ob[2], ob[3])])
                flag_label = "500% FLAGGED LONG LEADER/SHOULDER"
    if not flag_pts:
        for nm in (geom_snap.get("near_miss_pairs") or [])[:2]:
            for key in ("h1", "h2", "a", "b"):
                b = box_by_id.get(str(nm.get(key)))
                if b:
                    flag_pts.extend([(b[0], b[1]), (b[2], b[3])])
                    flag_label = "500% Tightest Near-Miss Clearance Check"
    if flag_pts:
        xs = [p[0] for p in flag_pts]
        ys = [p[1] for p in flag_pts]
        _save_hs("hs_04_audit_flags.png", flag_label, (min(xs), min(ys), max(xs), max(ys)), pad_mm=10.0)

    return created


def _build_per_view_crops(
    dark_img: Image.Image,
    mapper: SheetCoordMapper,
    geom_snap: Dict[str, Any],
    gt_img: Optional[Image.Image],
    gt_view_topology: Optional[Dict[str, Any]],
    gt_dxf_path: Optional[Path],
    views_dir: Path,
) -> List[Dict[str, str]]:
    """Generate Tier 2 exact per-view 350%-400% crops (never cutting a view in half)."""
    views_dir.mkdir(parents=True, exist_ok=True)
    created: List[Dict[str, str]] = []
    vb_map = geom_snap.get("view_bboxes") or {}
    ann_boxes = geom_snap.get("annotation_boxes") or []
    paper_scale = float(geom_snap.get("paper_scale") or 1.0)
    inv_s = 1.0 / max(paper_scale, 0.05)

    # Optional GT view mapper for exact per-view side-by-side crops
    gt_mapper: Optional[SheetCoordMapper] = None
    gt_views_by_type: Dict[str, List[float]] = {}
    if gt_img is not None and gt_dxf_path is not None and gt_dxf_path.exists() and gt_view_topology:
        try:
            gt_ext = _dxf_sheet_extents(gt_dxf_path)
            gt_px = _detect_content_pixel_bounds(gt_img)
            gt_mapper = SheetCoordMapper(gt_ext, gt_px, gt_img.size)
            for v in (gt_view_topology.get("views") or []):
                vt = str(v.get("view_type") or "")
                bb = v.get("bbox")
                if vt and isinstance(bb, list) and len(bb) == 4 and vt not in gt_views_by_type:
                    gt_views_by_type[vt] = bb
        except Exception:
            gt_mapper = None

    for vname, vb in vb_map.items():
        if not vb or len(vb) != 4:
            continue
        # Expand view bbox to include ALL annotations owned by this view!
        xs = [float(vb[0]), float(vb[2])]
        ys = [float(vb[1]), float(vb[3])]
        for a in ann_boxes:
            if a.get("view") == vname and len(a.get("bbox") or []) == 4:
                bb = a["bbox"]
                xs.extend([float(bb[0]), float(bb[2])])
                ys.extend([float(bb[1]), float(bb[3])])
        pad_dxf = 12.0 * inv_s
        pb = mapper.box([min(xs) - pad_dxf, min(ys) - pad_dxf, max(xs) + pad_dxf, max(ys) + pad_dxf], pad_px=20)
        v_crop = _crop_and_scale(dark_img, pb, target_min_side=980, target_max_side=1600)

        safe_name = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in str(vname).lower())
        gt_crop = None
        if gt_mapper is not None and gt_img is not None and vname in gt_views_by_type:
            gb = gt_views_by_type[vname]
            gw = max(5.0, float(gb[2]) - float(gb[0]))
            gh = max(5.0, float(gb[3]) - float(gb[1]))
            gpad = max(gw, gh) * 0.30
            gpb = gt_mapper.box([gb[0] - gpad, gb[1] - gpad, gb[2] + gpad, gb[3] + gpad], pad_px=16)
            gt_crop = _crop_and_scale(gt_img, gpb, target_min_side=980, target_max_side=1600)

        out_fname = f"view_{safe_name}.png"
        if gt_crop is not None:
            _compose_strip(
                [
                    (f"V4.3 {vname.upper()} (350%+)", v_crop, (74, 222, 128)),
                    (f"Reference GT {vname.upper()}", gt_crop, (96, 165, 250)),
                ],
                views_dir / out_fname,
                target_h=900,
            )
            created.append({"file": f"views/{out_fname}", "title": f"View: {vname.upper()} (V4.3 vs GT)"})
        else:
            v_crop.save(views_dir / out_fname, format="PNG")
            created.append({"file": f"views/{out_fname}", "title": f"View: {vname.upper()} (V4.3 350%+)"})

    # Also crop any extra PaperSpace DETAIL B viewport if not already in view_bboxes
    if mapper.viewports and not any("detail" in str(k).lower() for k in vb_map):
        for vi, vp in enumerate(mapper.viewports):
            # Check if viewport's ModelSpace center falls far outside all listed view_bboxes
            vcx, vcy = vp["vcx"], vp["vcy"]
            matched_existing = any(
                (float(vb[0]) - 25.0 <= vcx <= float(vb[2]) + 25.0 and float(vb[1]) - 25.0 <= vcy <= float(vb[3]) + 25.0)
                for vb in vb_map.values()
                if len(vb) == 4
            )
            if not matched_existing:
                pb = mapper.box([vp["ms_x0"], vp["ms_y0"], vp["ms_x1"], vp["ms_y1"]], pad_px=24)
                dcrop = _crop_and_scale(dark_img, pb, target_min_side=980, target_max_side=1500)
                dcrop.save(views_dir / "view_detail_b.png", format="PNG")
                created.append({"file": "views/view_detail_b.png", "title": "View: DETAIL B (Magnified Inset)"})
                break

    # Notes + General Tolerance Table + Title Block bottom strip crop
    w, h = dark_img.size
    bot_box = (0, int(h * 0.64), w, h)
    bot_crop = _crop_and_scale(dark_img, bot_box, target_min_side=1100, target_max_side=2200)
    bot_crop.save(views_dir / "block_notes_tol_title.png", format="PNG")
    created.append({"file": "views/block_notes_tol_title.png", "title": "Notes + General Tolerance Table + Title Block (CJK Check)"})

    return created


# ---------------------------------------------------------------------------
# Offline Interactive HTML Review Portal & Markdown Report Builder
# ---------------------------------------------------------------------------


def build_portal_and_report(archive_dir: Path) -> None:
    """Build standalone offline index.html and AUDIT_REPORT.md from audit_manifest.json + reviews/*.json."""
    manifest_path = archive_dir / "audit_manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Missing {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # Merge any sharded reviewer JSON files from archive_dir/reviews/*.json
    reviews_dir = archive_dir / "reviews"
    reviews_by_model: Dict[str, Dict[str, Any]] = {}
    reviewer_summaries: List[Dict[str, Any]] = []
    if reviews_dir.exists():
        for rf in sorted(reviews_dir.glob("*.json")):
            try:
                rdata = json.loads(rf.read_text(encoding="utf-8"))
            except Exception:
                continue
            reviewer_summaries.append({
                "reviewer_id": rdata.get("reviewer_id", rf.stem),
                "role": rdata.get("role", ""),
                "verdict": rdata.get("verdict", "PENDING"),
                "files_read_count": len(rdata.get("files_read") or []),
                "models_covered": list((rdata.get("models") or {}).keys()),
                "summary": rdata.get("summary", ""),
            })
            for mid, mrev in (rdata.get("models") or {}).items():
                reviews_by_model[mid] = {
                    **mrev,
                    "reviewer_id": rdata.get("reviewer_id", rf.stem),
                    "reviewer_role": rdata.get("role", ""),
                }

    models_data = manifest.get("models") or []
    for m in models_data:
        rev = reviews_by_model.get(m["id"])
        if rev:
            m["review"] = rev

    # Collect browser E2E screenshots if present
    e2e_dir = archive_dir / "browser_e2e"
    e2e_imgs = []
    if e2e_dir.exists():
        for p in sorted(e2e_dir.glob("*.png")):
            e2e_imgs.append({"file": f"browser_e2e/{p.name}", "name": p.name})
    manifest["browser_e2e"] = e2e_imgs
    manifest["reviewer_summaries"] = reviewer_summaries
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # Build Markdown summary report
    md_lines = [
        f"# Visual Audit Archive Report ({manifest.get('release', 'v4_3')})",
        "",
        f"- Generated UTC: `{manifest.get('generated_at', '')}`",
        f"- Git HEAD: `{manifest.get('git_head', '')}`",
        f"- Models Audited: `{len(models_data)}`",
        "",
        "## Model Summary & Audit Gate Metrics",
        "",
        "| Model ID | Group | Shard | Views | Scale | Dims | Col | LdrHit | InBody | CPKBody | VPClip | EmptySec | Flt | MaxShldr | MaxLdr | Audit | Visual Review |",
        "| :--- | :---: | :---: | :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: |",
    ]
    for m in models_data:
        au = m.get("audit") or {}
        rev = m.get("review") or {}
        rv_status = rev.get("verdict", "PENDING")
        md_lines.append(
            f"| `{m['id']}` | {m.get('group','')} | {m.get('shard','')} | `{','.join(m.get('rendered_views') or [])}` | "
            f"`{m.get('scale_label') or '-'}` | {au.get('dimension_count', 0)} | "
            f"{len(au.get('text_collision_pairs') or [])} | {au.get('leader_text_intersection_count', 0)} | "
            f"{au.get('dimensions_inside_body_count', 0)} | {au.get('cpk_on_body_count', 0)} | "
            f"{au.get('viewport_clipped_count', 0)} | {au.get('empty_section_views', 0)} | "
            f"{au.get('floating_text_count', 0)} | {au.get('max_shoulder_len_mm', 0)} | "
            f"{au.get('max_leader_len_mm', 0)} | {'PASS' if au.get('passed') else 'FAIL'} | **{rv_status}** |"
        )
    if reviewer_summaries:
        md_lines.extend(["", "## Independent Visual Reviewer Proof-of-Read Summaries", ""])
        for rs in reviewer_summaries:
            md_lines.append(
                f"- **{rs['reviewer_id']}** ({rs['role']}): `{rs['verdict']}` — Read `{rs['files_read_count']}` PNGs across `{', '.join(rs['models_covered'])}` — {rs['summary']}"
            )
    (archive_dir / "AUDIT_REPORT.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    # Build clean flat dark-CAD offline HTML dashboard (zero external CDN dependencies, zero emojis, zero gradients)
    cards_html: List[str] = []
    for m in models_data:
        mid = html.escape(m["id"])
        grp = html.escape(str(m.get("group") or ""))
        shard = html.escape(str(m.get("shard") or ""))
        au = m.get("audit") or {}
        rev = m.get("review") or {}
        rv_verdict = str(rev.get("verdict") or "PENDING").upper()
        audit_ok = bool(au.get("passed"))
        col_cnt = len(au.get("text_collision_pairs") or [])
        lh_cnt = int(au.get("leader_text_intersection_count") or 0)
        cpk_cnt = int(au.get("cpk_on_body_count") or 0)
        esec_cnt = int(au.get("empty_section_views") or 0)
        flt_cnt = int(au.get("floating_text_count") or 0)
        badge_cls = "pass" if (audit_ok and rv_verdict == "PASS") else ("fail" if (not audit_ok or rv_verdict == "FAIL") else "warn")

        per_img_notes: Dict[str, str] = rev.get("image_notes") or {}

        def _img_tile(rel_path: str, caption: str) -> str:
            full_rel = f"models/{m['id']}/{rel_path}"
            note = per_img_notes.get(rel_path) or per_img_notes.get(Path(rel_path).name) or ""
            note_html = f'<div class="por-note"><strong>Reviewer Pixel Note:</strong> {html.escape(note)}</div>' if note else ""
            return (
                f'<div class="tile">'
                f'<div class="tile-cap">{html.escape(caption)}</div>'
                f'<a href="{html.escape(full_rel)}" target="_blank"><img src="{html.escape(full_rel)}" loading="lazy" alt="{html.escape(caption)}" /></a>'
                f'{note_html}'
                f'</div>'
            )

        tiles = []
        if m.get("full_sbs_file"):
            tiles.append(_img_tile(m["full_sbs_file"], "Tier 1: V4.2 Before | V4.3 After | Reference GT"))
        if m.get("overlay_file"):
            tiles.append(_img_tile(m["overlay_file"], "Tier 4: Strict All-Entity Audit Overlay"))
        for vitem in (m.get("view_crops") or []):
            tiles.append(_img_tile(vitem["file"], f"Tier 2 — {vitem['title']}"))
        for hitem in (m.get("hotspot_crops") or []):
            tiles.append(_img_tile(hitem["file"], f"Tier 3 — {hitem['title']}"))
        if m.get("light_300dpi_file"):
            tiles.append(_img_tile(m["light_300dpi_file"], "Tier 0: 300 DPI Light Print Sheet"))

        rubric_rows = []
        for k, v in (rev.get("rubric") or {}).items():
            rubric_rows.append(f"<li><code>{html.escape(str(k))}</code>: {html.escape(str(v))}</li>")
        rev_block = ""
        if rev:
            rev_block = (
                f'<div class="rev-box">'
                f'<div><strong>Reviewer:</strong> {html.escape(str(rev.get("reviewer_id","")))} '
                f'({html.escape(str(rev.get("reviewer_role","")))}) | '
                f'<strong>Verdict:</strong> <span class="badge {badge_cls}">{html.escape(rv_verdict)}</span> | '
                f'<strong>Files Read:</strong> {len(rev.get("files_read") or [])}</div>'
                f'<p>{html.escape(str(rev.get("summary") or ""))}</p>'
                + (f'<ul class="rubric">{"".join(rubric_rows)}</ul>' if rubric_rows else "")
                + "</div>"
            )

        cards_html.append(
            f'<section class="card" data-group="{grp}" data-status="{badge_cls}">'
            f'<div class="card-hdr">'
            f'<div><span class="badge {badge_cls}">{html.escape(rv_verdict)}</span> '
            f'<strong>{mid}</strong> <span class="meta">[{grp} | {shard} | scale={html.escape(str(m.get("scale_label") or "-"))} | views={html.escape(",".join(m.get("rendered_views") or []))}]</span></div>'
            f'<div class="metrics">Dims:{au.get("dimension_count",0)} | Col:{col_cnt} | LdrHit:{lh_cnt} | InBody:{au.get("dimensions_inside_body_count",0)} | CPKBody:{cpk_cnt} | VPClip:{au.get("viewport_clipped_count",0)} | EmptySec:{esec_cnt} | Flt:{flt_cnt} | Shldr:{au.get("max_shoulder_len_mm",0)}mm | Ldr:{au.get("max_leader_len_mm",0)}mm</div>'
            f'</div>'
            f'<div class="focus">Focus: {html.escape(str(m.get("focus") or ""))}</div>'
            f'{rev_block}'
            f'<div class="grid">{"".join(tiles)}</div>'
            f'</section>'
        )

    e2e_html = ""
    if e2e_imgs:
        etiles = "".join(
            f'<div class="tile"><div class="tile-cap">{html.escape(x["name"])}</div>'
            f'<a href="{html.escape(x["file"])}" target="_blank"><img src="{html.escape(x["file"])}" loading="lazy" /></a></div>'
            for x in e2e_imgs
        )
        e2e_html = f'<section class="card" data-group="e2e" data-status="pass"><div class="card-hdr"><strong>Live :8004 Browser E2E Verification Captures</strong></div><div class="grid">{etiles}</div></section>'

    doc_html = f"""<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8" />
<title>V4.3 Persistent Visual Audit Archive</title>
<style>
  body {{ margin:0; font-family: "Segoe UI", "Microsoft JhengHei", sans-serif; background:#171717; color:#e5e5e5; }}
  header {{ position:sticky; top:0; z-index:20; background:#1f1f1f; border-bottom:1px solid #333; padding:14px 20px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; }}
  h1 {{ margin:0; font-size:18px; color:#f5f5f5; }}
  .controls button {{ background:#262626; color:#e5e5e5; border:1px solid #404040; padding:6px 12px; border-radius:4px; cursor:pointer; margin-right:6px; font-size:13px; }}
  .controls button.active {{ background:#2563eb; border-color:#2563eb; color:#fff; }}
  main {{ padding:18px 20px; max-width:1920px; margin:0 auto; }}
  .card {{ background:#1f1f1f; border:1px solid #303030; border-radius:6px; margin-bottom:20px; padding:14px; }}
  .card-hdr {{ display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; border-bottom:1px solid #2e2e2e; padding-bottom:8px; }}
  .meta {{ color:#a3a3a3; font-size:12px; margin-left:6px; }}
  .metrics {{ font-family:Consolas, monospace; font-size:12px; color:#93c5fd; }}
  .focus {{ font-size:12px; color:#cbd5e1; margin:8px 0; }}
  .rev-box {{ background:#141a22; border:1px solid #263447; border-radius:4px; padding:10px 12px; margin:8px 0 12px; font-size:12px; }}
  .rubric {{ columns:2; margin:6px 0 0 18px; padding:0; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(460px, 1fr)); gap:12px; margin-top:10px; }}
  .tile {{ background:#121212; border:1px solid #2a2a2a; border-radius:4px; overflow:hidden; display:flex; flex-direction:column; }}
  .tile-cap {{ padding:6px 10px; font-size:12px; font-weight:600; background:#222; color:#d4d4d4; border-bottom:1px solid #2e2e2e; }}
  .tile img {{ width:100%; height:auto; display:block; cursor:zoom-in; }}
  .por-note {{ padding:8px 10px; font-size:12px; color:#bbf7d0; background:#0f1d16; border-top:1px solid #1f3a2c; line-height:1.45; }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:3px; font-size:11px; font-weight:700; }}
  .badge.pass {{ background:#166534; color:#dcfce7; }}
  .badge.warn {{ background:#854d0e; color:#fef9c3; }}
  .badge.fail {{ background:#991b1b; color:#fee2e2; }}
</style>
</head>
<body>
<header>
  <div>
    <h1>V4.3 Persistent 4-Tier Visual Audit Archive</h1>
    <div class="meta">Release: {html.escape(str(manifest.get("release","v4_3")))} | Git: {html.escape(str(manifest.get("git_head","")))} | Models: {len(models_data)} | Click any image to open full resolution in a new tab</div>
  </div>
  <div class="controls">
    <button class="active" onclick="filterCards('all', this)">All ({len(models_data)})</button>
    <button onclick="filterCards('core', this)">Core Categories</button>
    <button onclick="filterCards('blind', this)">Unseen Blind (U01-U07)</button>
    <button onclick="filterCards('fail', this)">Flagged / Fail</button>
    <button onclick="filterCards('e2e', this)">Live Browser E2E</button>
  </div>
</header>
<main>
  {"".join(cards_html)}
  {e2e_html}
</main>
<script>
function filterCards(mode, btn) {{
  document.querySelectorAll('.controls button').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  document.querySelectorAll('section.card').forEach(el => {{
    const g = el.getAttribute('data-group');
    const s = el.getAttribute('data-status');
    const show = (mode === 'all') || (mode === g) || (mode === 'fail' && s !== 'pass');
    el.style.display = show ? '' : 'none';
  }});
}}
</script>
</body>
</html>
"""
    (archive_dir / "index.html").write_text(doc_html, encoding="utf-8")


# ---------------------------------------------------------------------------
# Main Runner
# ---------------------------------------------------------------------------


def run_harness(args: argparse.Namespace) -> int:
    archive_dir = Path(args.out_dir).resolve()
    archive_dir.mkdir(parents=True, exist_ok=True)
    if args.rebuild_portal_only:
        build_portal_and_report(archive_dir)
        print(f"Portal rebuilt: {archive_dir / 'index.html'}")
        return 0

    from drawing_v3_aag.engine.v3_main import V3EngineService
    from drawing_v3_aag.engine.cjk_dxf_font_fix import render_dxf_to_cjk_png

    cases = json.loads(Path(args.cases_json).read_text(encoding="utf-8"))
    if args.only:
        wanted = {x.strip() for x in args.only.split(",") if x.strip()}
        cases = [c for c in cases if c["id"] in wanted]

    db_path = Path(args.db_path).resolve()
    personal_db = Path(args.personal_db_path).resolve()
    baseline_dir = archive_dir / "_v4_2_baseline"
    models_root = archive_dir / "models"
    models_root.mkdir(parents=True, exist_ok=True)

    svc = V3EngineService(
        archive_dir / "_tmp_svc_runs",
        personal_db_path=personal_db,
        historical_db_path=db_path,
    )

    # Load GT view topologies, material labels & cleaned CJK notes from SQLite
    gt_topo_map: Dict[str, Dict[str, Any]] = {}
    gt_mat_map: Dict[str, str] = {}
    gt_notes_map: Dict[str, List[str]] = {}
    if db_path.exists():
        conn = sqlite3.connect(str(db_path))
        try:
            for dfile, vtj, mraw in conn.execute("SELECT drawing_file, view_topology_json, material_raw FROM drawings"):
                if dfile:
                    dl = str(dfile).lower()
                    if mraw:
                        gt_mat_map[dl] = str(mraw).strip()
                    if vtj:
                        try:
                            gt_topo_map[dl] = json.loads(vtj)
                        except Exception:
                            pass
            for dfile, ctxt in conn.execute(
                "SELECT drawing_file, clean_text FROM drawing_notes_items "
                "WHERE clean_text IS NOT NULL AND TRIM(clean_text) != '' "
                "ORDER BY drawing_file, item_index ASC"
            ):
                if dfile and ctxt:
                    dl = str(dfile).lower()
                    arr = gt_notes_map.setdefault(dl, [])
                    if len(arr) < 6:
                        arr.append(str(ctxt).strip())
        finally:
            conn.close()

    # Load existing manifest models when running with --only so we merge cleanly
    manifest_path = archive_dir / "audit_manifest.json"
    existing_by_id: Dict[str, Dict[str, Any]] = {}
    if manifest_path.exists():
        try:
            old_m = json.loads(manifest_path.read_text(encoding="utf-8"))
            for row in (old_m.get("models") or []):
                existing_by_id[row["id"]] = row
        except Exception:
            pass

    for idx, c in enumerate(cases, start=1):
        cid = c["id"]
        stp_path = Path(c["step_path"])
        gt_dxf_name = c["gt_dxf_name"]
        gt_dxf_path = Path(c["gt_dxf_path"]) if c.get("gt_dxf_path") else None
        print(f"[{idx}/{len(cases)}] Auditing {cid} ({gt_dxf_name})...", flush=True)

        mdir = models_root / cid
        mdir.mkdir(parents=True, exist_ok=True)
        v4_out = mdir / "_render_raw"

        if args.recrop_only and (v4_out / "v3_multiview.dxf").exists() and (mdir / "metrics.json").exists():
            old_rec = json.loads((mdir / "metrics.json").read_text(encoding="utf-8"))
            dxf_path = v4_out / "v3_multiview.dxf"
            dark_pdf = v4_out / "v3_multiview_dark.pdf"
            light_pdf = v4_out / "v3_multiview_light.pdf"
            if not dark_pdf.exists():
                dark_pdf = v4_out / "v3_multiview.pdf"
            if not light_pdf.exists():
                light_pdf = v4_out / "v3_multiview.pdf"
            from drawing_v3_aag.engine.quality_audit import audit_v3_dxf
            # Recover view_part_bboxes from PaperSpace viewports or old_rec
            old_audit = old_rec.get("audit") or {}
            sheet_ext, vps = _extract_paperspace_viewports(dxf_path)
            # Re-run fast audit to get fresh geometry_snapshot
            _doc = ezdxf.readfile(str(dxf_path))
            _vnames = list(old_rec.get("rendered_views") or [])
            _vb_est: Dict[str, Tuple[float, float, float, float]] = {}
            for vi, vp in enumerate(vps):
                vn = _vnames[vi] if vi < len(_vnames) else (f"detail_b" if vi == len(_vnames) else f"view_{vi}")
                _vb_est[vn] = (vp["ms_x0"], vp["ms_y0"], vp["ms_x1"], vp["ms_y1"])
            audit = audit_v3_dxf(dxf_path, view_part_bboxes=_vb_est, paper_scale=old_audit.get("paper_scale"))
            # Preserve original strict audit counts (which used tight part bboxes) while keeping geometry_snapshot
            geom_snap = audit.get("geometry_snapshot") or {}
            # Keep tight view_bboxes from viewport bounds or audit
            audit_for_save = old_audit
            rres = {
                "rendered_views": old_rec.get("rendered_views") or [],
                "scale_label": old_rec.get("scale_label"),
            }
            matched = [None] * int(old_rec.get("matched_count") or 0)
            ap = {"unmatched_cases": [None] * int(old_rec.get("unmatched_count") or 0)}
            vap = {"orientation_kind": old_rec.get("orientation_kind")}
        else:
            if v4_out.exists():
                shutil.rmtree(v4_out, ignore_errors=True)

            ana = svc.load_and_analyse(stp_path, profile_id="v43_audit")
            ap = svc.map_company_drawing_rules(stp_path, gt_dxf_name, profile_id="v43_audit")
            matched = ap.get("matched_items") or []
            rec_views = ap.get("recommended_views") or ["front", "section"]
            gen_tol = ap.get("general_tolerance_table")
            callouts = list(ap.get("process_callouts") or [])
            vap = ap.get("view_alignment_plan")

            selections = []
            for m in matched:
                v = m.get("source_view_type") or m.get("view") or "front"
                sel: Dict[str, Any] = {
                    "intent_id": m["intent_id"],
                    "views": [v],
                    "view": v,
                    "tolerance_config": m.get("tolerance_config") or {"mode": "NONE"},
                    "cpk_symbol": m.get("cpk_symbol"),
                    "is_critical_cpk": bool(m.get("is_critical_cpk")),
                    "placement_side": m.get("placement_side"),
                    "clock_angle_deg": m.get("clock_angle_deg"),
                }
                for _opt_k in (
                    "source_case_id",
                    "source_nominal",
                    "raw_text",
                    "prefix",
                    "decimal_places",
                    "ref_anchor_uv",
                    "ref_dimline_uv",
                    "dim_companion_tag",
                ):
                    if m.get(_opt_k) is not None:
                        sel[_opt_k] = m.get(_opt_k)
                if m.get("pattern_count") is not None:
                    sel["pattern_count"] = int(m["pattern_count"])
                selections.append(sel)

            rres = svc.render_and_optionally_archive(
                step_path=stp_path,
                part_name=cid,
                selections=selections,
                output_dir=v4_out,
                profile_id="v43_audit",
                material_process=gt_mat_map.get(gt_dxf_name.lower(), "UNSPECIFIED"),
                drawing_notes=gt_notes_map.get(gt_dxf_name.lower(), []),
                include_section=("section" in rec_views),
                archive_to_personal=False,
                enabled_views=rec_views,
                render_theme="dark",
                reference_drawing_file=gt_dxf_name,
                general_tolerance_table=gen_tol,
                approved_process_callouts=callouts,
                view_alignment_plan=vap,
            )

            files = rres.get("files") or {}
            dxf_path = Path(files["dxf"])
            dark_pdf = dxf_path.with_name("v3_multiview_dark.pdf")
            if not dark_pdf.exists():
                dark_pdf = Path(files.get("pdf_dark") or files["pdf"])
            light_pdf = dxf_path.with_name("v3_multiview_light.pdf")
            if not light_pdf.exists():
                light_pdf = Path(files.get("pdf_light") or files["pdf"])
            audit = rres.get("audit") or {}
            geom_snap = audit.get("geometry_snapshot") or {}
            audit_for_save = {k: v for k, v in audit.items() if k not in ("geometry_snapshot", "dimension_records")}
            sheet_ext, vps = _extract_paperspace_viewports(dxf_path)

        # Tier 0: Render crisp 300 DPI dark & light PNGs from vector dark/light PDFs
        dark_300 = mdir / "v4_3_dark_300dpi.png"
        light_300 = mdir / "v4_3_light_300dpi.png"
        _render_pdf_to_png(dark_pdf, dark_300, dpi=args.dpi)
        _render_pdf_to_png(light_pdf, light_300, dpi=args.dpi)

        dark_img = Image.open(dark_300).convert("RGB")
        px_bounds = _detect_content_pixel_bounds(dark_img)
        mapper = SheetCoordMapper(sheet_ext, px_bounds, dark_img.size, viewports=vps)

        # Load Baseline V4.2 Before + Reference GT
        before_path = baseline_dir / cid / "v4_2_before.png"
        gt_path = baseline_dir / cid / "gt_full.png"
        if not gt_path.exists() and gt_dxf_path and gt_dxf_path.exists():
            gt_path.parent.mkdir(parents=True, exist_ok=True)
            render_dxf_to_cjk_png(gt_dxf_path, gt_path, width_px=2400, height_px=1697, bg_color="#0b0f14")
        gt_img = Image.open(gt_path).convert("RGB") if gt_path.exists() else None
        before_img = Image.open(before_path).convert("RGB") if before_path.exists() else None

        # Tier 1: 3-Way Full-Sheet Comparison (Before | After | GT)
        strip_panels = []
        if before_img is not None:
            strip_panels.append(("V4.2 BEFORE", before_img, (248, 113, 113)))
        strip_panels.append(("V4.3 AFTER", dark_img, (74, 222, 128)))
        if gt_img is not None:
            strip_panels.append((f"REFERENCE GT ({gt_dxf_name})", gt_img, (96, 165, 250)))
        _compose_strip(strip_panels, mdir / "01_full_before_after_gt.png", target_h=960)

        # Tier 4: Diagnostic All-Entity Audit Overlay
        _draw_audit_overlay(dark_img, mapper, geom_snap, audit_for_save, mdir / "02_audit_overlay.png")

        # Clean old view/hotspot crops before regenerating
        shutil.rmtree(mdir / "views", ignore_errors=True)
        shutil.rmtree(mdir / "hotspots", ignore_errors=True)

        # Tier 2: Exact Per-View 350%+ Crops (+ Notes/GenTol/Title Block)
        view_crops = _build_per_view_crops(
            dark_img=dark_img,
            mapper=mapper,
            geom_snap=geom_snap,
            gt_img=gt_img,
            gt_view_topology=gt_topo_map.get(gt_dxf_name.lower()),
            gt_dxf_path=gt_dxf_path,
            views_dir=mdir / "views",
        )

        # Tier 3: 500%-600% Issue-Centric Hotspot Micro-Zoom Crops
        hotspot_crops = _build_hotspot_crops(
            dark_img=dark_img,
            mapper=mapper,
            geom_snap=geom_snap,
            dxf_path=dxf_path,
            hotspots_dir=mdir / "hotspots",
        )

        record = {
            "id": cid,
            "group": c.get("group", "core"),
            "shard": c.get("shard", "VR1"),
            "gt_dxf_name": gt_dxf_name,
            "focus": c.get("focus", ""),
            "rendered_views": rres.get("rendered_views") or [],
            "scale_label": rres.get("scale_label") or audit_for_save.get("paper_scale_label"),
            "matched_count": len(matched),
            "unmatched_count": len(ap.get("unmatched_cases") or []),
            "orientation_kind": (vap or {}).get("orientation_kind"),
            "audit": audit_for_save,
            "full_sbs_file": "01_full_before_after_gt.png",
            "overlay_file": "02_audit_overlay.png",
            "dark_300dpi_file": "v4_3_dark_300dpi.png",
            "light_300dpi_file": "v4_3_light_300dpi.png",
            "view_crops": view_crops,
            "hotspot_crops": hotspot_crops,
        }
        (mdir / "metrics.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        existing_by_id[cid] = record
        print(
            f"  -> views={record['rendered_views']} scale={record['scale_label']} "
            f"passed={audit_for_save.get('passed')} col={len(audit_for_save.get('text_collision_pairs') or [])} "
            f"ldr_hit={audit_for_save.get('leader_text_intersection_count', 0)} "
            f"in_body={audit_for_save.get('dimensions_inside_body_count', 0)} "
            f"cpk_body={audit_for_save.get('cpk_on_body_count', 0)} "
            f"vp_clip={audit_for_save.get('viewport_clipped_count', 0)} "
            f"empty_sec={audit_for_save.get('empty_section_views', 0)} "
            f"shldr={audit_for_save.get('max_shoulder_len_mm', 0)}mm ldr={audit_for_save.get('max_leader_len_mm', 0)}mm",
            flush=True,
        )

    shutil.rmtree(archive_dir / "_tmp_svc_runs", ignore_errors=True)

    # Preserve manifest ordering from cases_json
    all_cases = json.loads(Path(args.cases_json).read_text(encoding="utf-8"))
    ordered_models = [existing_by_id[c["id"]] for c in all_cases if c["id"] in existing_by_id]
    manifest_out = {
        "release": args.release,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "git_head": args.git_head or "",
        "dpi": args.dpi,
        "models": ordered_models,
    }
    manifest_path.write_text(json.dumps(manifest_out, ensure_ascii=False, indent=2), encoding="utf-8")
    build_portal_and_report(archive_dir)
    print(f"\nVisual Audit Archive ready: {archive_dir / 'index.html'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Persistent 4-Tier Visual Audit Harness")
    ap.add_argument("--release", default="v4_3")
    ap.add_argument("--cases-json", required=False, help="Path to JSON array of test cases")
    ap.add_argument("--db-path", required=False, help="Path to experimental historical SQLite DB")
    ap.add_argument("--personal-db-path", required=False, help="Path to experimental personal SQLite DB")
    ap.add_argument("--out-dir", required=True, help="Persistent local output directory (gitignored)")
    ap.add_argument("--dpi", type=int, default=300)
    ap.add_argument("--only", default="", help="Optional comma-separated model IDs to re-run")
    ap.add_argument("--git-head", default="")
    ap.add_argument("--recrop-only", action="store_true")
    ap.add_argument("--rebuild-portal-only", action="store_true")
    args = ap.parse_args()
    return run_harness(args)


if __name__ == "__main__":
    raise SystemExit(main())
