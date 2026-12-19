"""V3 True 2D View Segmentation & Extension-Line Geometric Feature Inference.

Unlike legacy feature_inference_2d.py (which skipped all LINEAR dimensions and
hard-locked retrieval_eligible=False), this module:
1. Strips drawing sheet borders & title blocks cleanly before view clustering.
2. Clusters 2D geometry into Views (tagging SECTION / DETAIL / END-VIEW).
3. Uses a fast spatial grid index to inspect what exact 2D geometry (circles,
   outer silhouette, HATCH cross-sections, hole centers, parallel step edges,
   centerlines) each dimension's extension origins touch — for ALL categories
   including LINEAR, DIAMETER, RADIUS, CHAMFER, ANGULAR, THREAD.
4. Fuses DrawingContextV3 (Title Block part_family + material_process) + 2D
   geometric attachment + tolerance signature into an explainable V3 feature_role
   and calibrated confidence score.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from drawing_v3_aag.historical_v3.dxf_parser_v3 import (
    DrawingContextV3,
    ParsedDimensionV3,
)

Point2D = Tuple[float, float]
BBox2D = Tuple[float, float, float, float]


@dataclass
class Geom2D:
    kind: str  # LINE, CIRCLE, ARC
    bbox: BBox2D
    layer: str
    is_hidden: bool = False
    is_center: bool = False
    p1: Optional[Point2D] = None
    p2: Optional[Point2D] = None
    center: Optional[Point2D] = None
    radius: float = 0.0
    length: float = 0.0
    span_deg: float = 0.0


@dataclass
class View2D:
    view_id: str
    bbox: BBox2D
    geom_indices: List[int] = field(default_factory=list)
    hatch_bboxes: List[BBox2D] = field(default_factory=list)
    circle_indices: List[int] = field(default_factory=list)
    is_section: bool = False
    is_detail: bool = False
    is_end_view: bool = False
    view_type: str = "front"  # front | back | top | bottom | left | right | section | detail
    dominant_circle_r: float = 0.0
    dominant_circle_center: Optional[Point2D] = None

    @property
    def width(self) -> float:
        return max(1e-4, self.bbox[2] - self.bbox[0])

    @property
    def height(self) -> float:
        return max(1e-4, self.bbox[3] - self.bbox[1])

    @property
    def center(self) -> Point2D:
        return ((self.bbox[0] + self.bbox[2]) * 0.5, (self.bbox[1] + self.bbox[3]) * 0.5)


def _point_to_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-10:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _bbox_contains(b: BBox2D, x: float, y: float, pad: float = 0.0) -> bool:
    return (b[0] - pad) <= x <= (b[2] + pad) and (b[1] - pad) <= y <= (b[3] + pad)


def _bbox_overlaps(a: BBox2D, b: BBox2D, pad: float = 0.0) -> bool:
    return not (
        a[2] + pad < b[0]
        or b[2] + pad < a[0]
        or a[3] + pad < b[1]
        or b[3] + pad < a[1]
    )


class Geometry2DInferV3:
    """Fast 2D DXF view segmenter and multi-evidence feature-role classifier."""

    HIDDEN_TOKENS = ("hid", "dash", "隱藏", "隐藏")
    CENTER_TOKENS = ("cen", "axis", "中心", "phantom", "cut")
    FRAME_LAYER_TOKENS = (
        "圖框", "图框", "title", "border", "frame", "format", "sheet",
        "rev", "ecn", "notes", "note", "dim", "標註", "标注",
        "簽名", "签名", "sign", "section", "剖面",
    )

    def __init__(self, msp, ctx: DrawingContextV3):
        self.ctx = ctx
        self.geoms: List[Geom2D] = []
        self.hatch_bboxes: List[BBox2D] = []
        self.views: List[View2D] = []
        self.view_topology: Dict[str, Any] = {
            "views": [],
            "view_count": 0,
            "has_front": False,
            "has_back": False,
            "has_top": False,
            "has_bottom": False,
            "has_left": False,
            "has_right": False,
            "has_section": False,
            "is_all_faces_housing": False,
            "view_bboxes": [],
        }
        self._grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        self._cell_size: float = 10.0

        self._collect_geometry(msp)
        self._strip_sheet_border_and_titleblock()
        self._build_spatial_index()
        self._cluster_views()
        self._classify_view_topology()
        self._tag_process_callouts_with_views()

    # ------------------------------------------------------------------
    # 1. Collect 2D Geometry & HATCH
    # ------------------------------------------------------------------

    def _collect_geometry(self, msp) -> None:
        excluded_layers = set(getattr(self.ctx, "frame_layers", []) or [])
        for e in msp:
            t = e.dxftype()
            layer = str(getattr(e.dxf, "layer", "") or "")
            l_low = layer.lower()
            if t != "HATCH":
                if layer in excluded_layers or any(tok in l_low for tok in self.FRAME_LAYER_TOKENS):
                    continue
            lt = str(getattr(e.dxf, "linetype", "") or "").lower()
            is_hidden = any(tok in l_low or tok in lt for tok in self.HIDDEN_TOKENS)
            is_center = any(tok in l_low or tok in lt for tok in self.CENTER_TOKENS)

            if t == "LINE":
                try:
                    s, en = e.dxf.start, e.dxf.end
                    x1, y1, x2, y2 = float(s.x), float(s.y), float(en.x), float(en.y)
                    length = math.hypot(x2 - x1, y2 - y1)
                    if length < 1e-4:
                        continue
                    self.geoms.append(
                        Geom2D(
                            kind="LINE",
                            bbox=(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)),
                            layer=layer,
                            is_hidden=is_hidden,
                            is_center=is_center,
                            p1=(x1, y1),
                            p2=(x2, y2),
                            length=length,
                        )
                    )
                except Exception:
                    continue
            elif t == "CIRCLE":
                try:
                    c = e.dxf.center
                    cx, cy, r = float(c.x), float(c.y), abs(float(e.dxf.radius))
                    if r < 1e-4:
                        continue
                    self.geoms.append(
                        Geom2D(
                            kind="CIRCLE",
                            bbox=(cx - r, cy - r, cx + r, cy + r),
                            layer=layer,
                            is_hidden=is_hidden,
                            is_center=is_center,
                            center=(cx, cy),
                            radius=r,
                            length=2.0 * math.pi * r,
                        )
                    )
                except Exception:
                    continue
            elif t == "ARC":
                try:
                    c = e.dxf.center
                    cx, cy, r = float(c.x), float(c.y), abs(float(e.dxf.radius))
                    if r < 1e-4:
                        continue
                    sa = math.radians(float(e.dxf.start_angle))
                    ea = math.radians(float(e.dxf.end_angle))
                    p1 = (cx + r * math.cos(sa), cy + r * math.sin(sa))
                    p2 = (cx + r * math.cos(ea), cy + r * math.sin(ea))
                    span = (ea - sa) % (2.0 * math.pi)
                    mid = sa + span * 0.5
                    pm = (cx + r * math.cos(mid), cy + r * math.sin(mid))
                    xs = [p1[0], p2[0], pm[0]]
                    ys = [p1[1], p2[1], pm[1]]
                    self.geoms.append(
                        Geom2D(
                            kind="ARC",
                            bbox=(min(xs), min(ys), max(xs), max(ys)),
                            layer=layer,
                            is_hidden=is_hidden,
                            is_center=is_center,
                            p1=p1,
                            p2=p2,
                            center=(cx, cy),
                            radius=r,
                            length=r * max(0.05, span),
                            span_deg=math.degrees(span),
                        )
                    )
                except Exception:
                    continue
            elif t == "LWPOLYLINE":
                try:
                    pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
                    if len(pts) < 2:
                        continue
                    if e.closed:
                        pts.append(pts[0])
                    for a, b in zip(pts, pts[1:]):
                        ln = math.hypot(b[0] - a[0], b[1] - a[1])
                        if ln < 1e-4:
                            continue
                        self.geoms.append(
                            Geom2D(
                                kind="LINE",
                                bbox=(min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])),
                                layer=layer,
                                is_hidden=is_hidden,
                                is_center=is_center,
                                p1=a,
                                p2=b,
                                length=ln,
                            )
                        )
                except Exception:
                    continue
            elif t == "ELLIPSE":
                try:
                    c = e.dxf.center
                    ma = e.dxf.major_axis
                    r_maj = math.hypot(float(ma.x), float(ma.y))
                    r_min = r_maj * abs(float(getattr(e.dxf, "ratio", 1.0) or 1.0))
                    r_eff = max(r_maj, r_min)
                    if r_eff < 1e-4:
                        continue
                    cx, cy = float(c.x), float(c.y)
                    self.geoms.append(
                        Geom2D(
                            kind="CIRCLE",
                            bbox=(cx - r_eff, cy - r_eff, cx + r_eff, cy + r_eff),
                            layer=layer,
                            is_hidden=is_hidden,
                            is_center=is_center,
                            center=(cx, cy),
                            radius=r_eff,
                            length=2.0 * math.pi * r_eff,
                        )
                    )
                except Exception:
                    continue
            elif t == "SPLINE":
                try:
                    spts = [(float(p[0]), float(p[1])) for p in getattr(e, "control_points", []) or []]
                    if len(spts) < 2:
                        spts = [(float(p[0]), float(p[1])) for p in getattr(e, "fit_points", []) or []]
                    if len(spts) < 2:
                        continue
                    xs_s = [p[0] for p in spts]
                    ys_s = [p[1] for p in spts]
                    ln = math.hypot(max(xs_s) - min(xs_s), max(ys_s) - min(ys_s))
                    if ln < 1e-4:
                        continue
                    self.geoms.append(
                        Geom2D(
                            kind="LINE",
                            bbox=(min(xs_s), min(ys_s), max(xs_s), max(ys_s)),
                            layer=layer,
                            is_hidden=is_hidden,
                            is_center=is_center,
                            p1=spts[0],
                            p2=spts[-1],
                            length=ln,
                        )
                    )
                except Exception:
                    continue
            elif t == "HATCH":
                try:
                    # Skip pure cosmetic SOLID fills (e.g., filled arrowheads / shaded logos on ortho views)
                    is_solid = bool(getattr(e.dxf, "solid_fill", 0))
                    pat_name = str(getattr(e.dxf, "pattern_name", "") or "").upper()
                    if is_solid or pat_name == "SOLID":
                        continue
                    xs, ys = [], []
                    for path in e.paths:
                        if hasattr(path, "vertices"):
                            for v in path.vertices:
                                xs.append(float(v[0]))
                                ys.append(float(v[1]))
                        elif hasattr(path, "edges"):
                            for ed in path.edges:
                                for attr in ("start", "end", "center"):
                                    pt = getattr(ed, attr, None)
                                    if pt is not None:
                                        xs.append(float(pt[0]))
                                        ys.append(float(pt[1]))
                    if xs and ys:
                        self.hatch_bboxes.append((min(xs), min(ys), max(xs), max(ys)))
                except Exception:
                    continue

    def _strip_sheet_border_and_titleblock(self) -> None:
        """Remove outer sheet border frame lines, title-block, revision table, notes, and general tol table."""
        if len(self.geoms) < 8:
            return
        xs = [g.bbox[0] for g in self.geoms] + [g.bbox[2] for g in self.geoms]
        ys = [g.bbox[1] for g in self.geoms] + [g.bbox[3] for g in self.geoms]
        gxmin, gxmax = min(xs), max(xs)
        gymin, gymax = min(ys), max(ys)
        gw = max(1.0, gxmax - gxmin)
        gh = max(1.0, gymax - gymin)

        # Auto-detect non-"0" sheet border layer if it has >=2 giant horizontal/vertical lines
        # (catches mojibake frame layer names even if not detected from text headers)
        border_layer_hits: Dict[str, int] = defaultdict(int)
        for g in self.geoms:
            if g.kind == "LINE" and g.layer and g.layer != "0":
                dx = abs(g.bbox[2] - g.bbox[0])
                dy = abs(g.bbox[3] - g.bbox[1])
                if (dx > gw * 0.60 and dy < gh * 0.025) or (dy > gh * 0.60 and dx < gw * 0.025):
                    border_layer_hits[g.layer] += 1
        auto_border_layers = {lay for lay, cnt in border_layer_hits.items() if cnt >= 2}

        tb = self.ctx.title_block_bbox
        rev_b = getattr(self.ctx, "revision_table_bbox", None)
        notes_b = getattr(self.ctx, "notes_bbox", None)
        gtol_b = getattr(self.ctx, "general_tol_bbox", None)

        filtered: List[Geom2D] = []
        for g in self.geoms:
            if g.layer in auto_border_layers:
                continue
            # Drop giant sheet-border lines spanning > 65% of overall sheet width or height
            if g.kind == "LINE":
                dx = abs(g.bbox[2] - g.bbox[0])
                dy = abs(g.bbox[3] - g.bbox[1])
                if dx > gw * 0.65 and dy < gh * 0.025:
                    continue
                if dy > gh * 0.65 and dx < gw * 0.025:
                    continue
                # Drop lines sitting strictly along the outer 1.8% rim of the sheet
                if (
                    (g.bbox[0] < gxmin + gw * 0.018 and g.bbox[2] < gxmin + gw * 0.025)
                    or (g.bbox[0] > gxmax - gw * 0.025 and g.bbox[2] > gxmax - gw * 0.018)
                    or (g.bbox[1] < gymin + gh * 0.018 and g.bbox[3] < gymin + gh * 0.025)
                    or (g.bbox[1] > gymax - gh * 0.025 and g.bbox[3] > gymax - gh * 0.018)
                ):
                    continue
            # Drop geometry inside title-block, revision table, notes block, or general tol table
            cx = (g.bbox[0] + g.bbox[2]) * 0.5
            cy = (g.bbox[1] + g.bbox[3]) * 0.5
            if tb is not None and _bbox_contains(tb, cx, cy, pad=0.0):
                continue
            if rev_b is not None and _bbox_contains(rev_b, cx, cy, pad=0.0):
                continue
            if gtol_b is not None and _bbox_contains(gtol_b, cx, cy, pad=0.0):
                continue
            if notes_b is not None and _bbox_contains(notes_b, cx, cy, pad=0.0):
                # Only strip small symbol/box geometry inside notes block, never large part geometry
                if max(g.bbox[2] - g.bbox[0], g.bbox[3] - g.bbox[1]) < max(gw, gh) * 0.12:
                    continue
            filtered.append(g)

        if filtered:
            self.geoms = filtered

    def _build_spatial_index(self) -> None:
        if not self.geoms:
            return
        xs = [g.bbox[0] for g in self.geoms] + [g.bbox[2] for g in self.geoms]
        ys = [g.bbox[1] for g in self.geoms] + [g.bbox[3] for g in self.geoms]
        span = max(10.0, max(max(xs) - min(xs), max(ys) - min(ys)))
        self._cell_size = max(2.0, span / 48.0)
        cs = self._cell_size
        for idx, g in enumerate(self.geoms):
            x0, y0, x1, y1 = g.bbox
            gx0, gy0 = int(math.floor(x0 / cs)), int(math.floor(y0 / cs))
            gx1, gy1 = int(math.floor(x1 / cs)), int(math.floor(y1 / cs))
            # Cap extremely long lines to avoid polluting every cell
            if (gx1 - gx0 + 1) * (gy1 - gy0 + 1) > 400:
                for px, py in ((x0, y0), (x1, y1), ((x0 + x1) * 0.5, (y0 + y1) * 0.5)):
                    self._grid[(int(math.floor(px / cs)), int(math.floor(py / cs)))].append(idx)
            else:
                for gx in range(gx0, gx1 + 1):
                    for gy in range(gy0, gy1 + 1):
                        self._grid[(gx, gy)].append(idx)

    def _query_near(self, x: float, y: float, radius: float) -> List[int]:
        cs = self._cell_size
        gx0 = int(math.floor((x - radius) / cs))
        gx1 = int(math.floor((x + radius) / cs))
        gy0 = int(math.floor((y - radius) / cs))
        gy1 = int(math.floor((y + radius) / cs))
        seen = set()
        out: List[int] = []
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                for idx in self._grid.get((gx, gy), ()):
                    if idx not in seen:
                        seen.add(idx)
                        out.append(idx)
        return out

    # ------------------------------------------------------------------
    # 2. Fast View Clustering
    # ------------------------------------------------------------------

    def _cluster_views(self) -> None:
        if not self.geoms:
            return
        xs = [g.bbox[0] for g in self.geoms] + [g.bbox[2] for g in self.geoms]
        ys = [g.bbox[1] for g in self.geoms] + [g.bbox[3] for g in self.geoms]
        part_span = max(10.0, max(max(xs) - min(xs), max(ys) - min(ys)))

        # Tighter scale-adaptive cell size prevents adjacent orthographic views from bridging into 1 blob
        vc_size = max(0.8, min(5.0, part_span * 0.010))
        cell_to_geoms: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        for idx, g in enumerate(self.geoms):
            if g.is_center:
                continue
            # Skip isolated giant bridge/cutting-plane lines that span >55% of overall part area
            if g.kind == "LINE" and g.length > part_span * 0.55:
                continue
            x0, y0, x1, y1 = g.bbox
            gx0, gy0 = int(math.floor(x0 / vc_size)), int(math.floor(y0 / vc_size))
            gx1, gy1 = int(math.floor(x1 / vc_size)), int(math.floor(y1 / vc_size))
            if (gx1 - gx0 + 1) * (gy1 - gy0 + 1) > 1500:
                continue
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    cell_to_geoms[(gx, gy)].append(idx)

        visited_cells = set()
        raw_views: List[View2D] = []
        for cell in list(cell_to_geoms.keys()):
            if cell in visited_cells:
                continue
            stack = [cell]
            visited_cells.add(cell)
            comp_geoms = set()
            while stack:
                cx, cy = stack.pop()
                for gi in cell_to_geoms[(cx, cy)]:
                    comp_geoms.add(gi)
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        nb = (cx + dx, cy + dy)
                        if nb not in visited_cells and nb in cell_to_geoms:
                            visited_cells.add(nb)
                            stack.append(nb)
            if len(comp_geoms) < 3:
                continue
            idxs = sorted(comp_geoms)
            bx0 = min(self.geoms[i].bbox[0] for i in idxs)
            by0 = min(self.geoms[i].bbox[1] for i in idxs)
            bx1 = max(self.geoms[i].bbox[2] for i in idxs)
            by1 = max(self.geoms[i].bbox[3] for i in idxs)
            if (bx1 - bx0) < 1e-2 and (by1 - by0) < 1e-2:
                continue
            raw_views.append(View2D(view_id="", bbox=(bx0, by0, bx1, by1), geom_indices=idxs))

        # Iteratively merge genuinely nested / overlapping components (e.g., internal holes inside a housing view)
        # using a tight pad so separate adjacent views do NOT merge.
        raw_views.sort(key=lambda v: -(v.width * v.height))
        merge_pad = vc_size * 0.25
        merged: List[View2D] = list(raw_views)
        changed = True
        while changed and len(merged) > 1:
            changed = False
            next_merged: List[View2D] = []
            for rv in merged:
                absorbed = False
                for mv in next_merged:
                    if _bbox_overlaps(mv.bbox, rv.bbox, pad=merge_pad):
                        mv.geom_indices.extend(rv.geom_indices)
                        mv.bbox = (
                            min(mv.bbox[0], rv.bbox[0]),
                            min(mv.bbox[1], rv.bbox[1]),
                            max(mv.bbox[2], rv.bbox[2]),
                            max(mv.bbox[3], rv.bbox[3]),
                        )
                        absorbed = True
                        changed = True
                        break
                if not absorbed:
                    next_merged.append(rv)
            merged = next_merged

        # Pre-check hatches and labels before pruning tiny annotation artifacts
        def _bbox_dist_pt(b: BBox2D, px: float, py: float) -> float:
            dx = max(b[0] - px, 0.0, px - b[2])
            dy = max(b[1] - py, 0.0, py - b[3])
            return math.hypot(dx, dy)

        for v in merged:
            v.hatch_bboxes = [hb for hb in self.hatch_bboxes if _bbox_overlaps(v.bbox, hb, pad=vc_size * 0.4)]
            v_area = max(1e-4, v.width * v.height)
            hatch_area = sum(
                max(0.0, (hb[2] - hb[0])) * max(0.0, (hb[3] - hb[1])) for hb in v.hatch_bboxes
            )
            if len(v.hatch_bboxes) >= 2 or (len(v.hatch_bboxes) == 1 and hatch_area >= 0.004 * v_area):
                v.is_section = True

        # Assign each SECTION / DETAIL label strictly to its single closest view (prevents leaking across views).
        # Prefer views positioned ABOVE the section label (standard CAD label-below-view placement) and hatched views.
        section_labeled_views: set[int] = set()
        for sl in self.ctx.section_labels:
            if not merged:
                break
            sx, sy = float(sl["x"]), float(sl["y"])

            def _sec_lbl_cost(item: Tuple[int, View2D]) -> float:
                _, v = item
                d = _bbox_dist_pt(v.bbox, sx, sy)
                # Standard CAD puts "SECTION A-A" directly below the section view (v.bbox[1] >= sy - 5)
                below_pen = 0.0 if v.bbox[1] >= sy - 5.0 else 15.0
                hatch_bonus = -10.0 if v.hatch_bboxes else 0.0
                return d + below_pen + hatch_bonus

            best_i, best_v = min(enumerate(merged), key=_sec_lbl_cost)
            max_lbl_d = max(best_v.width, best_v.height) * 0.65 + 18.0
            if _bbox_dist_pt(best_v.bbox, sx, sy) <= max_lbl_d:
                best_v.is_section = True
                section_labeled_views.add(best_i)

        for dl in self.ctx.detail_labels:
            if not merged:
                break
            dx_, dy_ = float(dl["x"]), float(dl["y"])
            best_v = min(merged, key=lambda v: _bbox_dist_pt(v.bbox, dx_, dy_))
            max_lbl_d = max(best_v.width, best_v.height) * 0.65 + 18.0
            if _bbox_dist_pt(best_v.bbox, dx_, dy_) <= max_lbl_d:
                best_v.is_detail = True

        # Guard: if ALL views were flagged as section (e.g. surface/coating hatches drawn on main plan views),
        # promote broad unlabeled plan views back to orthographic views so the drawing retains a primary FRONT view.
        if merged and all(v.is_section for v in merged):
            unlabeled = [v for i, v in enumerate(merged) if i not in section_labeled_views]
            cands = unlabeled if unlabeled else merged
            # Prefer broad plan views (larger area & closer-to-square aspect ratio) over thin cross-section strips
            cands_sorted = sorted(
                cands,
                key=lambda v: -(v.width * v.height * (min(v.width, v.height) / max(1e-4, max(v.width, v.height)))),
            )
            cands_sorted[0].is_section = False
            # Also promote a second broad plan view if it matches the primary view's height/width (front+back pair)
            p0 = cands_sorted[0]
            for cand in cands_sorted[1:]:
                aspect = min(cand.width, cand.height) / max(1e-4, max(cand.width, cand.height))
                if aspect >= 0.45 and abs(cand.height - p0.height) <= 0.25 * max(cand.height, p0.height):
                    cand.is_section = False

        # Filter out tiny non-view annotation artifacts (e.g., stray revision triangles / CPK boxes)
        if len(merged) > 1:
            max_v_dim = max(max(v.width, v.height) for v in merged)
            kept: List[View2D] = []
            for v in merged:
                if (
                    len(v.geom_indices) < 10
                    and max(v.width, v.height) < max(2.5, max_v_dim * 0.08)
                    and not v.is_section
                    and not v.is_detail
                ):
                    continue
                kept.append(v)
            if kept:
                merged = kept

        # Annotate circles and end-view geometry
        for vi, v in enumerate(merged):
            v.view_id = f"view_{vi}"
            v.circle_indices = [
                gi for gi in v.geom_indices if self.geoms[gi].kind in ("CIRCLE", "ARC")
            ]
            if v.circle_indices:
                best_ci = max(v.circle_indices, key=lambda gi: self.geoms[gi].radius)
                cg = self.geoms[best_ci]
                v.dominant_circle_r = cg.radius
                v.dominant_circle_center = cg.center
                if (2.0 * cg.radius) >= 0.72 * min(v.width, v.height) and (
                    0.75 <= (v.width / max(1e-4, v.height)) <= 1.35
                ):
                    v.is_end_view = True

        self.views = merged

    def _classify_view_topology(self) -> None:
        """Classify separated views into ISO/CNS third-angle orthographic roles
        (front, back, top, bottom, left, right, section, detail) and populate self.view_topology.
        """
        if not self.views:
            return

        def _interval_overlap_ratio(a0: float, a1: float, b0: float, b1: float) -> float:
            ov = max(0.0, min(a1, b1) - max(a0, b0))
            denom = max(1e-4, min(a1 - a0, b1 - b0))
            return ov / denom

        def _x_aligned(u: View2D, v: View2D) -> bool:
            if _interval_overlap_ratio(u.bbox[0], u.bbox[2], v.bbox[0], v.bbox[2]) >= 0.35:
                return True
            return abs(u.center[0] - v.center[0]) <= 0.45 * max(u.width, v.width)

        def _y_aligned(u: View2D, v: View2D) -> bool:
            if _interval_overlap_ratio(u.bbox[1], u.bbox[3], v.bbox[1], v.bbox[3]) >= 0.35:
                return True
            return abs(u.center[1] - v.center[1]) <= 0.45 * max(u.height, v.height)

        def _is_size_twin(u: View2D, v: View2D) -> bool:
            wr = u.width / max(1e-4, v.width)
            hr = u.height / max(1e-4, v.height)
            return (0.68 <= wr <= 1.48) and (0.68 <= hr <= 1.48)

        # Tag section & detail views first
        ortho_views: List[View2D] = []
        for v in self.views:
            if v.is_section:
                v.view_type = "section"
            elif v.is_detail:
                v.view_type = "detail"
            else:
                ortho_views.append(v)

        if ortho_views:
            max_area = max(v.width * v.height for v in ortho_views)
            max_geom = max(len(v.geom_indices) for v in ortho_views)

            # Score each ortho view to identify primary FRONT view:
            # highest orthographic alignment connectivity (X/Y aligned neighbors) + area + geometry richness
            def _front_score(cand: View2D) -> float:
                align_cnt = sum(
                    1 for other in self.views
                    if other is not cand and (_x_aligned(cand, other) or _y_aligned(cand, other))
                )
                area_s = (cand.width * cand.height) / max(1e-4, max_area)
                geom_s = len(cand.geom_indices) / max(1, max_geom)
                end_bonus = 0.25 if cand.is_end_view else 0.0
                # Slight preference for left-of-row / standard primary placement when tied
                return align_cnt * 2.0 + area_s * 1.5 + geom_s * 0.6 + end_bonus

            front = max(ortho_views, key=_front_score)
            front.view_type = "front"
            fcx, fcy = front.center

            # Partition remaining ortho views by spatial relationship to FRONT
            right_band: List[View2D] = []
            left_band: List[View2D] = []
            top_band: List[View2D] = []
            bottom_band: List[View2D] = []
            diag_views: List[View2D] = []

            for v in ortho_views:
                if v is front:
                    continue
                vcx, vcy = v.center
                dx = vcx - fcx
                dy = vcy - fcy
                xa = _x_aligned(front, v)
                ya = _y_aligned(front, v)
                if ya and not xa:
                    (right_band if dx >= 0 else left_band).append(v)
                elif xa and not ya:
                    (top_band if dy >= 0 else bottom_band).append(v)
                else:
                    diag_views.append(v)

            has_back_assigned = False

            # Same row RIGHT of front: nearest = right, second/twin = back (standard third-angle unfolding)
            right_band.sort(key=lambda v: v.center[0])
            for idx_r, v in enumerate(right_band):
                if idx_r == 0 and (len(right_band) > 1 or not (_is_size_twin(front, v) and front.is_end_view and v.is_end_view)):
                    v.view_type = "right"
                elif not has_back_assigned and (_is_size_twin(front, v) or idx_r >= 1):
                    v.view_type = "back"
                    has_back_assigned = True
                else:
                    v.view_type = "right"

            # Same row LEFT of front: nearest = left, second/twin = back
            left_band.sort(key=lambda v: -v.center[0])
            for idx_l, v in enumerate(left_band):
                if idx_l == 0:
                    v.view_type = "left"
                elif not has_back_assigned and (_is_size_twin(front, v) or idx_l >= 1):
                    v.view_type = "back"
                    has_back_assigned = True
                else:
                    v.view_type = "left"

            # Same column ABOVE front: nearest = top, second/twin = back
            top_band.sort(key=lambda v: v.center[1])
            for idx_t, v in enumerate(top_band):
                if idx_t == 0:
                    v.view_type = "top"
                elif not has_back_assigned and (_is_size_twin(front, v) or idx_t >= 1):
                    v.view_type = "back"
                    has_back_assigned = True
                else:
                    v.view_type = "top"

            # Same column BELOW front: nearest = bottom, second/twin = back
            bottom_band.sort(key=lambda v: -v.center[1])
            for idx_b, v in enumerate(bottom_band):
                if idx_b == 0:
                    v.view_type = "bottom"
                elif not has_back_assigned and (_is_size_twin(front, v) or idx_b >= 1):
                    v.view_type = "back"
                    has_back_assigned = True
                else:
                    v.view_type = "bottom"

            # Off-axis / diagonal views
            for v in diag_views:
                if not has_back_assigned and _is_size_twin(front, v):
                    v.view_type = "back"
                    has_back_assigned = True
                else:
                    dx = v.center[0] - fcx
                    dy = v.center[1] - fcy
                    if abs(dx) >= abs(dy):
                        v.view_type = "right" if dx >= 0 else "left"
                    else:
                        v.view_type = "top" if dy >= 0 else "bottom"

        # Assemble structured view_topology dict (GAP-08 + GAP-15)
        vtypes = {v.view_type for v in self.views}
        ortho_faces = vtypes & {"front", "back", "top", "bottom", "left", "right"}
        has_front = "front" in vtypes
        has_back = "back" in vtypes
        has_top = "top" in vtypes
        has_bottom = "bottom" in vtypes
        has_left = "left" in vtypes
        has_right = "right" in vtypes
        has_section = "section" in vtypes
        is_all_faces_housing = bool(
            len(ortho_faces) >= 4
            and (has_front and (has_back or (has_top and has_bottom) or (has_left and has_right)))
        )

        self.view_topology = {
            "views": [
                {
                    "view_id": v.view_id,
                    "view_type": v.view_type,
                    "bbox": [round(c, 2) for c in v.bbox],
                    "width": round(v.width, 2),
                    "height": round(v.height, 2),
                    "geom_count": len(v.geom_indices),
                    "hatch_count": len(v.hatch_bboxes),
                    "is_section": bool(v.is_section),
                    "is_detail": bool(v.is_detail),
                    "is_end_view": bool(v.is_end_view),
                }
                for v in self.views
            ],
            "view_count": len(self.views),
            "has_front": has_front,
            "has_back": has_back,
            "has_top": has_top,
            "has_bottom": has_bottom,
            "has_left": has_left,
            "has_right": has_right,
            "has_section": has_section,
            "is_all_faces_housing": is_all_faces_housing,
            "view_bboxes": [
                {
                    "view_id": v.view_id,
                    "view_type": v.view_type,
                    "bbox": [round(c, 2) for c in v.bbox],
                }
                for v in self.views
            ],
        }

    def get_view_topology(self) -> Dict[str, Any]:
        return dict(self.view_topology)

    def find_view_type_for_point(self, x: float, y: float) -> str:
        """Assign an arbitrary 2D point (e.g. process callout leader tip) to its nearest separated view."""
        if not self.views:
            return "front"
        best_v: Optional[View2D] = None
        best_score = -1e18
        for v in self.views:
            pad = max(v.width, v.height) * 0.12 + 2.0
            inside = 1 if _bbox_contains(v.bbox, x, y, pad=pad) else 0
            dx = max(v.bbox[0] - x, 0.0, x - v.bbox[2])
            dy = max(v.bbox[1] - y, 0.0, y - v.bbox[3])
            d_edge = math.hypot(dx, dy)
            d_ctr = math.hypot(x - v.center[0], y - v.center[1])
            score = inside * 10000.0 - d_edge * 50.0 - d_ctr * 0.5
            if score > best_score:
                best_score = score
                best_v = v
        return best_v.view_type if best_v is not None else "front"

    def _tag_process_callouts_with_views(self) -> None:
        """Tag structured process_callouts on ctx with their exact nearest separated view_type."""
        if not self.views or not getattr(self.ctx, "process_callouts", None):
            return
        for item in self.ctx.process_callouts:
            if not isinstance(item, dict):
                continue
            tip = item.get("leader_tip")
            if isinstance(tip, (list, tuple)) and len(tip) >= 2:
                px, py = float(tip[0]), float(tip[1])
            else:
                px, py = float(item.get("x", 0.0)), float(item.get("y", 0.0))
            item["view_type"] = self.find_view_type_for_point(px, py)

    @staticmethod
    def _get_dim_anchor_points(dim: ParsedDimensionV3) -> List[Point2D]:
        """Return true geometric anchor points per AutoCAD DIMENSION subtype.
        Crucially avoids dummy [0, 0] defpoint2/defpoint3 stored on DIAMETER & RADIUS entities.
        """
        pts_map = dim.points or {}

        def _is_origin(pt: Point2D) -> bool:
            return abs(pt[0]) < 1e-4 and abs(pt[1]) < 1e-4

        if dim.dim_type in ("DIAMETER", "RADIUS"):
            cand = [tuple(pts_map[k]) for k in ("defpoint", "defpoint4") if k in pts_map]
            non_zero = [p for p in cand if not _is_origin(p)]
            if non_zero:
                return non_zero
            if "text_midpoint" in pts_map:
                return [tuple(pts_map["text_midpoint"])]
            return cand

        if dim.dim_type == "ANGULAR":
            cand = [
                tuple(pts_map[k])
                for k in ("defpoint2", "defpoint3", "defpoint", "defpoint4", "defpoint5")
                if k in pts_map
            ]
            non_zero = [p for p in cand if not _is_origin(p)]
            if non_zero:
                return non_zero
            if "text_midpoint" in pts_map:
                return [tuple(pts_map["text_midpoint"])]
            return cand

        # LINEAR / ALIGNED / ORDINATE / CHAMFER text callout
        cand = [tuple(pts_map[k]) for k in ("defpoint2", "defpoint3") if k in pts_map]
        if cand:
            return cand
        cand = [tuple(pts_map[k]) for k in ("defpoint", "defpoint4") if k in pts_map]
        if cand:
            return cand
        if "text_midpoint" in pts_map:
            return [tuple(pts_map["text_midpoint"])]
        return []

    def _find_view_for_dim(self, dim: ParsedDimensionV3) -> Optional[View2D]:
        if not self.views:
            return None
        anchor_pts = self._get_dim_anchor_points(dim)
        if not anchor_pts:
            return None

        best_v: Optional[View2D] = None
        best_score = -1e18
        for v in self.views:
            pad = max(v.width, v.height) * 0.12 + 2.0
            hits = sum(1 for px, py in anchor_pts if _bbox_contains(v.bbox, px, py, pad=pad))
            d_edge_avg = sum(
                math.hypot(max(v.bbox[0] - px, 0.0, px - v.bbox[2]), max(v.bbox[1] - py, 0.0, py - v.bbox[3]))
                for px, py in anchor_pts
            ) / len(anchor_pts)
            cx, cy = v.center
            avg_d = sum(math.hypot(px - cx, py - cy) for px, py in anchor_pts) / len(anchor_pts)
            score = hits * 10000.0 - d_edge_avg * 40.0 - avg_d
            if hits > 0:
                score -= math.sqrt(v.width * v.height) * 0.05
            if score > best_score:
                best_score = score
                best_v = v
        return best_v

    # ------------------------------------------------------------------
    # 3. Inspect Anchor Geometry & Infer V3 Feature Role
    # ------------------------------------------------------------------

    def infer_dimension(
        self,
        dim: ParsedDimensionV3,
        all_dims: Optional[List[ParsedDimensionV3]] = None,
    ) -> Dict[str, Any]:
        """Classify a single ParsedDimensionV3 using 2D geometry + drawing context."""
        view = self._find_view_for_dim(dim)
        fam = self.ctx.part_family
        cat = dim.dimension_category
        nom = dim.nominal_value
        tol_span = dim.tol_span if dim.tol_span is not None else 999.0
        tight_tol = tol_span <= 0.035 or dim.tol_mode == "FIT"
        very_tight = tol_span <= 0.025 or dim.tol_mode == "FIT"
        dual_neg = (
            dim.upper_dev is not None
            and dim.lower_dev is not None
            and dim.upper_dev <= 0.0
            and dim.lower_dev < 0.0
        )
        dual_pos = (
            dim.upper_dev is not None
            and dim.lower_dev is not None
            and dim.upper_dev > 0.0
            and dim.lower_dev >= 0.0
        )

        # Compute 2D geometric observations
        obs = self._observe_2d_context(dim, view)
        evidence: List[str] = []
        if self.ctx.title_raw:
            evidence.append(f"圖框品名={self.ctx.title_raw} ({fam})")
        elif fam != "GENERAL":
            evidence.append(f"零件族群={fam}")
        if self.ctx.material_process != "UNKNOWN":
            evidence.append(f"材質製程={self.ctx.material_process}")
        if dim.is_critical_cpk:
            sym_lbl = getattr(dim, "cpk_symbol", "") or dim.cpk_marker or "CPK"
            evidence.append(f"關鍵尺寸標記 {sym_lbl}")

        view_type = view.view_type if view is not None else "front"

        # Default fallback
        role = "planar_span"
        subtype = ""
        conf = 0.55

        # ---- Category 1: THREAD ----
        if cat == "THREAD":
            role = "threaded_hole"
            conf = 0.94
            evidence.append(f"螺紋前綴 M{nom:g}")

        # ---- Category 2: CHAMFER ----
        elif cat == "CHAMFER":
            role = "pilot_chamfer"
            conf = 0.94
            evidence.append(f"倒角標註 C{nom:g}")

        # ---- Category 3: RADIUS ----
        elif cat == "RADIUS":
            if nom <= 5.0 or (view and dim.dim_span_2d < min(view.width, view.height) * 0.35):
                role = "transition_fillet"
                conf = 0.86 if obs["touches_circle_boundary"] else 0.80
                evidence.append(f"R{nom:g} 過渡圓角")
            else:
                role = "arc_profile_radius"
                conf = 0.82
                evidence.append(f"R{nom:g} 輪廓大圓弧半徑")

        # ---- Category 4: ANGULAR (4-way 2D ray-topology semantic classifier!) ----
        elif cat == "ANGULAR":
            role, subtype, conf, ev = self._classify_angular_topology(dim, view, obs, all_dims or [])
            evidence.extend(ev)

        # ---- Category 5: DIAMETER (native DIAMETER or LINEAR with %%C / Ø) ----
        elif cat == "DIAMETER":
            role, subtype, conf, ev = self._classify_diameter(
                dim, view, obs, fam, tight_tol, very_tight, dual_neg, dual_pos
            )
            evidence.extend(ev)

        # ---- Category 6: LINEAR (now FULLY analyzed via 2D view geometry!) ----
        else:
            role, subtype, conf, ev = self._classify_linear(
                dim, view, obs, fam, tight_tol, very_tight
            )
            evidence.extend(ev)

        # Boost slightly for explicit CPK / fit / strong part family context
        if dim.is_critical_cpk and conf >= 0.72:
            conf = min(0.96, conf + 0.03)
        if self.ctx.part_family_confidence >= 0.90 and conf >= 0.70:
            conf = min(0.96, conf + 0.02)

        return {
            "feature_role": role,
            "feature_subtype": subtype,
            "view_type": view_type,
            "confidence": round(conf, 3),
            "evidence": evidence,
            "geometry_2d": obs,
        }

    def _observe_2d_context(
        self,
        dim: ParsedDimensionV3,
        view: Optional[View2D],
    ) -> Dict[str, Any]:
        anchors = self._get_dim_anchor_points(dim)
        p1 = anchors[0] if len(anchors) >= 1 else None
        p2 = anchors[1] if len(anchors) >= 2 else None
        obs: Dict[str, Any] = {
            "view_id": view.view_id if view else None,
            "view_type": view.view_type if view else "front",
            "view_is_section": bool(view.is_section) if view else False,
            "view_is_end_view": bool(view.is_end_view) if view else False,
            "span_ratio_aligned": 0.0,
            "span_ratio_min": 0.0,
            "touches_circle_boundary": False,
            "matched_circle_is_outermost": False,
            "matched_circle_is_concentric": False,
            "matched_circle_is_offcenter": False,
            "touches_circle_centers": False,
            "touches_hatch_wall": False,
            "touches_hidden": False,
            "touches_parallel_edges": False,
            "is_horizontal": False,
            "is_vertical": False,
            "anchors_near_outer_boundary": False,
        }

        if dim.dim_angle_deg is not None:
            ang = dim.dim_angle_deg % 180.0
            obs["is_horizontal"] = ang <= 12.0 or ang >= 168.0
            obs["is_vertical"] = 78.0 <= ang <= 102.0
        elif p1 and p2:
            dx, dy = abs(p2[0] - p1[0]), abs(p2[1] - p1[1])
            if dx > dy * 3.0:
                obs["is_horizontal"] = True
            elif dy > dx * 3.0:
                obs["is_vertical"] = True

        if view is not None:
            if obs["is_horizontal"]:
                aligned_extent = view.width
            elif obs["is_vertical"]:
                aligned_extent = view.height
            else:
                aligned_extent = max(view.width, view.height)
            obs["span_ratio_aligned"] = round(dim.dim_span_2d / max(1e-4, aligned_extent), 3)
            obs["span_ratio_min"] = round(dim.dim_span_2d / max(1e-4, min(view.width, view.height)), 3)

            # Check whether p1 and p2 sit near opposite outer edges of the view bbox
            if p1 and p2:
                tol_b = max(view.width, view.height) * 0.06 + 0.5
                if obs["is_horizontal"]:
                    xs_a = sorted([p1[0], p2[0]])
                    if abs(xs_a[0] - view.bbox[0]) <= tol_b and abs(xs_a[1] - view.bbox[2]) <= tol_b:
                        obs["anchors_near_outer_boundary"] = True
                elif obs["is_vertical"]:
                    ys_a = sorted([p1[1], p2[1]])
                    if abs(ys_a[0] - view.bbox[1]) <= tol_b and abs(ys_a[1] - view.bbox[3]) <= tol_b:
                        obs["anchors_near_outer_boundary"] = True

            # HATCH straddle check (wall thickness in section view!)
            if p1 and p2 and view.hatch_bboxes:
                mx, my = (p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5
                for hb in view.hatch_bboxes:
                    if _bbox_contains(hb, mx, my, pad=0.5):
                        obs["touches_hatch_wall"] = True
                        break

        # Query nearby geometry around p1 and p2
        search_r = max(1.0, min(8.0, dim.dim_span_2d * 0.12))
        near_circles_p1 = []
        near_circles_p2 = []
        center_hit_p1 = False
        center_hit_p2 = False
        edge_hit_p1 = False
        edge_hit_p2 = False
        hidden_hits = 0

        for idx_pt, pt in enumerate((p1, p2)):
            if pt is None:
                continue
            px, py = pt
            for gi in self._query_near(px, py, search_r):
                g = self.geoms[gi]
                if g.kind in ("CIRCLE", "ARC") and g.center is not None:
                    dc = math.hypot(px - g.center[0], py - g.center[1])
                    # Anchor at circle center (hole pitch!)
                    if dc <= max(0.5, min(2.0, g.radius * 0.25)):
                        if idx_pt == 0:
                            center_hit_p1 = True
                        else:
                            center_hit_p2 = True
                    # Anchor on circle circumference
                    if abs(dc - g.radius) <= max(0.6, g.radius * 0.12):
                        if idx_pt == 0:
                            near_circles_p1.append(g)
                        else:
                            near_circles_p2.append(g)
                        if g.is_hidden:
                            hidden_hits += 1
                elif g.kind == "LINE" and g.p1 and g.p2 and not g.is_center:
                    dl = _point_to_seg_dist(px, py, g.p1[0], g.p1[1], g.p2[0], g.p2[1])
                    if dl <= max(0.6, search_r * 0.35):
                        if idx_pt == 0:
                            edge_hit_p1 = True
                        else:
                            edge_hit_p2 = True
                        if g.is_hidden:
                            hidden_hits += 1

        obs["touches_circle_centers"] = bool(center_hit_p1 and center_hit_p2)
        obs["touches_parallel_edges"] = bool(edge_hit_p1 and edge_hit_p2)
        obs["touches_hidden"] = hidden_hits > 0

        # Evaluate matched circle geometry (for DIAMETER / RADIUS)
        matched_circles = [
            g for g in (near_circles_p1 + near_circles_p2)
            if abs(2.0 * g.radius - dim.dim_span_2d) <= max(0.8, dim.dim_span_2d * 0.12)
            or abs(g.radius - dim.dim_span_2d * 0.5) <= max(0.8, dim.dim_span_2d * 0.12)
        ]
        if matched_circles:
            obs["touches_circle_boundary"] = True
            mc = matched_circles[0]
            if view and view.dominant_circle_r > 0 and view.dominant_circle_center and mc.center:
                r_ratio = mc.radius / view.dominant_circle_r
                c_dist = math.hypot(
                    mc.center[0] - view.dominant_circle_center[0],
                    mc.center[1] - view.dominant_circle_center[1],
                )
                if r_ratio >= 0.88:
                    obs["matched_circle_is_outermost"] = True
                elif c_dist <= max(1.0, view.dominant_circle_r * 0.15):
                    obs["matched_circle_is_concentric"] = True
                else:
                    obs["matched_circle_is_offcenter"] = True
        return obs

    def _classify_diameter(
        self,
        dim: ParsedDimensionV3,
        view: Optional[View2D],
        obs: Dict[str, Any],
        fam: str,
        tight_tol: bool,
        very_tight: bool,
        dual_neg: bool,
        dual_pos: bool,
    ) -> Tuple[str, str, float, List[str]]:
        ev: List[str] = []
        txt = dim.clean_text.lower()
        nom = dim.nominal_value
        span_r = obs["span_ratio_aligned"]

        # 1. Explicit PCD keyword
        if "pcd" in txt or "節圓" in txt or "分度圓" in txt:
            return ("hole_pcd", "pcd", 0.94, ["標註含 PCD/節圓語意"])

        # 2. Explicit ISO fit class (uppercase = hole, lowercase = shaft)
        if dim.fit_class:
            if dim.fit_class[0].isupper():
                role = "bearing_bore" if tight_tol else "bore_id"
                return (role, dim.fit_class, 0.95, [f"ISO 孔配合代號 {dim.fit_class}"])
            else:
                role = "shaft_journal" if fam in ("SHAFT", "BUSHING") or very_tight else "shaft_od"
                return (role, dim.fit_class, 0.95, [f"ISO 軸配合代號 {dim.fit_class}"])

        # 3. Pattern count (e.g. 4-Ø3.2, 2xØ2.5) -> almost always mounting/pin holes!
        if dim.pattern_count >= 2:
            role = "pin_hole" if very_tight else "mounting_hole"
            ev.append(f"陣列數量 {dim.pattern_count}x 指向孔組")
            return (role, f"{dim.pattern_count}x_hole", 0.92, ev)

        # 4. Direct circle attachment in end/plan view
        if obs["touches_circle_boundary"]:
            if obs["matched_circle_is_outermost"] or span_r >= 0.86:
                role = "shaft_od" if fam == "SHAFT" else "outer_diameter"
                ev.append("2D 延伸線貼合視圖最外圓輪廓")
                return (role, "outer_circle", 0.91, ev)
            if obs["matched_circle_is_offcenter"]:
                role = "pin_hole" if very_tight else "mounting_hole"
                ev.append("2D 圓周偏離視圖主軸中心 -> 安裝/定位孔")
                return (role, "offcenter_hole", 0.90, ev)
            if obs["matched_circle_is_concentric"]:
                if fam in ("BLADE_IMPELLER", "CASING", "HOUSING", "BUSHING", "BEARING", "COVER"):
                    role = "bearing_bore" if tight_tol else "bore_id"
                    ev.append("2D 圓周與主軸同心且小於外徑 -> 中心內孔/軸承孔")
                    return (role, "concentric_bore", 0.89, ev)
                if fam == "SHAFT":
                    role = "shaft_journal" if very_tight else "shaft_od"
                    ev.append("軸心同心圓階梯外徑")
                    return (role, "shaft_step_circle", 0.88, ev)

        # 5. Side/Section view linear-drawn diameters (`%%C<>`)
        if span_r >= 0.86 or obs["anchors_near_outer_boundary"]:
            if fam == "SHAFT":
                role = "shaft_journal" if (very_tight or dual_neg) else "shaft_od"
                ev.append(f"跨距佔視圖 {span_r*100:.0f}% -> 軸心外徑")
                return (role, "outer_span_diam", 0.89, ev)
            role = "outer_diameter"
            ev.append(f"直徑跨距佔視圖 {span_r*100:.0f}% -> 零件總外徑")
            return (role, "overall_od", 0.89, ev)

        # 6. Hidden line or internal bore tolerance sign (+/0) on bushing/casing/blade
        if obs["touches_hidden"]:
            role = "bearing_bore" if tight_tol else "bore_id"
            ev.append("直徑延伸線貼合隱藏線 -> 內部孔徑")
            return (role, "hidden_bore", 0.88, ev)

        if fam == "SHAFT":
            role = "shaft_journal" if (very_tight or dual_neg) else "shaft_od"
            ev.append("軸心家族直徑特徵" + (" (緊公差/負偏差軸頸)" if (very_tight or dual_neg) else ""))
            return (role, "shaft_diam", 0.88 if (very_tight or dual_neg) else 0.83, ev)

        if fam in ("BUSHING", "BEARING"):
            # On bushing/bearing: dual_pos (+/0) or smaller inner diam -> bore; dual_neg (0/-) or outer -> outer_diameter
            if dual_pos and not dual_neg:
                ev.append("套筒/軸承正偏差直徑 -> 內孔配合")
                return ("bearing_bore" if tight_tol else "bore_id", "bushing_bore", 0.87, ev)
            if dual_neg and not dual_pos:
                ev.append("套筒/軸承負偏差直徑 -> 外徑配合")
                return ("shaft_od" if tight_tol else "outer_diameter", "bushing_od", 0.87, ev)
            if obs["view_is_section"] and span_r < 0.65:
                ev.append("剖面視圖內部直徑 -> 內孔")
                return ("bearing_bore" if tight_tol else "bore_id", "section_inner_diam", 0.84, ev)
            ev.append("套筒/軸承直徑特徵")
            return ("bore_id" if span_r < 0.72 else "outer_diameter", "bushing_diam", 0.79, ev)

        # On casings / covers / blades / housings / brackets
        if obs["view_is_section"] and span_r < 0.55:
            role = "bearing_bore" if tight_tol else "bore_id"
            ev.append("剖面視圖內部直徑 -> 內孔/軸承孔")
            return (role, "section_bore", 0.84, ev)
        if nom <= 6.5 and not obs["anchors_near_outer_boundary"]:
            role = "pin_hole" if very_tight else "mounting_hole"
            ev.append(f"小直徑 Ø{nom:g} 位於殼體/蓋板內部 -> 孔特徵")
            return (role, "small_hole", 0.82, ev)
        if dual_pos and tight_tol:
            ev.append("緊正偏差直徑 -> 配合內孔")
            return ("bearing_bore", "tight_pos_bore", 0.83, ev)
        if dual_neg and tight_tol:
            ev.append("緊負偏差直徑 -> 配合外徑/凸台")
            return ("boss_od", "tight_neg_boss", 0.82, ev)

        ev.append("一般直徑特徵 (依尺寸與視圖比例推估)")
        return ("bore_id" if span_r < 0.60 else "outer_diameter", "general_diam", 0.72, ev)

    def _classify_linear(
        self,
        dim: ParsedDimensionV3,
        view: Optional[View2D],
        obs: Dict[str, Any],
        fam: str,
        tight_tol: bool,
        very_tight: bool,
    ) -> Tuple[str, str, float, List[str]]:
        ev: List[str] = []
        txt = dim.clean_text.lower()
        nom = dim.nominal_value
        span_r = obs["span_ratio_aligned"]

        # 1. Explicit text semantics
        if any(k in txt for k in ("卡簧", "扣環", "止動環", "circlip", "groove", "溝槽", "槽寬")):
            return ("retaining_ring_groove", "text_groove", 0.94, ["標註文字明示溝槽/卡簧槽"])
        if any(k in txt for k in ("壁厚", "板厚", "料厚", "t=", "thick")):
            return ("wall_thickness", "text_thick", 0.93, ["標註文字明示壁厚/板厚"])
        if any(k in txt for k in ("孔深", "深度", "deep", "depth")):
            return ("hole_depth", "text_depth", 0.91, ["標註文字明示深度"])

        # 1.5 Universal 2D Oblong / Stadium Slot Topology Detection (2 semicircular ~180° ARCs + tangent parallel LINEs!)
        slot_hit = self._detect_oblong_slot_role(dim, obs)
        if slot_hit is not None:
            return slot_hit

        # 2. Hole Pitch / Center-to-Center Distance! (Guard nom >= 1.5mm so 0.1mm arc gaps never trigger hole_pitch)
        if obs["touches_circle_centers"] and nom >= 1.5:
            ev.append("延伸線兩端落在圓心位置 -> 孔距/中心距")
            return ("hole_pitch", "center_to_center", 0.90, ev)

        # 3. Overall Envelope Dimension (span >= 88% of view width or height!)
        if span_r >= 0.88 or (span_r >= 0.82 and obs["anchors_near_outer_boundary"]):
            if fam in ("SHAFT", "BUSHING"):
                # Longest axis of shaft/bushing = overall_length; shorter axis = outer_diameter
                if view and ((obs["is_horizontal"] and view.width >= view.height * 1.15) or (obs["is_vertical"] and view.height >= view.width * 1.15)):
                    ev.append(f"軸向跨距佔視圖 {span_r*100:.0f}% -> 總長")
                    return ("overall_length", "shaft_overall_len", 0.91, ev)
                ev.append(f"跨距佔視圖 {span_r*100:.0f}% -> 總長/包絡尺寸")
                return ("overall_length", "overall_span", 0.88, ev)
            if fam in ("CASING", "COVER", "BLADE_IMPELLER", "HOUSING", "BRACKET"):
                # Thin side view vertical/horizontal thickness vs wide plan overall length/width
                if view and (
                    (obs["is_vertical"] and view.height < view.width * 0.55)
                    or (obs["is_horizontal"] and view.width < view.height * 0.55)
                ):
                    if nom <= 3.5 and fam in ("COVER", "BRACKET"):
                        ev.append(f"薄板側視總厚 {nom:g}mm (佔視圖 {span_r*100:.0f}%) -> 板厚")
                        return ("plate_thickness", "sheet_overall_thick", 0.90, ev)
                    ev.append(f"側視高度跨距佔視圖 {span_r*100:.0f}% -> 總高")
                    return ("overall_height", "side_overall_height", 0.90, ev)
                ev.append(f"主視跨距佔視圖 {span_r*100:.0f}% -> 外形總長/總寬")
                return ("overall_length", "plan_overall_span", 0.89, ev)
            ev.append(f"跨距佔視圖 {span_r*100:.0f}% -> 整體外形包絡尺寸")
            return ("overall_length", "generic_overall", 0.86, ev)

        # 4. Wall / Plate Thickness (straddling HATCH section wall or thin parallel plate)
        if obs["touches_hatch_wall"] and nom <= 6.0 and span_r <= 0.30:
            ev.append(f"延伸線夾住剖面 HATCH 實體 ({nom:g}mm) -> 壁厚")
            return ("wall_thickness", "hatch_wall", 0.90, ev)
        if nom <= 2.5 and span_r <= 0.14 and fam in ("COVER", "CASING", "BRACKET", "BLADE_IMPELLER", "HOUSING"):
            if obs["touches_parallel_edges"] or obs["view_is_section"]:
                role = "plate_thickness" if fam in ("COVER", "BRACKET") and self.ctx.material_process == "SHEET_METAL" else "wall_thickness"
                ev.append(f"薄壁平行邊跨距 {nom:g}mm (佔視圖 {span_r*100:.0f}%) -> 壁厚/板厚")
                return (role, "thin_wall_span", 0.85, ev)

        # 5. Retaining Ring Groove / Narrow Axial Undercut on Shaft/Bushing
        if fam in ("SHAFT", "BUSHING") and 0.3 <= nom <= 2.2 and span_r <= 0.16:
            if obs["touches_parallel_edges"] or dim.is_critical_cpk:
                ev.append(f"軸心/套筒窄軸向槽距 {nom:g}mm -> 溝槽/卡簧槽寬")
                return ("retaining_ring_groove", "narrow_axial_groove", 0.86, ev)

        # 6. Shaft/Bushing Axial Step Length / Shoulder
        if fam in ("SHAFT", "BUSHING") and 0.10 <= span_r < 0.88:
            if obs["touches_parallel_edges"]:
                ev.append(f"軸心/套筒台階平行端面間距 (佔視圖 {span_r*100:.0f}%) -> 台階軸向長")
                return ("step_length", "shaft_step_len", 0.86, ev)
            ev.append(f"軸心/套筒軸向分段尺寸 ({nom:g}mm)")
            return ("step_length", "shaft_axial_span", 0.80, ev)

        # 7. Section / Side-view Step Height / Boss Height / Depth on Housings, Blades, Covers
        if obs["view_is_section"] and obs["touches_parallel_edges"] and 0.08 <= span_r < 0.88:
            role = "hole_depth" if obs["touches_hidden"] else "step_height"
            ev.append(f"剖面視圖內部階梯高度/深度 ({nom:g}mm)")
            return (role, "section_step_height", 0.83, ev)

        if view and (
            (obs["is_vertical"] and view.height < view.width * 0.55)
            or (obs["is_horizontal"] and view.width < view.height * 0.55)
        ) and obs["touches_parallel_edges"]:
            ev.append(f"側視圖台階/凸台高度 ({nom:g}mm, 佔視圖 {span_r*100:.0f}%)")
            return ("step_height", "side_step_height", 0.82, ev)

        # 8. General Functional Planar Span with verified parallel edge attachment
        if obs["touches_parallel_edges"] and 0.05 <= span_r < 0.88:
            ev.append(f"2D 延伸線雙端貼合平行幾何邊 (跨距 {nom:g}mm, 佔視圖 {span_r*100:.0f}%)")
            return ("planar_span", "attached_planar_span", 0.80 if fam != "GENERAL" else 0.76, ev)

        # 9. Partial / weak 2D geometry
        ev.append(f"線性尺寸 ({nom:g}mm)，延伸線僅部分貼合視圖邊界")
        return ("planar_span", "partial_planar_span", 0.66 if fam != "GENERAL" else 0.58, ev)

    def _detect_oblong_slot_role(
        self,
        dim: ParsedDimensionV3,
        obs: Dict[str, Any],
    ) -> Optional[Tuple[str, str, float, List[str]]]:
        """Universal 2D oblong/stadium slot topology detector (2 semicircular ~180° ARCs + tangent parallel LINEs).

        Distinguishes oblong_slot_length (d_center + 2R, e.g. 3.66mm) & oblong_slot_width (2R, e.g. 2.00mm)
        purely from attached 2D geometry near defpoint2/defpoint3 — zero part-name assumptions!
        """
        if "defpoint2" not in dim.points or "defpoint3" not in dim.points:
            return None
        p1 = dim.points["defpoint2"]
        p2 = dim.points["defpoint3"]
        mx, my = 0.5 * (p1[0] + p2[0]), 0.5 * (p1[1] + p2[1])
        nom = float(dim.nominal_value or 0.0)
        if nom < 0.4 or nom > 120.0:
            return None
        sr = max(3.0, min(18.0, nom * 0.85))
        idxs = self._query_near(mx, my, sr)
        semicircles: List[Geom2D] = []
        lines: List[Geom2D] = []
        for idx in idxs:
            g = self.geoms[idx]
            if g.is_center:
                continue
            if g.kind == "ARC" and g.center is not None and 145.0 <= g.span_deg <= 215.0 and 0.2 <= g.radius <= nom * 0.65:
                if math.hypot(g.center[0] - mx, g.center[1] - my) <= sr:
                    semicircles.append(g)
            elif g.kind == "LINE" and g.p1 is not None and g.p2 is not None and 0.1 <= g.length <= nom * 1.1:
                lines.append(g)
        if len(semicircles) < 2:
            return None

        for i in range(len(semicircles)):
            a1 = semicircles[i]
            assert a1.center is not None
            for j in range(i + 1, len(semicircles)):
                a2 = semicircles[j]
                assert a2.center is not None
                if abs(a1.radius - a2.radius) > max(0.05, a1.radius * 0.03):
                    continue
                r = 0.5 * (a1.radius + a2.radius)
                dc = math.hypot(a2.center[0] - a1.center[0], a2.center[1] - a1.center[1])
                if dc < 0.15 or dc > r * 30.0:
                    continue
                # Verify at least 1 tangent straight side line of length ~= dc connecting the two semicircles
                ux = (a2.center[0] - a1.center[0]) / dc
                uy = (a2.center[1] - a1.center[1]) / dc
                nx, ny = -uy, ux
                tangent_hits = 0
                for ln in lines:
                    assert ln.p1 is not None and ln.p2 is not None
                    if abs(ln.length - dc) > max(0.12, dc * 0.06):
                        continue
                    lmx = 0.5 * (ln.p1[0] + ln.p2[0])
                    lmy = 0.5 * (ln.p1[1] + ln.p2[1])
                    scx = 0.5 * (a1.center[0] + a2.center[0])
                    scy = 0.5 * (a1.center[1] + a2.center[1])
                    perp_d = abs((lmx - scx) * nx + (lmy - scy) * ny)
                    along_d = abs((lmx - scx) * ux + (lmy - scy) * uy)
                    if abs(perp_d - r) <= max(0.12, r * 0.08) and along_d <= max(0.25, dc * 0.15):
                        tangent_hits += 1
                if tangent_hits < 1:
                    continue

                # Check slot total length (dc + 2R) vs slot width (2R) AND verify p1/p2 touch this slot!
                slot_len = dc + 2.0 * r
                slot_wid = 2.0 * r
                scx = 0.5 * (a1.center[0] + a2.center[0])
                scy = 0.5 * (a1.center[1] + a2.center[1])
                max_p_dist = max(math.hypot(p1[0] - scx, p1[1] - scy), math.hypot(p2[0] - scx, p2[1] - scy))
                if max_p_dist > slot_len * 0.72 + 0.6:
                    continue
                if abs(nom - slot_len) <= max(0.12, slot_len * 0.025):
                    obs["oblong_slot_geometry"] = {"length": round(slot_len, 3), "width": round(slot_wid, 3), "radius": round(r, 3)}
                    return ("oblong_slot_length", "2d_oblong_slot_len", 0.93, [f"2D拓樸: 兩端180°半圓弧(R{r:g})+切線 -> 腰形槽總長 {slot_len:.2f}mm"])
                if abs(nom - slot_wid) <= max(0.10, slot_wid * 0.025):
                    obs["oblong_slot_geometry"] = {"length": round(slot_len, 3), "width": round(slot_wid, 3), "radius": round(r, 3)}
                    return ("oblong_slot_width", "2d_oblong_slot_wid", 0.93, [f"2D拓樸: 腰形槽兩側平行切線 -> 腰形槽寬 {slot_wid:.2f}mm"])
        return None

    @staticmethod
    def _extract_angular_rays(dim: ParsedDimensionV3) -> Tuple[Optional[Tuple[Point2D, Point2D]], Optional[Tuple[Point2D, Point2D]]]:
        pts = dim.points
        if "defpoint" in pts and "defpoint4" in pts and "defpoint2" in pts and "defpoint3" in pts:
            r1 = (tuple(pts["defpoint"]), tuple(pts["defpoint4"]))
            r2 = (tuple(pts["defpoint2"]), tuple(pts["defpoint3"]))
            if math.hypot(r1[1][0] - r1[0][0], r1[1][1] - r1[0][1]) > 1e-4 and math.hypot(r2[1][0] - r2[0][0], r2[1][1] - r2[0][1]) > 1e-4:
                return (r1, r2)  # type: ignore[return-value]
        if "defpoint" in pts and "defpoint2" in pts and "defpoint3" in pts:
            r1 = (tuple(pts["defpoint"]), tuple(pts["defpoint2"]))
            r2 = (tuple(pts["defpoint"]), tuple(pts["defpoint3"]))
            if math.hypot(r1[1][0] - r1[0][0], r1[1][1] - r1[0][1]) > 1e-4 and math.hypot(r2[1][0] - r2[0][0], r2[1][1] - r2[0][1]) > 1e-4:
                return (r1, r2)  # type: ignore[return-value]
        return (None, None)

    @staticmethod
    def _ray_intersect(
        r1: Tuple[Point2D, Point2D],
        r2: Tuple[Point2D, Point2D],
    ) -> Optional[Point2D]:
        (x1, y1), (x2, y2) = r1
        (x3, y3), (x4, y4) = r2
        den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
        if abs(den) < 1e-8:
            return None
        px = ((x1 * y2 - y1 * x2) * (x3 - x4) - (x1 - x2) * (x3 * y4 - y3 * x4)) / den
        py = ((x1 * y2 - y1 * x2) * (y3 - y4) - (y1 - y2) * (x3 * y4 - y3 * x4)) / den
        return (px, py)

    @staticmethod
    def _ray_dir(r: Tuple[Point2D, Point2D]) -> Tuple[float, float]:
        dx, dy = r[1][0] - r[0][0], r[1][1] - r[0][1]
        ln = math.hypot(dx, dy)
        return (dx / ln, dy / ln) if ln > 1e-8 else (1.0, 0.0)

    def _classify_angular_topology(
        self,
        dim: ParsedDimensionV3,
        view: Optional[View2D],
        obs: Dict[str, Any],
        all_dims: List[ParsedDimensionV3],
    ) -> Tuple[str, str, float, List[str]]:
        """4-way universal 2D angular topology classifier:
        1. circular_hole_pitch_angle (rays from circular view center through hole centers, e.g. 9-40°, 6-60°)
        2. radial_slot_width_angle   (rays from circular view center straddling radial slot walls with N-θ°, e.g. 13-20°)
        3. radial_slot_half_angle    (shares 1 wall ray with #2, other ray is H/V centerline, value ~= θ/2, e.g. 10°)
        4. planar_bevel_angle        (vertex away from circular center, e.g. 4-45° housing corner bevel)
        """
        nom = float(dim.nominal_value or 0.0)
        if any(k in dim.clean_text.lower() for k in ("倒角", "chamfer")):
            return ("pilot_chamfer", "text_chamfer_ang", 0.88, [f"倒角角度標註 {nom:g}°"])

        r1, r2 = self._extract_angular_rays(dim)
        vertex = self._ray_intersect(r1, r2) if (r1 and r2) else None
        at_circle_center = False
        if vertex is not None and view is not None and view.dominant_circle_center is not None and view.dominant_circle_r > 1.0:
            vc = view.dominant_circle_center
            if math.hypot(vertex[0] - vc[0], vertex[1] - vc[1]) <= max(1.5, view.dominant_circle_r * 0.08):
                at_circle_center = True

        if at_circle_center and r1 is not None and r2 is not None and vertex is not None:
            obs["angular_vertex_at_view_center"] = True
            d1 = self._ray_dir(r1)
            d2 = self._ray_dir(r2)
            # Check if rays pass directly through small mounting-hole circle centers (circular bolt-circle pitch angle!)
            hole_ray_hits = 0
            if view is not None:
                small_holes = [
                    self.geoms[ci] for ci in view.circle_indices
                    if self.geoms[ci].kind == "CIRCLE"
                    and self.geoms[ci].center is not None
                    and 0.3 <= self.geoms[ci].radius <= view.dominant_circle_r * 0.28
                    and math.hypot(self.geoms[ci].center[0] - vertex[0], self.geoms[ci].center[1] - vertex[1]) >= view.dominant_circle_r * 0.18
                ]
                for ray_d in (d1, d2):
                    for hc in small_holes:
                        assert hc.center is not None
                        vx, vy = hc.center[0] - vertex[0], hc.center[1] - vertex[1]
                        perp = abs(vx * (-ray_d[1]) + vy * ray_d[0])
                        if perp <= max(0.35, hc.radius * 0.45):
                            hole_ray_hits += 1
                            break
            if hole_ray_hits >= 2 and (dim.pattern_count >= 2 or abs(360.0 % max(nom, 1.0)) < 1.0 or abs(360.0 / max(nom, 1.0) - round(360.0 / max(nom, 1.0))) < 0.03):
                return ("circular_hole_pitch_angle", "2d_pcd_pitch_ang", 0.91, [f"2D拓樸: 兩射線自圓心穿過圓周孔心 -> 孔群等分角 {dim.pattern_count}x {nom:g}°"])

            # Check if this angle is a paired symmetry HALF-angle of a radial_slot_width_angle (e.g. 10° paired with 13-20°!)
            is_hv_r1 = abs(d1[0]) <= 0.06 or abs(d1[1]) <= 0.06
            is_hv_r2 = abs(d2[0]) <= 0.06 or abs(d2[1]) <= 0.06
            if is_hv_r1 or is_hv_r2:
                non_hv_ray = r2 if is_hv_r1 else r1
                non_hv_dir = d2 if is_hv_r1 else d1
                for other in all_dims:
                    if other is dim or other.dimension_category != "ANGULAR":
                        continue
                    if abs(other.nominal_value - nom * 2.0) > 0.8:
                        continue
                    or1, or2 = self._extract_angular_rays(other)
                    if not (or1 and or2):
                        continue
                    for oray in (or1, or2):
                        od = self._ray_dir(oray)
                        collinear = abs(non_hv_dir[0] * od[0] + non_hv_dir[1] * od[1]) >= 0.992
                        shared_pt = min(
                            math.hypot(non_hv_ray[0][0] - oray[0][0], non_hv_ray[0][1] - oray[0][1]),
                            math.hypot(non_hv_ray[1][0] - oray[1][0], non_hv_ray[1][1] - oray[1][1]),
                            math.hypot(non_hv_ray[0][0] - oray[1][0], non_hv_ray[0][1] - oray[1][1]),
                        ) <= 0.25
                        if collinear or shared_pt:
                            obs["paired_slot_width_deg"] = other.nominal_value
                            obs["paired_slot_count"] = other.pattern_count
                            return (
                                "radial_slot_half_angle",
                                "2d_radial_slot_half",
                                0.94,
                                [f"2D拓樸: 與 {other.pattern_count}-{other.nominal_value:g}° 共用槽壁射線+對齊中心軸 -> 徑向槽對稱半角 {nom:g}°"],
                            )

            if dim.pattern_count >= 2:
                return (
                    "radial_slot_width_angle",
                    "2d_radial_slot_width",
                    0.93,
                    [f"2D拓樸: 兩射線交於圓心夾住徑向均布槽 -> 徑向槽角寬 {dim.pattern_count}-{nom:g}°"],
                )
            return ("angular_feature", "2d_centered_angle", 0.85, [f"2D拓樸: 圓心徑向角度特徵 {nom:g}°"])

        if vertex is not None:
            return ("planar_bevel_angle", "2d_bevel_angle", 0.88, [f"2D拓樸: 外框/斜邊頂點夾角 {dim.pattern_count}x {nom:g}°"])
        return ("angular_feature", "generic_angle", 0.82, [f"角度幾何特徵 {nom:g}°"])
