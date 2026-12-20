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
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from drawing_v3_aag.historical_v3.dxf_parser_v3 import (
    DrawingContextV3,
    ParsedDimensionV3,
    _clean_mtext,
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
class Hatch2D:
    bbox: BBox2D
    layer: str = ""
    pattern_name: str = ""
    color: int = 256
    is_cosmetic_paint: bool = False


@dataclass
class View2D:
    view_id: str
    bbox: BBox2D
    geom_indices: List[int] = field(default_factory=list)
    hatch_bboxes: List[BBox2D] = field(default_factory=list)
    hatches: List[Hatch2D] = field(default_factory=list)
    circle_indices: List[int] = field(default_factory=list)
    is_section: bool = False
    has_section_label: bool = False
    section_inference: str = ""
    is_detail: bool = False
    is_auxiliary: bool = False
    is_iso: bool = False
    oblique_ratio: float = 0.0
    aux_label: str = ""
    aux_frame_bbox: Optional[BBox2D] = None
    is_end_view: bool = False
    view_type: str = "front"  # front | back | top | bottom | left | right | section | detail | auxiliary | iso
    dominant_circle_r: float = 0.0
    dominant_circle_center: Optional[Point2D] = None
    silhouette_profile: Dict[str, Any] = field(default_factory=dict)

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
        "rev", "ecn", "notes", "note", "dim", "標註", "标注", "尺寸線", "尺寸线",
        "簽名", "签名", "sign", "section", "剖面",
    )
    INSERT_FRAME_LAYER_TOKENS = (
        "圖框", "图框", "title", "border", "frame", "format", "sheet",
        "rev", "ecn", "notes", "note", "簽名", "签名", "sign",
    )
    INSERT_DIM_LAYER_TOKENS = ("dim", "標註", "标注", "尺寸", "section", "剖面")
    INSERT_SKIP_NAME_TOKENS = (
        "frame", "border", "title", "format", "sheet", "圖框", "图框", "圖面", "表框",
        "revision", "revisions", "_rev", "rev_", "ecn", "修改",
        "sign", "簽名", "签名", "logo", "stamp", "cpk", "fai",
        "balloon", "symbol", "datum", "基準", "triangle", "arrow",
        "ave_render", "seannot_group", "sw_note", "note_", "legend", "table",
    )
    COSMETIC_HATCH_LAYER_TOKENS = (
        "dim", "標註", "标注", "尺寸", "note", "notes", "paint", "coat", "烤漆", "塗裝", "涂装",
        "ecn", "rev",
    )
    COATING_CALLOUT_TOKENS = (
        # Paint / coating / plating
        "烤漆", "噴塗", "喷涂", "無鹵", "无卤", "不烤漆", "塗裝", "涂装", "溢漆", "paint", "coat",
        # Thermal grease / TIM / pad / adhesive
        "grease", "散熱膏", "散热膏", "導熱膏", "导热膏", "矽脂", "硅脂",
        "導熱墊", "导热垫", "thermal pad", "thermal grease",
        # Test DIE / heater / heat zone / cooling zone
        "測試die", "测试die", "test die", "heater", "加熱塊", "加热块",
        "加熱區", "加热区", "散熱區", "散热区", "加熱瓦數", "加热瓦数", "發熱源", "熱源",
        # Non-weld / label / barcode / tape / foam / mylar cosmetic regions
        "不銲接", "不焊接", "不焊", "條碼", "条码", "barcode",
        "標籤", "标签", "貼紙", "贴纸", "泡棉", "麥拉", "麦拉", "mylar", "膠帶", "胶带", "背膠",
    )
    _RE_COSMETIC_WORD = re.compile(r"\b(?:die|tim|grease|heater|paint|coat|mylar|barcode|foam|tape)\b", re.IGNORECASE)
    SPEC_TABLE_KEYWORDS = (
        "performance test", "test condition", "test criteria", "heater",
        "cooling length", "test time", "test room", "heat area", "working temperature",
        "wopking temperature",  # common typo in company spec tables
        "parts list", "bill of material", "bom", "item no", "part no", "part name",
        "specification", "thermal resistance", "spec table", "inspection table",
        "規格表", "測試條件", "測試標準", "零件表", "材料表", "性能測試", "性能表",
        "檢測項目", "檢驗項目", "電氣規格", "風扇規格", "特性表", "熱阻",
    )
    _RE_AUX_LABEL = re.compile(
        r"(?:輔助視圖|辅助视图|斜向(?:輔助)?視圖|斜向(?:辅助)?视图|參考視圖|参考视图|AUXILIARY(?:\s+VIEW)?|AUX\.?\s*VIEW)",
        re.IGNORECASE,
    )
    _RE_BOXED_DETAIL_LABEL = re.compile(
        r"(?:扣[點点]位置|測試\s*DIE|测试\s*DIE|DIE\s*尺寸|局部放大|放大[圖图]|局部視圖|局部视图|局部詳圖|局部详图|詳圖|详图|位置[圖图]|DETAIL(?:\s+[A-Z0-9]{1,2})?)",
        re.IGNORECASE,
    )
    MAX_INSERT_DEPTH = 4
    MAX_ENTITIES_PER_BLOCK = 4000
    MAX_TOTAL_GEOMS = 35000

    def __init__(
        self,
        msp,
        ctx: DrawingContextV3,
        dims: Optional[List[ParsedDimensionV3]] = None,
    ):
        self.ctx = ctx
        self._dims: List[ParsedDimensionV3] = list(dims) if dims else []
        self.geoms: List[Geom2D] = []
        self.hatches: List[Hatch2D] = []
        self.hatch_bboxes: List[BBox2D] = []
        self.views: List[View2D] = []
        self.auxiliary_views: List[View2D] = []
        self.spec_tables: List[Dict[str, Any]] = []
        self.stepped_section_specs: List[Dict[str, Any]] = []
        self._sheet_texts: List[Tuple[str, float, float, str]] = []
        self._sheet_leaders: List[List[Point2D]] = []
        self._closed_rect_boxes: List[Tuple[BBox2D, int, str]] = []
        self._dim_records: List[Dict[str, Any]] = self._collect_dim_records(msp, dims)
        self._dim_anchor_groups: List[List[Point2D]] = [
            rec["anchors"] for rec in self._dim_records if rec["anchors"]
        ]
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
            "has_auxiliary": False,
            "has_stepped_section": False,
            "is_all_faces_housing": False,
            "view_bboxes": [],
            "spec_tables": [],
            "auxiliary_views": [],
            "stepped_section_spec": [],
        }
        self._grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        self._cell_size: float = 10.0

        self._collect_geometry(msp)
        self._strip_sheet_border_and_titleblock()
        self._build_spatial_index()
        self._cluster_views()
        self._classify_view_topology()
        self._extract_stepped_section_specs(msp)
        self._tag_process_callouts_with_views()

    @classmethod
    def _collect_dim_records(
        cls,
        msp,
        dims: Optional[List[ParsedDimensionV3]] = None,
    ) -> List[Dict[str, Any]]:
        """Collect per-dimension anchor points and lightweight semantic metadata."""
        records: List[Dict[str, Any]] = []
        if dims:
            for d in dims:
                pts = cls._get_dim_anchor_points(d)
                if not pts:
                    continue
                raw_l = str(getattr(d, "raw_text", "") or "").lower()
                clean_l = str(getattr(d, "clean_text", "") or "").lower()
                pref = str(getattr(d, "prefix", "") or "")
                is_diam = (
                    d.dimension_category == "DIAMETER"
                    or d.dim_type == "DIAMETER"
                    or "%%c" in raw_l
                    or any(ch in pref for ch in ("Ø", "Φ", "∅"))
                    or any(ch in clean_l for ch in ("ø", "φ", "∅"))
                )
                records.append(
                    {
                        "anchors": pts,
                        "dim_type": str(d.dim_type or "LINEAR"),
                        "is_diameter": bool(is_diam),
                        "nominal": float(getattr(d, "nominal_value", 0.0) or 0.0),
                    }
                )
            return records
        if msp is None:
            return records

        def _is_origin(px: float, py: float) -> bool:
            return abs(px) < 1e-4 and abs(py) < 1e-4

        for e in msp:
            et = e.dxftype()
            if "DIMENSION" not in et:
                continue
            try:
                dimtype_code = int(getattr(e.dxf, "dimtype", 0) or 0) & 7
                pts_map: Dict[str, Point2D] = {}
                for attr in ("defpoint", "defpoint2", "defpoint3", "defpoint4", "defpoint5", "text_midpoint"):
                    pt = getattr(e.dxf, attr, None)
                    if pt is not None:
                        pts_map[attr] = (float(pt.x), float(pt.y))
                cand: List[Point2D] = []
                if dimtype_code in (3, 4):  # DIAMETER, RADIUS
                    cand = [pts_map[k] for k in ("defpoint", "defpoint4") if k in pts_map and not _is_origin(*pts_map[k])]
                elif dimtype_code in (2, 5):  # ANGULAR
                    cand = [
                        pts_map[k]
                        for k in ("defpoint2", "defpoint3", "defpoint", "defpoint4", "defpoint5")
                        if k in pts_map and not _is_origin(*pts_map[k])
                    ]
                else:
                    cand = [pts_map[k] for k in ("defpoint2", "defpoint3") if k in pts_map]
                    if not cand:
                        cand = [pts_map[k] for k in ("defpoint", "defpoint4") if k in pts_map]
                if not cand and "text_midpoint" in pts_map:
                    cand = [pts_map["text_midpoint"]]
                if not cand:
                    continue
                raw_txt = str(getattr(e.dxf, "text", "") or "")
                raw_l = raw_txt.lower()
                is_diam = (
                    dimtype_code == 3
                    or "%%c" in raw_l
                    or any(ch in raw_txt for ch in ("Ø", "Φ", "∅", "ø", "φ"))
                )
                meas = getattr(e.dxf, "actual_measurement", None)
                if meas is None:
                    try:
                        meas = float(e.get_measurement())
                    except Exception:
                        meas = 0.0
                else:
                    meas = float(meas)
                if meas <= 0.0 and len(cand) >= 2:
                    meas = math.hypot(cand[1][0] - cand[0][0], cand[1][1] - cand[0][1])
                dt_name = {0: "LINEAR", 1: "ALIGNED", 2: "ANGULAR", 3: "DIAMETER", 4: "RADIUS", 5: "ANGULAR", 6: "ORDINATE"}.get(dimtype_code, "LINEAR")
                records.append(
                    {
                        "anchors": cand,
                        "dim_type": dt_name,
                        "is_diameter": bool(is_diam),
                        "nominal": float(meas or 0.0),
                    }
                )
            except Exception:
                continue
        return records

    @classmethod
    def _collect_dim_anchor_groups(
        cls,
        msp,
        dims: Optional[List[ParsedDimensionV3]] = None,
    ) -> List[List[Point2D]]:
        """Collect per-dimension anchor point groups for tiny-cluster pruning."""
        return [rec["anchors"] for rec in cls._collect_dim_records(msp, dims) if rec["anchors"]]

    # ------------------------------------------------------------------
    # 1. Collect 2D Geometry & HATCH (with recursive INSERT expansion)
    # ------------------------------------------------------------------

    @staticmethod
    def _arc_exact_geometry(e) -> Optional[Tuple[BBox2D, Point2D, Point2D, Point2D, float, float]]:
        """Compute exact tight 2D bbox and endpoints for a DXF ARC entity.

        Returns (bbox, p1, p2, center_xy, radius, span_rad) using only start,
        end, and cardinal angles {0, 90, 180, 270} strictly inside the CCW sweep.
        """
        c = e.dxf.center
        r = abs(float(e.dxf.radius))
        if r < 1e-4:
            return None
        sa_raw = float(e.dxf.start_angle)
        ea_raw = float(e.dxf.end_angle)
        sa_deg = sa_raw % 360.0
        ea_deg = ea_raw % 360.0
        mod_span = (ea_deg - sa_deg) % 360.0
        if abs(ea_raw - sa_raw) >= 360.0 - 1e-4 and (mod_span <= 1e-4 or mod_span >= 360.0 - 1e-4):
            span_deg = 360.0
        else:
            span_deg = mod_span
        span_rad = math.radians(span_deg)

        ext = getattr(e.dxf, "extrusion", None)
        is_std_z = (
            ext is None
            or (abs(float(ext.x)) < 1e-5 and abs(float(ext.y)) < 1e-5 and abs(float(ext.z) - 1.0) < 1e-5)
        )

        cx, cy = float(c.x), float(c.y)
        cz = float(getattr(c, "z", 0.0) or 0.0)
        sa_rad = math.radians(sa_deg)
        ea_rad = math.radians(ea_deg)

        if is_std_z:
            p1 = (cx + r * math.cos(sa_rad), cy + r * math.sin(sa_rad))
            p2 = (cx + r * math.cos(ea_rad), cy + r * math.sin(ea_rad))
            xs = [p1[0], p2[0]]
            ys = [p1[1], p2[1]]
            if span_deg >= 360.0 - 1e-4:
                xs.extend([cx - r, cx + r])
                ys.extend([cy - r, cy + r])
            else:
                for card_deg, dx, dy in (
                    (0.0, r, 0.0),
                    (90.0, 0.0, r),
                    (180.0, -r, 0.0),
                    (270.0, 0.0, -r),
                ):
                    off = (card_deg - sa_deg) % 360.0
                    if 1e-6 < off < span_deg - 1e-6:
                        xs.append(cx + dx)
                        ys.append(cy + dy)
            bbox = (min(xs), min(ys), max(xs), max(ys))
            return bbox, p1, p2, (cx, cy), r, span_rad

        # Non-default extrusion (e.g. mirrored OCS (0, 0, -1)): transform exact OCS arc points to WCS
        ocs = e.ocs()
        ang_degs = [sa_deg, ea_deg]
        if span_deg >= 360.0 - 1e-4:
            ang_degs.extend([0.0, 90.0, 180.0, 270.0])
        else:
            for card_deg in (0.0, 90.0, 180.0, 270.0):
                off = (card_deg - sa_deg) % 360.0
                if 1e-6 < off < span_deg - 1e-6:
                    ang_degs.append(card_deg)
        wcs_pts = [
            ocs.to_wcs((cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a)), cz))
            for a in ang_degs
        ]
        wcs_c = ocs.to_wcs((cx, cy, cz))
        p1 = (float(wcs_pts[0].x), float(wcs_pts[0].y))
        p2 = (float(wcs_pts[1].x), float(wcs_pts[1].y))
        xs = [float(p.x) for p in wcs_pts]
        ys = [float(p.y) for p in wcs_pts]
        bbox = (min(xs), min(ys), max(xs), max(ys))
        return bbox, p1, p2, (float(wcs_c.x), float(wcs_c.y)), r, span_rad

    @staticmethod
    def _ellipse_sample_geometry(
        e,
    ) -> Optional[Tuple[str, BBox2D, Point2D, float, List[Point2D], float, float]]:
        """Evaluate exact parametric 2D geometry for a DXF ELLIPSE entity.

        Returns (mode, bbox, center_xy, r_eff, pts, poly_len, span_rad) where
        mode is "CIRCLE" ONLY for full closed circular ellipses (ratio in [0.95, 1.05]),
        and "POLY" with tight parametric samples for all partial or non-circular ellipses.
        """
        c = e.dxf.center
        ma = e.dxf.major_axis
        cx, cy = float(c.x), float(c.y)
        mx, my = float(ma.x), float(ma.y)
        mz = float(getattr(ma, "z", 0.0) or 0.0)
        ma_len3 = math.sqrt(mx * mx + my * my + mz * mz)
        r_maj = math.hypot(mx, my)
        if ma_len3 < 1e-5:
            return None

        raw_ratio = getattr(e.dxf, "ratio", None)
        ratio = 1.0 if raw_ratio is None else abs(float(raw_ratio))
        if ratio < 1e-6:
            ratio = 1e-6

        ext = getattr(e.dxf, "extrusion", None)
        if ext is not None:
            nx, ny, nz = float(ext.x), float(ext.y), float(ext.z)
            n_len = math.sqrt(nx * nx + ny * ny + nz * nz)
            if n_len > 1e-9:
                nx, ny, nz = nx / n_len, ny / n_len, nz / n_len
            else:
                nx, ny, nz = 0.0, 0.0, 1.0
        else:
            nx, ny, nz = 0.0, 0.0, 1.0

        # Exact WCS minor axis: (unit_extrusion x major_axis) * ratio
        mix = (ny * mz - nz * my) * ratio
        miy = (nz * mx - nx * mz) * ratio

        two_pi = 2.0 * math.pi
        raw_sp = getattr(e.dxf, "start_param", None)
        raw_ep = getattr(e.dxf, "end_param", None)
        start_param = 0.0 if raw_sp is None else float(raw_sp)
        end_param = two_pi if raw_ep is None else float(raw_ep)
        raw_diff = end_param - start_param

        is_full = False
        mod_span = raw_diff % two_pi
        if abs(raw_diff) >= two_pi - 1e-3 and (mod_span <= 1e-3 or mod_span >= two_pi - 1e-3):
            is_full = True
            span_eff = two_pi
        elif mod_span <= 1e-6:
            if abs(raw_diff) > 1e-3:
                is_full = True
                span_eff = two_pi
            else:
                return None
        else:
            span_eff = mod_span

        r_eff = max(r_maj, r_maj * ratio)
        if is_full and 0.95 <= ratio <= 1.05 and abs(nz) >= 0.98 and abs(mz) <= 1e-3 * ma_len3:
            if r_eff < 1e-4:
                return None
            bbox = (cx - r_eff, cy - r_eff, cx + r_eff, cy + r_eff)
            return ("CIRCLE", bbox, (cx, cy), r_eff, [], two_pi * r_eff, two_pi)

        n_pts = max(5, min(32, int(math.ceil(abs(span_eff) / 0.20)) + 1))
        pts: List[Point2D] = []
        denom = float(n_pts - 1)
        for k in range(n_pts):
            t = start_param + span_eff * (k / denom)
            ct = math.cos(t)
            st = math.sin(t)
            pts.append((cx + mx * ct + mix * st, cy + my * ct + miy * st))

        poly_len = sum(
            math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])
        )
        if poly_len < 1e-4:
            return None
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        bbox = (min(xs), min(ys), max(xs), max(ys))
        return ("POLY", bbox, (cx, cy), r_eff, pts, poly_len, span_eff)

    @classmethod
    def _entity_raw_bbox(cls, e) -> Optional[BBox2D]:
        t = e.dxftype()
        try:
            if t == "LINE":
                s, en = e.dxf.start, e.dxf.end
                return (min(float(s.x), float(en.x)), min(float(s.y), float(en.y)), max(float(s.x), float(en.x)), max(float(s.y), float(en.y)))
            if t == "CIRCLE":
                c, r = e.dxf.center, abs(float(e.dxf.radius))
                return (float(c.x) - r, float(c.y) - r, float(c.x) + r, float(c.y) + r)
            if t == "ARC":
                arc_g = cls._arc_exact_geometry(e)
                return arc_g[0] if arc_g is not None else None
            if t == "ELLIPSE":
                ell_g = cls._ellipse_sample_geometry(e)
                return ell_g[1] if ell_g is not None else None
            if t == "LWPOLYLINE":
                pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
                if pts:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    return (min(xs), min(ys), max(xs), max(ys))
            if t in ("TEXT", "MTEXT"):
                ins = getattr(e.dxf, "insert", None)
                if ins is not None:
                    x, y = float(ins.x), float(ins.y)
                    return (x, y, x, y)
        except Exception:
            return None
        return None

    def _extract_primitive(
        self,
        e,
        *,
        excluded_layers: set[str],
        out_geoms: List[Geom2D],
        out_hatches: List[Hatch2D],
        fallback_layer: str = "",
        skip_layer_tokens: Optional[Tuple[str, ...]] = None,
    ) -> None:
        t = e.dxftype()
        raw_layer = str(getattr(e.dxf, "layer", "") or "")
        layer = fallback_layer if (fallback_layer and raw_layer in ("", "0")) else raw_layer
        l_low = layer.lower()
        layer_tokens = self.FRAME_LAYER_TOKENS if skip_layer_tokens is None else skip_layer_tokens

        if t != "HATCH":
            if layer in excluded_layers or any(tok in l_low for tok in layer_tokens):
                return
        lt = str(getattr(e.dxf, "linetype", "") or "").lower()
        is_hidden = any(tok in l_low or tok in lt for tok in self.HIDDEN_TOKENS)
        is_center = any(tok in l_low or tok in lt for tok in self.CENTER_TOKENS)

        if t == "LINE":
            try:
                s, en = e.dxf.start, e.dxf.end
                x1, y1, x2, y2 = float(s.x), float(s.y), float(en.x), float(en.y)
                length = math.hypot(x2 - x1, y2 - y1)
                if length < 1e-4:
                    return
                out_geoms.append(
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
                return
        elif t == "CIRCLE":
            try:
                c = e.dxf.center
                cx, cy, r = float(c.x), float(c.y), abs(float(e.dxf.radius))
                if r < 1e-4:
                    return
                out_geoms.append(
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
                return
        elif t == "ARC":
            try:
                arc_g = self._arc_exact_geometry(e)
                if arc_g is None:
                    return
                bbox, p1, p2, center_xy, r, span = arc_g
                out_geoms.append(
                    Geom2D(
                        kind="ARC",
                        bbox=bbox,
                        layer=layer,
                        is_hidden=is_hidden,
                        is_center=is_center,
                        p1=p1,
                        p2=p2,
                        center=center_xy,
                        radius=r,
                        length=r * max(0.05, span),
                        span_deg=math.degrees(span),
                    )
                )
            except Exception:
                return
        elif t == "LWPOLYLINE":
            try:
                pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
                if len(pts) < 2:
                    return
                if e.closed:
                    pts.append(pts[0])
                for a, b in zip(pts, pts[1:]):
                    ln = math.hypot(b[0] - a[0], b[1] - a[1])
                    if ln < 1e-4:
                        continue
                    out_geoms.append(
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
                return
        elif t == "POLYLINE":
            try:
                pts = [(float(p[0]), float(p[1])) for p in e.points()]
                if len(pts) < 2:
                    return
                if getattr(e, "is_closed", False):
                    pts.append(pts[0])
                for a, b in zip(pts, pts[1:]):
                    ln = math.hypot(b[0] - a[0], b[1] - a[1])
                    if ln < 1e-4:
                        continue
                    out_geoms.append(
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
                return
        elif t == "ELLIPSE":
            try:
                ell_g = self._ellipse_sample_geometry(e)
                if ell_g is None:
                    return
                mode, bbox, center_xy, r_eff, pts, poly_len, span_eff = ell_g
                if mode == "CIRCLE":
                    out_geoms.append(
                        Geom2D(
                            kind="CIRCLE",
                            bbox=bbox,
                            layer=layer,
                            is_hidden=is_hidden,
                            is_center=is_center,
                            center=center_xy,
                            radius=r_eff,
                            length=poly_len,
                        )
                    )
                else:
                    bw = bbox[2] - bbox[0]
                    bh = bbox[3] - bbox[1]
                    if span_eff > 0.55 and max(bw, bh) > 4.0 and len(pts) >= 4:
                        # Subdivide large curved ellipses into tight chords so view clustering
                        # traces the true contour instead of filling a solid bounding rectangle.
                        stride = max(1, (len(pts) - 1) // 16)
                        sampled = pts[::stride]
                        if sampled[-1] != pts[-1]:
                            sampled.append(pts[-1])
                        for a, b in zip(sampled, sampled[1:]):
                            ln = math.hypot(b[0] - a[0], b[1] - a[1])
                            if ln < 1e-4:
                                continue
                            out_geoms.append(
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
                    else:
                        out_geoms.append(
                            Geom2D(
                                kind="LINE",
                                bbox=bbox,
                                layer=layer,
                                is_hidden=is_hidden,
                                is_center=is_center,
                                p1=pts[0],
                                p2=pts[-1],
                                length=poly_len,
                            )
                        )
            except Exception:
                return
        elif t == "SPLINE":
            try:
                spts = [(float(p[0]), float(p[1])) for p in getattr(e, "control_points", []) or []]
                if len(spts) < 2:
                    spts = [(float(p[0]), float(p[1])) for p in getattr(e, "fit_points", []) or []]
                if len(spts) < 2:
                    return
                xs_s = [p[0] for p in spts]
                ys_s = [p[1] for p in spts]
                ln = math.hypot(max(xs_s) - min(xs_s), max(ys_s) - min(ys_s))
                if ln < 1e-4:
                    return
                out_geoms.append(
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
                return
        elif t == "HATCH":
            try:
                # Skip pure cosmetic SOLID fills (e.g., filled arrowheads / shaded logos on ortho views)
                is_solid = bool(getattr(e.dxf, "solid_fill", 0))
                pat_name = str(getattr(e.dxf, "pattern_name", "") or "").upper()
                if is_solid or pat_name == "SOLID":
                    return
                if layer in excluded_layers or any(tok in l_low for tok in self.INSERT_FRAME_LAYER_TOKENS):
                    return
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
                    col = int(getattr(e.dxf, "color", 256) or 256)
                    out_hatches.append(
                        Hatch2D(
                            bbox=(min(xs), min(ys), max(xs), max(ys)),
                            layer=layer,
                            pattern_name=pat_name,
                            color=col,
                        )
                    )
            except Exception:
                return

    @classmethod
    def _should_skip_insert_block(cls, bname: str, layer: str, excluded_layers: set[str]) -> bool:
        if not bname:
            return True
        bu = bname.upper()
        if (
            bu.startswith("*D")
            or bu.startswith("*X")
            or bu.startswith("*T")
            or "PAPER_SPACE" in bu
            or "MODEL_SPACE" in bu
        ):
            return True
        if bu in ("A0", "A1", "A2", "A3", "A4"):
            return True
        bl = bname.lower()
        if any(tok in bl for tok in cls.INSERT_SKIP_NAME_TOKENS):
            return True
        if layer in excluded_layers:
            return True
        ll = layer.lower()
        if any(tok in ll for tok in cls.INSERT_FRAME_LAYER_TOKENS):
            return True
        return False

    def _expand_insert_recursive(
        self,
        ins,
        *,
        depth: int,
        visited: frozenset[str],
        excluded_layers: set[str],
        out_geoms: List[Geom2D],
        out_hatches: List[Hatch2D],
        out_texts: List[str],
        cap: int,
    ) -> None:
        if depth >= self.MAX_INSERT_DEPTH or len(out_geoms) >= cap:
            return
        bname = str(getattr(ins.dxf, "name", "") or "")
        ins_layer = str(getattr(ins.dxf, "layer", "") or "")
        bu = bname.upper()
        if bu in visited or self._should_skip_insert_block(bname, ins_layer, excluded_layers):
            return
        next_visited = visited | {bu}
        ins_l_low = ins_layer.lower()
        fallback_lay = "" if any(tok in ins_l_low for tok in self.INSERT_DIM_LAYER_TOKENS) else ins_layer

        try:
            virt_iter = ins.virtual_entities()
        except Exception:
            return

        for ve in virt_iter:
            if len(out_geoms) >= cap:
                break
            vt = ve.dxftype()
            if vt == "INSERT":
                self._expand_insert_recursive(
                    ve,
                    depth=depth + 1,
                    visited=next_visited,
                    excluded_layers=excluded_layers,
                    out_geoms=out_geoms,
                    out_hatches=out_hatches,
                    out_texts=out_texts,
                    cap=cap,
                )
            elif vt in ("TEXT", "MTEXT"):
                try:
                    raw = str(ve.text if vt == "MTEXT" else getattr(ve.dxf, "text", "") or "").strip()
                    if raw:
                        out_texts.append(raw[:64].upper())
                except Exception:
                    pass
            else:
                self._extract_primitive(
                    ve,
                    excluded_layers=excluded_layers,
                    out_geoms=out_geoms,
                    out_hatches=out_hatches,
                    fallback_layer=fallback_lay,
                    skip_layer_tokens=self.INSERT_FRAME_LAYER_TOKENS,
                )

    def _collect_geometry(self, msp) -> None:
        excluded_layers = set(getattr(self.ctx, "frame_layers", []) or [])
        sheet_xs: List[float] = []
        sheet_ys: List[float] = []
        inserts: List[Any] = []

        # Seed sheet bounds with known title/revision/notes/legend bboxes
        for bb in (
            self.ctx.title_block_bbox,
            getattr(self.ctx, "revision_table_bbox", None),
            getattr(self.ctx, "notes_bbox", None),
            getattr(self.ctx, "general_tol_bbox", None),
            getattr(self.ctx, "legend_table_bbox", None),
        ):
            if bb is not None:
                sheet_xs.extend([bb[0], bb[2]])
                sheet_ys.extend([bb[1], bb[3]])

        excl_text_boxes = [
            bb for bb in (
                self.ctx.title_block_bbox,
                getattr(self.ctx, "revision_table_bbox", None),
                getattr(self.ctx, "notes_bbox", None),
                getattr(self.ctx, "general_tol_bbox", None),
                getattr(self.ctx, "legend_table_bbox", None),
            )
            if bb is not None
        ]

        for e in msp:
            t = e.dxftype()
            if t == "INSERT":
                inserts.append(e)
                continue
            if t in ("MTEXT", "TEXT"):
                try:
                    t_lay = str(getattr(e.dxf, "layer", "") or "")
                    if t_lay not in excluded_layers:
                        pt = getattr(e.dxf, "insert", None)
                        raw_s = str(e.text if (t == "MTEXT" and hasattr(e, "text")) else getattr(e.dxf, "text", "") or "")
                        clean_s = _clean_mtext(raw_s)
                        if pt is not None and clean_s:
                            tx, ty = float(pt.x), float(pt.y)
                            if not any(_bbox_contains(eb, tx, ty, pad=0.5) for eb in excl_text_boxes):
                                self._sheet_texts.append((clean_s, tx, ty, t_lay))
                except Exception:
                    pass
            elif t == "LEADER":
                try:
                    verts = [(float(v[0]), float(v[1])) for v in e.vertices]
                    if len(verts) >= 2:
                        self._sheet_leaders.append(verts)
                except Exception:
                    pass
            elif t in ("LWPOLYLINE", "POLYLINE"):
                try:
                    is_cl = bool(getattr(e, "closed", False) if t == "LWPOLYLINE" else getattr(e, "is_closed", False))
                    pts_p = (
                        [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
                        if t == "LWPOLYLINE"
                        else [(float(p[0]), float(p[1])) for p in e.points()]
                    )
                    # De-duplicate consecutive identical points (and closing duplicate)
                    uniq_p: List[Point2D] = []
                    for pt_c in pts_p:
                        if not uniq_p or math.hypot(pt_c[0] - uniq_p[-1][0], pt_c[1] - uniq_p[-1][1]) > 1e-3:
                            uniq_p.append(pt_c)
                    if len(uniq_p) >= 2 and math.hypot(uniq_p[0][0] - uniq_p[-1][0], uniq_p[0][1] - uniq_p[-1][1]) <= 1e-3:
                        uniq_p.pop()
                        is_cl = True
                    if is_cl and len(uniq_p) == 4:
                        xs_r = [p[0] for p in uniq_p]
                        ys_r = [p[1] for p in uniq_p]
                        rw = max(xs_r) - min(xs_r)
                        rh = max(ys_r) - min(ys_r)
                        if rw >= 10.0 and rh >= 10.0:
                            all_ortho = True
                            for ia in range(4):
                                pa = uniq_p[ia]
                                pb = uniq_p[(ia + 1) % 4]
                                ddx = abs(pb[0] - pa[0])
                                ddy = abs(pb[1] - pa[1])
                                if min(ddx, ddy) > max(0.5, 0.02 * max(ddx, ddy)):
                                    all_ortho = False
                                    break
                            if all_ortho:
                                r_col = int(getattr(e.dxf, "color", 256) or 256)
                                r_lay = str(getattr(e.dxf, "layer", "") or "")
                                self._closed_rect_boxes.append(((min(xs_r), min(ys_r), max(xs_r), max(ys_r)), r_col, r_lay))
                except Exception:
                    pass
            rb = self._entity_raw_bbox(e)
            if rb is not None:
                sheet_xs.extend([rb[0], rb[2]])
                sheet_ys.extend([rb[1], rb[3]])
            if len(self.geoms) < self.MAX_TOTAL_GEOMS:
                self._extract_primitive(
                    e,
                    excluded_layers=excluded_layers,
                    out_geoms=self.geoms,
                    out_hatches=self.hatches,
                )

        top_level_geom_count = len(self.geoms)

        if inserts and len(self.geoms) < self.MAX_TOTAL_GEOMS:
            # Expand candidate INSERTs first, tracking each block's bbox for sheet-spanning frame filtering
            expanded_blocks: List[Tuple[List[Geom2D], List[Hatch2D], List[str], BBox2D]] = []
            frame_hdr_tokens = (
                "TITLE", "SCALE", "PART NO", "REVISIONS", "RANGE", "TOLERANCE",
                "SHEET", "APPROVAL", "CHECKED", "DESIGN", "DRAWN",
            )
            for ins in inserts:
                if len(self.geoms) >= self.MAX_TOTAL_GEOMS:
                    break
                blk_geoms: List[Geom2D] = []
                blk_hatches: List[Hatch2D] = []
                blk_texts: List[str] = []
                self._expand_insert_recursive(
                    ins,
                    depth=0,
                    visited=frozenset(),
                    excluded_layers=excluded_layers,
                    out_geoms=blk_geoms,
                    out_hatches=blk_hatches,
                    out_texts=blk_texts,
                    cap=self.MAX_ENTITIES_PER_BLOCK,
                )
                # Skip tiny 1-2 entity balloon / CPK / datum / revision symbols
                if len(blk_geoms) <= 2 and not blk_hatches:
                    continue
                # Skip title-block / sheet-frame blocks containing boilerplate title/table headers
                hdr_hits = sum(
                    1 for txt in blk_texts if any(tok in txt for tok in frame_hdr_tokens)
                )
                if hdr_hits >= 3:
                    continue
                bxs = [g.bbox[0] for g in blk_geoms] + [g.bbox[2] for g in blk_geoms] + [h.bbox[0] for h in blk_hatches] + [h.bbox[2] for h in blk_hatches]
                bys = [g.bbox[1] for g in blk_geoms] + [g.bbox[3] for g in blk_geoms] + [h.bbox[1] for h in blk_hatches] + [h.bbox[3] for h in blk_hatches]
                if not bxs or not bys:
                    continue
                bb = (min(bxs), min(bys), max(bxs), max(bys))
                sheet_xs.extend([bb[0], bb[2]])
                sheet_ys.extend([bb[1], bb[3]])
                expanded_blocks.append((blk_geoms, blk_hatches, blk_texts, bb))

            sheet_w = (max(sheet_xs) - min(sheet_xs)) if sheet_xs else 0.0
            sheet_h = (max(sheet_ys) - min(sheet_ys)) if sheet_ys else 0.0
            has_other_sheet_content = (
                self.ctx.title_block_bbox is not None
                or getattr(self.ctx, "revision_table_bbox", None) is not None
                or top_level_geom_count >= 4
                or len(expanded_blocks) >= 2
            )

            excl_boxes = [
                b for b in (
                    self.ctx.title_block_bbox,
                    getattr(self.ctx, "revision_table_bbox", None),
                    getattr(self.ctx, "general_tol_bbox", None),
                    getattr(self.ctx, "legend_table_bbox", None),
                )
                if b is not None
            ]

            for blk_geoms, blk_hatches, _blk_texts, bb in expanded_blocks:
                bw = bb[2] - bb[0]
                bh = bb[3] - bb[1]
                # Skip frame/border blocks whose bbox spans > 85% of the entire DXF drawing sheet
                if has_other_sheet_content and sheet_w > 1.0 and sheet_h > 1.0:
                    if bw > 0.85 * sheet_w and bh > 0.85 * sheet_h:
                        continue
                # Skip blocks sitting entirely inside title/revision/tolerance/legend tables
                bcx, bcy = (bb[0] + bb[2]) * 0.5, (bb[1] + bb[3]) * 0.5
                if any(_bbox_contains(eb, bcx, bcy, pad=0.0) for eb in excl_boxes) and max(bw, bh) < max(sheet_w, sheet_h, 1.0) * 0.35:
                    continue
                rem = self.MAX_TOTAL_GEOMS - len(self.geoms)
                if rem <= 0:
                    break
                self.geoms.extend(blk_geoms[:rem])
                self.hatches.extend(blk_hatches)

        self.hatch_bboxes = [h.bbox for h in self.hatches]

    def _strip_sheet_border_and_titleblock(self) -> None:
        """Remove outer sheet border frame lines, title-block, revision table, notes, legend, and general tol table."""
        if len(self.geoms) < 8:
            return
        xs = [g.bbox[0] for g in self.geoms] + [g.bbox[2] for g in self.geoms]
        ys = [g.bbox[1] for g in self.geoms] + [g.bbox[3] for g in self.geoms]
        gxmin, gxmax = min(xs), max(xs)
        gymin, gymax = min(ys), max(ys)
        gw = max(1.0, gxmax - gxmin)
        gh = max(1.0, gymax - gymin)

        # Auto-detect non-default sheet border layer if it has >=2 giant H AND >=2 giant V lines
        # (catches mojibake frame layer names even if not detected from text headers, without
        # ever flagging an elongated single-view part layer as a border).
        border_layer_h: Dict[str, int] = defaultdict(int)
        border_layer_v: Dict[str, int] = defaultdict(int)
        giant_h_lines = 0
        giant_v_lines = 0
        for g in self.geoms:
            if g.kind == "LINE":
                dx = abs(g.bbox[2] - g.bbox[0])
                dy = abs(g.bbox[3] - g.bbox[1])
                is_gh = dx > gw * 0.65 and dy < gh * 0.025
                is_gv = dy > gh * 0.65 and dx < gw * 0.025
                if is_gh:
                    giant_h_lines += 1
                elif is_gv:
                    giant_v_lines += 1
                if g.layer and g.layer.lower() not in ("0", "default", "預設", "默认"):
                    if dx > gw * 0.60 and dy < gh * 0.025:
                        border_layer_h[g.layer] += 1
                    elif dy > gh * 0.60 and dx < gw * 0.025:
                        border_layer_v[g.layer] += 1

        tb = self.ctx.title_block_bbox
        rev_b = getattr(self.ctx, "revision_table_bbox", None)
        notes_b = getattr(self.ctx, "notes_bbox", None)
        gtol_b = getattr(self.ctx, "general_tol_bbox", None)
        legend_b = getattr(self.ctx, "legend_table_bbox", None)

        # Verify whether an actual outer sheet border frame is still present inside self.geoms
        # (if the frame layer was already excluded, gxmin/gxmax/gymin/gymax are part views,
        # and title_block_bbox sits outside self.geoms — stripping >65% lines or 1.8% rim would
        # destroy thin side/section profiles or single-view elongated parts!).
        geoms_bbox = (gxmin, gymin, gxmax, gymax)
        sheet_anchors = [b for b in (tb, rev_b) if b is not None]
        spans_sheet_anchors = (
            True
            if not sheet_anchors
            else any(_bbox_overlaps(geoms_bbox, ab, pad=max(gw, gh) * 0.05) for ab in sheet_anchors)
        )
        has_sheet_border_in_geoms = (
            spans_sheet_anchors
            and giant_h_lines >= 1
            and giant_v_lines >= 1
            and (giant_h_lines + giant_v_lines >= 3)
        )

        # Geometric rim collinear border detection (catches segmented outer borders even on layer "0"):
        # Collect horizontal segments in bottom/top 3.5% rim and vertical segments in left/right 3.5% rim.
        rim_h_bot: List[Tuple[float, float, float, int]] = []
        rim_h_top: List[Tuple[float, float, float, int]] = []
        rim_v_left: List[Tuple[float, float, float, int]] = []
        rim_v_right: List[Tuple[float, float, float, int]] = []
        for idx_g, g in enumerate(self.geoms):
            if g.kind != "LINE":
                continue
            bx0, by0, bx1, by1 = g.bbox
            dx = bx1 - bx0
            dy = by1 - by0
            if dy < gh * 0.012 and dx >= gw * 0.01:
                ym = (by0 + by1) * 0.5
                if ym <= gymin + gh * 0.035:
                    rim_h_bot.append((ym, bx0, bx1, idx_g))
                elif ym >= gymax - gh * 0.035:
                    rim_h_top.append((ym, bx0, bx1, idx_g))
            elif dx < gw * 0.012 and dy >= gh * 0.01:
                xm = (bx0 + bx1) * 0.5
                if xm <= gxmin + gw * 0.035:
                    rim_v_left.append((xm, by0, by1, idx_g))
                elif xm >= gxmax - gw * 0.035:
                    rim_v_right.append((xm, by0, by1, idx_g))

        def _detect_collinear_rim(
            segs: List[Tuple[float, float, float, int]],
            perp_span: float,
            axis_span: float,
        ) -> set[int]:
            if not segs:
                return set()
            segs_s = sorted(segs, key=lambda it: it[0])
            col_tol = max(0.2, 0.004 * perp_span)
            gap_tol = max(0.3, 0.004 * axis_span)
            hit_idxs: set[int] = set()
            i = 0
            n = len(segs_s)
            while i < n:
                j = i + 1
                c0 = segs_s[i][0]
                while j < n and (segs_s[j][0] - c0) <= col_tol:
                    j += 1
                grp = segs_s[i:j]
                intervals = sorted((it[1], it[2]) for it in grp)
                merged_cov = 0.0
                cur_a, cur_b = intervals[0]
                for a, b in intervals[1:]:
                    if a <= cur_b + gap_tol:
                        if b > cur_b:
                            cur_b = b
                    else:
                        merged_cov += cur_b - cur_a
                        cur_a, cur_b = a, b
                merged_cov += cur_b - cur_a
                if merged_cov >= 0.72 * axis_span:
                    for it in grp:
                        hit_idxs.add(it[3])
                i = j
            return hit_idxs

        rim_hits = {
            "bottom": _detect_collinear_rim(rim_h_bot, gh, gw),
            "top": _detect_collinear_rim(rim_h_top, gh, gw),
            "left": _detect_collinear_rim(rim_v_left, gw, gh),
            "right": _detect_collinear_rim(rim_v_right, gw, gh),
        }
        detected_rim_sides = [k for k, v in rim_hits.items() if v]
        has_h_rim = bool(rim_hits["bottom"] or rim_hits["top"])
        has_v_rim = bool(rim_hits["left"] or rim_hits["right"])
        cand_rim_idxs: set[int] = set()
        for v in rim_hits.values():
            cand_rim_idxs |= v

        segmented_rim_border_idxs: set[int] = set()
        has_segmented_rim_border = False
        if spans_sheet_anchors and has_h_rim and has_v_rim and len(detected_rim_sides) >= 2 and cand_rim_idxs:
            rx0 = min(self.geoms[i].bbox[0] for i in cand_rim_idxs)
            ry0 = min(self.geoms[i].bbox[1] for i in cand_rim_idxs)
            rx1 = max(self.geoms[i].bbox[2] for i in cand_rim_idxs)
            ry1 = max(self.geoms[i].bbox[3] for i in cand_rim_idxs)
            enclosed_area_ratio = ((rx1 - rx0) * (ry1 - ry0)) / max(1.0, gw * gh)
            if enclosed_area_ratio >= 0.80:
                # Verify distinct internal geometry exists strictly inside the 4% margin
                in_x0 = gxmin + gw * 0.04
                in_x1 = gxmax - gw * 0.04
                in_y0 = gymin + gh * 0.04
                in_y1 = gymax - gh * 0.04
                inner_geoms = [
                    g for idx_g, g in enumerate(self.geoms)
                    if idx_g not in cand_rim_idxs
                    and g.bbox[0] >= in_x0 and g.bbox[2] <= in_x1
                    and g.bbox[1] >= in_y0 and g.bbox[3] <= in_y1
                ]
                if len(inner_geoms) >= 6:
                    # Quick connected-component count on interior geoms (excludes table/anchor boxes)
                    ic_cell = max(1.0, max(gw, gh) * 0.025)
                    ic_grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
                    for ii, ig in enumerate(inner_geoms):
                        icx = (ig.bbox[0] + ig.bbox[2]) * 0.5
                        icy = (ig.bbox[1] + ig.bbox[3]) * 0.5
                        if tb is not None and _bbox_contains(tb, icx, icy, pad=0.0):
                            continue
                        if rev_b is not None and _bbox_contains(rev_b, icx, icy, pad=0.0):
                            continue
                        gx0 = int(math.floor(ig.bbox[0] / ic_cell))
                        gx1 = int(math.floor(ig.bbox[2] / ic_cell))
                        gy0 = int(math.floor(ig.bbox[1] / ic_cell))
                        gy1 = int(math.floor(ig.bbox[3] / ic_cell))
                        if (gx1 - gx0 + 1) * (gy1 - gy0 + 1) > 400:
                            ic_grid[(int(math.floor(icx / ic_cell)), int(math.floor(icy / ic_cell)))].append(ii)
                        else:
                            for gx in range(gx0, gx1 + 1):
                                for gy in range(gy0, gy1 + 1):
                                    ic_grid[(gx, gy)].append(ii)
                    seen_ic: set[Tuple[int, int]] = set()
                    inner_clusters = 0
                    for ck in list(ic_grid.keys()):
                        if ck in seen_ic:
                            continue
                        stk = [ck]
                        seen_ic.add(ck)
                        c_items: set[int] = set()
                        while stk:
                            cx_i, cy_i = stk.pop()
                            c_items.update(ic_grid[(cx_i, cy_i)])
                            for ddx in (-1, 0, 1):
                                for ddy in (-1, 0, 1):
                                    nb = (cx_i + ddx, cy_i + ddy)
                                    if nb not in seen_ic and nb in ic_grid:
                                        seen_ic.add(nb)
                                        stk.append(nb)
                        if len(c_items) >= 3:
                            inner_clusters += 1
                    has_anchor_inside = bool(sheet_anchors) and any(
                        _bbox_overlaps(geoms_bbox, ab, pad=0.0) for ab in sheet_anchors
                    )
                    if inner_clusters >= 2 or (inner_clusters >= 1 and has_anchor_inside):
                        has_segmented_rim_border = True
                        segmented_rim_border_idxs = cand_rim_idxs

        auto_border_layers: set[str] = set()
        if has_sheet_border_in_geoms:
            cand_lays = {
                lay for lay in set(border_layer_h) | set(border_layer_v)
                if border_layer_h.get(lay, 0) >= 2 and border_layer_v.get(lay, 0) >= 2
            }
            # Never strip a layer if doing so would remove virtually all geometry on the sheet
            remaining_if_stripped = sum(1 for g in self.geoms if g.layer not in cand_lays)
            if remaining_if_stripped >= 3:
                auto_border_layers = cand_lays

        filtered: List[Geom2D] = []
        for idx_g, g in enumerate(self.geoms):
            if g.layer in auto_border_layers:
                continue
            if has_segmented_rim_border:
                if idx_g in segmented_rim_border_idxs:
                    continue
                # Strip short rim zone-ticks strictly inside outer 2.5% margin
                if g.kind == "LINE" and g.length <= max(gw, gh) * 0.06:
                    if (
                        g.bbox[2] <= gxmin + gw * 0.025
                        or g.bbox[0] >= gxmax - gw * 0.025
                        or g.bbox[3] <= gymin + gh * 0.025
                        or g.bbox[1] >= gymax - gh * 0.025
                    ):
                        continue
            # Drop giant sheet-border lines & outer 1.8% rim ONLY when a real sheet border is present
            if has_sheet_border_in_geoms and g.kind == "LINE":
                dx = abs(g.bbox[2] - g.bbox[0])
                dy = abs(g.bbox[3] - g.bbox[1])
                if dx > gw * 0.65 and dy < gh * 0.025:
                    continue
                if dy > gh * 0.65 and dx < gw * 0.025:
                    continue
                if (
                    (g.bbox[0] < gxmin + gw * 0.018 and g.bbox[2] < gxmin + gw * 0.025)
                    or (g.bbox[0] > gxmax - gw * 0.025 and g.bbox[2] > gxmax - gw * 0.018)
                    or (g.bbox[1] < gymin + gh * 0.018 and g.bbox[3] < gymin + gh * 0.025)
                    or (g.bbox[1] > gymax - gh * 0.025 and g.bbox[3] > gymax - gh * 0.018)
                ):
                    continue
            # Drop geometry inside title-block, revision table, notes block, legend table, or general tol table
            cx = (g.bbox[0] + g.bbox[2]) * 0.5
            cy = (g.bbox[1] + g.bbox[3]) * 0.5
            if tb is not None and _bbox_contains(tb, cx, cy, pad=0.0):
                continue
            if rev_b is not None and _bbox_contains(rev_b, cx, cy, pad=0.0):
                continue
            if gtol_b is not None and _bbox_contains(gtol_b, cx, cy, pad=0.0):
                continue
            if legend_b is not None and _bbox_contains(legend_b, cx, cy, pad=0.0):
                continue
            if notes_b is not None and _bbox_contains(notes_b, cx, cy, pad=0.0):
                # Only strip small symbol/box geometry inside notes block, never large part geometry
                if max(g.bbox[2] - g.bbox[0], g.bbox[3] - g.bbox[1]) < max(gw, gh) * 0.12:
                    continue
            filtered.append(g)

        if filtered:
            self.geoms = filtered

        # Also filter hatches inside title/revision/legend/tol tables or on detected auto-border layers
        if self.hatches:
            kept_hatches: List[Hatch2D] = []
            for h in self.hatches:
                if h.layer in auto_border_layers:
                    continue
                hcx = (h.bbox[0] + h.bbox[2]) * 0.5
                hcy = (h.bbox[1] + h.bbox[3]) * 0.5
                if tb is not None and _bbox_contains(tb, hcx, hcy, pad=0.0):
                    continue
                if rev_b is not None and _bbox_contains(rev_b, hcx, hcy, pad=0.0):
                    continue
                if gtol_b is not None and _bbox_contains(gtol_b, hcx, hcy, pad=0.0):
                    continue
                if legend_b is not None and _bbox_contains(legend_b, hcx, hcy, pad=0.0):
                    continue
                kept_hatches.append(h)
            self.hatches = kept_hatches
            self.hatch_bboxes = [h.bbox for h in self.hatches]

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
    # 2. Fast View Clustering (with Auxiliary Box & Spec Table Guards)
    # ------------------------------------------------------------------

    @classmethod
    def _is_cosmetic_callout_text(cls, txt: str) -> bool:
        if not txt:
            return False
        low = txt.lower()
        if any(tok in low for tok in cls.COATING_CALLOUT_TOKENS):
            return True
        return bool(cls._RE_COSMETIC_WORD.search(txt))

    def _find_4line_enclosing_rect(
        self,
        lx: float,
        ly: float,
        part_w: float,
        part_h: float,
    ) -> Optional[BBox2D]:
        """Fallback detector for an auxiliary framing box drawn as 4 separate orthogonal LINEs."""
        h_lines: List[Tuple[float, float, float]] = []  # (y, x0, x1)
        v_lines: List[Tuple[float, float, float]] = []  # (x, y0, y1)
        for g in self.geoms:
            if g.is_center or g.kind != "LINE" or g.p1 is None or g.p2 is None:
                continue
            dx = abs(g.p2[0] - g.p1[0])
            dy = abs(g.p2[1] - g.p1[1])
            if dy <= max(0.5, 0.015 * g.length) and dx >= 15.0:
                h_lines.append(((g.p1[1] + g.p2[1]) * 0.5, g.bbox[0], g.bbox[2]))
            elif dx <= max(0.5, 0.015 * g.length) and dy >= 15.0:
                v_lines.append(((g.p1[0] + g.p2[0]) * 0.5, g.bbox[1], g.bbox[3]))

        # Candidate horizontal edges spanning lx above and below ly
        h_below = [h for h in h_lines if h[0] < ly and h[1] - 2.0 <= lx <= h[2] + 2.0]
        h_above = [h for h in h_lines if h[0] > ly and h[1] - 2.0 <= lx <= h[2] + 2.0]
        best_bb: Optional[BBox2D] = None
        best_area = 1e18
        for yb, xb0, xb1 in h_below:
            for yt, xt0, xt1 in h_above:
                if abs(xb0 - xt0) > 3.0 or abs(xb1 - xt1) > 3.0:
                    continue
                bx0, bx1 = min(xb0, xt0), max(xb1, xt1)
                bw, bh = bx1 - bx0, yt - yb
                if bw < 15.0 or bh < 15.0:
                    continue
                if bw > 0.78 * part_w and bh > 0.78 * part_h:
                    continue
                has_left = any(
                    abs(vx - bx0) <= 3.0 and vy0 <= yb + 3.0 and vy1 >= yt - 3.0
                    for vx, vy0, vy1 in v_lines
                )
                has_right = any(
                    abs(vx - bx1) <= 3.0 and vy0 <= yb + 3.0 and vy1 >= yt - 3.0
                    for vx, vy0, vy1 in v_lines
                )
                if has_left and has_right:
                    area = bw * bh
                    if area < best_area:
                        best_area = area
                        best_bb = (bx0, yb, bx1, yt)
        return best_bb

    def _detect_auxiliary_boxes(
        self,
        part_w: float,
        part_h: float,
    ) -> Tuple[List[Dict[str, Any]], set[int]]:
        """Detect boxed auxiliary views AND boxed special details (e.g. '輔助視圖', 'AUXILIARY',
        '扣点位置', '測試DIE尺寸與備註', 'DETAIL', '局部放大', '參考視圖').

        Returns (aux_boxes_meta, frame_edge_geom_indices) so framing edges can be excluded
        before clustering and internal disconnected clusters split cleanly into auxiliary_views
        without contaminating standard orthographic left/right/top/bottom views.
        """
        aux_labels: List[Tuple[str, float, float, str, str]] = []
        for txt, tx, ty, lay in self._sheet_texts:
            if self._RE_AUX_LABEL.search(txt):
                aux_labels.append((txt, tx, ty, lay, "auxiliary"))
            elif self._RE_BOXED_DETAIL_LABEL.search(txt):
                aux_labels.append((txt, tx, ty, lay, "detail"))
        if not aux_labels:
            return [], set()

        aux_boxes: List[Dict[str, Any]] = []
        frame_geom_idxs: set[int] = set()
        used_boxes: List[BBox2D] = []
        part_area = max(1e-4, part_w * part_h)

        for txt, lx, ly, _lay, box_kind in aux_labels:
            # Prefer tightest closed 4-vertex orthogonal LWPOLYLINE/POLYLINE enclosing the label
            best_bb: Optional[BBox2D] = None
            best_col = 256
            best_area = 1e18
            for pad_try in (4.0, 10.0):
                for bb, col, _blay in self._closed_rect_boxes:
                    bw = bb[2] - bb[0]
                    bh = bb[3] - bb[1]
                    if bw > 0.78 * part_w and bh > 0.78 * part_h:
                        continue
                    area = bw * bh
                    if area > 0.55 * part_area or area < 120.0:
                        continue
                    if _bbox_contains(bb, lx, ly, pad=pad_try):
                        if area < best_area:
                            best_area = area
                            best_bb = bb
                            best_col = col
                if best_bb is not None:
                    break

            if best_bb is None:
                best_bb = self._find_4line_enclosing_rect(lx, ly, part_w, part_h)
                best_col = 256
                if best_bb is not None:
                    bw0 = best_bb[2] - best_bb[0]
                    bh0 = best_bb[3] - best_bb[1]
                    if (bw0 * bh0) > 0.55 * part_area or (bw0 * bh0) < 120.0:
                        best_bb = None

            if best_bb is None:
                continue

            if any(
                abs(best_bb[0] - ub[0]) < 2.0 and abs(best_bb[1] - ub[1]) < 2.0
                and abs(best_bb[2] - ub[2]) < 2.0 and abs(best_bb[3] - ub[3]) < 2.0
                for ub in used_boxes
            ):
                continue

            bx0, by0, bx1, by1 = best_bb
            bw = max(1e-4, bx1 - bx0)
            bh = max(1e-4, by1 - by0)
            edge_tol = max(0.6, 0.006 * max(bw, bh))
            inner_pad = max(1.0, min(4.0, 0.015 * min(bw, bh)))

            # Identify framing edge geoms and confirm distinct internal geometry exists inside
            box_edge_idxs: set[int] = set()
            inner_count = 0
            for gi, g in enumerate(self.geoms):
                if g.is_center:
                    continue
                if g.kind == "LINE" and g.p1 is not None and g.p2 is not None:
                    dx = abs(g.p2[0] - g.p1[0])
                    dy = abs(g.p2[1] - g.p1[1])
                    on_h_edge = (
                        dy <= edge_tol
                        and dx >= 0.40 * bw
                        and (abs(g.bbox[1] - by0) <= edge_tol or abs(g.bbox[1] - by1) <= edge_tol)
                        and g.bbox[0] >= bx0 - edge_tol
                        and g.bbox[2] <= bx1 + edge_tol
                    )
                    on_v_edge = (
                        dx <= edge_tol
                        and dy >= 0.40 * bh
                        and (abs(g.bbox[0] - bx0) <= edge_tol or abs(g.bbox[0] - bx1) <= edge_tol)
                        and g.bbox[1] >= by0 - edge_tol
                        and g.bbox[3] <= by1 + edge_tol
                    )
                    if on_h_edge or on_v_edge:
                        box_edge_idxs.add(gi)
                        continue
                gcx = (g.bbox[0] + g.bbox[2]) * 0.5
                gcy = (g.bbox[1] + g.bbox[3]) * 0.5
                if (
                    (bx0 + inner_pad) <= gcx <= (bx1 - inner_pad)
                    and (by0 + inner_pad) <= gcy <= (by1 - inner_pad)
                ):
                    inner_count += 1

            if inner_count < 4:
                continue

            used_boxes.append(best_bb)
            frame_geom_idxs |= box_edge_idxs
            aux_boxes.append(
                {
                    "bbox": best_bb,
                    "label": txt.strip(),
                    "box_kind": box_kind,
                    "label_pos": [round(lx, 2), round(ly, 2)],
                    "color": best_col,
                }
            )

        return aux_boxes, frame_geom_idxs

    def _cluster_auxiliary_box(
        self,
        aux_box: Dict[str, Any],
        inside_idxs: List[int],
    ) -> List[View2D]:
        """Split disconnected internal geometry clusters inside a boxed auxiliary view."""
        if not inside_idxs:
            return []
        bx0, by0, bx1, by1 = aux_box["bbox"]
        aux_span = max(10.0, max(bx1 - bx0, by1 - by0))
        aux_vc = max(0.6, min(1.8, aux_span * 0.008))

        cell_to_geoms: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        for idx in inside_idxs:
            g = self.geoms[idx]
            if g.is_center:
                continue
            if g.kind == "LINE" and g.p1 is not None and g.p2 is not None:
                # Rasterize along true segment ink (not full diagonal bbox) so bent projections don't bridge
                n_steps = max(1, min(128, int(math.ceil(g.length / max(aux_vc * 0.5, 0.25)))))
                x1, y1 = g.p1
                x2, y2 = g.p2
                seen_cells: set[Tuple[int, int]] = set()
                for k in range(n_steps + 1):
                    t = k / n_steps
                    cx_p = x1 + (x2 - x1) * t
                    cy_p = y1 + (y2 - y1) * t
                    cell = (int(math.floor(cx_p / aux_vc)), int(math.floor(cy_p / aux_vc)))
                    if cell not in seen_cells:
                        seen_cells.add(cell)
                        cell_to_geoms[cell].append(idx)
            elif g.kind == "CIRCLE" and g.center is not None and g.radius > 0.0:
                n_perim = max(12, min(64, int(math.ceil((2.0 * math.pi * g.radius) / max(aux_vc * 0.75, 0.25)))))
                cx_g, cy_g = g.center
                r_g = g.radius
                seen_cells = set()
                for k in range(n_perim):
                    ang = (2.0 * math.pi * k) / n_perim
                    cell = (
                        int(math.floor((cx_g + r_g * math.cos(ang)) / aux_vc)),
                        int(math.floor((cy_g + r_g * math.sin(ang)) / aux_vc)),
                    )
                    if cell not in seen_cells:
                        seen_cells.add(cell)
                        cell_to_geoms[cell].append(idx)
            else:
                x0, y0, x1, y1 = g.bbox
                gx0, gy0 = int(math.floor(x0 / aux_vc)), int(math.floor(y0 / aux_vc))
                gx1, gy1 = int(math.floor(x1 / aux_vc)), int(math.floor(y1 / aux_vc))
                if (gx1 - gx0 + 1) * (gy1 - gy0 + 1) <= 800:
                    for gx in range(gx0, gx1 + 1):
                        for gy in range(gy0, gy1 + 1):
                            cell_to_geoms[(gx, gy)].append(idx)

        visited: set[Tuple[int, int]] = set()
        raw_aux: List[View2D] = []
        for cell in list(cell_to_geoms.keys()):
            if cell in visited:
                continue
            stack = [cell]
            visited.add(cell)
            comp: set[int] = set()
            while stack:
                cx, cy = stack.pop()
                comp.update(cell_to_geoms[(cx, cy)])
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        nb = (cx + dx, cy + dy)
                        if nb not in visited and nb in cell_to_geoms:
                            visited.add(nb)
                            stack.append(nb)
            if len(comp) < 3:
                continue
            idxs = sorted(comp)
            ax0 = min(self.geoms[i].bbox[0] for i in idxs)
            ay0 = min(self.geoms[i].bbox[1] for i in idxs)
            ax1 = max(self.geoms[i].bbox[2] for i in idxs)
            ay1 = max(self.geoms[i].bbox[3] for i in idxs)
            if max(ax1 - ax0, ay1 - ay0) < max(3.0, aux_span * 0.04):
                continue
            is_det_box = str(aux_box.get("box_kind") or "auxiliary") == "detail"
            raw_aux.append(
                View2D(
                    view_id="",
                    bbox=(ax0, ay0, ax1, ay1),
                    geom_indices=idxs,
                    is_auxiliary=True,
                    is_detail=is_det_box,
                    aux_label=str(aux_box.get("label") or ""),
                    aux_frame_bbox=aux_box["bbox"],
                    view_type="detail" if is_det_box else "auxiliary",
                )
            )

        # Merge ONLY genuinely contained internal features (overlap >= 45% of smaller bbox area),
        # never two disconnected auxiliary projections whose bboxes merely graze at a corner!
        raw_aux.sort(key=lambda v: -(v.width * v.height))
        merged_aux: List[View2D] = list(raw_aux)
        changed = True
        while changed and len(merged_aux) > 1:
            changed = False
            next_list: List[View2D] = []
            for rv in merged_aux:
                absorbed = False
                for mv in next_list:
                    ox = max(0.0, min(mv.bbox[2], rv.bbox[2]) - max(mv.bbox[0], rv.bbox[0]))
                    oy = max(0.0, min(mv.bbox[3], rv.bbox[3]) - max(mv.bbox[1], rv.bbox[1]))
                    ov_area = ox * oy
                    min_area = max(1e-4, min(mv.width * mv.height, rv.width * rv.height))
                    if ov_area >= 0.45 * min_area:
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
                    next_list.append(rv)
            merged_aux = next_list

        # Sort top-to-bottom, left-to-right for deterministic aux_id assignment
        merged_aux.sort(key=lambda v: (-round(v.center[1], 1), round(v.center[0], 1)))
        for av in merged_aux:
            av.circle_indices = [
                gi for gi in av.geom_indices if self.geoms[gi].kind in ("CIRCLE", "ARC")
            ]
            av.silhouette_profile = self._compute_silhouette_profile(av)
        return merged_aux

    def _detect_spec_table(
        self,
        v: View2D,
        attached_dim_count: int,
    ) -> Optional[Dict[str, Any]]:
        """Detect rectangular specification / performance test / BOM grid tables so they
        never masquerade as orthographic views (e.g. fake 'right' view).
        """
        if attached_dim_count > 0 or v.has_section_label or v.is_detail or v.is_auxiliary:
            return None
        geoms = [self.geoms[i] for i in v.geom_indices if not self.geoms[i].is_center]
        n_total = len(geoms)
        if n_total < 6:
            return None

        n_curves = 0
        h_segs: List[Tuple[float, float, float]] = []
        v_segs: List[Tuple[float, float, float]] = []
        for g in geoms:
            if g.kind in ("CIRCLE", "ARC"):
                n_curves += 1
                continue
            if g.kind == "LINE" and g.p1 is not None and g.p2 is not None:
                dx = abs(g.p2[0] - g.p1[0])
                dy = abs(g.p2[1] - g.p1[1])
                if dy <= max(0.6, 0.025 * g.length) and dx >= max(2.0, 0.06 * v.width):
                    h_segs.append(((g.p1[1] + g.p2[1]) * 0.5, g.bbox[0], g.bbox[2]))
                elif dx <= max(0.6, 0.025 * g.length) and dy >= max(2.0, 0.06 * v.height):
                    v_segs.append(((g.p1[0] + g.p2[0]) * 0.5, g.bbox[1], g.bbox[3]))

        if n_curves > 1 or (n_curves / max(1, n_total)) > 0.05:
            return None
        ortho_ratio = (len(h_segs) + len(v_segs)) / max(1, n_total)
        if ortho_ratio < 0.85:
            return None

        # Cluster distinct horizontal row Y-levels and vertical column X-levels
        def _extract_grid_levels(segs: List[Tuple[float, float, float]], tol: float, min_span: float) -> List[float]:
            if not segs:
                return []
            segs_s = sorted(segs, key=lambda it: it[0])
            levels: List[float] = []
            i = 0
            n = len(segs_s)
            while i < n:
                j = i + 1
                c0 = segs_s[i][0]
                while j < n and (segs_s[j][0] - c0) <= tol:
                    j += 1
                span = max(it[2] for it in segs_s[i:j]) - min(it[1] for it in segs_s[i:j])
                if span >= min_span:
                    avg_c = sum(it[0] for it in segs_s[i:j]) / (j - i)
                    levels.append(avg_c)
                i = j
            return levels

        h_tol = max(0.8, 0.015 * v.height)
        v_tol = max(0.8, 0.015 * v.width)
        h_levels_all = _extract_grid_levels(h_segs, h_tol, 0.35 * v.width)
        h_levels_full = _extract_grid_levels(h_segs, h_tol, 0.72 * v.width)
        v_levels = _extract_grid_levels(v_segs, v_tol, 0.08 * v.height)
        h_rows = len(h_levels_all)
        v_cols = len(v_levels)
        if not ((h_rows >= 3 and v_cols >= 2) or (h_rows >= 2 and v_cols >= 3)):
            return None

        def _clean_cell_text(raw: str) -> str:
            s = str(raw or "").strip()
            s = re.sub(r"%%[Dd]", "°", s)
            s = re.sub(r"%%[Pp]", "±", s)
            s = re.sub(r"%%[Cc]", "Ø", s)
            s = re.sub(r"\s+", " ", s).strip()
            return s

        pad = max(2.0, 0.02 * max(v.width, v.height))
        inside_texts = [
            (_clean_cell_text(txt), tx, ty)
            for txt, tx, ty, _lay in self._sheet_texts
            if _bbox_contains(v.bbox, tx, ty, pad=pad) and _clean_cell_text(txt)
        ]
        if not inside_texts:
            return None

        inside_texts.sort(key=lambda it: (-round(it[2], 1), round(it[1], 1)))
        joined_l = " ".join(it[0].lower() for it in inside_texts)
        matched_kw = [kw for kw in self.SPEC_TABLE_KEYWORDS if kw in joined_l]
        text_cnt = len(inside_texts)
        text_ratio = text_cnt / max(1, n_total)

        is_table = bool(
            (len(matched_kw) >= 1 and text_cnt >= 3)
            or (text_cnt >= 6 and text_ratio >= 0.35 and h_rows >= 4 and v_cols >= 3)
        )
        if not is_table:
            return None

        # Bin texts into ordered horizontal table row bands using full-width grid dividers
        row_dividers = sorted(h_levels_full if len(h_levels_full) >= 3 else h_levels_all, reverse=True)
        # Ensure outer table top & bottom bounds are present
        if not row_dividers or abs(row_dividers[0] - v.bbox[3]) > h_tol * 2.0:
            row_dividers.insert(0, v.bbox[3])
        if abs(row_dividers[-1] - v.bbox[1]) > h_tol * 2.0:
            row_dividers.append(v.bbox[1])

        raw_bands: List[List[Tuple[str, float, float]]] = [[] for _ in range(max(1, len(row_dividers) - 1))]
        band_pad = max(0.8, 0.01 * v.height)
        for txt, tx, ty in inside_texts:
            placed = False
            for bi in range(len(row_dividers) - 1):
                y_hi, y_lo = row_dividers[bi], row_dividers[bi + 1]
                if (y_lo - band_pad) <= ty <= (y_hi + band_pad):
                    raw_bands[bi].append((txt, tx, ty))
                    placed = True
                    break
            if not placed:
                # Assign to nearest band midpoint
                best_bi = min(
                    range(len(raw_bands)),
                    key=lambda bi: abs(ty - 0.5 * (row_dividers[bi] + row_dividers[bi + 1])),
                )
                raw_bands[best_bi].append((txt, tx, ty))

        # Format each non-empty band into clean left-to-right cells
        structured_bands: List[List[str]] = []
        for band in raw_bands:
            if not band:
                continue
            band.sort(key=lambda it: (round(it[1], 1), -round(it[2], 1)))
            cells = [it[0] for it in band]
            # Merge leading row-index token ("1", "2", ...) with its parameter label for compact display
            if len(cells) >= 2 and re.fullmatch(r"\d{1,2}\.?", cells[0]):
                idx_tok = cells[0].rstrip(".")
                cells = [f"{idx_tok}. {cells[1]}"] + cells[2:]
            # Compact rows with >3 cells by joining trailing value cells so 2-3 col render never clips
            if len(cells) > 3:
                cells = [cells[0], " / ".join(cells[1:])]
            structured_bands.append(cells)

        # Extract title from top band (if single non-numeric header) or first non-numeric text
        title = ""
        headers: List[str] = []
        data_rows: List[List[str]] = []
        if structured_bands:
            first_band = structured_bands[0]
            if len(first_band) == 1 and len(first_band[0]) >= 3 and not re.fullmatch(r"[\d.\s:/+\-*×x%]+", first_band[0]):
                title = first_band[0]
                rem_bands = structured_bands[1:]
            else:
                for txt, _tx, _ty in inside_texts:
                    if len(txt) >= 3 and not re.fullmatch(r"[\d.\s:/+\-*×x%]+", txt):
                        title = txt
                        break
                rem_bands = structured_bands

            # Check if first remaining band is a pure column header row (no digits in any cell, >=2 cells)
            if rem_bands:
                b0 = rem_bands[0]
                if len(b0) >= 2 and all(not re.search(r"\d", c) for c in b0):
                    # If subsequent data rows have an index+label prefix (e.g. "1. Heater"), keep concise
                    # sub-header labels aligned cleanly or merge into a 2-col ["Parameter", "Spec"] layout.
                    if len(rem_bands) >= 2 and len(b0) == len(rem_bands[1]):
                        headers = b0
                        rem_bands = rem_bands[1:]
                    elif len(b0) == 2 and len(rem_bands) >= 2 and len(rem_bands[1]) == 3:
                        # Sub-column labels (e.g. ["Power", "Heat area"]) over row 1 values -> combine into row 1
                        r1 = rem_bands[1]
                        rem_bands[1] = [r1[0], f"{b0[0]}:{r1[1]} | {b0[1]}:{r1[2]}"]
                        rem_bands = rem_bands[1:]
            data_rows = rem_bands

        if not data_rows and inside_texts:
            data_rows = [[t] for t, _tx, _ty in inside_texts if t != title][:10]

        return {
            "bbox": [round(c, 2) for c in v.bbox],
            "width": round(v.width, 2),
            "height": round(v.height, 2),
            "title": title,
            "headers": headers,
            "rows": data_rows[:12],
            "row_count": max(1, h_rows - 1),
            "col_count": max(1, v_cols - 1),
            "geom_count": n_total,
            "text_count": text_cnt,
            "keywords": matched_kw[:8],
            "texts": [it[0] for it in inside_texts[:40]],
        }

    def _cluster_views(self) -> None:
        if not self.geoms:
            return
        xs = [g.bbox[0] for g in self.geoms] + [g.bbox[2] for g in self.geoms]
        ys = [g.bbox[1] for g in self.geoms] + [g.bbox[3] for g in self.geoms]
        part_w = max(10.0, max(xs) - min(xs))
        part_h = max(10.0, max(ys) - min(ys))
        part_span = max(part_w, part_h)

        # Detect boxed auxiliary views (e.g. red box enclosing '輔助視圖' / 'AUXILIARY') BEFORE clustering
        aux_boxes, aux_frame_idxs = self._detect_auxiliary_boxes(part_w, part_h)
        aux_inner_idxs: set[int] = set()
        if aux_boxes:
            self.auxiliary_views = []
            for ab in aux_boxes:
                bb = ab["bbox"]
                inner_list: List[int] = []
                for idx_g, g in enumerate(self.geoms):
                    if idx_g in aux_frame_idxs or g.is_center:
                        continue
                    gcx = (g.bbox[0] + g.bbox[2]) * 0.5
                    gcy = (g.bbox[1] + g.bbox[3]) * 0.5
                    if _bbox_contains(bb, gcx, gcy, pad=0.0):
                        inner_list.append(idx_g)
                        aux_inner_idxs.add(idx_g)
                split_views = self._cluster_auxiliary_box(ab, inner_list)
                for av in split_views:
                    av.view_id = f"aux_{len(self.auxiliary_views)}"
                    self.auxiliary_views.append(av)

        aux_excluded_idxs = aux_frame_idxs | aux_inner_idxs

        # Tighter scale-adaptive cell size prevents adjacent orthographic views from bridging into 1 blob
        vc_size = max(0.8, min(5.0, part_span * 0.010))

        # Precompute endpoint connectivity for very long lines (> 55% of part_span):
        # true part-contour edges (e.g. a single-view shaft's main cylindrical walls) connect at BOTH
        # endpoints to adjacent edges/arcs, whereas isolated cutting-plane/projection/bridge lines have
        # dangling free endpoints sticking into empty space and should be skipped during view clustering.
        long_line_idxs = [
            idx for idx, g in enumerate(self.geoms)
            if not g.is_center and g.kind == "LINE" and g.length > part_span * 0.55 and g.p1 and g.p2
        ]
        skip_bridge_lines: set[int] = set()
        if long_line_idxs:
            ep_tol = max(0.15, min(1.5, part_span * 0.005))
            for li in long_line_idxs:
                lg = self.geoms[li]
                assert lg.p1 is not None and lg.p2 is not None
                p1_conn = False
                p2_conn = False
                for pt_i, pt in enumerate((lg.p1, lg.p2)):
                    for oi in self._query_near(pt[0], pt[1], ep_tol * 2.0):
                        if oi == li:
                            continue
                        og = self.geoms[oi]
                        if og.is_center:
                            continue
                        hit = False
                        if og.kind == "LINE" and og.p1 and og.p2:
                            if _point_to_seg_dist(pt[0], pt[1], og.p1[0], og.p1[1], og.p2[0], og.p2[1]) <= ep_tol:
                                hit = True
                        elif og.kind == "ARC" and og.p1 and og.p2:
                            if (
                                math.hypot(pt[0] - og.p1[0], pt[1] - og.p1[1]) <= ep_tol
                                or math.hypot(pt[0] - og.p2[0], pt[1] - og.p2[1]) <= ep_tol
                            ):
                                hit = True
                        if hit:
                            if pt_i == 0:
                                p1_conn = True
                            else:
                                p2_conn = True
                            break
                if not (p1_conn and p2_conn):
                    skip_bridge_lines.add(li)

        # Secondary bridge-line check: detect isolated long empty-space bridge/cutting-plane lines
        # crossing whitespace between views while strictly protecting rectangular part & shaft outlines.
        min_bridge_len = max(18.0, part_span * 0.12)
        cand_bridge_idxs = [
            idx for idx, g in enumerate(self.geoms)
            if idx not in skip_bridge_lines
            and not g.is_center
            and g.kind == "LINE"
            and g.length >= min_bridge_len
            and g.p1 is not None
            and g.p2 is not None
        ]
        if cand_bridge_idxs:
            ep_tol_b = max(0.15, min(1.5, part_span * 0.005))
            empty_r = 2.2 * vc_size
            dense_r = max(3.0, 2.5 * vc_size)
            partner_min_len = max(8.0, min_bridge_len * 0.55)
            partner_lines = [
                (pi, self.geoms[pi])
                for pi, pg in enumerate(self.geoms)
                if not pg.is_center
                and pg.kind == "LINE"
                and pg.length >= partner_min_len
                and pg.p1 is not None
                and pg.p2 is not None
            ]

            def _point_near_geom(px: float, py: float, og: Geom2D, thresh: float) -> bool:
                if og.kind == "LINE" and og.p1 and og.p2:
                    return _point_to_seg_dist(px, py, og.p1[0], og.p1[1], og.p2[0], og.p2[1]) <= thresh
                if og.kind == "CIRCLE" and og.center is not None:
                    return abs(math.hypot(px - og.center[0], py - og.center[1]) - og.radius) <= thresh
                if og.kind == "ARC":
                    dx_b = max(og.bbox[0] - px, 0.0, px - og.bbox[2])
                    dy_b = max(og.bbox[1] - py, 0.0, py - og.bbox[3])
                    return math.hypot(dx_b, dy_b) <= thresh
                return False

            for li in cand_bridge_idxs:
                lg = self.geoms[li]
                assert lg.p1 is not None and lg.p2 is not None
                x1, y1 = lg.p1
                x2, y2 = lg.p2
                ux = (x2 - x1) / lg.length
                uy = (y2 - y1) / lg.length
                nx, ny = -uy, ux

                # Test 5 interior sample points; require >= 3 consecutive empty points
                max_consec = 0
                cur_consec = 0
                for t in (0.25, 0.40, 0.50, 0.60, 0.75):
                    sx = x1 + (x2 - x1) * t
                    sy = y1 + (y2 - y1) * t
                    occupied = False
                    for oi in self._query_near(sx, sy, empty_r):
                        if oi == li:
                            continue
                        og = self.geoms[oi]
                        if og.is_center:
                            continue
                        if _point_near_geom(sx, sy, og, empty_r):
                            occupied = True
                            break
                    if not occupied:
                        cur_consec += 1
                        if cur_consec > max_consec:
                            max_consec = cur_consec
                    else:
                        cur_consec = 0
                if max_consec < 3:
                    continue

                # Protect shaft walls (parallel partner within 0.35*L) and closed rectangular housing
                # outlines (same-length parallel wall within 1.25*L with >=75% overlap).
                has_parallel_wall = False
                for pi, pg in partner_lines:
                    if pi == li:
                        continue
                    assert pg.p1 is not None and pg.p2 is not None
                    vx = (pg.p2[0] - pg.p1[0]) / pg.length
                    vy = (pg.p2[1] - pg.p1[1]) / pg.length
                    if abs(ux * vx + uy * vy) < 0.985:
                        continue
                    # Perpendicular distance from partner midpoint to lg line
                    pmx = (pg.p1[0] + pg.p2[0]) * 0.5
                    pmy = (pg.p1[1] + pg.p2[1]) * 0.5
                    perp_d = abs((pmx - x1) * nx + (pmy - y1) * ny)
                    if perp_d <= 0.05 or perp_d > 1.25 * lg.length:
                        continue
                    # Longitudinal projection overlap along lg axis
                    q1 = (pg.p1[0] - x1) * ux + (pg.p1[1] - y1) * uy
                    q2 = (pg.p2[0] - x1) * ux + (pg.p2[1] - y1) * uy
                    qa, qb = (q1, q2) if q1 <= q2 else (q2, q1)
                    ov = max(0.0, min(lg.length, qb) - max(0.0, qa))
                    min_l = min(lg.length, pg.length)
                    if perp_d <= 0.35 * lg.length and ov >= 0.60 * min_l:
                        has_parallel_wall = True
                        break
                    if (
                        0.75 * lg.length <= pg.length <= 1.35 * lg.length
                        and ov >= 0.75 * min_l
                    ):
                        has_parallel_wall = True
                        break
                if has_parallel_wall:
                    continue

                # Confirm either dangling free endpoint(s) OR both ends sit in distinct dense view regions
                p1_conn = False
                p2_conn = False
                p1_dense = 0
                p2_dense = 0
                for pt_i, pt in enumerate((lg.p1, lg.p2)):
                    for oi in self._query_near(pt[0], pt[1], dense_r):
                        if oi == li:
                            continue
                        og = self.geoms[oi]
                        if og.is_center:
                            continue
                        if _point_near_geom(pt[0], pt[1], og, dense_r):
                            if pt_i == 0:
                                p1_dense += 1
                            else:
                                p2_dense += 1
                            if _point_near_geom(pt[0], pt[1], og, ep_tol_b):
                                if pt_i == 0:
                                    p1_conn = True
                                else:
                                    p2_conn = True
                if (not (p1_conn and p2_conn)) or (p1_dense >= 4 and p2_dense >= 4):
                    skip_bridge_lines.add(li)

        cell_to_geoms: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        for idx, g in enumerate(self.geoms):
            if g.is_center:
                continue
            # Skip framing box & internal geometries already routed into boxed auxiliary views
            if idx in aux_excluded_idxs:
                continue
            # Skip isolated giant bridge/cutting-plane lines that span >55% of overall part area
            if idx in skip_bridge_lines:
                continue
            if g.kind == "CIRCLE" and g.center is not None and g.radius > 0.0:
                # Sample perimeter cells + center cell so large outer circles never exceed the
                # dense bbox cell cap while concentric circles still connect into a single component.
                n_perim = max(16, min(96, int(math.ceil((2.0 * math.pi * g.radius) / max(vc_size * 0.75, 1e-3)))))
                cx_g, cy_g = g.center
                r_g = g.radius
                seen_c: set[Tuple[int, int]] = set()
                ctr_cell = (int(math.floor(cx_g / vc_size)), int(math.floor(cy_g / vc_size)))
                seen_c.add(ctr_cell)
                cell_to_geoms[ctr_cell].append(idx)
                for k in range(n_perim):
                    ang = (2.0 * math.pi * k) / n_perim
                    cell = (
                        int(math.floor((cx_g + r_g * math.cos(ang)) / vc_size)),
                        int(math.floor((cy_g + r_g * math.sin(ang)) / vc_size)),
                    )
                    if cell not in seen_c:
                        seen_c.add(cell)
                        cell_to_geoms[cell].append(idx)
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

        # Merge disconnected solid islands belonging to the SAME single thin cross-section HATCH
        # (e.g., a perforated thin sheet-metal dish or slotted housing sliced by a cutting plane
        # whose multi-loop HATCH entity spans across the air gap of a center bore).
        if len(merged) > 1 and self.hatches:
            for h in self.hatches:
                hl = h.layer.lower()
                if any(tok in hl for tok in self.COSMETIC_HATCH_LAYER_TOKENS):
                    continue
                hw = max(1e-4, h.bbox[2] - h.bbox[0])
                hh = max(1e-4, h.bbox[3] - h.bbox[1])
                if min(hw, hh) / max(hw, hh) >= 0.35:
                    continue
                is_h_strip = hw >= hh
                hit_idxs = []
                for idx_m, mv in enumerate(merged):
                    if not _bbox_overlaps(mv.bbox, h.bbox, pad=vc_size * 0.6):
                        continue
                    # Only bridge views aligned with this thin cross-section strip (never swallow a huge flat face)
                    if is_h_strip:
                        if mv.height <= max(hh * 3.5, 14.0) and mv.height < max(hw, mv.width) * 0.45:
                            hit_idxs.append(idx_m)
                    else:
                        if mv.width <= max(hw * 3.5, 14.0) and mv.width < max(hh, mv.height) * 0.45:
                            hit_idxs.append(idx_m)
                if len(hit_idxs) >= 2:
                    base = merged[hit_idxs[0]]
                    drop_set = set(hit_idxs[1:])
                    for idx_o in hit_idxs[1:]:
                        ov = merged[idx_o]
                        base.geom_indices.extend(ov.geom_indices)
                        base.bbox = (
                            min(base.bbox[0], ov.bbox[0]),
                            min(base.bbox[1], ov.bbox[1]),
                            max(base.bbox[2], ov.bbox[2]),
                            max(base.bbox[3], ov.bbox[3]),
                        )
                    merged = [mv for idx_m, mv in enumerate(merged) if idx_m not in drop_set]

        # Pre-check hatches and labels before pruning tiny annotation artifacts
        def _bbox_dist_pt(b: BBox2D, px: float, py: float) -> float:
            dx = max(b[0] - px, 0.0, px - b[2])
            dy = max(b[1] - py, 0.0, py - b[3])
            return math.hypot(dx, dy)

        for v in merged:
            v.hatches = [h for h in self.hatches if _bbox_overlaps(v.bbox, h.bbox, pad=vc_size * 0.4)]
            v.hatch_bboxes = [h.bbox for h in v.hatches]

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
                best_v.has_section_label = True
                best_v.section_inference = "section_label"
                section_labeled_views.add(best_i)

        for dl in self.ctx.detail_labels:
            if not merged:
                break
            dx_, dy_ = float(dl["x"]), float(dl["y"])
            best_v = min(merged, key=lambda v: _bbox_dist_pt(v.bbox, dx_, dy_))
            max_lbl_d = max(best_v.width, best_v.height) * 0.65 + 18.0
            if _bbox_dist_pt(best_v.bbox, dx_, dy_) <= max_lbl_d:
                best_v.is_detail = True

        # Rectangular Spec / Test / BOM Table Guard (Fix E):
        # Compute attached dimension counts before stripping tables so dimensioned views are never touched.
        if len(merged) > 1:
            pre_attached = [0] * len(merged)
            for grp in self._dim_anchor_groups:
                best_idx = -1
                best_sc = -1e18
                for vi, v in enumerate(merged):
                    pad = max(v.width, v.height) * 0.15 + 2.5
                    hits = sum(1 for px, py in grp if _bbox_contains(v.bbox, px, py, pad=pad))
                    if hits <= 0:
                        continue
                    d_edge_avg = sum(_bbox_dist_pt(v.bbox, px, py) for px, py in grp) / len(grp)
                    sc = hits * 10000.0 - d_edge_avg * 40.0 - math.sqrt(v.width * v.height) * 0.05
                    if sc > best_sc:
                        best_sc = sc
                        best_idx = vi
                if best_idx >= 0:
                    pre_attached[best_idx] += 1

            non_table_views: List[View2D] = []
            for vi, v in enumerate(merged):
                tbl = self._detect_spec_table(v, pre_attached[vi])
                if tbl is not None:
                    self.spec_tables.append(tbl)
                else:
                    non_table_views.append(v)
            if non_table_views:
                merged = non_table_views
                section_labeled_views = {i for i, v in enumerate(merged) if v.has_section_label}

        # Universal Cosmetic / Material / Grease / Test-DIE / Paint Hatch vs Real Section Disambiguation (Fix D):
        # Gather view-area cosmetic callout coordinates (text positions + leader tips), excluding spec tables.
        spec_table_bboxes: List[BBox2D] = [
            (float(t["bbox"][0]), float(t["bbox"][1]), float(t["bbox"][2]), float(t["bbox"][3]))
            for t in self.spec_tables
            if isinstance(t.get("bbox"), list) and len(t["bbox"]) == 4
        ]
        coating_pts: List[Point2D] = []
        for item in list(getattr(self.ctx, "coating_callouts", []) or []) + list(
            getattr(self.ctx, "process_callouts", []) or []
        ):
            if not isinstance(item, dict):
                continue
            txt_s = str(item.get("text", "") or "")
            if self._is_cosmetic_callout_text(txt_s):
                if "x" in item and "y" in item:
                    ix, iy = float(item["x"]), float(item["y"])
                    if not any(_bbox_contains(sb, ix, iy, pad=2.0) for sb in spec_table_bboxes):
                        coating_pts.append((ix, iy))
                tip = item.get("leader_tip")
                if isinstance(tip, (list, tuple)) and len(tip) >= 2:
                    tx_, ty_ = float(tip[0]), float(tip[1])
                    if not any(_bbox_contains(sb, tx_, ty_, pad=2.0) for sb in spec_table_bboxes):
                        coating_pts.append((tx_, ty_))

        for txt_s, tx_, ty_, _lay in self._sheet_texts:
            if not self._is_cosmetic_callout_text(txt_s):
                continue
            if any(_bbox_contains(sb, tx_, ty_, pad=2.0) for sb in spec_table_bboxes):
                continue
            coating_pts.append((tx_, ty_))
            # Also attach nearby leader tip if a leader tail originates near this cosmetic text
            for verts in self._sheet_leaders:
                tail = verts[-1]
                tip = verts[0]
                if math.hypot(tail[0] - tx_, tail[1] - ty_) <= 25.0:
                    coating_pts.append(tip)

        largest_view_span = max((max(v.width, v.height) for v in merged), default=1.0)
        sheet_has_section_label = any(v.has_section_label for v in merged)

        for v in merged:
            if not v.hatches:
                continue
            if v.has_section_label:
                v.is_section = True
                continue

            # Ignore purely ECN/REV revision-marker hatches when evaluating real cross-sections
            mech_hatches = [
                h for h in v.hatches
                if not any(tok in h.layer.lower() for tok in ("ecn", "rev"))
            ]
            if not mech_hatches:
                for h in v.hatches:
                    h.is_cosmetic_paint = True
                v.is_section = False
                v.section_inference = ""
                continue

            # Rule (a): Nearby or overlapping cosmetic/grease/paint/test-die callout pointing to this view
            near_coating = False
            if coating_pts:
                coat_thresh = max(v.width, v.height) * 0.65 + 25.0
                for cpx, cpy in coating_pts:
                    dv = _bbox_dist_pt(v.bbox, cpx, cpy)
                    if dv <= coat_thresh:
                        # Confirm this view is the nearest (or nearly tied nearest) view to the callout
                        min_all = min(_bbox_dist_pt(u.bbox, cpx, cpy) for u in merged)
                        if dv <= min_all + 2.0 or _bbox_contains(v.bbox, cpx, cpy, pad=12.0):
                            near_coating = True
                            break

            # Rule (b): Large flat sheet front/back view while a much thinner profile/section view exists on sheet
            v_min_d = min(v.width, v.height)
            v_max_d = max(v.width, v.height)
            v_aspect = v_min_d / max(1e-4, v_max_d)
            has_thin_companion = False
            if v_aspect >= 0.45 and v_max_d >= 0.85 * largest_view_span:
                for other in merged:
                    if other is v:
                        continue
                    o_min = min(other.width, other.height)
                    o_max = max(other.width, other.height)
                    if (
                        o_min / max(1e-4, o_max) < 0.30
                        and o_min < 0.35 * v_min_d
                        and o_max >= 0.45 * v_min_d
                    ):
                        has_thin_companion = True
                        break

            # Rule (c): Cosmetic hatch layer/color (e.g. DIM/NOTES layer or green coating hatch)
            # while another view on the same sheet carries an explicit SECTION label
            all_cosmetic_layer = all(
                any(tok in h.layer.lower() for tok in self.COSMETIC_HATCH_LAYER_TOKENS) or h.color == 3
                for h in mech_hatches
            )
            cosmetic_vs_labeled_section = sheet_has_section_label and all_cosmetic_layer

            if near_coating or has_thin_companion or cosmetic_vs_labeled_section:
                for h in v.hatches:
                    h.is_cosmetic_paint = True
                v.is_section = False
                v.section_inference = ""
                continue

            v_area = max(1e-4, v.width * v.height)
            hatch_area = sum(
                max(0.0, (h.bbox[2] - h.bbox[0])) * max(0.0, (h.bbox[3] - h.bbox[1])) for h in mech_hatches
            )
            if len(mech_hatches) >= 2 or (len(mech_hatches) == 1 and hatch_area >= 0.004 * v_area):
                v.is_section = True
                if not v.section_inference:
                    v.section_inference = "hatch"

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
            cands_sorted[0].section_inference = ""
            # Also promote a second broad plan view if it matches the primary view's height/width (front+back pair)
            p0 = cands_sorted[0]
            for cand in cands_sorted[1:]:
                aspect = min(cand.width, cand.height) / max(1e-4, max(cand.width, cand.height))
                if aspect >= 0.45 and abs(cand.height - p0.height) <= 0.25 * max(cand.height, p0.height):
                    cand.is_section = False
                    cand.section_inference = ""

        # Prune tiny stray artifact clusters (stray revision triangles, CPK legend boxes, unattached tiny shards):
        # drop when max(w, h) < max(6.0, 0.08 * largest_view_span) with 0 attached dimensions and NOT labeled DETAIL.
        if len(merged) > 1:
            attached_counts = [0] * len(merged)
            for grp in self._dim_anchor_groups:
                best_idx = -1
                best_sc = -1e18
                for vi, v in enumerate(merged):
                    pad = max(v.width, v.height) * 0.20 + 3.0
                    hits = sum(1 for px, py in grp if _bbox_contains(v.bbox, px, py, pad=pad))
                    if hits <= 0:
                        continue
                    d_edge_avg = sum(_bbox_dist_pt(v.bbox, px, py) for px, py in grp) / len(grp)
                    sc = hits * 10000.0 - d_edge_avg * 40.0 - math.sqrt(v.width * v.height) * 0.05
                    if sc > best_sc:
                        best_sc = sc
                        best_idx = vi
                if best_idx >= 0:
                    attached_counts[best_idx] += 1

            max_v_dim = max(max(v.width, v.height) for v in merged)
            tiny_thresh = max(6.0, 0.08 * max_v_dim)
            kept: List[View2D] = []
            for vi, v in enumerate(merged):
                v_span = max(v.width, v.height)
                if (
                    v_span < tiny_thresh
                    and attached_counts[vi] == 0
                    and not v.is_detail
                    and not v.has_section_label
                ):
                    continue
                if (
                    len(v.geom_indices) < 10
                    and v_span < max(2.5, max_v_dim * 0.08)
                    and not v.is_section
                    and not v.is_detail
                ):
                    continue
                kept.append(v)
            if kept:
                merged = kept

        # Annotate circles, end-view geometry, and 2D silhouette_profile fingerprint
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
            v.silhouette_profile = self._compute_silhouette_profile(v)

        # Unlabeled Multi-Blade Rotor Side/Bottom Cross-Section Fallback Classifier:
        # Only triggers when NO view already has is_section==True and the sheet has at least one
        # circular plan view; promotes thin orthogonal companion views carrying internal bore/hub
        # diameter (%%C / Ø) and interior axial step dimensions.
        if merged and not any(v.is_section for v in merged) and self._dim_records:
            circular_plans: List[Tuple[View2D, float]] = []
            for v in merged:
                if v.is_detail:
                    continue
                v_asp = min(v.width, v.height) / max(1e-4, max(v.width, v.height))
                if v_asp < 0.80:
                    continue
                if v.is_end_view or (
                    len(v.geom_indices) >= 18
                    and v.dominant_circle_r > 0.0
                    and (2.0 * v.dominant_circle_r) >= 0.70 * min(v.width, v.height)
                ):
                    circular_plans.append((v, max(v.width, v.height)))

            if circular_plans:
                circular_set = {id(cp[0]) for cp in circular_plans}
                # Assign each dim record strictly to its closest view using _find_view_for_dim scoring
                view_dim_recs: List[List[Dict[str, Any]]] = [[] for _ in merged]
                for rec in self._dim_records:
                    pts = rec["anchors"]
                    if not pts:
                        continue
                    best_vi = -1
                    best_sc = -1e18
                    for vi, v in enumerate(merged):
                        pad = max(v.width, v.height) * 0.12 + 2.0
                        hits = sum(1 for px, py in pts if _bbox_contains(v.bbox, px, py, pad=pad))
                        d_edge_avg = sum(_bbox_dist_pt(v.bbox, px, py) for px, py in pts) / len(pts)
                        cx_v, cy_v = v.center
                        avg_d = sum(math.hypot(px - cx_v, py - cy_v) for px, py in pts) / len(pts)
                        sc = hits * 10000.0 - d_edge_avg * 40.0 - avg_d
                        if hits > 0:
                            sc -= math.sqrt(v.width * v.height) * 0.05
                        if sc > best_sc:
                            best_sc = sc
                            best_vi = vi
                    if best_vi >= 0:
                        view_dim_recs[best_vi].append(rec)

                for vi, u in enumerate(merged):
                    if id(u) in circular_set or u.is_end_view or u.is_detail:
                        continue
                    u_min = min(u.width, u.height)
                    u_max = max(u.width, u.height)
                    if (u_min / max(1e-4, u_max)) > 0.45:
                        continue
                    matched_ds = [
                        d_outer for _cp, d_outer in circular_plans
                        if (0.70 * d_outer) <= u_max <= (1.25 * d_outer)
                    ]
                    if not matched_ds:
                        continue
                    d_ref = min(matched_ds, key=lambda d_o: abs(d_o - u_max))

                    internal_diam_cnt = 0
                    internal_axial_cnt = 0
                    ux0, uy0, ux1, uy1 = u.bbox
                    is_vertical_major = u.height >= u.width
                    for rec in view_dim_recs[vi]:
                        nom = float(rec.get("nominal") or 0.0)
                        if nom <= 0.0:
                            continue
                        if rec.get("is_diameter"):
                            if nom < 0.70 * d_ref:
                                internal_diam_cnt += 1
                        elif rec.get("dim_type") in ("LINEAR", "ALIGNED"):
                            pts = rec["anchors"]
                            if len(pts) >= 2 and nom <= u_max * 0.45:
                                if is_vertical_major:
                                    lo_m = uy0 + u.height * 0.15
                                    hi_m = uy1 - u.height * 0.15
                                    if all(lo_m <= py <= hi_m for _px, py in pts[:2]):
                                        internal_axial_cnt += 1
                                else:
                                    lo_m = ux0 + u.width * 0.15
                                    hi_m = ux1 - u.width * 0.15
                                    if all(lo_m <= px <= hi_m for px, _py in pts[:2]):
                                        internal_axial_cnt += 1

                    # Require at least 1 internal diameter callout (<0.70*D) so flat sheet covers
                    # with only thin edge-step dims are never misclassified as rotor sections.
                    if internal_diam_cnt >= 1 and (internal_diam_cnt + internal_axial_cnt) >= 2:
                        u.is_section = True
                        u.section_inference = "unlabeled_rotor_internal_dims"

                # Safety guard: circular plan views are never sections
                if all(v.is_section for v in merged):
                    for cp_v, _ in circular_plans:
                        cp_v.is_section = False
                        cp_v.section_inference = ""

        self.views = merged

    def _compute_silhouette_profile(self, v: View2D) -> Dict[str, Any]:
        """Compute compact 2D view silhouette fingerprint for 3D-to-2D projection matching."""
        vx0, vy0, vx1, vy1 = v.bbox
        vw = max(v.width, 1e-6)
        vh = max(v.height, 1e-6)
        max_wh = max(vw, vh)
        min_wh = min(vw, vh)

        has_outer_circle = False
        for ci in v.circle_indices:
            g = self.geoms[ci]
            diam = 2.0 * g.radius
            if diam >= 0.78 * max_wh:
                if g.kind == "CIRCLE" or (g.span_deg >= 85.0 and diam <= 1.25 * max_wh):
                    has_outer_circle = True
                    break

        step_target = max(min_wh * 0.12, 1e-3)
        total_w = 0.0
        sum_nx = 0.0
        sum_ny = 0.0
        left_w = 0.0
        top_w = 0.0
        inner_w = 0.0
        grid = [0.0] * 16

        def _accum(px: float, py: float, w: float) -> None:
            nonlocal total_w, sum_nx, sum_ny, left_w, top_w, inner_w
            if w <= 0.0:
                return
            nx = min(1.0, max(0.0, (px - vx0) / vw))
            ny = min(1.0, max(0.0, (py - vy0) / vh))
            total_w += w
            sum_nx += nx * w
            sum_ny += ny * w
            if nx < 0.5:
                left_w += w
            if ny > 0.5:
                top_w += w
            dx_c = abs(nx - 0.5) * 2.0
            dy_c = abs(ny - 0.5) * 2.0
            if has_outer_circle:
                if math.hypot(dx_c, dy_c) <= 0.55:
                    inner_w += w
            else:
                if max(dx_c, dy_c) <= 0.55:
                    inner_w += w
            col = min(3, int(nx * 4.0))
            row = min(3, int(ny * 4.0))
            grid[row * 4 + col] += w

        for gi in v.geom_indices:
            g = self.geoms[gi]
            if g.is_center:
                continue
            w_tot = max(float(g.length), 1e-4)
            if g.kind == "LINE" and g.p1 is not None and g.p2 is not None:
                n = max(1, min(16, int(math.ceil(w_tot / step_target))))
                dw = w_tot / n
                x1, y1 = g.p1
                x2, y2 = g.p2
                for k in range(n):
                    t = (k + 0.5) / n
                    _accum(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t, dw)
            elif g.kind == "CIRCLE" and g.center is not None and g.radius > 0.0:
                n = 16
                dw = w_tot / n
                cx, cy = g.center
                r = g.radius
                for k in range(n):
                    ang = (2.0 * math.pi * k) / n
                    _accum(cx + r * math.cos(ang), cy + r * math.sin(ang), dw)
            elif g.kind == "ARC" and g.center is not None and g.radius > 0.0 and g.p1 is not None:
                n = max(3, min(12, int(math.ceil(max(g.span_deg, 15.0) / 25.0))))
                dw = w_tot / n
                cx, cy = g.center
                r = g.radius
                sa = math.atan2(g.p1[1] - cy, g.p1[0] - cx)
                span_rad = math.radians(max(g.span_deg, 1.0))
                for k in range(n):
                    ang = sa + span_rad * ((k + 0.5) / n)
                    _accum(cx + r * math.cos(ang), cy + r * math.sin(ang), dw)
            else:
                _accum((g.bbox[0] + g.bbox[2]) * 0.5, (g.bbox[1] + g.bbox[3]) * 0.5, w_tot)

        if total_w > 1e-9:
            x_cent = round(sum_nx / total_w, 4)
            y_cent = round(sum_ny / total_w, 4)
            left_ratio = round(left_w / total_w, 4)
            top_ratio = round(top_w / total_w, 4)
            inner_ratio = round(inner_w / total_w, 4)
            grid_norm = [round(c / total_w, 4) for c in grid]
        else:
            x_cent = 0.5
            y_cent = 0.5
            left_ratio = 0.5
            top_ratio = 0.5
            inner_ratio = 0.0
            grid_norm = [0.0] * 16

        return {
            "aspect": round(vw / vh, 4),
            "geom_count": len(v.geom_indices),
            "circle_count": len(v.circle_indices),
            "has_outer_circle": bool(has_outer_circle),
            "x_centroid_norm": x_cent,
            "y_centroid_norm": y_cent,
            "left_half_density_ratio": left_ratio,
            "top_half_density_ratio": top_ratio,
            "inner_core_density_ratio": inner_ratio,
            "grid_4x4": grid_norm,
        }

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

        # Compute oblique-edge ratio & attached-dim counts for universal 3D ISO & oblique auxiliary detection
        seg_counts: Dict[str, int] = {}
        for v in self.views:
            n_seg = 0
            n_oblique = 0
            for gi in v.geom_indices:
                g = self.geoms[gi]
                if g.is_center:
                    continue
                if g.kind == "LINE" and g.p1 is not None and g.p2 is not None and g.length >= 0.5:
                    n_seg += 1
                    ang = abs(math.degrees(math.atan2(g.p2[1] - g.p1[1], g.p2[0] - g.p1[0]))) % 180.0
                    if min(ang, abs(ang - 90.0), abs(ang - 180.0)) > 6.0:
                        n_oblique += 1
            seg_counts[v.view_id] = n_seg
            v.oblique_ratio = (n_oblique / n_seg) if n_seg > 0 else 0.0

        attached_dim_counts: Dict[str, int] = {v.view_id: 0 for v in self.views}
        if self._dim_anchor_groups:
            def _pt_box_dist(bb: BBox2D, px: float, py: float) -> float:
                dx = max(bb[0] - px, 0.0, px - bb[2])
                dy = max(bb[1] - py, 0.0, py - bb[3])
                return math.hypot(dx, dy)

            all_v_for_attach = list(self.views) + list(self.auxiliary_views)
            for grp in self._dim_anchor_groups:
                best_vid = ""
                best_sc = -1e18
                for v in all_v_for_attach:
                    pad = max(v.width, v.height) * 0.15 + 2.5
                    hits = sum(1 for px, py in grp if _bbox_contains(v.bbox, px, py, pad=pad))
                    if hits <= 0:
                        continue
                    d_edge_avg = sum(_pt_box_dist(v.bbox, px, py) for px, py in grp) / len(grp)
                    sc = hits * 10000.0 - d_edge_avg * 40.0 - math.sqrt(v.width * v.height) * 0.05
                    if sc > best_sc:
                        best_sc = sc
                        best_vid = v.view_id
                if best_vid in attached_dim_counts:
                    attached_dim_counts[best_vid] += 1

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
            # highest orthographic alignment connectivity (X/Y aligned neighbors) + area + geometry richness,
            # penalizing 0-dim high-oblique 3D isometric projections so ISO never hijacks FRONT.
            def _front_score(cand: View2D) -> float:
                align_cnt = sum(
                    1 for other in self.views
                    if other is not cand and (_x_aligned(cand, other) or _y_aligned(cand, other))
                )
                area_s = (cand.width * cand.height) / max(1e-4, max_area)
                geom_s = len(cand.geom_indices) / max(1, max_geom)
                end_bonus = 0.25 if cand.is_end_view else 0.0
                iso_pen = (
                    -3.5
                    if (
                        attached_dim_counts.get(cand.view_id, 0) == 0
                        and cand.oblique_ratio >= 0.55
                        and seg_counts.get(cand.view_id, 0) >= 12
                    )
                    else 0.0
                )
                return align_cnt * 2.0 + area_s * 1.5 + geom_s * 0.6 + end_bonus + iso_pen

            front = max(ortho_views, key=_front_score)
            front.view_type = "front"
            fcx, fcy = front.center

            def _matches_front_span(v: View2D) -> bool:
                mw = abs(v.width - front.width) <= max(3.0, 0.09 * front.width)
                mh = abs(v.height - front.height) <= max(3.0, 0.09 * front.height)
                return mw or mh

            # Partition remaining ortho views: isolate 3D ISO projections first so they never pollute right/left/bottom!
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
                is_dimless = attached_dim_counts.get(v.view_id, 0) == 0
                n_s = seg_counts.get(v.view_id, 0)
                matches_span = _matches_front_span(v)

                # Universal 3D ISO projection detector:
                # 1) 0-dim corner view outside the orthographic cross with >=30% oblique line segments, OR
                # 2) 0-dim strongly oblique (>=55%) view whose projected width & height do NOT match FRONT's spans.
                if is_dimless and (
                    (not xa and not ya and v.oblique_ratio >= 0.30 and n_s >= 8)
                    or (not matches_span and v.oblique_ratio >= 0.55 and n_s >= 16)
                ):
                    v.is_iso = True
                    v.view_type = "iso"
                    continue

                if ya and not xa:
                    (right_band if dx >= 0 else left_band).append(v)
                elif xa and not ya:
                    (top_band if dy >= 0 else bottom_band).append(v)
                else:
                    diag_views.append(v)

            has_back_assigned = False

            def _is_unboxed_oblique_aux(v: View2D) -> bool:
                if seg_counts.get(v.view_id, 0) < 16:
                    return False
                if v.oblique_ratio >= 0.70 and (
                    abs(v.width - front.width) > 2.5 or abs(v.height - front.height) > 2.5
                ):
                    return True
                return bool(
                    v.oblique_ratio >= 0.60
                    and not _matches_front_span(v)
                    and not _is_size_twin(front, v)
                )

            # Same row RIGHT of front: nearest = right, second/twin = back (standard third-angle unfolding)
            right_band.sort(key=lambda v: v.center[0])
            for idx_r, v in enumerate(right_band):
                if idx_r == 0 and (len(right_band) > 1 or not (_is_size_twin(front, v) and front.is_end_view and v.is_end_view)):
                    v.view_type = "right"
                elif not has_back_assigned and (_is_size_twin(front, v) or (idx_r >= 1 and not _is_unboxed_oblique_aux(v))):
                    v.view_type = "back"
                    has_back_assigned = True
                elif _is_unboxed_oblique_aux(v):
                    v.is_auxiliary = True
                    v.view_type = "auxiliary"
                else:
                    v.view_type = "right"

            # Same row LEFT of front: nearest = left, second/twin = back
            left_band.sort(key=lambda v: -v.center[0])
            for idx_l, v in enumerate(left_band):
                if idx_l == 0:
                    v.view_type = "left"
                elif not has_back_assigned and (_is_size_twin(front, v) or (idx_l >= 1 and not _is_unboxed_oblique_aux(v))):
                    v.view_type = "back"
                    has_back_assigned = True
                elif _is_unboxed_oblique_aux(v):
                    v.is_auxiliary = True
                    v.view_type = "auxiliary"
                else:
                    v.view_type = "left"

            # Same column ABOVE front: nearest = top, second/twin = back
            top_band.sort(key=lambda v: v.center[1])
            for idx_t, v in enumerate(top_band):
                if idx_t == 0:
                    v.view_type = "top"
                elif not has_back_assigned and (_is_size_twin(front, v) or (idx_t >= 1 and not _is_unboxed_oblique_aux(v))):
                    v.view_type = "back"
                    has_back_assigned = True
                elif _is_unboxed_oblique_aux(v):
                    v.is_auxiliary = True
                    v.view_type = "auxiliary"
                else:
                    v.view_type = "top"

            # Same column BELOW front: nearest = bottom, second/twin = back
            bottom_band.sort(key=lambda v: -v.center[1])
            for idx_b, v in enumerate(bottom_band):
                if idx_b == 0:
                    v.view_type = "bottom"
                elif not has_back_assigned and (_is_size_twin(front, v) or (idx_b >= 1 and not _is_unboxed_oblique_aux(v))):
                    v.view_type = "back"
                    has_back_assigned = True
                elif _is_unboxed_oblique_aux(v):
                    v.is_auxiliary = True
                    v.view_type = "auxiliary"
                else:
                    v.view_type = "bottom"

            # Off-axis / diagonal views
            for v in diag_views:
                if not has_back_assigned and _is_size_twin(front, v) and not _is_unboxed_oblique_aux(v):
                    v.view_type = "back"
                    has_back_assigned = True
                elif _is_unboxed_oblique_aux(v):
                    v.is_auxiliary = True
                    v.view_type = "auxiliary"
                else:
                    dx = v.center[0] - fcx
                    dy = v.center[1] - fcy
                    if abs(dx) >= abs(dy):
                        v.view_type = "right" if dx >= 0 else "left"
                    else:
                        v.view_type = "top" if dy >= 0 else "bottom"

        # Assemble structured view_topology dict (GAP-08 + GAP-15 + V5 ISO/Auxiliary)
        vtypes = {v.view_type for v in self.views}
        ortho_faces = vtypes & {"front", "back", "top", "bottom", "left", "right"}
        has_front = "front" in vtypes
        has_back = "back" in vtypes
        has_top = "top" in vtypes
        has_bottom = "bottom" in vtypes
        has_left = "left" in vtypes
        has_right = "right" in vtypes
        has_section = "section" in vtypes
        has_iso = "iso" in vtypes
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
                    "section_inference": v.section_inference or "",
                    "is_detail": bool(v.is_detail),
                    "is_auxiliary": bool(v.is_auxiliary),
                    "is_iso": bool(v.is_iso),
                    "oblique_ratio": round(v.oblique_ratio, 3),
                    "is_end_view": bool(v.is_end_view),
                    "silhouette_profile": dict(v.silhouette_profile),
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
            "has_iso": has_iso,
            "has_auxiliary": bool(self.auxiliary_views) or ("auxiliary" in vtypes),
            "has_stepped_section": bool(self.stepped_section_specs),
            "is_all_faces_housing": is_all_faces_housing,
            "view_bboxes": [
                {
                    "view_id": v.view_id,
                    "view_type": v.view_type,
                    "bbox": [round(c, 2) for c in v.bbox],
                }
                for v in self.views
            ],
            "spec_tables": list(self.spec_tables),
            "auxiliary_views": [
                {
                    "aux_id": av.view_id,
                    "view_type": av.view_type,
                    "is_detail": bool(av.is_detail),
                    "label": av.aux_label or "AUXILIARY",
                    "frame_bbox": [round(c, 2) for c in av.aux_frame_bbox] if av.aux_frame_bbox else [],
                    "bbox": [round(c, 2) for c in av.bbox],
                    "width": round(av.width, 2),
                    "height": round(av.height, 2),
                    "geom_count": len(av.geom_indices),
                    "silhouette_profile": dict(av.silhouette_profile),
                }
                for av in self.auxiliary_views
            ],
            "stepped_section_spec": list(self.stepped_section_specs),
        }

    def _extract_stepped_section_specs(self, msp) -> None:
        """Detect multi-segment stepped cutting lines (MULTI_LINE_SECTION, >= 2 orthogonal turns)
        on section/phantom/magenta layers and record normalized cut-plane coordinates & arrow
        viewing direction (+Y/-Y/+X/-X) into view_topology['stepped_section_spec'].
        """
        if msp is None or not self.views:
            return

        doc = getattr(msp, "doc", None)
        layers_table = getattr(doc, "layers", None) if doc is not None else None
        excl_boxes = [
            b for b in (
                self.ctx.title_block_bbox,
                getattr(self.ctx, "revision_table_bbox", None),
                getattr(self.ctx, "notes_bbox", None),
                getattr(self.ctx, "general_tol_bbox", None),
                getattr(self.ctx, "legend_table_bbox", None),
            )
            if b is not None
        ]
        for st in self.spec_tables:
            sb = st.get("bbox")
            if isinstance(sb, list) and len(sb) == 4:
                excl_boxes.append((float(sb[0]), float(sb[1]), float(sb[2]), float(sb[3])))

        sec_layer_tokens = ("section", "sec_", "_sec", "cut", "剖面", "剖視", "剖切", "phantom")
        sec_lt_tokens = ("phantom", "cut", "section", "dashdot")

        # Collect orthogonal candidate segments (x1, y1, x2, y2, orient='H'|'V')
        raw_segs: List[Tuple[float, float, float, float, str]] = []

        def _add_seg(p1: Point2D, p2: Point2D) -> None:
            dx = p2[0] - p1[0]
            dy = p2[1] - p1[1]
            ln = math.hypot(dx, dy)
            if ln < 1.5:
                return
            adx, ady = abs(dx), abs(dy)
            if ady <= max(0.5, 0.05 * ln):
                ym = (p1[1] + p2[1]) * 0.5
                raw_segs.append((min(p1[0], p2[0]), ym, max(p1[0], p2[0]), ym, "H"))
            elif adx <= max(0.5, 0.05 * ln):
                xm = (p1[0] + p2[0]) * 0.5
                raw_segs.append((xm, min(p1[1], p2[1]), xm, max(p1[1], p2[1]), "V"))

        for e in msp:
            et = e.dxftype()
            if et not in ("LINE", "LWPOLYLINE", "POLYLINE"):
                continue
            lay = str(getattr(e.dxf, "layer", "") or "")
            lay_l = lay.lower()
            col = int(getattr(e.dxf, "color", 256) or 256)
            lt = str(getattr(e.dxf, "linetype", "") or "")
            if layers_table is not None and lay in layers_table:
                try:
                    l_obj = layers_table.get(lay)
                    if col == 256:
                        col = int(getattr(l_obj.dxf, "color", 7) or 7)
                    if not lt or lt.upper() in ("BYLAYER", "BYBLOCK"):
                        lt = str(getattr(l_obj.dxf, "linetype", "") or "")
                except Exception:
                    pass
            lt_l = lt.lower()

            is_sec_layer = (lay_l == "sec") or any(tok in lay_l for tok in sec_layer_tokens)
            is_phantom_lt = any(tok in lt_l for tok in sec_lt_tokens)
            is_magenta = abs(col) == 6

            if not (is_sec_layer or is_phantom_lt or is_magenta):
                continue

            try:
                if et == "LINE":
                    if is_magenta and not (is_sec_layer or is_phantom_lt or "center" in lt_l):
                        continue
                    s, en = e.dxf.start, e.dxf.end
                    p1, p2 = (float(s.x), float(s.y)), (float(en.x), float(en.y))
                    mx, my = (p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5
                    if any(_bbox_contains(eb, mx, my, pad=0.0) for eb in excl_boxes):
                        continue
                    _add_seg(p1, p2)
                else:
                    is_cl = bool(getattr(e, "closed", False) if et == "LWPOLYLINE" else getattr(e, "is_closed", False))
                    if is_cl:
                        continue
                    pts_p = (
                        [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
                        if et == "LWPOLYLINE"
                        else [(float(p[0]), float(p[1])) for p in e.points()]
                    )
                    if len(pts_p) < 2:
                        continue
                    xs_p = [p[0] for p in pts_p]
                    ys_p = [p[1] for p in pts_p]
                    mx, my = (min(xs_p) + max(xs_p)) * 0.5, (min(ys_p) + max(ys_p)) * 0.5
                    if any(_bbox_contains(eb, mx, my, pad=0.0) for eb in excl_boxes):
                        continue
                    # For magenta continuous polylines outside section layers, require >= 4 vertices (>= 2 turns)
                    if is_magenta and not (is_sec_layer or is_phantom_lt) and len(pts_p) < 4:
                        continue
                    for pa, pb in zip(pts_p, pts_p[1:]):
                        _add_seg(pa, pb)
            except Exception:
                continue

        if len(raw_segs) < 3:
            return

        # Step 1: Merge collinear adjacent / small-gap segments (heals CAD bore-center gaps like 3.5mm)
        def _merge_collinear(segs: List[Tuple[float, float, float, float, str]], orient: str) -> List[Tuple[float, float, float, float, str]]:
            sub = [s for s in segs if s[4] == orient]
            if not sub:
                return []
            # Key: (perp_coord, a, b)
            items = (
                [(s[1], s[0], s[2]) for s in sub]
                if orient == "H"
                else [(s[0], s[1], s[3]) for s in sub]
            )
            items.sort(key=lambda it: (it[0], it[1]))
            out_m: List[Tuple[float, float, float, float, str]] = []
            i = 0
            n = len(items)
            while i < n:
                j = i + 1
                c0 = items[i][0]
                while j < n and (items[j][0] - c0) <= 0.6:
                    j += 1
                grp = sorted(items[i:j], key=lambda it: it[1])
                c_avg = sum(it[0] for it in grp) / len(grp)
                cur_a, cur_b = grp[0][1], grp[0][2]
                for _, a, b in grp[1:]:
                    if a <= cur_b + 8.0:
                        if b > cur_b:
                            cur_b = b
                    else:
                        if orient == "H":
                            out_m.append((cur_a, c_avg, cur_b, c_avg, "H"))
                        else:
                            out_m.append((c_avg, cur_a, c_avg, cur_b, "V"))
                        cur_a, cur_b = a, b
                if orient == "H":
                    out_m.append((cur_a, c_avg, cur_b, c_avg, "H"))
                else:
                    out_m.append((c_avg, cur_a, c_avg, cur_b, "V"))
                i = j
            return out_m

        segs = _merge_collinear(raw_segs, "H") + _merge_collinear(raw_segs, "V")
        if len(segs) < 3:
            return

        # Step 2: Connect segments sharing an endpoint within 1.8mm into connected chains
        n_s = len(segs)
        ep_tol = 1.8
        adj: Dict[int, List[int]] = defaultdict(list)

        def _seg_eps(s: Tuple[float, float, float, float, str]) -> Tuple[Point2D, Point2D]:
            return (s[0], s[1]), (s[2], s[3])

        for i in range(n_s):
            p1, p2 = _seg_eps(segs[i])
            for j in range(i + 1, n_s):
                q1, q2 = _seg_eps(segs[j])
                if (
                    math.hypot(p1[0] - q1[0], p1[1] - q1[1]) <= ep_tol
                    or math.hypot(p1[0] - q2[0], p1[1] - q2[1]) <= ep_tol
                    or math.hypot(p2[0] - q1[0], p2[1] - q1[1]) <= ep_tol
                    or math.hypot(p2[0] - q2[0], p2[1] - q2[1]) <= ep_tol
                ):
                    adj[i].append(j)
                    adj[j].append(i)

        visited_s: set[int] = set()
        specs: List[Dict[str, Any]] = []
        ortho_views = [v for v in self.views if not v.is_section and not v.is_detail]
        section_views = [v for v in self.views if v.is_section]

        for start_i in range(n_s):
            if start_i in visited_s or not adj[start_i]:
                continue
            comp: List[int] = []
            stk = [start_i]
            visited_s.add(start_i)
            while stk:
                cur = stk.pop()
                comp.append(cur)
                for nb in adj[cur]:
                    if nb not in visited_s:
                        visited_s.add(nb)
                        stk.append(nb)

            if len(comp) < 3:
                continue

            # Require an OPEN stepped chain (degree-1 free endpoints -> rejects closed rectangles)
            ends = [idx for idx in comp if len(adj[idx]) == 1]
            if len(ends) < 2:
                continue

            # Trace longest simple segment path starting from a free endpoint (bounded against dense grids)
            best_path: List[int] = []
            dfs_budget = [1500]

            def _dfs_path(u: int, used: set[int], path: List[int]) -> None:
                nonlocal best_path
                if dfs_budget[0] <= 0:
                    return
                dfs_budget[0] -= 1
                if len(path) > len(best_path):
                    best_path = list(path)
                if len(path) >= 32:
                    return
                for nb in adj[u]:
                    if nb not in used:
                        used.add(nb)
                        path.append(nb)
                        _dfs_path(nb, used, path)
                        path.pop()
                        used.remove(nb)

            for e_idx in ends[:4]:
                _dfs_path(e_idx, {e_idx}, [e_idx])

            if len(best_path) < 3:
                continue

            # Build ordered vertex polyline along best_path
            ordered_verts: List[Point2D] = []
            s0_a, s0_b = _seg_eps(segs[best_path[0]])
            s1_a, s1_b = _seg_eps(segs[best_path[1]])
            # Orient first segment so its second endpoint connects to second segment
            d_a = min(math.hypot(s0_a[0] - s1_a[0], s0_a[1] - s1_a[1]), math.hypot(s0_a[0] - s1_b[0], s0_a[1] - s1_b[1]))
            d_b = min(math.hypot(s0_b[0] - s1_a[0], s0_b[1] - s1_a[1]), math.hypot(s0_b[0] - s1_b[0], s0_b[1] - s1_b[1]))
            if d_a < d_b:
                ordered_verts.extend([s0_b, s0_a])
            else:
                ordered_verts.extend([s0_a, s0_b])

            for seg_idx in best_path[1:]:
                pa, pb = _seg_eps(segs[seg_idx])
                last = ordered_verts[-1]
                if math.hypot(pa[0] - last[0], pa[1] - last[1]) <= math.hypot(pb[0] - last[0], pb[1] - last[1]):
                    ordered_verts.append(pb)
                else:
                    ordered_verts.append(pa)

            # Collapse any consecutive collinear vertices
            clean_verts: List[Point2D] = [ordered_verts[0]]
            for pt in ordered_verts[1:]:
                if math.hypot(pt[0] - clean_verts[-1][0], pt[1] - clean_verts[-1][1]) < 0.5:
                    continue
                if len(clean_verts) >= 2:
                    p0, p1 = clean_verts[-2], clean_verts[-1]
                    v1x, v1y = p1[0] - p0[0], p1[1] - p0[1]
                    v2x, v2y = pt[0] - p1[0], pt[1] - p1[1]
                    l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
                    if l1 > 1e-4 and l2 > 1e-4:
                        dot = (v1x * v2x + v1y * v2y) / (l1 * l2)
                        if abs(dot) > 0.995:
                            clean_verts[-1] = pt
                            continue
                clean_verts.append(pt)

            turn_count = len(clean_verts) - 2
            if turn_count < 2:
                continue

            # Match host orthographic view with maximum overlap with the cutting chain
            cxs = [p[0] for p in clean_verts]
            cys = [p[1] for p in clean_verts]
            chain_bb: BBox2D = (min(cxs), min(cys), max(cxs), max(cys))
            chain_w = max(1e-4, chain_bb[2] - chain_bb[0])
            chain_h = max(1e-4, chain_bb[3] - chain_bb[1])

            host_v: Optional[View2D] = None
            best_ov = 0.0
            for v in ortho_views:
                ox = max(0.0, min(v.bbox[2] + 8.0, chain_bb[2]) - max(v.bbox[0] - 8.0, chain_bb[0]))
                oy = max(0.0, min(v.bbox[3] + 8.0, chain_bb[3]) - max(v.bbox[1] - 8.0, chain_bb[1]))
                ov_score = ox * oy
                if ov_score <= 0.0:
                    continue
                # Count interior vertices inside v.bbox
                in_cnt = sum(1 for px, py in clean_verts if _bbox_contains(v.bbox, px, py, pad=6.0))
                sc = in_cnt * 1000.0 + ov_score
                if sc > best_ov:
                    best_ov = sc
                    host_v = v

            if host_v is None:
                continue

            vx0, vy0, vx1, vy1 = host_v.bbox
            vw = max(host_v.width, 1e-4)
            vh = max(host_v.height, 1e-4)
            host_span = max(vw, vh)
            cut_axis = "HORIZONTAL" if chain_w >= chain_h else "VERTICAL"

            # Canonicalize polyline start->end order along cut axis (left->right or bottom->top)
            if cut_axis == "HORIZONTAL" and clean_verts[0][0] > clean_verts[-1][0]:
                clean_verts.reverse()
            elif cut_axis == "VERTICAL" and clean_verts[0][1] > clean_verts[-1][1]:
                clean_verts.reverse()

            # Extract normalized cut planes along primary cut axis
            cut_planes_norm: List[Dict[str, Any]] = []
            for pa, pb in zip(clean_verts, clean_verts[1:]):
                dx = abs(pb[0] - pa[0])
                dy = abs(pb[1] - pa[1])
                if cut_axis == "HORIZONTAL" and dx >= dy:
                    y_norm = ((pa[1] + pb[1]) * 0.5 - vy0) / vh
                    x0_n = (min(pa[0], pb[0]) - vx0) / vw
                    x1_n = (max(pa[0], pb[0]) - vx0) / vw
                    cut_planes_norm.append(
                        {
                            "axis_pos_norm": round(y_norm, 4),
                            "span_norm": [round(x0_n, 4), round(x1_n, 4)],
                        }
                    )
                elif cut_axis == "VERTICAL" and dy >= dx:
                    x_norm = ((pa[0] + pb[0]) * 0.5 - vx0) / vw
                    y0_n = (min(pa[1], pb[1]) - vy0) / vh
                    y1_n = (max(pa[1], pb[1]) - vy0) / vh
                    cut_planes_norm.append(
                        {
                            "axis_pos_norm": round(x_norm, 4),
                            "span_norm": [round(y0_n, 4), round(y1_n, 4)],
                        }
                    )

            # Determine arrow viewing direction (+Y / -Y / +X / -X) from endpoint LEADERs
            end_pts = (clean_verts[0], clean_verts[-1])
            arrow_r = max(18.0, 0.18 * host_span)
            dir_votes: Dict[str, int] = defaultdict(int)
            for lverts in self._sheet_leaders:
                tip = lverts[0]
                tail = lverts[-1]
                ldx = tip[0] - tail[0]
                ldy = tip[1] - tail[1]
                if math.hypot(ldx, ldy) < 1.0:
                    continue
                near_end = any(
                    min(math.hypot(tip[0] - ep[0], tip[1] - ep[1]), math.hypot(tail[0] - ep[0], tail[1] - ep[1])) <= arrow_r
                    for ep in end_pts
                )
                if not near_end:
                    continue
                if cut_axis == "HORIZONTAL" and abs(ldy) > abs(ldx) * 0.5:
                    dir_votes["+Y" if ldy > 0 else "-Y"] += 1
                elif cut_axis == "VERTICAL" and abs(ldx) > abs(ldy) * 0.5:
                    dir_votes["+X" if ldx > 0 else "-X"] += 1

            view_dir = ""
            if dir_votes:
                view_dir = max(dir_votes.items(), key=lambda kv: kv[1])[0]
            elif section_views:
                # Third-angle projection fallback from matching section view relative to host view
                best_sv = min(
                    section_views,
                    key=lambda sv: math.hypot(sv.center[0] - host_v.center[0], sv.center[1] - host_v.center[1]),
                )
                if cut_axis == "HORIZONTAL":
                    view_dir = "+Y" if best_sv.center[1] < host_v.center[1] else "-Y"
                else:
                    view_dir = "-X" if best_sv.center[0] > host_v.center[0] else "+X"
            else:
                view_dir = "+Y" if cut_axis == "HORIZONTAL" else "-X"

            # Match section label letter near cutting line endpoints (e.g. 'F' -> 'F-F')
            lbl_r = max(25.0, 0.22 * host_span)
            letter_votes: Dict[str, int] = defaultdict(int)
            for txt_s, tx_, ty_, _tlay in self._sheet_texts:
                ts = txt_s.strip().upper()
                if re.fullmatch(r"[A-Z]", ts):
                    if any(math.hypot(tx_ - ep[0], ty_ - ep[1]) <= lbl_r for ep in end_pts):
                        letter_votes[ts] += 1
            sec_label = ""
            if letter_votes:
                top_letter = max(letter_votes.items(), key=lambda kv: kv[1])[0]
                sec_label = f"{top_letter}-{top_letter}"
            elif self.ctx.section_labels:
                m_sl = re.search(r"([A-Z]\s*-\s*[A-Z])", str(self.ctx.section_labels[0].get("label") or ""), re.IGNORECASE)
                if m_sl:
                    sec_label = re.sub(r"\s+", "", m_sl.group(1).upper())

            specs.append(
                {
                    "section_label": sec_label or "SECTION",
                    "kind": "MULTI_LINE_SECTION",
                    "host_view_id": host_v.view_id,
                    "host_view_type": host_v.view_type,
                    "cut_axis": cut_axis,
                    "view_direction": view_dir,
                    "turn_count": turn_count,
                    "step_count": max(1, len(cut_planes_norm) - 1),
                    "cut_plane_count": len(cut_planes_norm),
                    "polyline_world": [[round(p[0], 3), round(p[1], 3)] for p in clean_verts],
                    "polyline_norm": [[round((p[0] - vx0) / vw, 4), round((p[1] - vy0) / vh, 4)] for p in clean_verts],
                    "cut_planes_norm": cut_planes_norm,
                }
            )

        self.stepped_section_specs = specs
        self.view_topology["stepped_section_spec"] = list(specs)
        self.view_topology["has_stepped_section"] = bool(specs)

    def get_view_topology(self) -> Dict[str, Any]:
        return dict(self.view_topology)

    def _find_view_for_point(self, x: float, y: float) -> Optional[View2D]:
        """Assign an arbitrary 2D point (e.g. process callout leader tip) to its nearest separated View2D."""
        all_views = list(self.views) + list(self.auxiliary_views)
        if not all_views:
            return None
        best_v: Optional[View2D] = None
        best_score = -1e18
        for v in all_views:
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
        return best_v

    def find_view_type_for_point(self, x: float, y: float) -> str:
        """Assign an arbitrary 2D point (e.g. process callout leader tip) to its nearest separated view."""
        best_v = self._find_view_for_point(x, y)
        return best_v.view_type if best_v is not None else "front"

    def _tag_process_callouts_with_views(self) -> None:
        """Tag structured process_callouts on ctx with view_type and normalized view-relative coords."""
        if not self.views or not getattr(self.ctx, "process_callouts", None):
            return
        for item in self.ctx.process_callouts:
            if not isinstance(item, dict):
                continue
            tip = item.get("leader_tip")
            has_tip = isinstance(tip, (list, tuple)) and len(tip) >= 2
            if has_tip:
                px, py = float(tip[0]), float(tip[1])
            else:
                px, py = float(item.get("x", 0.0)), float(item.get("y", 0.0))
            v = self._find_view_for_point(px, py)
            if v is None:
                item["view_type"] = "front"
                continue
            item["view_type"] = v.view_type
            vx0, vy0, _vx1, _vy1 = v.bbox
            vw = max(v.width, 1e-4)
            vh = max(v.height, 1e-4)
            tx = float(item.get("x", px))
            ty = float(item.get("y", py))
            item["rel_pos"] = [round((tx - vx0) / vw, 3), round((ty - vy0) / vh, 3)]
            if has_tip:
                item["rel_tip"] = [round((float(tip[0]) - vx0) / vw, 3), round((float(tip[1]) - vy0) / vh, 3)]
            else:
                item["rel_tip"] = None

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
        all_views = list(self.views) + list(self.auxiliary_views)
        if not all_views:
            return None
        anchor_pts = self._get_dim_anchor_points(dim)
        if not anchor_pts:
            return None

        best_v: Optional[View2D] = None
        best_score = -1e18
        for v in all_views:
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
            "placement_side": obs.get("placement_side"),
            "clock_angle_deg": obs.get("clock_angle_deg"),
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
            "placement_side": None,
            "clock_angle_deg": None,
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
            # Compute placement_side ("TOP"|"BOTTOM"|"LEFT"|"RIGHT") and exact clock_angle_deg
            tm_pt: Optional[Point2D] = None
            pts_map = dim.points or {}
            if "text_midpoint" in pts_map and len(pts_map["text_midpoint"]) >= 2:
                tm_pt = (float(pts_map["text_midpoint"][0]), float(pts_map["text_midpoint"][1]))
            elif getattr(dim, "text_bbox", None) is not None:
                tb_d = dim.text_bbox
                assert tb_d is not None
                tm_pt = ((tb_d[0] + tb_d[2]) * 0.5, (tb_d[1] + tb_d[3]) * 0.5)
            elif anchors:
                tm_pt = (
                    sum(a[0] for a in anchors) / len(anchors),
                    sum(a[1] for a in anchors) / len(anchors),
                )

            if tm_pt is not None:
                tx, ty = tm_pt
                vx0, vy0, vx1, vy1 = view.bbox
                vcx, vcy = view.center
                if anchors:
                    ax = sum(a[0] for a in anchors) / len(anchors)
                    ay = sum(a[1] for a in anchors) / len(anchors)
                else:
                    ax, ay = vcx, vcy

                clock_deg = round(math.degrees(math.atan2(ty - vcy, tx - vcx)) % 360.0, 1)
                obs["clock_angle_deg"] = clock_deg

                is_linear_like = dim.dim_type in ("LINEAR", "ALIGNED", "ORDINATE")
                if is_linear_like and obs["is_horizontal"]:
                    if ty > vy1:
                        side = "TOP"
                    elif ty < vy0:
                        side = "BOTTOM"
                    else:
                        ref_y = vcy if abs(ty - vcy) > 1e-3 else ay
                        side = "TOP" if ty >= ref_y else "BOTTOM"
                elif is_linear_like and obs["is_vertical"]:
                    if tx > vx1:
                        side = "RIGHT"
                    elif tx < vx0:
                        side = "LEFT"
                    else:
                        ref_x = vcx if abs(tx - vcx) > 1e-3 else ax
                        side = "RIGHT" if tx >= ref_x else "LEFT"
                else:
                    # Radial / Diameter / Angular / Oblique / Chamfer: dominant quadrant side relative to view bbox
                    dx_n = (tx - vcx) / max(view.width * 0.5, 1e-4)
                    dy_n = (ty - vcy) / max(view.height * 0.5, 1e-4)
                    if abs(dx_n) >= abs(dy_n):
                        side = "RIGHT" if dx_n >= 0.0 else "LEFT"
                    else:
                        side = "TOP" if dy_n >= 0.0 else "BOTTOM"

                obs["placement_side"] = side
                dim.placement_side = side
                dim.clock_angle_deg = clock_deg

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
            if p1 and p2 and view.hatch_bboxes and view.is_section:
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
