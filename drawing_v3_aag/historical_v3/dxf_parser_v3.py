"""V3/V4 DXF Native Tolerance & Drawing Context Parser.

Key capabilities:
1. Preserves exact signs on AutoCAD DIMTP / DIMTM (fixes dual-negative & dual-positive bug,
   and fixes the `dimtm == 0.0` Python `or` fallback bug).
2. Extracts Title Block (TITLE, part_family, MATERIAL, material_process, drawn_by),
   General Tolerance Table (RANGE/TOLERANCE & ISO 2768), Notes, Section/Detail labels,
   and local drawing-area process callouts with LEADER/MULTILEADER geometry.
3. Detects both inline CPK markers like `(E)%%C<>` and spatial CPK hexagons (`<A>`) /
   FAI inspection circles (`(B)`) from modelspace polylines/circles and INSERT blocks,
   distinguishing them cleanly from reference dims `( <> )` and GD&T tolerance frames.
"""

from __future__ import annotations

import logging
import math
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import ezdxf

try:
    from drawing_v3_aag.engine.cjk_dxf_font_fix import decode_autocad_mif
except Exception:  # pragma: no cover
    def decode_autocad_mif(text: str) -> str:
        return text

logging.getLogger("ezdxf").setLevel(logging.ERROR)


# =============================================================================
# Data Models
# =============================================================================

@dataclass
class TextAnnotation2D:
    text_clean: str
    raw_text: str
    x: float
    y: float
    layer: str = ""
    height: float = 0.0
    width: float = 0.0
    rotation: float = 0.0


@dataclass
class DrawingContextV3:
    drawing_file: str
    dxf_path: str
    part_number: str = ""
    title_raw: str = ""
    drawing_domain: str = "UNKNOWN"   # CORE_MECHANICAL | STANDARD_HARDWARE | ASSEMBLY_MODULE | NON_MECHANICAL
    drawing_domain_reason: str = ""
    part_family: str = "GENERAL"
    part_family_confidence: float = 0.0
    part_family_evidence: List[str] = field(default_factory=list)
    material_raw: str = ""
    material_process: str = "UNKNOWN"
    drawn_by: str = ""
    has_cpk_notes: bool = False
    notes_excerpt: str = ""
    notes_items: List[Dict[str, Any]] = field(default_factory=list)
    section_labels: List[Dict[str, Any]] = field(default_factory=list)
    detail_labels: List[Dict[str, Any]] = field(default_factory=list)
    process_callouts: List[Dict[str, Any]] = field(default_factory=list)
    general_tolerance_table: List[Dict[str, Any]] = field(default_factory=list)
    title_block_bbox: Optional[Tuple[float, float, float, float]] = None
    revision_table_bbox: Optional[Tuple[float, float, float, float]] = None
    notes_bbox: Optional[Tuple[float, float, float, float]] = None
    general_tol_bbox: Optional[Tuple[float, float, float, float]] = None
    legend_table_bbox: Optional[Tuple[float, float, float, float]] = None
    coating_callouts: List[Dict[str, Any]] = field(default_factory=list)
    frame_layers: List[str] = field(default_factory=list)


@dataclass
class ParsedDimensionV3:
    entity_handle: str
    dim_type: str               # LINEAR, ALIGNED, DIAMETER, RADIUS, ANGULAR, ORDINATE
    dimension_category: str     # LINEAR, DIAMETER, RADIUS, CHAMFER, ANGULAR, THREAD
    nominal_value: float
    measured_value: float
    prefix: str                 # "Ø", "R", "C", "M", "SR", ""
    pattern_count: int
    raw_text: str
    clean_text: str
    layer: str
    is_reference: bool
    is_critical_cpk: bool
    cpk_marker: str
    tol_mode: str               # FIT, SYMMETRIC, ASYMMETRIC, LIMITS, NONE
    fit_class: Optional[str]
    upper_dev: Optional[float]
    lower_dev: Optional[float]
    tol_span: Optional[float]
    tol_source: str             # TEXT_FIT, TEXT_STACK, TEXT_SYM, TEXT_DUAL, DXF_DIMTOL, DXF_DIMLIM, NONE
    is_explicit_tol: bool
    points: Dict[str, List[float]]   # defpoint, defpoint2, defpoint3, defpoint4, text_mid
    dim_angle_deg: Optional[float]   # 0=horizontal, 90=vertical, etc.
    dim_span_2d: float               # exact 2D distance between extension origins
    cpk_symbol: str = ""             # e.g. "<A>" for CPK hexagon, "(B)" for FAI circle
    text_bbox: Optional[Tuple[float, float, float, float]] = None
    dim_text_height: float = 0.0
    placement_side: Optional[str] = None
    clock_angle_deg: Optional[float] = None
    dim_orientation: str = ""        # LINEAR-H, LINEAR-V, ALIGNED, ANGULAR, DIAMETER, RADIUS, ORDINATE
    decimal_places: int = 2


# =============================================================================
# Rules for Part Family & Material Classification
# =============================================================================

# 4-tier Drawing Domain Gate (prevents labels, foams, wires, screws, PCBs, stators, and final
# assembly envelopes from polluting single-part mechanical CAD tolerance recommendations).
_DOMAIN_NON_MECHANICAL_TOKENS: Tuple[str, ...] = (
    "導電泡棉", "导电泡棉", "泡棉", "棉貼片", "膠帶", "胶带", "背膠", "導熱膠",
    "導熱墊", "导热垫", "導熱墊片", "导热垫片", "散熱墊", "散热垫", "矽膠片", "硅胶片",
    "散熱膏", "散热膏", "導熱膏", "导热膏", "矽脂", "硅脂", "thermal pad", "thermal grease", "grease",
    "外箱條碼", "外箱条码", "標籤", "标签", "貼紙", "贴纸", "條碼", "条码",
    "薄膜", "麥拉", "麦拉", "mylar", "導線", "导线", "線材", "线材", "線束", "线束",
    "端子", "連接器", "connector", "wire", "harness",
    "pcb", "pcba", "fpc", "電路板", "电路板", "定子", "stator",
    "托盤", "托盘", "格盤", "格盘", "吸塑", "吸塑盤", "紙箱", "纸箱",
    "外箱", "內箱", "包裝", "包装", "包材", "說明書", "说明书",
    "磁石", "磁鐵", "磁铁", "磁環", "magnet",
    "label", "tape", "foam", "film", "tray", "packing", "carton", "box",
    "絕緣片", "绝缘片",
)

_DOMAIN_STANDARD_HARDWARE_TOKENS: Tuple[str, ...] = (
    "螺絲", "螺丝", "螺釘", "螺钉", "螺帽", "螺母", "螺栓", "screw", "bolt", "nut",
    "扣環", "扣环", "e環", "c環", "卡簧", "circlip", "e-ring", "c-ring",
    "彈簧", "弹簧", "spring", "墊片", "垫片", "華司", "华司", "軸受片",
    "washer", "gasket", "o-ring", "o環", "滾珠軸承", "滚珠轴承", "ball bearing",
    "鉚釘", "铆钉", "rivet", "銷釘", "销钉",
)

_DOMAIN_ASSEMBLY_MODULE_TOKENS: Tuple[str, ...] = (
    "風扇成品", "风扇成品", "成品", "半成品", "風扇組合", "風扇總成",
    "磁鐵組合", "貼件組合", "錫銲組合", "錫焊組合", "烤漆組合", "鉚合組合",
    "線圈", "繞線", "馬達組合", "散熱器", "散熱模組", "散热模组",
    "水冷模組", "熱管模組", "模組", "模组", "總成", "总成",
    "coil", "module", "fan assy", "thermal module", "assembly",
)

_TITLE_FAMILY_RULES: List[Tuple[str, Tuple[str, ...], float]] = [
    ("SHAFT", ("軸心", "轴心", "转轴", "轉軸", "主軸", "心軸", "shaft", "spindle"), 0.96),
    ("BUSHING", ("套筒", "壓環", "压环", "襯套", "軸套", "銅套", "bushing", "sleeve", "collar", "spacer"), 0.95),
    ("BEARING", ("動壓軸承", "动压轴承", "含油軸承", "燒結軸承", "液壓軸承", "流體軸承", "sintered bearing", "oilite", "fluid bearing", "hydro bearing", "fdb", "含油"), 0.95),
    ("BLADE_IMPELLER", ("葉輪", "叶轮", "葉片", "叶片", "扇葉", "扇叶", "風葉", "impeller", "blade", "rotor", "轉子", "hub"), 0.95),
    ("HEATPIPE", ("導熱管", "导热管", "熱導管", "热导管", "熱管", "热管", "燒結管", "烧结管", "heatpipe", "heat pipe", "heat_pipe"), 0.95),
    ("VAPOR_CHAMBER", ("均溫板", "均温板", "均熱板", "均热板", "vc板", "vapor chamber", "vapor_chamber"), 0.95),
    ("COLDPLATE", ("水冷板", "液冷板", "冷板", "銅塊", "铜块", "鋁塊", "铝块", "均熱塊", "導熱塊", "coldplate", "cold plate", "cold_plate", "liquid plate", "copper block", "heat spreader"), 0.94),
    ("FIN_STACK", ("鋁鰭片", "铝鳍片", "銅鰭片", "铜鳍片", "散熱鰭片", "散热鳍片", "鰭片", "鳍片", "散熱片", "散热片", "fin stack", "fin_stack", "heatsink", "heat sink", "fin"), 0.94),
    ("COVER", ("上蓋", "上盖", "下蓋", "蓋板", "底蓋", "頂蓋", "鐵蓋", "鋁蓋", "背蓋", "蓋子", "cover", "lid", "cap", "plate", "dish"), 0.93),
    ("CASING", ("外殼", "外壳", "底殼", "下殼", "上殼", "底座", "馬達外殼", "馬達殼", "鐵殼", "鋁殼", "風扇殼", "框體", "風扇框", "casing", "frame", "housing", "shell", "case", "base"), 0.93),
    ("LAMINATION", ("矽鋼片", "硅钢片", "鐵芯", "铁芯", "lamination"), 0.94),
    ("BRACKET", ("支架", "固定座", "扣具", "彈片", "背板", "固定架", "支撐架", "bracket", "clip", "holder", "retainer", "mount"), 0.90),
    ("ASSEMBLY", ("風扇成品", "成品", "組合", "組裝", "總成", "模組", "散熱器", "assy", "assembly", "module", "fan"), 0.82),
]

_MATERIAL_PROCESS_RULES: List[Tuple[str, Tuple[str, ...]]] = [
    ("SINTERED_BEARING", ("含油", "燒結", "sintered", "oilite", "粉末冶金")),
    ("BRASS_TURNED", ("c3604", "c3602", "c36000", "黃銅", "黄铜", "brass", "快削銅", "快削黃銅")),
    ("STEEL_TURNED", ("sus420", "sus303", "sus304", "sus416", "sum24", "s45c", "sk4", "不銹鋼", "不鏽鋼", "快削鋼", "碳鋼", "軸心鋼")),
    ("SHEET_METAL", ("secc", "spcc", "sgcc", "spce", "sus301", "鍍鋅鋼", "冷軋鋼", "馬口鐵", "沖壓", "衝壓", "sheet metal")),
    ("DIE_CAST_AL", ("adc12", "adc-12", "aldc", "壓鑄", "压铸", "die cast", "die-cast")),
    ("ALUMINUM_CNC", ("al5052", "al1050", "al1100", "al6061", "al6063", "a5052", "a6061", "鋁合金", "铝板", "鋁板", "aluminum", "aluminium")),
    ("COPPER_FORMED", ("c1100", "c1020", "紅銅", "紫銅", "純銅", "copper", "磷青銅", "c5191")),
    ("PLASTIC_INJECTION", ("pbt", "pa66", "pa6", "pom", "lcp", "pc+abs", "abs", "pps", "nylon", "gf30", "30%gf", "塑膠", "塑胶", "射出", "注塑")),
]

# Regex patterns
_RE_FIT = re.compile(r"(?<![A-Za-z0-9])([hpgjsknmfHPGJSKNMF](?:[5-9]|1[0-3]))(?![A-Za-z0-9])")
_RE_STACK = re.compile(r"\\S\s*([+-]?\d*\.?\d+)\s*\^\s*([+-]?\d*\.?\d+)\s*;?")
_RE_SYM = re.compile(r"(?:%%[pP]|±|\+/-)\s*(\d*\.?\d+)")
_RE_DUAL = re.compile(r"[\(\[]?\s*([+-]\d*\.?\d+)\s*/\s*([+-]?\d*\.?\d+)\s*[\)\]]?")
_RE_CPK_MARKER = re.compile(r"^\s*[\(\[<]\s*([A-Za-z]{1,2}\d?|\d{1,2})\s*[\)\]>]")
_RE_PATTERN_PREFIX = re.compile(r"(?:^|\s)(\d{1,2})\s*[-xX×*]\s*(?:%%[cC]|Φ|Ø|∅|R|M|C|\(|\d|<)")
_RE_PATTERN_SUFFIX = re.compile(r"[xX×*]\s*(\d{1,2})\s*$")
_RE_CHAMFER = re.compile(r"(?:^|\s)(?:C\s*(\d*\.?\d+)|(\d*\.?\d+)\s*[xX×*]\s*45)", re.IGNORECASE)
_RE_THREAD = re.compile(r"(?:^|\s)M(\d+(?:\.\d+)?)(?:\s*[xX×]\s*\d+(?:\.\d+)?)?(?![A-Za-z])")
_RE_SECTION = re.compile(
    r"(?:\b(?:SECTION|SEC\.)\s*([A-Z]\s*-\s*[A-Z]|[A-Z])\b|\b([A-Z]\s*-\s*[A-Z])\s*(?:SECTION|SEC\.)\b|(?:剖面|剖視)\s*([A-Z]\s*-\s*[A-Z]|[A-Z])?|([A-Z]\s*-\s*[A-Z])\s*(?:剖面|剖視))",
    re.IGNORECASE,
)
_RE_DETAIL = re.compile(r"(?:\bDETAIL\s*([A-Z0-9])?\b|(?:局部放大|放大圖)\s*([A-Z0-9])?)", re.IGNORECASE)
_RE_SHORT_SYM_TEXT = re.compile(r"^(?:[A-Za-z]{1,2}\d?|\d{1,2}[A-Za-z]?)$")
_RE_TOL_VALUE = re.compile(r"(?:%%[pP]|±|\+/-)\s*(\d+(?:\.\d+)?)")
_RE_RANGE_BELOW = re.compile(
    r"^(?:(?:<=?|≦|UNDER|UP\s*TO)\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:BELOW|OR\s*LESS|以下))$",
    re.IGNORECASE,
)
_RE_RANGE_ABOVE = re.compile(
    r"^(?:(?:>=?|≧|OVER|ABOVE)\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:ABOVE|OVER|UP|以上))$",
    re.IGNORECASE,
)
_RE_RANGE_SPAN = re.compile(
    r"^(\d+(?:\.\d+)?)\s*(?:~|～|\-|–|—|TO|至)\s*(\d+(?:\.\d+)?)(?:\s*mm)?$",
    re.IGNORECASE,
)


def _clean_mtext(text: str) -> str:
    if not text:
        return ""
    s = decode_autocad_mif(str(text))
    s = re.sub(r"\\p[^;]*;", " ", s)
    s = re.sub(r"\\[fFHCAWQT][^;]*;", "", s)
    s = s.replace("\\P", " ").replace("\\~", " ")
    s = re.sub(r"\\[LlOoKk]", "", s)
    s = re.sub(r"\\S([^;]+);", r" \1 ", s)
    s = s.replace("{", "").replace("}", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _clean_mtext_preserve_newlines(text: str) -> str:
    """Clean AutoCAD MTEXT formatting while preserving explicit \\P / newline line breaks."""
    if not text:
        return ""
    s = decode_autocad_mif(str(text))
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("\\P", "\n").replace("\\p", "\n")
    s = re.sub(r"\\[fFHCAWQT][^;]*;", "", s)
    s = s.replace("\\~", " ")
    s = re.sub(r"\\[LlOoKk]", "", s)
    s = re.sub(r"\\S([^;]+);", r" \1 ", s)
    s = s.replace("{", "").replace("}", "")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def _extract_material_from_raw(raw_text: str) -> str:
    """Extract clean material specification stopping strictly before subsequent numbered notes or clauses."""
    if not raw_text:
        return ""
    preserved = _clean_mtext_preserve_newlines(raw_text)
    if not preserved:
        return ""
    # Priority 1: explicit colon separator (e.g. "6.材料: C1020", "6.射出材質: PBT+30%GF(BK)(無鹵)")
    re_explicit = re.compile(
        r"(?:射出|壓鑄|沖壓|本體|主體|外殼|管材|鰭片)?(?:材料|材質|MATERIAL)\s*[:：]\s*(.+)",
        re.IGNORECASE,
    )
    # Priority 2: space-separated material token (excluding prose sentences like "材料必須符合UL")
    re_loose = re.compile(
        r"(?:射出|壓鑄|沖壓)?(?:材料|材質|MATERIAL)\s+(?!(?:必須|需|須|應|不可|證明|規範|要求|符合|為))([A-Za-z0-9\u4e00-\u9fff][^\n;。]{1,48})",
        re.IGNORECASE,
    )
    for rx in (re_explicit, re_loose):
        for ln in preserved.split("\n"):
            m = rx.search(ln)
            if not m:
                continue
            val = m.group(1).strip()
            # Stop strictly before any subsequent numbered note item (e.g. " 7.加註...", " 6.表面處理...")
            val = re.split(r"\s+\d{1,2}\s*[\.、\)）]", val, maxsplit=1)[0]
            # Stop strictly before trailing compliance / shipping clauses
            val = re.split(
                r"(?:[;；。]|[,，]\s*(?:並|并|且|需|須|附|符合|要求|不可|應|使用|請|依))",
                val,
                maxsplit=1,
            )[0]
            # Remove trailing dangling separators (including dangling '/')
            val = val.strip().rstrip(" /\\,;:.，；：、-")
            if len(val) < 2:
                continue
            if re.fullmatch(r"(?:NONE|N/A|NA|MATERIAL|材料|材質|TBD|待定)", val, re.IGNORECASE):
                continue
            return val[:64].strip().rstrip(" /\\,;:.，；：、-")
    return ""


def _parse_rendered_numeric(
    raw_or_block_text: str,
    *,
    category: str = "LINEAR",
    is_critical_cpk: bool = False,
) -> Tuple[Optional[float], Optional[int]]:
    """Extract displayed nominal float and decimal-place count from rendered DXF dimension text."""
    if not raw_or_block_text or not raw_or_block_text.strip():
        return None, None
    # Strip stacked/symmetric/dual tolerance suffixes BEFORE reading the base nominal number
    s = re.sub(r"\{\s*\\H[^;]*;\s*\\S[^;]*;?\s*\}", " ", raw_or_block_text)
    s = _RE_STACK.sub(" ", s)
    s = re.sub(r"\{\s*\\H[^;]*;\s*(?:%%[pP]|±|\+/-)[^}]*\}", " ", s)
    s = _RE_SYM.sub(" ", s)
    s = _RE_DUAL.sub(" ", s)
    s = _clean_mtext(s)
    if not s:
        return None, None
    if is_critical_cpk:
        s = _RE_CPK_MARKER.sub("", s).strip()
    # Unwrap reference parentheses around the numeric expression (e.g. "(108.37)", "6*(60°)")
    # First strip leading pattern count prefix like "3-%%C5.50", "2-1.20", "8-1.20", "4*%%c8.20", "6*(60°)"
    s = re.sub(
        r"^\s*\d{1,2}\s*[-xX×*]\s*(?=(?:%%[cC]|Φ|Ø|∅|S?R|M|C|\(|\d))",
        "",
        s,
    )
    # Strip leading label/prefix tokens (e.g. "T=", "Pitch=", "%%C", "Ø", "SR", "R", "M", "C")
    s = re.sub(r"^\s*(?:[A-Za-z_]{1,8}\s*=\s*)", "", s)
    s = s.strip("()[] ")
    if category == "CHAMFER":
        mc = _RE_CHAMFER.search(s)
        if mc:
            num_s = mc.group(1) or mc.group(2)
            if num_s:
                dec = len(num_s.split(".")[1]) if "." in num_s else 0
                return float(num_s), dec
    if category == "THREAD":
        mt = _RE_THREAD.search(s)
        if mt:
            num_s = mt.group(1)
            dec = len(num_s.split(".")[1]) if "." in num_s else 0
            return float(num_s), dec
    # Strip symbol prefixes right before the numeric literal
    s = re.sub(r"^(?:%%[cC]|Φ|Ø|∅|S?R|C|M)\s*", "", s)
    s = s.strip("()[] ")
    # Support both period '.' and ISO European decimal comma ',' (e.g. ezdxf ISO-25 '21,4')
    m_num = re.search(r"(\d+(?:[.,](\d+))?)", s)
    if not m_num:
        return None, None
    try:
        val = float(m_num.group(1).replace(",", "."))
        dec = len(m_num.group(2)) if m_num.group(2) is not None else 0
        if val > 0.0 and math.isfinite(val):
            return val, dec
    except Exception:
        pass
    return None, None


def _bbox_contains_pt(bbox: Optional[Tuple[float, float, float, float]], x: float, y: float, pad: float = 0.0) -> bool:
    if bbox is None:
        return False
    return (bbox[0] - pad) <= x <= (bbox[2] + pad) and (bbox[1] - pad) <= y <= (bbox[3] + pad)


def _point_to_bbox_dist(px: float, py: float, bbox: Tuple[float, float, float, float]) -> float:
    dx = max(bbox[0] - px, 0.0, px - bbox[2])
    dy = max(bbox[1] - py, 0.0, py - bbox[3])
    return math.hypot(dx, dy)


def _norm_zero(v: float) -> float:
    return 0.0 if abs(v) < 1e-6 else round(float(v), 5)


def _pt_xy(pt: Any) -> Optional[Tuple[float, float]]:
    if pt is None:
        return None
    try:
        return (float(pt.x), float(pt.y))
    except AttributeError:
        try:
            return (float(pt[0]), float(pt[1]))
        except Exception:
            return None


# =============================================================================
# Main Parser Class
# =============================================================================

class DxfParserV3:
    """Parse DXF context (Title Block/Notes/Tolerance Table/Sections/Callouts) and all Dimensions cleanly."""

    def parse_file(
        self,
        dxf_path: str,
        step_path: str = "",
    ) -> Tuple[Any, DrawingContextV3, List[ParsedDimensionV3]]:
        doc = ezdxf.readfile(dxf_path)
        msp = doc.modelspace()
        texts = self._collect_texts(doc, msp)
        ctx = self._extract_drawing_context(dxf_path, step_path, texts, msp=msp)
        dims = self._extract_dimensions(msp, doc)
        self._associate_cpk_fai_symbols(doc, msp, ctx, texts, dims)
        callout_dims = self._extract_text_callouts(msp, ctx, texts, dims)
        if callout_dims:
            dims.extend(callout_dims)
        try:
            from drawing_v3_aag.historical_v3.bom_store import extract_dxf_notes_items

            ctx.notes_items = extract_dxf_notes_items(doc=doc)
        except Exception:
            ctx.notes_items = []
        return doc, ctx, dims

    # ------------------------------------------------------------------
    # Text & Title Block Context Extraction
    # ------------------------------------------------------------------

    def _collect_texts(self, doc, msp) -> List[TextAnnotation2D]:
        out: List[TextAnnotation2D] = []
        for e in msp:
            t = e.dxftype()
            if t == "TEXT":
                raw = str(getattr(e.dxf, "text", "") or "")
                pt = _pt_xy(getattr(e.dxf, "insert", None))
                cleaned = _clean_mtext(raw)
                if pt and cleaned:
                    out.append(
                        TextAnnotation2D(
                            text_clean=cleaned,
                            raw_text=raw,
                            x=pt[0],
                            y=pt[1],
                            layer=str(getattr(e.dxf, "layer", "") or ""),
                            height=float(getattr(e.dxf, "height", 0.0) or 0.0),
                            rotation=float(getattr(e.dxf, "rotation", 0.0) or 0.0),
                        )
                    )
            elif t == "MTEXT":
                raw = str(e.text if hasattr(e, "text") else getattr(e.dxf, "text", "") or "")
                pt = _pt_xy(getattr(e.dxf, "insert", None))
                cleaned = _clean_mtext(raw)
                if pt and cleaned:
                    out.append(
                        TextAnnotation2D(
                            text_clean=cleaned,
                            raw_text=raw,
                            x=pt[0],
                            y=pt[1],
                            layer=str(getattr(e.dxf, "layer", "") or ""),
                            height=float(getattr(e.dxf, "char_height", 0.0) or 0.0),
                            width=float(getattr(e.dxf, "width", 0.0) or 0.0),
                            rotation=float(getattr(e.dxf, "rotation", 0.0) or 0.0),
                        )
                    )
            elif t == "INSERT":
                # Collect ATTRIB entities attached to title-block inserts
                try:
                    for attrib in getattr(e, "attribs", []) or []:
                        raw = str(getattr(attrib.dxf, "text", "") or "")
                        pt = _pt_xy(getattr(attrib.dxf, "insert", None))
                        cleaned = _clean_mtext(raw)
                        if pt and cleaned:
                            out.append(
                                TextAnnotation2D(
                                    text_clean=cleaned,
                                    raw_text=raw,
                                    x=pt[0],
                                    y=pt[1],
                                    layer=str(getattr(attrib.dxf, "layer", "") or ""),
                                    height=float(getattr(attrib.dxf, "height", 0.0) or 0.0),
                                )
                            )
                except Exception:
                    pass
                # Also inspect title-block / table INSERT blocks (large blocks with >= 6 text entities)
                try:
                    bname = str(getattr(e.dxf, "name", "") or "")
                    if bname and not bname.startswith("*") and doc is not None and bname in doc.blocks:
                        blk = doc.blocks[bname]
                        blk_texts = [be for be in blk if be.dxftype() in ("TEXT", "MTEXT")]
                        if len(blk_texts) >= 6:
                            ins_pt = _pt_xy(getattr(e.dxf, "insert", None)) or (0.0, 0.0)
                            sx = float(getattr(e.dxf, "xscale", 1.0) or 1.0)
                            sy = float(getattr(e.dxf, "yscale", 1.0) or 1.0)
                            rot = math.radians(float(getattr(e.dxf, "rotation", 0.0) or 0.0))
                            cr, sr = math.cos(rot), math.sin(rot)
                            ins_layer = str(getattr(e.dxf, "layer", "") or "")
                            for be in blk_texts:
                                bt = be.dxftype()
                                raw = str(be.text if bt == "MTEXT" else getattr(be.dxf, "text", "") or "")
                                cleaned = _clean_mtext(raw)
                                bpt = _pt_xy(getattr(be.dxf, "insert", None))
                                if not cleaned or bpt is None:
                                    continue
                                lx, ly = bpt[0] * sx, bpt[1] * sy
                                wx = ins_pt[0] + lx * cr - ly * sr
                                wy = ins_pt[1] + lx * sr + ly * cr
                                bh = float(
                                    getattr(be.dxf, "char_height" if bt == "MTEXT" else "height", 0.0) or 0.0
                                ) * abs(sy)
                                out.append(
                                    TextAnnotation2D(
                                        text_clean=cleaned,
                                        raw_text=raw,
                                        x=wx,
                                        y=wy,
                                        layer=str(getattr(be.dxf, "layer", "") or ins_layer),
                                        height=bh,
                                    )
                                )
                except Exception:
                    pass
        return out

    def _extract_drawing_context(
        self,
        dxf_path: str,
        step_path: str,
        texts: List[TextAnnotation2D],
        msp=None,
    ) -> DrawingContextV3:
        bn = os.path.basename(dxf_path)
        stem = os.path.splitext(bn)[0]
        ctx = DrawingContextV3(
            drawing_file=bn,
            dxf_path=dxf_path,
            part_number=stem,
        )

        if not texts:
            self._classify_family_from_filename(ctx, step_path)
            return ctx

        xs = [t.x for t in texts]
        ys = [t.y for t in texts]
        span_x = max(1.0, max(xs) - min(xs))
        span_y = max(1.0, max(ys) - min(ys))

        # 1. Locate TITLE: anchor in title block
        title_anchors = [
            t for t in texts
            if re.match(r"^(?:TITLE|品名|名稱|名\s*稱)\s*[:：]?$", t.text_clean.strip(), re.IGNORECASE)
        ]
        title_candidates: List[Tuple[float, str]] = []
        drawn_by_candidates: List[Tuple[float, str]] = []
        if title_anchors:
            # Prefer bottom-right TITLE anchor
            anchor = max(title_anchors, key=lambda t: (t.x - t.y))
            ctx.title_block_bbox = (
                anchor.x - span_x * 0.28,
                min(ys) - span_y * 0.02,
                max(xs) + span_x * 0.02,
                anchor.y + span_y * 0.14,
            )
            for t in texts:
                if t is anchor:
                    continue
                dx = t.x - anchor.x
                dy = t.y - anchor.y
                txt = t.text_clean.strip()
                if not txt or len(txt) > 60:
                    continue
                if re.match(
                    r"^(?:SCALE|DATE|REV|SHEET|DWG|NO\.?|MATERIAL|APPROVAL|DRAWN|CHECK|UNIT\.?|MM|INCH|SIZE|PAGE|A[0-4]|1:\d|\d+:\d|NONE|FORCECON|TECH\.?\s*CO\.?,?\s*LTD\.?|CO\.?,?\s*LTD\.?)$",
                    txt,
                    re.IGNORECASE,
                ) or "CO., LTD" in txt.upper() or "FORCECON" in txt.upper():
                    continue
                if txt.upper() in {stem.upper(), stem.split("-")[0].upper()}:
                    continue
                # Forcecon title block layout:
                # - Strictly RIGHT of TITLE: (dx > 0) = actual Part Title (e.g. 上蓋 / 套筒 / 葉片組合 / 軸心)
                # - Slightly LEFT of TITLE: (dx < 0) = Drawn-By engineer name (e.g. 王于珍 / 陳謦沂)
                if dx > 0.0 and dx <= span_x * 0.25 and -span_y * 0.08 <= dy <= span_y * 0.03:
                    # Prefer Chinese/engineering part names over pure numbers or single symbols
                    if re.match(r"^[\d.\s:/-]+$", txt):
                        continue
                    dist = math.hypot(dx * 0.6, dy * 2.0)
                    title_candidates.append((dist, txt))
                elif -span_x * 0.12 <= dx < 0.0 and -span_y * 0.08 <= dy <= span_y * 0.02:
                    if 2 <= len(txt) <= 12 and any(ord(ch) > 127 for ch in txt):
                        drawn_by_candidates.append((math.hypot(dx, dy), txt))
            if title_candidates:
                title_candidates.sort(key=lambda item: item[0])
                ctx.title_raw = title_candidates[0][1]
            if drawn_by_candidates:
                drawn_by_candidates.sort(key=lambda item: item[0])
                ctx.drawn_by = drawn_by_candidates[0][1]

        # 2. Scan Notes, Material, CPK, Section/Detail labels, Drawn-By
        notes_chunks: List[str] = []
        all_corpus_text: List[str] = [ctx.title_raw]

        for t in texts:
            s = t.text_clean
            su = s.upper()
            all_corpus_text.append(s)

            if any(k in su for k in ("NOTES", "NOTE:", "備註", "备注", "材料", "MATERIAL", "表面處理", "熱處理", "CPK", "FAI")):
                if "PROPRIETARY" not in su and "APPROVAL" not in su:
                    notes_chunks.append(s)
            if "CPK" in su or "關鍵尺寸" in s or "主要尺寸" in s or "FAI" in su:
                ctx.has_cpk_notes = True

            # Extract explicit material snippet strictly bounded to its own note line / clause
            if not ctx.material_raw:
                mat_cand = _extract_material_from_raw(t.raw_text or s)
                if mat_cand:
                    ctx.material_raw = mat_cand

            # Section / Detail labels with coordinates
            m_sec = _RE_SECTION.search(s)
            if m_sec and len(s) < 35:
                ctx.section_labels.append({"label": m_sec.group(0).strip(), "x": t.x, "y": t.y})
            m_det = _RE_DETAIL.search(s)
            if m_det and len(s) < 35:
                ctx.detail_labels.append({"label": m_det.group(0).strip(), "x": t.x, "y": t.y})

        ctx.notes_excerpt = " | ".join(notes_chunks[:8])[:4000]

        # 3. Classify material_process from material_raw -> notes -> full text
        search_mat_texts = [ctx.material_raw, ctx.notes_excerpt, " ".join(all_corpus_text)]
        for blob in search_mat_texts:
            if not blob:
                continue
            low = blob.lower()
            found_proc = None
            for proc_name, tokens in _MATERIAL_PROCESS_RULES:
                if any(tok in low for tok in tokens):
                    found_proc = proc_name
                    if not ctx.material_raw:
                        for tok in tokens:
                            if tok in low:
                                ctx.material_raw = tok.upper()
                                break
                    break
            if found_proc:
                ctx.material_process = found_proc
                break

        # 4. Classify part_family with priority: Title Block -> STEP filename -> Notes/Text -> DXF prefix
        self._classify_part_family(ctx, step_path, all_corpus_text)
        # 5. Classify 4-tier drawing_domain gate (CORE_MECHANICAL vs HARDWARE / ASSEMBLY / NON_MECHANICAL)
        self._classify_drawing_domain(ctx)
        # 6. Detect sheet border/frame layers (including mojibake layer names), revision, notes,
        #    CPK/FAI legend tables, and parse structured General Tolerance Table (GAP-10).
        self._detect_frame_layers_and_tables(msp, texts, ctx)
        ctx.general_tolerance_table = self._parse_general_tolerance_table(texts, ctx)
        # 7. Collect view-area coating/paint text annotations for hatch disambiguation
        ctx.coating_callouts = self._collect_coating_callouts(texts, ctx)
        return ctx

    @staticmethod
    def _collect_coating_callouts(
        texts: List[TextAnnotation2D],
        ctx: DrawingContextV3,
    ) -> List[Dict[str, Any]]:
        """Collect view-area paint/coating/grease/test-die/cosmetic-zone callouts
        (excluding Notes/Title/Rev/Legend tables) for hatch disambiguation.
        """
        re_coat = re.compile(
            r"(?:烤漆|噴塗|喷涂|不烤漆|遮噴|遮喷|塗裝|涂装|溢漆|PAINT|COAT"
            r"|GREASE|散熱膏|散热膏|導熱膏|导热膏|矽脂|硅脂|導熱墊|导热垫|導熱膠片|导热胶片|THERMAL\s*PAD|THERMAL\s*GREASE"
            r"|測試\s*DIE|测试\s*DIE|TEST\s*DIE|\bDIE\b|HEATER|加熱塊|加热块|加熱區|加热区|散熱區|散热区|加熱瓦數|加热瓦数"
            r"|HEATING\s*AREA|HEAT\s*DISSIP(?:ATION)?|COOLING\s*(?:AREA|ZONE)|熱源|热源|接觸面|接触面"
            r"|不銲接|不焊接|不焊|條碼|条码|BARCODE|貼紙|贴纸|標籤|标签|泡棉|麥拉|麦拉|MYLAR|膠帶|胶带|背膠)",
            re.IGNORECASE,
        )
        frame_layers = set(ctx.frame_layers or [])
        out: List[Dict[str, Any]] = []
        for t in texts:
            if t.layer in frame_layers:
                continue
            if (
                _bbox_contains_pt(ctx.title_block_bbox, t.x, t.y, pad=0.5)
                or _bbox_contains_pt(ctx.revision_table_bbox, t.x, t.y, pad=0.5)
                or _bbox_contains_pt(ctx.notes_bbox, t.x, t.y, pad=1.0)
                or _bbox_contains_pt(ctx.general_tol_bbox, t.x, t.y, pad=0.5)
                or _bbox_contains_pt(ctx.legend_table_bbox, t.x, t.y, pad=0.5)
            ):
                continue
            s = t.text_clean.strip()
            if not s or len(s) > 80 or re.match(r"^\d{1,2}\s*[\.、\)]", s):
                continue
            if re_coat.search(s):
                out.append({"text": s, "x": round(t.x, 3), "y": round(t.y, 3), "layer": t.layer})
        return out

    @staticmethod
    def _detect_frame_layers_and_tables(
        msp,
        texts: List[TextAnnotation2D],
        ctx: DrawingContextV3,
    ) -> None:
        if not texts:
            return
        xs = [t.x for t in texts]
        ys = [t.y for t in texts]
        xmin, xmax = min(xs), max(xs)
        ymin, ymax = min(ys), max(ys)
        span_x = max(1.0, xmax - xmin)
        span_y = max(1.0, ymax - ymin)

        # Dynamically detect frame/border layers by counting boilerplate title-block/table headers per layer
        # (handles non-UTF8 / mojibake layer names cleanly without hardcoding specific strings).
        frame_header_hits: Dict[str, int] = defaultdict(int)
        header_tokens = {
            "REVISIONS", "REV.", "DESCRIPTION", "APPROVAL", "CHECKED", "DESIGN",
            "TITLE:", "TITLE", "SCALE:", "SCALE", "UNIT.", "UNIT", "PART NO.",
            "RANGE", "TOLERANCE", "30 BELOW", "201 ABOVE", "DATE",
        }
        default_layers_low = {"", "0", "default", "預設", "默认"}
        for t in texts:
            tu = t.text_clean.strip().upper()
            if tu in header_tokens or tu.startswith("SHEET "):
                if t.layer and t.layer.lower() not in default_layers_low:
                    frame_header_hits[t.layer] += 1

        detected_layers = [lay for lay, cnt in frame_header_hits.items() if cnt >= 3]

        # Also inspect long sheet-border lines if msp is available
        if msp is not None:
            long_line_hits: Dict[str, int] = defaultdict(int)
            for e in msp:
                if e.dxftype() != "LINE":
                    continue
                lay = str(getattr(e.dxf, "layer", "") or "")
                if not lay or lay.lower() in default_layers_low:
                    continue
                try:
                    s, en = e.dxf.start, e.dxf.end
                    dx = abs(float(en.x) - float(s.x))
                    dy = abs(float(en.y) - float(s.y))
                    if (dx > span_x * 0.55 and dy < span_y * 0.03) or (
                        dy > span_y * 0.55 and dx < span_x * 0.03
                    ):
                        long_line_hits[lay] += 1
                except Exception:
                    continue
            for lay, cnt in long_line_hits.items():
                if cnt >= 2 and lay not in detected_layers:
                    detected_layers.append(lay)

        ctx.frame_layers = detected_layers

        # Detect top-right REVISIONS table bbox tightly from actual revision-table text rows
        rev_anchors = [
            t for t in texts
            if re.match(r"^(?:REVISIONS?|REV\.?\s*HISTORY|ECN\s*NO\.?)$", t.text_clean.strip(), re.IGNORECASE)
        ]
        if rev_anchors:
            ra = max(rev_anchors, key=lambda t: t.y)
            # Gather all header/row texts belonging to the revisions table (on frame/signature layer or near ra.y)
            rev_band_y_min = ra.y - span_y * 0.14
            rev_band_x_min = ra.x - span_x * 0.22
            rev_txts = [
                t for t in texts
                if t.x >= rev_band_x_min and t.y >= rev_band_y_min and t.y <= ra.y + span_y * 0.04
                and (
                    t.layer in detected_layers
                    or any(tok in t.layer.lower() for tok in ("圖框", "图框", "簽名", "签名", "sign", "rev", "ecn"))
                    or re.match(
                        r"^(?:REVISIONS?|REV\.?|DESCRIPTION|DESIGN|DATE|CHECKED|APPROVAL|R\d{2}|Initial\s*Release)",
                        t.text_clean.strip(),
                        re.IGNORECASE,
                    )
                )
            ]
            if rev_txts:
                pad_r = max(ra.height, span_y * 0.008, 2.0)
                ctx.revision_table_bbox = (
                    min(t.x for t in rev_txts) - pad_r * 2.0,
                    min(t.y for t in rev_txts) - pad_r * 1.5,
                    xmax + span_x * 0.02,
                    ymax + span_y * 0.02,
                )
            else:
                ctx.revision_table_bbox = (
                    ra.x - span_x * 0.16,
                    ra.y - span_y * 0.08,
                    xmax + span_x * 0.02,
                    ymax + span_y * 0.02,
                )

        # Detect main NOTES block bbox (top-left or left/bottom-left numbered notes paragraph)
        notes_anchors = [
            t for t in texts
            if re.match(r"^(?:NOTES?|備註|备注|注意(?:事項)?)\s*[:：]?", t.text_clean.strip(), re.IGNORECASE)
            and (len(t.text_clean) >= 18 or "NOTES" in t.text_clean.upper() or "備註" in t.text_clean or "备注" in t.text_clean)
        ]
        if notes_anchors:
            na = max(notes_anchors, key=lambda t: (len(t.text_clean), t.y))
            raw_wo_pfmt = re.sub(r"\\p[^;]*;", "", na.raw_text)
            raw_lines = max(2, raw_wo_pfmt.count("\\P") + raw_wo_pfmt.count("\n") + 1)
            char_h = max(na.height, span_y * 0.009, 1.5)
            est_h = min(span_y * 0.35, max(char_h * raw_lines * 1.65, span_y * 0.06))
            est_w = min(span_x * 0.32, max(na.width, span_x * 0.22))
            ctx.notes_bbox = (
                na.x - char_h * 1.5,
                na.y - est_h,
                na.x + est_w,
                na.y + char_h * 2.0,
            )

        # Detect CPK / FAI / Inspection Legend summary tables (tight grid of keywords near title block / margin)
        re_legend_seed = re.compile(
            r"^(?:量測點|量测点|FAI\s*量測|FAI\s*量测|主要尺寸|次要尺寸|重點尺寸|重点尺寸|"
            r"關鍵尺寸|关键尺寸|檢驗項目|检验项目|檢查項目|检查项目|管制項目|管制项目|CPK|FAI|SPC)$",
            re.IGNORECASE,
        )
        re_legend_cell = re.compile(
            r"^(?:[A-Za-z]{1,2}\d?|\d{1,2}|V|v|✓|✔|○|◎|●|△|◇|◆|★|※|-|/|NA|N/A|"
            r"量測點|量测点|FAI\s*量測|FAI\s*量测|主要尺寸|次要尺寸|重點尺寸|重点尺寸|"
            r"關鍵尺寸|关键尺寸|檢驗項目|检验项目|檢查項目|检查项目|CPK|FAI|SPC)$",
            re.IGNORECASE,
        )
        legend_seeds = [
            t for t in texts
            if len(t.text_clean.strip()) <= 16 and re_legend_seed.match(t.text_clean.strip())
            and not _bbox_contains_pt(ctx.notes_bbox, t.x, t.y, pad=1.0)
            and not _bbox_contains_pt(ctx.revision_table_bbox, t.x, t.y, pad=1.0)
        ]
        if len(legend_seeds) >= 2:
            # Cluster legend header keywords spatially into candidate header rows/groups
            used_ls: set[int] = set()
            clusters: List[List[TextAnnotation2D]] = []
            for i, seed in enumerate(legend_seeds):
                if i in used_ls:
                    continue
                cluster = [seed]
                used_ls.add(i)
                changed_c = True
                while changed_c:
                    changed_c = False
                    for j, cand in enumerate(legend_seeds):
                        if j in used_ls:
                            continue
                        if any(
                            abs(cand.x - m.x) <= span_x * 0.28 and abs(cand.y - m.y) <= span_y * 0.12
                            for m in cluster
                        ):
                            cluster.append(cand)
                            used_ls.add(j)
                            changed_c = True
                uniq_kw = {c.text_clean.strip().upper() for c in cluster}
                if len(uniq_kw) >= 2:
                    clusters.append(cluster)

            if clusters:
                # Prefer the cluster with most distinct legend keywords, biased toward lower-right / title block
                def _legend_score(cl: List[TextAnnotation2D]) -> Tuple[int, int, float]:
                    uniq_n = len({c.text_clean.strip().upper() for c in cl})
                    cx_avg = sum(c.x for c in cl) / len(cl)
                    cy_avg = sum(c.y for c in cl) / len(cl)
                    near_tb = 0
                    if ctx.title_block_bbox is not None:
                        if (
                            cx_avg >= ctx.title_block_bbox[0] - span_x * 0.15
                            and cy_avg <= ctx.title_block_bbox[3] + span_y * 0.35
                        ):
                            near_tb = 1
                    elif cx_avg >= xmin + span_x * 0.50 and cy_avg <= ymin + span_y * 0.55:
                        near_tb = 1
                    return (uniq_n, near_tb, cx_avg - cy_avg)

                best_cl = max(clusters, key=_legend_score)
                uniq_best = len({c.text_clean.strip().upper() for c in best_cl})
                cx_avg = sum(c.x for c in best_cl) / len(best_cl)
                cy_avg = sum(c.y for c in best_cl) / len(best_cl)
                in_margin_or_strong = (
                    uniq_best >= 3
                    or (
                        ctx.title_block_bbox is not None
                        and cx_avg >= ctx.title_block_bbox[0] - span_x * 0.15
                        and cy_avg <= ctx.title_block_bbox[3] + span_y * 0.35
                    )
                    or (cx_avg >= xmin + span_x * 0.55 and cy_avg <= ymin + span_y * 0.45)
                )
                if in_margin_or_strong:
                    ch_vals = sorted(max(c.height, 0.2) for c in best_cl)
                    ch = max(ch_vals[len(ch_vals) // 2], span_y * 0.008)
                    hx0 = min(c.x for c in best_cl)
                    hx1 = max(c.x for c in best_cl)
                    hy0 = min(c.y for c in best_cl)
                    hy1 = max(c.y for c in best_cl)
                    hw_est = max(hx1 - hx0, ch * 8.0)
                    tx0 = hx0 - max(ch * 3.0, hw_est * 0.12)
                    tx1 = min(xmax + span_x * 0.02, hx1 + max(ch * 6.5, hw_est * 0.28))
                    ty_top = hy1 + max(ch * 3.2, span_y * 0.015)

                    # Gather tabular body cells directly beneath (or beside) the legend header
                    body_y_floor = hy0 - span_y * 0.26
                    if ctx.title_block_bbox is not None and hy0 >= ctx.title_block_bbox[3] - ch * 2.0:
                        body_y_floor = max(body_y_floor, ctx.title_block_bbox[1])
                    body_cells = [
                        t for t in texts
                        if tx0 <= t.x <= tx1
                        and body_y_floor <= t.y <= ty_top
                        and re_legend_cell.match(t.text_clean.strip())
                        and not _bbox_contains_pt(ctx.notes_bbox, t.x, t.y, pad=0.5)
                    ]
                    ty_bot = min([hy0 - ch * 2.5] + [t.y - ch * 2.5 for t in body_cells])
                    if ctx.title_block_bbox is not None:
                        if (
                            tx0 >= ctx.title_block_bbox[0] - span_x * 0.08
                            and 0.0 <= (ty_bot - ctx.title_block_bbox[3]) <= span_y * 0.06
                        ):
                            ty_bot = min(ty_bot, ctx.title_block_bbox[3] - ch * 1.5)

                    # Snap tightly to any grid lines forming the legend box border in modelspace
                    if msp is not None:
                        max_tbl_w = max((tx1 - tx0) * 1.40, span_x * 0.06)
                        max_tbl_h = max((ty_top - ty_bot) * 1.40, span_y * 0.06)
                        pad_snap = max(ch * 2.0, span_y * 0.012)
                        for e in msp:
                            if e.dxftype() != "LINE":
                                continue
                            try:
                                sx_, sy_ = float(e.dxf.start.x), float(e.dxf.start.y)
                                ex_, ey_ = float(e.dxf.end.x), float(e.dxf.end.y)
                            except Exception:
                                continue
                            lx0, lx1 = min(sx_, ex_), max(sx_, ex_)
                            ly0, ly1 = min(sy_, ey_), max(sy_, ey_)
                            if (lx1 - lx0) > max_tbl_w or (ly1 - ly0) > max_tbl_h:
                                continue
                            if (
                                lx1 >= tx0 - pad_snap
                                and lx0 <= tx1 + pad_snap
                                and ly1 >= ty_bot - pad_snap
                                and ly0 <= ty_top + pad_snap
                            ):
                                tx0 = min(tx0, lx0 - ch * 0.5)
                                tx1 = max(tx1, lx1 + ch * 0.5)
                                ty_bot = min(ty_bot, ly0 - ch * 0.5)
                                ty_top = max(ty_top, ly1 + ch * 0.5)

                    ctx.legend_table_bbox = (tx0, ty_bot, tx1, ty_top)

    @staticmethod
    def _parse_range_bounds(label: str) -> Optional[Tuple[float, float, str]]:
        """Parse a tolerance range label into (low_mm, high_mm, normalized_label)."""
        s = re.sub(r"\s+", " ", str(label or "").strip())
        if not s or len(s) > 32:
            return None
        m_b = _RE_RANGE_BELOW.match(s)
        if m_b:
            hi = float(m_b.group(1) or m_b.group(2))
            if 0.0 < hi <= 5000.0:
                return (0.0, hi, s)
        m_s = _RE_RANGE_SPAN.match(s)
        if m_s:
            lo, hi = float(m_s.group(1)), float(m_s.group(2))
            if 0.0 <= lo < hi <= 10000.0:
                return (lo, hi, s)
        m_a = _RE_RANGE_ABOVE.match(s)
        if m_a:
            lo = float(m_a.group(1) or m_a.group(2))
            if 0.0 < lo <= 10000.0:
                return (lo, 1e9, s)
        return None

    def _parse_general_tolerance_table(
        self,
        texts: List[TextAnnotation2D],
        ctx: DrawingContextV3,
    ) -> List[Dict[str, Any]]:
        """Extract structured general tolerance table rows:
        [{"range_label": str, "tol_label": str, "tol_mm": float}, ...] sorted ascending.
        Supports both two-column (`RANGE | TOLERANCE`, `30 BELOW / 31~50 / ...`) and
        two-row / inline ISO 2768 (`0~6 / 6~30 / 30~120 / ...`, `未註公差`) tables.
        """
        if not texts:
            return []

        xs = [t.x for t in texts]
        ys = [t.y for t in texts]
        span_x = max(1.0, max(xs) - min(xs))
        span_y = max(1.0, max(ys) - min(ys))

        # Locate table header anchor(s) if present
        range_hdrs = [
            t for t in texts
            if re.match(r"^(?:RANGE(?:\s*\(mm\))?|尺寸範圍|長度範圍|基本尺寸)$", t.text_clean.strip(), re.IGNORECASE)
        ]
        tol_hdrs = [
            t for t in texts
            if re.match(r"^(?:TOLERANCE|TOL\.?|公差|未註公差|未注公差|一般公差)$", t.text_clean.strip(), re.IGNORECASE)
        ]

        # Collect candidate range cells and pure tolerance-value cells
        range_cells: List[Tuple[TextAnnotation2D, float, float, str]] = []
        tol_cells: List[Tuple[TextAnnotation2D, float, str]] = []

        for t in texts:
            s = t.text_clean.strip()
            rb = self._parse_range_bounds(s)
            if rb is not None:
                range_cells.append((t, rb[0], rb[1], rb[2]))
                continue
            # Standalone ±value cell (short cell, not a full dimension like "17.70±0.05")
            if len(s) <= 16:
                m_tv = _RE_TOL_VALUE.fullmatch(s)
                if m_tv:
                    val = float(m_tv.group(1))
                    if 0.001 <= val <= 5.0:
                        tol_cells.append((t, val, f"±{val:g}"))

        # Filter to the cluster near RANGE / TOLERANCE headers when available
        if range_hdrs and range_cells:
            rh = range_hdrs[0]
            # Prefer a RANGE header that actually has a TOLERANCE header nearby
            if tol_hdrs:
                best_pair = min(
                    ((math.hypot(r.x - th.x, r.y - th.y), r, th) for r in range_hdrs for th in tol_hdrs),
                    key=lambda item: item[0],
                )
                rh = best_pair[1]
            rad_x = span_x * 0.30
            rad_y = span_y * 0.30
            near_r = [rc for rc in range_cells if abs(rc[0].x - rh.x) <= rad_x and abs(rc[0].y - rh.y) <= rad_y]
            near_t = [tc for tc in tol_cells if abs(tc[0].x - rh.x) <= rad_x and abs(tc[0].y - rh.y) <= rad_y]
            if len(near_r) >= 2 and len(near_t) >= 2:
                range_cells = near_r
                tol_cells = near_t

        matched: List[Tuple[float, float, Dict[str, Any]]] = []
        used_tols: set[int] = set()
        table_pts_x: List[float] = []
        table_pts_y: List[float] = []

        if range_cells and tol_cells:
            # Estimate typical cell height/width from text heights
            med_h = max(1.0, sorted(max(rc[0].height, 0.5) for rc in range_cells)[len(range_cells) // 2])
            row_y_tol = max(med_h * 1.4, span_y * 0.015)
            max_dx = max(med_h * 35.0, span_x * 0.22)
            col_x_tol = max(med_h * 3.5, span_x * 0.035)
            max_dy = max(med_h * 14.0, span_y * 0.10)

            # Determine orientation: vertical stack (common 2-col table) vs horizontal row (ISO 2768)
            r_xs = [rc[0].x for rc in range_cells]
            r_ys = [rc[0].y for rc in range_cells]
            is_vertical_col = (max(r_ys) - min(r_ys)) >= (max(r_xs) - min(r_xs))

            for rt, lo, hi, rlbl in range_cells:
                best_idx = -1
                best_score = 1e18
                for ti, (tt, tval, tlbl) in enumerate(tol_cells):
                    if ti in used_tols:
                        continue
                    dx = tt.x - rt.x
                    dy = tt.y - rt.y
                    if is_vertical_col:
                        if abs(dy) <= row_y_tol and 0.0 < abs(dx) <= max_dx:
                            # Prefer tolerance column to the right of range column
                            dir_pen = 0.0 if dx > 0 else max_dx * 0.5
                            score = abs(dy) * 5.0 + abs(dx) + dir_pen
                            if score < best_score:
                                best_score = score
                                best_idx = ti
                    else:
                        if abs(dx) <= col_x_tol and 0.0 < abs(dy) <= max_dy:
                            # Prefer tolerance row below range row
                            dir_pen = 0.0 if dy < 0 else max_dy * 0.5
                            score = abs(dx) * 5.0 + abs(dy) + dir_pen
                            if score < best_score:
                                best_score = score
                                best_idx = ti
                if best_idx >= 0:
                    used_tols.add(best_idx)
                    tt, tval, tlbl = tol_cells[best_idx]
                    table_pts_x.extend([rt.x, tt.x])
                    table_pts_y.extend([rt.y, tt.y])
                    matched.append(
                        (
                            lo,
                            hi,
                            {
                                "range_label": rlbl,
                                "tol_label": tlbl,
                                "tol_mm": round(tval, 4),
                            },
                        )
                    )

        # Fallback: inline general tolerance text inside Notes or single MTEXT (e.g. "0~6:±0.1 6~30:±0.15")
        if len(matched) < 2:
            inline_re = re.compile(
                r"(\d+(?:\.\d+)?\s*(?:BELOW|以下|ABOVE|以上|[~～\-]\s*\d+(?:\.\d+)?)|[<>≤≥]\s*\d+(?:\.\d+)?)\s*[:：=\s]+\s*(?:%%[pP]|±|\+/-)\s*(\d+(?:\.\d+)?)",
                re.IGNORECASE,
            )
            seen_lbls: set[str] = set()
            inline_matched: List[Tuple[float, float, Dict[str, Any]]] = []
            for t in texts:
                s = t.text_clean
                if not any(k in s.upper() for k in ("TOLERANCE", "RANGE", "公差", "BELOW", "ABOVE", "~", "±", "%%P")):
                    continue
                for m in inline_re.finditer(s):
                    rb = self._parse_range_bounds(m.group(1))
                    if rb is None:
                        continue
                    val = float(m.group(2))
                    if not (0.001 <= val <= 5.0):
                        continue
                    key = rb[2].upper()
                    if key in seen_lbls:
                        continue
                    seen_lbls.add(key)
                    inline_matched.append(
                        (
                            rb[0],
                            rb[1],
                            {
                                "range_label": rb[2],
                                "tol_label": f"±{val:g}",
                                "tol_mm": round(val, 4),
                            },
                        )
                    )
            if len(inline_matched) > len(matched):
                matched = inline_matched

        if table_pts_x and table_pts_y:
            pad_t = max(span_x, span_y) * 0.025
            ctx.general_tol_bbox = (
                min(table_pts_x) - pad_t,
                min(table_pts_y) - pad_t,
                max(table_pts_x) + pad_t * 2.0,
                max(table_pts_y) + pad_t,
            )

        matched.sort(key=lambda item: (item[0], item[1]))
        deduped: List[Dict[str, Any]] = []
        seen_r: set[str] = set()
        for _, _, row in matched:
            k = row["range_label"].upper()
            if k not in seen_r:
                seen_r.add(k)
                deduped.append(row)
        return deduped

    @staticmethod
    def _classify_drawing_domain(ctx: DrawingContextV3) -> None:
        title_l = (ctx.title_raw or "").strip().lower()
        file_l = (ctx.drawing_file or "").lower()

        # Check 1: Explicit NON_MECHANICAL consumables / electronics / labels / packaging in title
        for tok in _DOMAIN_NON_MECHANICAL_TOKENS:
            if tok in title_l:
                ctx.drawing_domain = "NON_MECHANICAL"
                ctx.drawing_domain_reason = f"圖框品名 '{ctx.title_raw}' 命中非機構/耗材類 ({tok})"
                return

        # Check 2: Explicit STANDARD_HARDWARE fasteners / washers / springs / ball bearings in title
        for tok in _DOMAIN_STANDARD_HARDWARE_TOKENS:
            if tok in title_l:
                ctx.drawing_domain = "STANDARD_HARDWARE"
                ctx.drawing_domain_reason = f"圖框品名 '{ctx.title_raw}' 命中標準小五金/緊固件 ({tok})"
                return

        # Check 3: Explicit ASSEMBLY_MODULE (final fan assembly / stator / coil / magnet module) in title
        for tok in _DOMAIN_ASSEMBLY_MODULE_TOKENS:
            if tok in title_l:
                ctx.drawing_domain = "ASSEMBLY_MODULE"
                ctx.drawing_domain_reason = f"圖框品名 '{ctx.title_raw}' 命中總成/模組類 ({tok})"
                return

        # Check 4: Core mechanical single-part / molded-housing-subpart families
        if ctx.part_family in {
            "SHAFT", "BUSHING", "BEARING", "BLADE_IMPELLER",
            "COVER", "CASING", "LAMINATION", "BRACKET",
            "HEATPIPE", "VAPOR_CHAMBER", "FIN_STACK", "COLDPLATE", "HEATSINK",
        }:
            ctx.drawing_domain = "CORE_MECHANICAL"
            ctx.drawing_domain_reason = f"核心機構零件族群 {ctx.part_family} (TITLE='{ctx.title_raw}')"
            return

        if ctx.part_family == "ASSEMBLY":
            ctx.drawing_domain = "ASSEMBLY_MODULE"
            ctx.drawing_domain_reason = f"一般總成圖 (TITLE='{ctx.title_raw}')"
            return

        # Fallback: check filename if title was missing
        for tok in _DOMAIN_NON_MECHANICAL_TOKENS:
            if tok in file_l:
                ctx.drawing_domain = "NON_MECHANICAL"
                ctx.drawing_domain_reason = f"檔名命中非機構類 ({tok})"
                return
        for tok in _DOMAIN_STANDARD_HARDWARE_TOKENS:
            if tok in file_l:
                ctx.drawing_domain = "STANDARD_HARDWARE"
                ctx.drawing_domain_reason = f"檔名命中標準小五金 ({tok})"
                return
        for tok in _DOMAIN_ASSEMBLY_MODULE_TOKENS:
            if tok in file_l:
                ctx.drawing_domain = "ASSEMBLY_MODULE"
                ctx.drawing_domain_reason = f"檔名命中總成/模組類 ({tok})"
                return

        # Unknown / unclassified titles are conservatively kept out of CORE_MECHANICAL
        ctx.drawing_domain = "UNKNOWN"
        ctx.drawing_domain_reason = f"未識別機構品名 (TITLE='{ctx.title_raw}')"

    def _classify_part_family(
        self,
        ctx: DrawingContextV3,
        step_path: str,
        all_corpus_text: List[str],
    ) -> None:
        # Priority 1: Explicit Title Block name (highest precision!)
        if ctx.title_raw:
            t_low = ctx.title_raw.lower()
            # Check specific component types before generic ASSEMBLY
            for fam, tokens, conf in _TITLE_FAMILY_RULES:
                if fam == "ASSEMBLY":
                    continue
                if any(tok in t_low for tok in tokens):
                    ctx.part_family = fam
                    ctx.part_family_confidence = conf
                    ctx.part_family_evidence.append(f"圖框 TITLE='{ctx.title_raw}' 對應 {fam}")
                    return
            # Check ASSEMBLY last
            for fam, tokens, conf in _TITLE_FAMILY_RULES:
                if fam == "ASSEMBLY" and any(tok in t_low for tok in tokens):
                    ctx.part_family = fam
                    ctx.part_family_confidence = conf
                    ctx.part_family_evidence.append(f"圖框 TITLE='{ctx.title_raw}' 對應 {fam}")
                    return

        # Priority 2: Paired STEP filename (e.g., COVER_0FQ..., Housing_Assy..., shaft_...)
        if step_path:
            s_low = os.path.basename(step_path).lower()
            for fam, tokens, conf in _TITLE_FAMILY_RULES:
                if fam == "ASSEMBLY":
                    continue
                if any(tok in s_low for tok in tokens):
                    ctx.part_family = fam
                    ctx.part_family_confidence = round(conf - 0.04, 2)
                    ctx.part_family_evidence.append(f"配對 STEP 檔名 '{os.path.basename(step_path)}' 對應 {fam}")
                    return

        # Priority 3: Strong functional cues in Notes / Callouts
        joined = " ".join(all_corpus_text).lower()
        cue_rules = [
            ("BLADE_IMPELLER", ("葉尖", "補土槽", "動平衡", "平衡轉速", "拔出強度", "葉片", "葉輪"), 0.88),
            ("HEATPIPE", ("導熱管", "熱導管", "燒結管", "加熱區", "熱阻值", "heatpipe", "heat pipe"), 0.88),
            ("VAPOR_CHAMBER", ("均溫板", "均熱板", "vapor chamber"), 0.88),
            ("COLDPLATE", ("水冷板", "液冷板", "冷板", "流道", "氣密測試", "coldplate", "cold plate"), 0.86),
            ("FIN_STACK", ("鋁鰭片", "銅鰭片", "散熱鰭片", "鰭片", "散熱片", "fin stack"), 0.86),
            ("BEARING", ("動壓軸承", "含油軸承", "燒結軸承", "流體軸承", "oilite"), 0.86),
            ("SHAFT", ("斜壓花", "卡簧槽", "扣環槽", "軸心", "軸頸", "倒角", "同軸度"), 0.80),
            ("BUSHING", ("套筒", "襯套", "含油軸承", "銅套"), 0.84),
            ("CASING", ("風扇框", "馬達殼", "下殼", "外殼", "底殼"), 0.82),
            ("COVER", ("上蓋", "底蓋", "蓋板", "背蓋"), 0.82),
        ]
        best_fam, best_hits, best_conf = None, 0, 0.0
        for fam, cues, conf in cue_rules:
            hits = sum(1 for c in cues if c in joined)
            if hits >= 2 and hits > best_hits:
                best_fam, best_hits, best_conf = fam, hits, conf
            elif hits == 1 and best_fam is None and fam in ("BUSHING", "CASING", "COVER"):
                best_fam, best_hits, best_conf = fam, hits, conf - 0.08
        if best_fam:
            ctx.part_family = best_fam
            ctx.part_family_confidence = round(best_conf, 2)
            ctx.part_family_evidence.append(f"圖面備註關鍵字命中 {best_hits} 項 -> {best_fam}")
            return

        # Priority 4: DXF filename tokens
        self._classify_family_from_filename(ctx, step_path)

    @staticmethod
    def _classify_family_from_filename(ctx: DrawingContextV3, step_path: str) -> None:
        combined = f"{ctx.drawing_file} {os.path.basename(step_path)}".lower()
        for fam, tokens, conf in _TITLE_FAMILY_RULES:
            if any(tok in combined for tok in tokens):
                ctx.part_family = fam
                ctx.part_family_confidence = round(min(0.75, conf - 0.18), 2)
                ctx.part_family_evidence.append(f"檔名線索對應 {fam}")
                return

    # ------------------------------------------------------------------
    # Dimension & Signed Tolerance Extraction
    # ------------------------------------------------------------------

    def _extract_dimensions(self, msp, doc) -> List[ParsedDimensionV3]:
        out: List[ParsedDimensionV3] = []
        for e in msp:
            etype = e.dxftype()
            if "DIMENSION" not in etype:
                continue
            parsed = self._parse_dimension_entity(e, doc=doc)
            if parsed is not None:
                out.append(parsed)
        return out

    def _parse_dimension_entity(self, entity, doc=None) -> Optional[ParsedDimensionV3]:
        raw_text = str(getattr(entity.dxf, "text", "") or "")
        # Also read AutoCAD/Creo's pre-rendered MTEXT/TEXT inside the anonymous geometry block (*Dxxx):
        # it preserves exact dimpost prefixes (e.g. "9-40°", "6*(60°)", "(B)%%c37.6{\S+0.05^ -0;}")
        # that are omitted from entity.dxf.text when default <> is used.
        block_raw_text = ""
        block_text_boxes: List[Tuple[float, float, float, float]] = []
        block_text_h = 0.0
        if doc is not None:
            try:
                bname = getattr(entity.dxf, "geometry", None)
                if bname and bname in doc.blocks:
                    parts = []
                    for be in doc.blocks[bname]:
                        bt = be.dxftype()
                        if bt == "MTEXT":
                            s = str(be.text if hasattr(be, "text") else getattr(be.dxf, "text", "") or "")
                            if s.strip():
                                parts.append(s)
                                ch = float(getattr(be.dxf, "char_height", 0.0) or 0.0)
                                block_text_h = max(block_text_h, ch)
                                bpt = _pt_xy(getattr(be.dxf, "insert", None))
                                if bpt is not None:
                                    b_clean = _clean_mtext(s)
                                    rot_deg = float(getattr(be.dxf, "rotation", 0.0) or 0.0)
                                    # Also check text_direction vector on MTEXT if rotation == 0
                                    if abs(rot_deg) < 1e-3:
                                        td = _pt_xy(getattr(be.dxf, "text_direction", None))
                                        if td is not None and math.hypot(td[0], td[1]) > 1e-4:
                                            rot_deg = math.degrees(math.atan2(td[1], td[0]))
                                    est_h = max(ch, 1.5)
                                    est_w = max(est_h * 1.5, len(b_clean) * est_h * 0.65)
                                    rad = math.radians(rot_deg)
                                    ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
                                    bw = est_w * ca + est_h * sa
                                    bh = est_w * sa + est_h * ca
                                    block_text_boxes.append(
                                        (bpt[0] - bw * 0.55, bpt[1] - bh * 0.55, bpt[0] + bw * 0.55, bpt[1] + bh * 0.55)
                                    )
                        elif bt == "TEXT":
                            s = str(getattr(be.dxf, "text", "") or "")
                            if s.strip():
                                parts.append(s)
                                ch = float(getattr(be.dxf, "height", 0.0) or 0.0)
                                block_text_h = max(block_text_h, ch)
                                bpt = _pt_xy(getattr(be.dxf, "insert", None))
                                if bpt is not None:
                                    b_clean = _clean_mtext(s)
                                    rot_deg = float(getattr(be.dxf, "rotation", 0.0) or 0.0)
                                    est_h = max(ch, 1.5)
                                    est_w = max(est_h * 1.5, len(b_clean) * est_h * 0.65)
                                    rad = math.radians(rot_deg)
                                    ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
                                    bw = est_w * ca + est_h * sa
                                    bh = est_w * sa + est_h * ca
                                    block_text_boxes.append(
                                        (bpt[0] - bw * 0.55, bpt[1] - bh * 0.55, bpt[0] + bw * 0.55, bpt[1] + bh * 0.55)
                                    )
                    if parts:
                        block_raw_text = " ".join(parts)
            except Exception:
                block_raw_text = ""

        effective_raw = raw_text if raw_text.strip() else block_raw_text
        clean_text = _clean_mtext(effective_raw)
        block_clean_text = _clean_mtext(block_raw_text)
        layer = str(getattr(entity.dxf, "layer", "") or "")

        # Ignore obvious title-block/border layer dims
        if any(tok in layer.lower() for tok in ("圖框", "图框", "title", "border", "frame")):
            return None

        dimtype_code = int(getattr(entity.dxf, "dimtype", 0) or 0) & 7
        dim_type_map = {
            0: "LINEAR",
            1: "ALIGNED",
            2: "ANGULAR",
            3: "DIAMETER",
            4: "RADIUS",
            5: "ANGULAR",
            6: "ORDINATE",
        }
        dim_type = dim_type_map.get(dimtype_code, "LINEAR")

        # Extract geometry points early so measurement fallback, span, and dim_orientation can use them cleanly
        pts: Dict[str, List[float]] = {}
        for attr in ("defpoint", "defpoint2", "defpoint3", "defpoint4", "defpoint5", "text_midpoint"):
            xy = _pt_xy(getattr(entity.dxf, attr, None))
            if xy is not None:
                pts[attr] = [round(xy[0], 4), round(xy[1], 4)]

        # Read dimstyle overrides cleanly FIRST (NO `or` bug on 0.0!), with dimstyle table fallback
        dimpost = ""
        dimlfac = 1.0
        dimdec_val: Optional[int] = None
        dimadec_val: Optional[int] = None
        dimstyle_tol: Optional[Tuple[str, float, float, str]] = None
        try:
            ov = entity.override()
            dimpost = str(ov.get("dimpost", "") or "")
            lf = ov.get("dimlfac", None)
            raw_dec = ov.get("dimdec", None)
            raw_adec = ov.get("dimadec", None)
            # Fall back to named dimstyle table when XDATA override omits these attributes
            if doc is not None and (lf is None or raw_dec is None or raw_adec is None or not dimpost):
                ds_name = str(getattr(entity.dxf, "dimstyle", "") or "")
                if ds_name and ds_name in doc.dimstyles:
                    ds_ent = doc.dimstyles.get(ds_name)
                    if lf is None:
                        lf = getattr(ds_ent.dxf, "dimlfac", None)
                    if raw_dec is None:
                        raw_dec = getattr(ds_ent.dxf, "dimdec", None)
                    if raw_adec is None:
                        raw_adec = getattr(ds_ent.dxf, "dimadec", None)
                    if not dimpost:
                        dimpost = str(getattr(ds_ent.dxf, "dimpost", "") or "")
            if lf is not None and float(lf) != 0.0:
                dimlfac = abs(float(lf))
            if raw_dec is not None:
                try:
                    d_i = int(raw_dec)
                    if 0 <= d_i <= 6:
                        dimdec_val = d_i
                except Exception:
                    pass
            if raw_adec is not None:
                try:
                    da_i = int(raw_adec)
                    if 0 <= da_i <= 6:
                        dimadec_val = da_i
                except Exception:
                    pass

            dimtol = bool(ov.get("dimtol", 0))
            dimlim = bool(ov.get("dimlim", 0))
            if dimtol or dimlim:
                raw_tp = ov.get("dimtp", None)
                raw_tm = ov.get("dimtm", None)
                tp = float(raw_tp) if raw_tp is not None else 0.0
                if raw_tm is not None:
                    tm = float(raw_tm)
                else:
                    # AutoCAD omits dimtm from XDATA when dimtm == 0.0! Only treat as symmetric
                    # if block_raw_text explicitly shows ±/%%p (not a stacked asymmetric \S+0.05^ -0;).
                    if block_raw_text and ("%%p" in block_raw_text.lower() or "±" in block_raw_text):
                        tm = tp
                    elif block_raw_text and _RE_STACK.search(block_raw_text):
                        tm = 0.0
                    else:
                        tm = 0.0
                upper = _norm_zero(tp)
                lower = _norm_zero(-tm)
                if upper < lower:
                    upper, lower = lower, upper
                if abs(upper) > 1e-6 or abs(lower) > 1e-6:
                    if abs(upper + lower) < 1e-6:
                        tmode = "SYMMETRIC"
                    elif dimlim:
                        tmode = "LIMITS"
                    else:
                        tmode = "ASYMMETRIC"
                    src = "DXF_DIMLIM" if dimlim else "DXF_DIMTOL"
                    dimstyle_tol = (tmode, upper, lower, src)
        except Exception:
            pass

        # Compute exact geometric 2D span, angle, and universal dim_orientation
        dim_angle_deg: Optional[float] = None
        dim_span_2d = 0.0
        dim_orientation = dim_type
        if dim_type == "ANGULAR":
            dim_orientation = "ANGULAR"
        elif dim_type == "DIAMETER":
            dim_orientation = "DIAMETER"
        elif dim_type == "RADIUS":
            dim_orientation = "RADIUS"
        elif dim_type == "ORDINATE":
            dim_orientation = "ORDINATE"

        if "defpoint2" in pts and "defpoint3" in pts and dim_type in ("LINEAR", "ALIGNED"):
            dx = pts["defpoint3"][0] - pts["defpoint2"][0]
            dy = pts["defpoint3"][1] - pts["defpoint2"][1]
            rot = float(getattr(entity.dxf, "angle", 0.0) or 0.0) % 180.0
            if dim_type == "LINEAR":
                rad = math.radians(rot)
                ux, uy = math.cos(rad), math.sin(rad)
                dim_span_2d = abs(dx * ux + dy * uy)
                dim_angle_deg = round(rot, 1)
                if rot <= 5.0 or rot >= 175.0:
                    dim_orientation = "LINEAR-H"
                elif 85.0 <= rot <= 95.0:
                    dim_orientation = "LINEAR-V"
                else:
                    dim_orientation = "ALIGNED"
            else:
                dim_span_2d = math.hypot(dx, dy)
                if dim_span_2d > 1e-5:
                    ang_mod = math.degrees(math.atan2(dy, dx)) % 180.0
                    dim_angle_deg = round(ang_mod, 1)
                    ang_acute = math.degrees(math.atan2(abs(dy), abs(dx)))
                    if ang_acute <= 2.0:
                        dim_orientation = "LINEAR-H"
                    elif ang_acute >= 88.0:
                        dim_orientation = "LINEAR-V"
                    else:
                        dim_orientation = "ALIGNED"
                else:
                    dim_orientation = "ALIGNED"
        elif "defpoint" in pts and "defpoint4" in pts and dim_type in ("DIAMETER", "RADIUS"):
            dx = pts["defpoint4"][0] - pts["defpoint"][0]
            dy = pts["defpoint4"][1] - pts["defpoint"][1]
            dim_span_2d = math.hypot(dx, dy)
            if dim_type == "RADIUS":
                dim_span_2d *= 2.0
        elif dim_type == "LINEAR":
            rot = float(getattr(entity.dxf, "angle", 0.0) or 0.0) % 180.0
            dim_angle_deg = round(rot, 1)
            if rot <= 5.0 or rot >= 175.0:
                dim_orientation = "LINEAR-H"
            elif 85.0 <= rot <= 95.0:
                dim_orientation = "LINEAR-V"
            else:
                dim_orientation = "ALIGNED"

        # CPK marker & Reference dimension detection (check both raw_text and rendered block text)
        cpk_marker = ""
        cpk_symbol = ""
        is_critical_cpk = False
        m_cpk = _RE_CPK_MARKER.search(clean_text) or (_RE_CPK_MARKER.search(block_clean_text) if block_clean_text else None)
        cpk_src = clean_text if _RE_CPK_MARKER.search(clean_text) else block_clean_text
        if m_cpk:
            candidate_mark = m_cpk.group(1)
            # Distinguish "(E)%%C<>" (CPK marker) from "(12.5)" (reference dim)
            remainder = cpk_src[m_cpk.end():].strip()
            if remainder:
                cpk_marker = candidate_mark
                lead_ch = m_cpk.group(0).strip()[:1]
                cpk_symbol = f"<{candidate_mark}>" if lead_ch == "<" else f"({candidate_mark})"
                is_critical_cpk = True
        if any(sym in clean_text for sym in ("★", "◆", "◇", "CPK", "FAI")):
            is_critical_cpk = True

        # Reference dimension: entire text wrapped in parens like "(<>)", "(12.5)", "6*(60°)", "6*Ø(1.5)" or REF
        stripped_no_cpk = clean_text[m_cpk.end():].strip() if (is_critical_cpk and m_cpk and cpk_src == clean_text) else clean_text
        block_no_cpk = block_clean_text[m_cpk.end():].strip() if (is_critical_cpk and m_cpk and cpk_src == block_clean_text) else block_clean_text
        _ref_re = re.compile(
            r"^(?:\d{1,2}\s*[-xX×*]\s*)?(?:%%[cC]|Φ|Ø|∅|R|C)?\s*\(\s*(?:%%[cC]|Φ|Ø|∅|R|C)?\s*(?:<>|\d+(?:\.\d+)?)\s*(?:%%[dD]|°)?\s*\)$"
        )
        is_reference = bool(
            _ref_re.match(stripped_no_cpk)
            or (block_no_cpk and _ref_re.match(block_no_cpk))
            or re.search(r"\bREF\.?\b|參考", f"{clean_text} {block_clean_text}", re.IGNORECASE)
        )

        # Pattern count (e.g. "2-1.20", "3-Ø5.50", "8-<>", "4x Ø3.2", "9-40°", "6*(60°)", "2-M3")
        pattern_count = 1
        for pat_src in (stripped_no_cpk, block_no_cpk, dimpost):
            if not pat_src:
                continue
            m_pat = _RE_PATTERN_PREFIX.search(pat_src) or _RE_PATTERN_SUFFIX.search(pat_src)
            if m_pat:
                try:
                    pc = int(m_pat.group(1))
                    if 2 <= pc <= 64:
                        pattern_count = pc
                        break
                except Exception:
                    pass

        # Prefix & Category
        prefix = ""
        category = dim_type if dim_type in ("DIAMETER", "RADIUS", "ANGULAR") else "LINEAR"
        text_plus_post = f"{stripped_no_cpk} {block_no_cpk} {dimpost}"

        if _RE_THREAD.search(stripped_no_cpk):
            prefix = "M"
            category = "THREAD"
        elif _RE_CHAMFER.search(stripped_no_cpk) or "倒角" in stripped_no_cpk or "CHAMFER" in stripped_no_cpk.upper():
            prefix = "C"
            category = "CHAMFER"
        elif dim_type == "DIAMETER" or any(tok in text_plus_post for tok in ("%%C", "%%c", "Φ", "Ø", "∅", "\\U+2205")):
            prefix = "Ø"
            category = "DIAMETER"
        elif dim_type == "RADIUS" or re.search(r"(?:^|\s|\d[-xX×*])S?R\s*(?:<>|\d|\()", text_plus_post):
            prefix = "SR" if "SR" in text_plus_post else "R"
            category = "RADIUS"
        elif dim_type == "ANGULAR" or "%%D" in stripped_no_cpk.upper() or "°" in stripped_no_cpk:
            category = "ANGULAR"
            if dim_orientation not in ("ANGULAR",):
                dim_orientation = "ANGULAR"

        # Parse pre-rendered CAD block numeric text & displayed decimal precision
        block_num, block_dec = _parse_rendered_numeric(
            block_raw_text,
            category=category,
            is_critical_cpk=is_critical_cpk,
        )

        # Universal Measurement Extraction:
        # CRITICAL: ezdxf's entity.get_measurement() projects ALIGNED dims onto entity.dxf.angle (0°),
        # causing cosine/zeroing errors (e.g. 28.31->25.27, 104.40->0.0021, 0.30->0.16), ignores DIMLFAC,
        # and returns opposite-quadrant angles for ANGULAR dims!
        # AutoCAD/Creo/SolidWorks/ODA write the exact true engineering measurement into DXF Group 42
        # (`entity.dxf.actual_measurement`, in radians for ANGULAR and already DIMLFAC-scaled for linear).
        measured = 0.0
        am_raw = getattr(entity.dxf, "actual_measurement", None)
        if dim_type == "ANGULAR":
            if am_raw is not None:
                try:
                    am_f = float(am_raw)
                    if math.isfinite(am_f) and 1e-6 < abs(am_f) <= 2.0 * math.pi + 0.02:
                        measured = math.degrees(abs(am_f))
                except Exception:
                    measured = 0.0
            if measured <= 1e-4:
                try:
                    measured = abs(float(entity.get_measurement()))
                except Exception:
                    measured = 0.0
        else:
            if am_raw is not None:
                try:
                    am_f = float(am_raw)
                    if math.isfinite(am_f) and abs(am_f) > 1e-6:
                        measured = abs(am_f)
                        # Guard 3rd-party exporters that store unscaled group 42 alongside DIMLFAC
                        if abs(dimlfac - 1.0) > 1e-3 and block_num is not None and block_num > 1e-4:
                            scaled_am = measured * dimlfac
                            if (
                                abs(scaled_am - block_num) < abs(measured - block_num)
                                and abs(scaled_am - block_num) <= max(0.02, 0.02 * block_num)
                            ):
                                measured = scaled_am
                except Exception:
                    measured = 0.0

            if measured <= 1e-6:
                # Geometric defpoint fallback (NEVER call buggy get_measurement() on ALIGNED!)
                geom_meas = 0.0
                if dim_type == "ALIGNED" and dim_span_2d > 1e-6:
                    geom_meas = dim_span_2d
                elif dim_type == "LINEAR" and dim_span_2d > 1e-6:
                    geom_meas = dim_span_2d
                elif dim_type == "DIAMETER" and dim_span_2d > 1e-6:
                    geom_meas = dim_span_2d
                elif dim_type == "RADIUS" and dim_span_2d > 1e-6:
                    geom_meas = dim_span_2d * 0.5
                else:
                    try:
                        geom_meas = abs(float(entity.get_measurement()))
                    except Exception:
                        geom_meas = 0.0
                if math.isfinite(geom_meas) and geom_meas > 1e-6:
                    measured = geom_meas * dimlfac

        if not math.isfinite(measured):
            measured = 0.0

        # Determine exact displayed decimal_places (override text -> block text -> dimadec/dimdec -> default)
        has_explicit_override = bool(raw_text.strip() and "<>" not in raw_text)
        override_num: Optional[float] = None
        override_dec: Optional[int] = None
        if has_explicit_override:
            override_num, override_dec = _parse_rendered_numeric(
                raw_text,
                category=category,
                is_critical_cpk=is_critical_cpk,
            )

        if has_explicit_override and override_dec is not None:
            decimal_places = override_dec
        elif block_dec is not None:
            decimal_places = block_dec
        elif category == "ANGULAR" and dimadec_val is not None:
            decimal_places = dimadec_val
        elif dimdec_val is not None:
            decimal_places = dimdec_val
        else:
            decimal_places = 1 if category == "ANGULAR" else 2
        decimal_places = max(0, min(6, int(decimal_places)))

        # Parse exact true engineering nominal:
        # - Explicit override text (no <>): trust parsed override value.
        # - Associative dim (empty raw_text or contains <>): combine actual_measurement + dimlfac + block text.
        nominal = abs(measured)
        if has_explicit_override and override_num is not None and override_num > 1e-4:
            nominal = override_num
        elif has_explicit_override and stripped_no_cpk:
            if category == "CHAMFER":
                mc = _RE_CHAMFER.search(stripped_no_cpk)
                if mc:
                    val_s = mc.group(1) or mc.group(2)
                    if val_s:
                        nominal = float(val_s)
            elif category == "THREAD":
                mt = _RE_THREAD.search(stripped_no_cpk)
                if mt:
                    nominal = float(mt.group(1))
        elif block_num is not None and block_num > 1e-4:
            round_tol = max(0.55 * (10.0 ** (-decimal_places)), 0.0055)
            if nominal <= 1e-4:
                nominal = block_num
                if measured <= 1e-4:
                    measured = block_num
            elif abs(block_num - nominal) <= round_tol:
                # Exact rounding match between actual_measurement and CAD-rendered block text
                # (e.g. 28.3061 -> 28.31, 5.00029 -> 5.000, 104.4023 -> 104.40, 0.3003 -> 0.30)
                nominal = block_num
            elif abs(dimlfac - 1.0) > 1e-3 and abs(block_num - nominal * dimlfac) <= max(round_tol, 0.015 * block_num):
                nominal = block_num
                measured = block_num
            else:
                # Check standard CAD detail/viewport scale ratios (e.g. 2:1 detail view where
                # raw modelspace span is 2x the CAD-rendered engineering nominal in *Dxxx)
                ratio = nominal / block_num
                for std_scale in (0.1, 0.125, 0.2, 0.25, 0.4, 0.5, 2.0, 2.5, 3.0, 4.0, 5.0, 8.0, 10.0):
                    if abs(ratio - std_scale) <= 0.015 * std_scale:
                        nominal = block_num
                        measured = block_num
                        break
        elif nominal <= 1e-4 and stripped_no_cpk:
            fallback_num, fallback_dec = _parse_rendered_numeric(
                effective_raw,
                category=category,
                is_critical_cpk=is_critical_cpk,
            )
            if fallback_num is not None and fallback_num > 1e-4:
                nominal = fallback_num
                if fallback_dec is not None:
                    decimal_places = max(0, min(6, int(fallback_dec)))

        if nominal <= 1e-4 or nominal > 50000.0:
            return None

        # Parse Tolerance (priority: Text explicit FIT/STACK/SYM/DUAL -> Rendered Block -> DXF DIMTOL/DIMLIM)
        tol_mode = "NONE"
        fit_class: Optional[str] = None
        upper_dev: Optional[float] = None
        lower_dev: Optional[float] = None
        tol_source = "NONE"
        is_explicit_tol = False

        # 1. Text ISO fit
        m_fit = _RE_FIT.search(stripped_no_cpk)
        if m_fit:
            fit_class = m_fit.group(1)
            tol_mode = "FIT"
            tol_source = "TEXT_FIT"
            is_explicit_tol = True
            iso_devs = self._lookup_iso_fit(nominal, fit_class)
            if iso_devs:
                upper_dev, lower_dev = iso_devs

        # 2. Text stacked \S+0.02^-0.01; (check raw_text first, then pre-rendered anonymous block text!)
        if tol_mode == "NONE":
            m_st = _RE_STACK.search(raw_text) or (_RE_STACK.search(block_raw_text) if block_raw_text else None)
            if m_st:
                try:
                    u = _norm_zero(float(m_st.group(1)))
                    l = _norm_zero(float(m_st.group(2)))
                    if u < l:
                        u, l = l, u
                    if abs(u) > 1e-6 or abs(l) > 1e-6:
                        upper_dev, lower_dev = u, l
                        tol_mode = "SYMMETRIC" if abs(u + l) < 1e-6 else "ASYMMETRIC"
                        tol_source = "TEXT_STACK"
                        is_explicit_tol = True
                except Exception:
                    pass

        # 3. Text symmetric %%p / ±
        if tol_mode == "NONE":
            m_sym = _RE_SYM.search(raw_text) or (_RE_SYM.search(block_raw_text) if block_raw_text else None)
            if m_sym:
                try:
                    val = _norm_zero(abs(float(m_sym.group(1))))
                    if val > 0:
                        upper_dev, lower_dev = val, -val
                        tol_mode = "SYMMETRIC"
                        tol_source = "TEXT_SYM"
                        is_explicit_tol = True
                except Exception:
                    pass

        # 4. Text dual +0.04/-0.01 or -0.006/-0.009
        if tol_mode == "NONE":
            m_dual = _RE_DUAL.search(stripped_no_cpk)
            if m_dual:
                try:
                    u = _norm_zero(float(m_dual.group(1)))
                    l = _norm_zero(float(m_dual.group(2)))
                    if u < l:
                        u, l = l, u
                    if abs(u) > 1e-6 or abs(l) > 1e-6:
                        upper_dev, lower_dev = u, l
                        tol_mode = "SYMMETRIC" if abs(u + l) < 1e-6 else "ASYMMETRIC"
                        tol_source = "TEXT_DUAL"
                        is_explicit_tol = True
                except Exception:
                    pass

        # 5. Native DXF DIMTOL / DIMLIM (with exact signed math!)
        if tol_mode == "NONE" and dimstyle_tol is not None:
            tol_mode, upper_dev, lower_dev, tol_source = dimstyle_tol
            is_explicit_tol = True

        tol_span = None
        if upper_dev is not None and lower_dev is not None:
            tol_span = round(upper_dev - lower_dev, 5)
            # Filter out bogus huge tolerances (e.g. > nominal * 0.5 and > 5mm)
            if tol_span > max(5.0, nominal * 0.5) and category != "ANGULAR":
                return None

        # If dim_span_2d couldn't be computed cleanly, approximate with nominal / dimlfac
        if dim_span_2d < 1e-4:
            dim_span_2d = nominal / max(1e-4, dimlfac)

        # Build rendered text bounding box for spatial CPK/FAI symbol association
        dim_text_h = block_text_h
        if dim_text_h <= 1e-4:
            try:
                ov_h = entity.override().get("dimtxt", 0.0)
                dim_text_h = float(ov_h or 0.0)
            except Exception:
                dim_text_h = 0.0
        if dim_text_h <= 1e-4:
            dim_text_h = 3.0

        text_bbox: Optional[Tuple[float, float, float, float]] = None
        if block_text_boxes:
            text_bbox = (
                min(b[0] for b in block_text_boxes),
                min(b[1] for b in block_text_boxes),
                max(b[2] for b in block_text_boxes),
                max(b[3] for b in block_text_boxes),
            )
        if "text_midpoint" in pts:
            tmx, tmy = pts["text_midpoint"]
            est_w = max(dim_text_h * 2.0, len(clean_text or f"{nominal:g}") * dim_text_h * 0.65)
            est_h = max(dim_text_h * 1.4, 1.5)
            rot_deg = dim_angle_deg if dim_angle_deg is not None else 0.0
            rad = math.radians(rot_deg)
            ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
            bw = est_w * ca + est_h * sa
            bh = est_w * sa + est_h * ca
            tm_box = (tmx - bw * 0.55, tmy - bh * 0.55, tmx + bw * 0.55, tmy + bh * 0.55)
            if text_bbox is None:
                text_bbox = tm_box
            else:
                text_bbox = (
                    min(text_bbox[0], tm_box[0]),
                    min(text_bbox[1], tm_box[1]),
                    max(text_bbox[2], tm_box[2]),
                    max(text_bbox[3], tm_box[3]),
                )

        return ParsedDimensionV3(
            entity_handle=str(getattr(entity.dxf, "handle", "") or ""),
            dim_type=dim_type,
            dimension_category=category,
            nominal_value=round(nominal, 4),
            measured_value=round(abs(measured), 4),
            prefix=prefix,
            pattern_count=pattern_count,
            raw_text=raw_text,
            clean_text=clean_text,
            layer=layer,
            is_reference=is_reference,
            is_critical_cpk=is_critical_cpk,
            cpk_marker=cpk_marker,
            tol_mode=tol_mode,
            fit_class=fit_class,
            upper_dev=upper_dev,
            lower_dev=lower_dev,
            tol_span=tol_span,
            tol_source=tol_source,
            is_explicit_tol=is_explicit_tol,
            points=pts,
            dim_angle_deg=dim_angle_deg,
            dim_span_2d=round(dim_span_2d, 4),
            cpk_symbol=cpk_symbol,
            text_bbox=text_bbox,
            dim_text_height=round(dim_text_h, 4),
            dim_orientation=dim_orientation,
            decimal_places=decimal_places,
        )

    # ------------------------------------------------------------------
    # Spatial CPK Hexagon & FAI Circle Symbol Association (GAP-06)
    # ------------------------------------------------------------------

    @staticmethod
    def _unique_poly_vertices(pts: List[Tuple[float, float]], eps: float = 0.05) -> List[Tuple[float, float]]:
        uniq: List[Tuple[float, float]] = []
        for px, py in pts:
            if not any(math.hypot(px - ux, py - uy) <= eps for ux, uy in uniq):
                uniq.append((px, py))
        return uniq

    @staticmethod
    def _is_valid_symbol_label(txt: str) -> bool:
        s = txt.strip()
        if not s or len(s) > 3:
            return False
        su = s.upper()
        # Exclude legend placeholders (XX / xx) and revision tags (R00..R99)
        if su in {"XX", "X", "REV", "OK", "NG"} or re.match(r"^R\d{2}$", su):
            return False
        return bool(_RE_SHORT_SYM_TEXT.match(s))

    def _associate_cpk_fai_symbols(
        self,
        doc,
        msp,
        ctx: DrawingContextV3,
        texts: List[TextAnnotation2D],
        dims: List[ParsedDimensionV3],
    ) -> None:
        """Detect spatial CPK hexagons (<A>, <1>) and FAI/inspection circles ((B), (03))
        from modelspace polylines/circles and INSERT blocks, then associate each symbol
        with its nearest DIMENSION text via scale-adaptive spatial proximity.
        """
        if not dims:
            return

        frame_layers = set(ctx.frame_layers or [])
        tb = ctx.title_block_bbox
        rev_b = ctx.revision_table_bbox
        notes_b = ctx.notes_bbox
        gtol_b = ctx.general_tol_bbox
        legend_b = ctx.legend_table_bbox

        def _in_excluded_region(x: float, y: float) -> bool:
            return (
                _bbox_contains_pt(tb, x, y, pad=1.0)
                or _bbox_contains_pt(rev_b, x, y, pad=1.0)
                or _bbox_contains_pt(notes_b, x, y, pad=1.5)
                or _bbox_contains_pt(gtol_b, x, y, pad=1.0)
                or _bbox_contains_pt(legend_b, x, y, pad=1.0)
            )

        # Short alphanumeric texts eligible to sit inside a hexagon or circle symbol
        short_texts: List[TextAnnotation2D] = []
        for t in texts:
            if t.layer in frame_layers:
                continue
            lay_l = t.layer.lower()
            if any(tok in lay_l for tok in ("圖框", "图框", "簽名", "签名", "title", "border", "frame", "section", "剖面")):
                continue
            if _in_excluded_region(t.x, t.y):
                continue
            if self._is_valid_symbol_label(t.text_clean):
                short_texts.append(t)

        # Candidate markers: (cx, cy, kind ['HEX'|'CIR'], label, sym_size)
        markers: List[Tuple[float, float, str, str, float]] = []

        def _find_enclosed_text(cx: float, cy: float, radius: float) -> Optional[str]:
            best_txt: Optional[str] = None
            best_d = radius
            for st in short_texts:
                d = math.hypot(st.x - cx, st.y - cy)
                if d <= best_d:
                    best_d = d
                    best_txt = st.text_clean.strip()
            return best_txt

        # 1. Scan modelspace LWPOLYLINE (CPK hexagons) & CIRCLE (FAI balloons)
        for e in msp:
            et = e.dxftype()
            lay = str(getattr(e.dxf, "layer", "") or "")
            if lay in frame_layers or any(tok in lay.lower() for tok in ("圖框", "图框", "title", "border", "frame", "ecn")):
                continue
            if et == "LWPOLYLINE":
                try:
                    pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
                    if len(pts) < 5 or len(pts) > 12:
                        continue
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    w, h = max(xs) - min(xs), max(ys) - min(ys)
                    max_wh = max(w, h)
                    min_wh = min(w, h)
                    if not (0.25 <= max_wh <= 22.0 and min_wh >= 0.15):
                        continue
                    if max_wh / max(min_wh, 1e-4) > 3.5:
                        continue
                    uniq = self._unique_poly_vertices(pts, eps=max(0.02, max_wh * 0.04))
                    # Classic 6-vertex hexagon (including pointed capsule hexagons with 6 unique corners)
                    if not (5 <= len(uniq) <= 7):
                        continue
                    cx, cy = (min(xs) + max(xs)) * 0.5, (min(ys) + max(ys)) * 0.5
                    if _in_excluded_region(cx, cy):
                        continue
                    lbl = _find_enclosed_text(cx, cy, max_wh * 0.85)
                    if lbl:
                        markers.append((cx, cy, "HEX", lbl, max_wh))
                except Exception:
                    continue
            elif et == "CIRCLE":
                try:
                    r = abs(float(e.dxf.radius))
                    if not (0.15 <= r <= 8.0):
                        continue
                    c = e.dxf.center
                    cx, cy = float(c.x), float(c.y)
                    if _in_excluded_region(cx, cy):
                        continue
                    lbl = _find_enclosed_text(cx, cy, r * 1.45)
                    if lbl:
                        markers.append((cx, cy, "CIR", lbl, r * 2.0))
                except Exception:
                    continue
            elif et == "INSERT":
                try:
                    bname = str(getattr(e.dxf, "name", "") or "")
                    bname_u = bname.upper()
                    if any(tok in bname_u for tok in ("修改", "REV", "TRIANGLE", "基準", "DATUM")):
                        continue
                    ins_pt = _pt_xy(getattr(e.dxf, "insert", None))
                    if ins_pt is None or not bname or doc is None or bname not in doc.blocks:
                        continue
                    sx = float(getattr(e.dxf, "xscale", 1.0) or 1.0)
                    sy = float(getattr(e.dxf, "yscale", 1.0) or 1.0)
                    rot = math.radians(float(getattr(e.dxf, "rotation", 0.0) or 0.0))
                    cr, sr = math.cos(rot), math.sin(rot)
                    s_avg = max(1e-4, (abs(sx) + abs(sy)) * 0.5)

                    def _to_world(lx: float, ly: float) -> Tuple[float, float]:
                        ax, ay = lx * sx, ly * sy
                        return (ins_pt[0] + ax * cr - ay * sr, ins_pt[1] + ax * sr + ay * cr)

                    blk = doc.blocks[bname]
                    blk_ents = list(blk)
                    if len(blk_ents) > 15:
                        continue

                    # Gather attributes + internal texts
                    blk_labels: List[str] = []
                    for att in getattr(e, "attribs", []) or []:
                        atxt = _clean_mtext(str(getattr(att.dxf, "text", "") or ""))
                        if self._is_valid_symbol_label(atxt):
                            blk_labels.append(atxt)
                    for be in blk_ents:
                        bt = be.dxftype()
                        if bt in ("TEXT", "MTEXT"):
                            raw = str(be.text if bt == "MTEXT" else getattr(be.dxf, "text", "") or "")
                            cl = _clean_mtext(raw)
                            if self._is_valid_symbol_label(cl):
                                blk_labels.append(cl)

                    if not blk_labels:
                        continue
                    lbl = blk_labels[0]

                    # Inspect geometry inside block (circle vs 6-vertex hexagon; skip 3-vertex rev triangles)
                    found_kind: Optional[str] = None
                    wcx, wcy, sym_sz = ins_pt[0], ins_pt[1], 4.0
                    for be in blk_ents:
                        bt = be.dxftype()
                        if bt == "LWPOLYLINE":
                            bpts = [(float(p[0]), float(p[1])) for p in be.get_points("xy")]
                            if len(bpts) < 3:
                                continue
                            bxs = [p[0] for p in bpts]
                            bys = [p[1] for p in bpts]
                            bw = (max(bxs) - min(bxs)) * abs(sx)
                            bh = (max(bys) - min(bys)) * abs(sy)
                            max_wh = max(bw, bh)
                            uniq = self._unique_poly_vertices(bpts, eps=max(0.01, max(max(bxs) - min(bxs), max(bys) - min(bys)) * 0.04))
                            if len(uniq) == 3:
                                found_kind = None
                                break
                            if 5 <= len(uniq) <= 7 and 0.2 <= max_wh <= 22.0:
                                wcx, wcy = _to_world((min(bxs) + max(bxs)) * 0.5, (min(bys) + max(bys)) * 0.5)
                                found_kind = "HEX"
                                sym_sz = max_wh
                                break
                        elif bt == "CIRCLE":
                            r = abs(float(be.dxf.radius)) * s_avg
                            if 0.15 <= r <= 8.0:
                                bc = be.dxf.center
                                wcx, wcy = _to_world(float(bc.x), float(bc.y))
                                found_kind = "CIR"
                                sym_sz = r * 2.0
                                break

                    if found_kind is None and any(k in bname_u for k in ("CPK", "HEX", "SPC")):
                        found_kind = "HEX"
                    elif found_kind is None and any(k in bname_u for k in ("FAI", "BALLOON", "CIR")):
                        found_kind = "CIR"

                    if found_kind and not _in_excluded_region(wcx, wcy):
                        markers.append((wcx, wcy, found_kind, lbl, sym_sz))
                except Exception:
                    continue

        if not markers:
            return

        # Deduplicate overlapping markers (same center within 0.5 * sym_size)
        dedup_markers: List[Tuple[float, float, str, str, float]] = []
        for m in markers:
            if any(math.hypot(m[0] - d[0], m[1] - d[1]) <= max(0.5, min(m[4], d[4]) * 0.5) and m[3] == d[3] for d in dedup_markers):
                continue
            dedup_markers.append(m)

        # Collect GD&T TOLERANCE frames as competing anchors so GD&T balloons don't falsely attach to far dims
        gdt_pts: List[Tuple[float, float]] = []
        for e in msp:
            if e.dxftype() == "TOLERANCE":
                pt = _pt_xy(getattr(e.dxf, "insert", None))
                if pt is not None:
                    gdt_pts.append(pt)

        # Build candidate (cost, marker_idx, dim_idx) pairs with text-axis alignment
        # and solve globally optimal 1-to-1 bipartite matching (Hungarian) per connected component
        # so tightly stacked parallel/columnar dimensions never swap CPK numbers.
        adj_edges: Dict[Tuple[int, int], float] = {}
        marker_max_cost: Dict[int, float] = {}
        for mi, (mx, my, kind, lbl, sym_sz) in enumerate(dedup_markers):
            gdt_min_d = min((math.hypot(mx - gx, my - gy) for gx, gy in gdt_pts), default=1e9)
            for di, dim in enumerate(dims):
                if dim.text_bbox is not None:
                    d_box = _point_to_bbox_dist(mx, my, dim.text_bbox)
                elif "text_midpoint" in dim.points:
                    tmx, tmy = dim.points["text_midpoint"]
                    d_box = math.hypot(mx - tmx, my - tmy)
                else:
                    continue
                if "text_midpoint" in dim.points:
                    tmx, tmy = dim.points["text_midpoint"]
                    d_mid = math.hypot(mx - tmx, my - tmy)
                else:
                    d_mid = d_box

                th = max(dim.dim_text_height, 0.3)
                # Scale-adaptive thresholds: handle both tiny 1:1 shaft sheets (sym_sz~0.6mm)
                # and standard mm sheets (sym_sz~5mm, dim_text_h~3-5mm).
                if sym_sz < 1.5 and th < 1.5:
                    max_box_r = max(4.5 * max(sym_sz, th), 2.5)
                    max_mid_r = max(7.5 * max(sym_sz, th), 4.5)
                else:
                    max_box_r = max(22.0, 5.2 * th)
                    max_mid_r = max(36.0, 8.5 * th)

                if d_box <= max_box_r and d_mid <= max_mid_r:
                    # Skip if a GD&T frame sits much closer to this symbol than the dimension text box
                    if gdt_min_d < max(12.0, 3.0 * sym_sz) and gdt_min_d * 1.15 < d_box:
                        continue
                    # Text-axis perpendicular alignment penalty:
                    # Horizontal dim text expects balloons on the same Y row; vertical dim text on the same X column.
                    perp_pen = 0.0
                    if dim.text_bbox is not None:
                        bx0, by0, bx1, by1 = dim.text_bbox
                        bw = max(1e-4, bx1 - bx0)
                        bh = max(1e-4, by1 - by0)
                        if bw >= 1.35 * bh:
                            perp_pen = 0.65 * abs(my - (by0 + by1) * 0.5)
                        elif bh >= 1.35 * bw:
                            perp_pen = 0.65 * abs(mx - (bx0 + bx1) * 0.5)
                    cost = d_box + 0.12 * d_mid + perp_pen
                    adj_edges[(mi, di)] = cost
                    lim_c = max_box_r + 0.12 * max_mid_r + 0.65 * max_mid_r + 10.0
                    if lim_c > marker_max_cost.get(mi, 0.0):
                        marker_max_cost[mi] = lim_c

        if not adj_edges:
            return

        # Connected-component decomposition of the bipartite graph
        m_to_d: Dict[int, List[int]] = {}
        d_to_m: Dict[int, List[int]] = {}
        for mi, di in adj_edges:
            m_to_d.setdefault(mi, []).append(di)
            d_to_m.setdefault(di, []).append(mi)

        def _hungarian_min_assign(cost_mat: List[List[float]]) -> List[int]:
            """Exact O(n^3) Kuhn-Munkres assignment for rectangular matrix (rows <= cols).
            Returns col_for_row[r] for each row r in 0..n_rows-1.
            """
            n_r = len(cost_mat)
            n_c = len(cost_mat[0])
            u = [0.0] * (n_r + 1)
            v = [0.0] * (n_c + 1)
            p = [0] * (n_c + 1)
            way = [0] * (n_c + 1)
            for i in range(1, n_r + 1):
                p[0] = i
                j0 = 0
                minv = [float("inf")] * (n_c + 1)
                used = [False] * (n_c + 1)
                while True:
                    used[j0] = True
                    i0 = p[j0]
                    delta = float("inf")
                    j1 = 0
                    row_i0 = cost_mat[i0 - 1]
                    for j in range(1, n_c + 1):
                        if not used[j]:
                            cur = row_i0[j - 1] - u[i0] - v[j]
                            if cur < minv[j]:
                                minv[j] = cur
                                way[j] = j0
                            if minv[j] < delta:
                                delta = minv[j]
                                j1 = j
                    for j in range(n_c + 1):
                        if used[j]:
                            u[p[j]] += delta
                            v[j] -= delta
                        else:
                            minv[j] -= delta
                    j0 = j1
                    if p[j0] == 0:
                        break
                while True:
                    j1 = way[j0]
                    p[j0] = p[j1]
                    j0 = j1
                    if j0 == 0:
                        break
            ans = [-1] * n_r
            for j in range(1, n_c + 1):
                if p[j] > 0:
                    ans[p[j] - 1] = j - 1
            return ans

        visited_m: set[int] = set()
        matched_pairs: List[Tuple[int, int]] = []
        for start_m in sorted(m_to_d.keys()):
            if start_m in visited_m:
                continue
            comp_m: List[int] = []
            comp_d_set: set[int] = set()
            queue_m = [start_m]
            visited_m.add(start_m)
            while queue_m:
                cm = queue_m.pop()
                comp_m.append(cm)
                for cd in m_to_d.get(cm, ()):
                    if cd not in comp_d_set:
                        comp_d_set.add(cd)
                        for nm in d_to_m.get(cd, ()):
                            if nm not in visited_m:
                                visited_m.add(nm)
                                queue_m.append(nm)
            comp_m.sort()
            comp_d = sorted(comp_d_set)
            # Fast path for singleton component
            if len(comp_m) == 1:
                mi0 = comp_m[0]
                best_di = min(comp_d, key=lambda d_i: adj_edges[(mi0, d_i)])
                matched_pairs.append((mi0, best_di))
                continue
            # Build matrix with n_m rows and (n_d + n_m) cols so any marker can remain
            # unmatched at cost = unmatched_sentinel instead of forcing an invalid far match.
            n_m = len(comp_m)
            n_d = len(comp_d)
            sentinel = max(marker_max_cost.get(m_i, 100.0) for m_i in comp_m) * 2.0
            forbid = sentinel * 10.0
            mat: List[List[float]] = []
            for r_i, mi_v in enumerate(comp_m):
                row = [adj_edges.get((mi_v, di_v), forbid) for di_v in comp_d]
                # Dummy unmatched columns (only own dummy column costs sentinel)
                dummy = [forbid] * n_m
                dummy[r_i] = sentinel
                mat.append(row + dummy)
            assign = _hungarian_min_assign(mat)
            for r_i, col_i in enumerate(assign):
                if 0 <= col_i < n_d:
                    mi_v = comp_m[r_i]
                    di_v = comp_d[col_i]
                    if (mi_v, di_v) in adj_edges:
                        matched_pairs.append((mi_v, di_v))

        for mi, di in matched_pairs:
            _, _, kind, lbl, _ = dedup_markers[mi]
            dim = dims[di]
            dim.is_critical_cpk = True
            dim.cpk_symbol = f"<{lbl}>" if kind == "HEX" else f"({lbl})"
            if not dim.cpk_marker:
                dim.cpk_marker = lbl

    # ------------------------------------------------------------------
    # Local Process Callout & Leader Extraction (GAP-07)
    # ------------------------------------------------------------------

    @staticmethod
    def _collect_leader_tips(msp) -> List[Tuple[Tuple[float, float], Tuple[float, float], bool]]:
        """Collect (tip_xy, tail_xy, is_directed) tuples from LEADER, MULTILEADER, and DIM polylines."""
        leaders: List[Tuple[Tuple[float, float], Tuple[float, float], bool]] = []
        for e in msp:
            et = e.dxftype()
            if et == "LEADER":
                try:
                    verts = [(float(v[0]), float(v[1])) for v in e.vertices]
                    if len(verts) >= 2:
                        leaders.append((verts[0], verts[-1], True))
                except Exception:
                    continue
            elif et == "MULTILEADER":
                try:
                    ctx_data = getattr(e, "context", None)
                    if ctx_data is not None and hasattr(ctx_data, "leaders"):
                        for ldr in ctx_data.leaders:
                            for line in getattr(ldr, "lines", []) or []:
                                vts = getattr(line, "vertices", []) or []
                                if vts:
                                    tip = (float(vts[0][0]), float(vts[0][1]))
                                    tail = (float(vts[-1][0]), float(vts[-1][1]))
                                    leaders.append((tip, tail, True))
                except Exception:
                    continue
            elif et == "LWPOLYLINE":
                lay_l = str(getattr(e.dxf, "layer", "") or "").lower()
                if not e.closed and any(tok in lay_l for tok in ("dim", "標註", "标注", "callout", "leader")):
                    try:
                        pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
                        if 2 <= len(pts) <= 4:
                            leaders.append((pts[0], pts[-1], False))
                    except Exception:
                        continue
        return leaders

    def _extract_text_callouts(
        self,
        msp,
        ctx: DrawingContextV3,
        texts: List[TextAnnotation2D],
        existing_dims: List[ParsedDimensionV3],
    ) -> List[ParsedDimensionV3]:
        """Universal extractor for view-area MTEXT/TEXT/LEADER/MULTILEADER callouts:
        1. Geometric chamfer/radius text callouts (C0.1, R0.2) -> ParsedDimensionV3.
        2. Local manufacturing/process/surface/feature callouts -> structured dicts on ctx.process_callouts:
           {"text": str, "x": float, "y": float, "leader_tip": [x, y] | None, "view_type": str, "layer": str}.
        Strictly excludes Title Block, REVISIONS table, General Tolerance table, and main NOTES block.
        """
        tb = ctx.title_block_bbox
        rev_b = ctx.revision_table_bbox
        notes_b = ctx.notes_bbox
        gtol_b = ctx.general_tol_bbox
        legend_b = ctx.legend_table_bbox
        frame_layers = set(ctx.frame_layers or [])
        leaders = self._collect_leader_tips(msp) if msp is not None else []

        existing_chamfers = {round(d.nominal_value, 2) for d in existing_dims if d.dimension_category == "CHAMFER"}
        existing_radii = {round(d.nominal_value, 2) for d in existing_dims if d.dimension_category == "RADIUS"}

        re_chamfer_txt = re.compile(
            r"^(?:(\d{1,2})\s*[-xX×*]\s*)?(?:C\s*(?:or\s*R\s*)?(\d*\.?\d+)|(\d*\.?\d+)\s*[xX×*]\s*45(?:\s*°|%%d)?)$",
            re.IGNORECASE,
        )
        re_radius_txt = re.compile(
            r"^(?:(\d{1,2})\s*[-xX×*]\s*)?R\s*(\d+\.\d+|[1-9]\d*(?:\.\d+)?)\s*(?:MAX\.?|MIN\.?|TYP\.?)?$",
            re.IGNORECASE,
        )
        re_proc_semantic = re.compile(
            r"(?:\bR[azy]\s*\d+(?:\.\d+)?[A-Za-z]?\b|"
            r"壓花|压花|KNURL|P\s*0\.\d+|NO\s*BURR|去毛邊|去毛刺|不可有毛邊|"
            r"鏡面|镜面|光面|霧面|雾面|咬花|粗糙度|拋光|抛光|噴砂|喷砂|陽極|阳极|電鍍|电镀|烤漆|噴塗|喷涂|遮噴|遮喷|塗裝|涂装|溢漆|熱處理|热处理|研磨|"
            r"反光點|反光点|補土槽|补土槽|凹下|凸字|凹字|字樣|字样|刻字|印字|雷雕|LOGO|深度\s*\d|"
            r"進膠|进胶|澆口|浇口|頂針|顶针|分模線|分模线|拔模|沉頭|攻牙|倒角|焊|鉚|"
            r"有效端|無效端|无效端|基準端|基准端|圓頭打扁|圆头打扁|平頭|平头|"
            r"HEATING\s*AREA|HEAT\s*DISSIP(?:ATION)?|熱源|热源|接觸面|接触面|條碼|条码|沿鰭片|沿鳍片|導熱膠片|导热胶片|"
            r"毛邊方向|毛刺方向|開口方向|开口方向|重力方向|出風方向|進風方向|BURR\s*DIR|GRAVITY|AIRFLOW|"
            r"^\d{1,2}\s*[*×xX\-]\s*[\u4e00-\u9fffA-Za-z])",
            re.IGNORECASE,
        )
        re_noise_text = re.compile(
            r"(?:^(?:NOTES?|備註|备注|REVISIONS?|TOLERANCE|RANGE|SHEET|SCALE|UNIT|DESIGN|CHECKED|APPROVAL|DATE|DRAWN|PART\s*NO|MODEL|TITLE|MATERIAL|PROPRIETARY|THIRD\s*ANGLE|3RD\s*ANGLE)\b|"
            r"^(?:R\d{2}|A[0-4]|1\s*:\s*\d+|\d+\s*:\s*1|MM|INCH)$|"
            r"^(?:量測點|量测点|FAI\s*量測|FAI\s*量测|主要尺寸|次要尺寸|重點尺寸|重点尺寸|關鍵尺寸|关键尺寸|檢驗項目|检验项目|檢查項目|检查项目|管制項目|管制项目|CPK|FAI|SPC)$|"
            r"^(?:[\d\.\+\-\s~～±/]+|(?:%%[pPcCdD])[\d\.]+)$|"
            r"Initial\s*Release|變更|發行|修正|更新|首件尺寸量測|禁用物質|RoHS)",
            re.IGNORECASE,
        )
        re_coating_allow = re.compile(r"(?:烤漆|噴塗|喷涂|塗裝|涂装|溢漆|PAINT|COAT)", re.IGNORECASE)

        out: List[ParsedDimensionV3] = []
        seen_local: set[Tuple[str, float]] = set()
        process_callouts: List[Dict[str, Any]] = []
        seen_proc_keys: set[str] = set()

        # Also extract MULTILEADER text directly if not already in `texts`
        extra_texts: List[Tuple[TextAnnotation2D, Optional[List[float]]]] = []
        if msp is not None:
            for e in msp:
                if e.dxftype() != "MULTILEADER":
                    continue
                try:
                    ctx_data = getattr(e, "context", None)
                    mtext_obj = getattr(ctx_data, "mtext", None) if ctx_data else None
                    if mtext_obj is None:
                        continue
                    raw = str(getattr(mtext_obj, "default_content", "") or "")
                    cleaned = _clean_mtext(raw)
                    loc = _pt_xy(getattr(mtext_obj, "insert", None))
                    if not cleaned or loc is None:
                        continue
                    tip_xy: Optional[List[float]] = None
                    for ldr in getattr(ctx_data, "leaders", []) or []:
                        for line in getattr(ldr, "lines", []) or []:
                            vts = getattr(line, "vertices", []) or []
                            if vts:
                                tip_xy = [round(float(vts[0][0]), 3), round(float(vts[0][1]), 3)]
                                break
                        if tip_xy:
                            break
                    extra_texts.append(
                        (
                            TextAnnotation2D(
                                text_clean=cleaned,
                                raw_text=raw,
                                x=loc[0],
                                y=loc[1],
                                layer=str(getattr(e.dxf, "layer", "") or ""),
                                height=float(getattr(mtext_obj, "char_height", 0.0) or 0.0),
                            ),
                            tip_xy,
                        )
                    )
                except Exception:
                    continue

        def _snap_arrow_dir(dx: float, dy: float) -> Optional[List[float]]:
            n = math.hypot(dx, dy)
            if n <= 1e-4:
                return None
            ux, uy = dx / n, dy / n
            # Snap to cardinal ±X / ±Y when within 10°
            if abs(ux) >= math.cos(math.radians(10.0)):
                return [1.0 if ux > 0.0 else -1.0, 0.0]
            if abs(uy) >= math.cos(math.radians(10.0)):
                return [0.0, 1.0 if uy > 0.0 else -1.0]
            return [round(ux, 4), round(uy, 4)]

        def _match_leader_tip_and_dir(
            tx: float, ty: float, th: float, text_len: int, is_dir_text: bool = False
        ) -> Tuple[Optional[List[float]], Optional[List[float]]]:
            if not leaders:
                return None, None
            est_w = max(th * 2.0, min(80.0, text_len * max(th, 2.0) * 0.6))
            max_r = max(48.0 if is_dir_text else 22.0, 5.0 * max(th, 2.5))
            best_tip: Optional[Tuple[float, float]] = None
            best_dir: Optional[List[float]] = None
            best_d = max_r
            tx_mid = tx + est_w * 0.5
            for tip, tail, is_directed in leaders:
                mx, my = 0.5 * (tip[0] + tail[0]), 0.5 * (tip[1] + tail[1])
                d_tail = min(math.hypot(tail[0] - tx, tail[1] - ty), math.hypot(tail[0] - tx_mid, tail[1] - ty))
                d_tip = min(math.hypot(tip[0] - tx, tip[1] - ty), math.hypot(tip[0] - tx_mid, tip[1] - ty))
                d_mid = min(math.hypot(mx - tx, my - ty), math.hypot(mx - tx_mid, my - ty)) if is_dir_text else 1e9
                if is_directed:
                    d_eff = min(d_tail, d_tip, d_mid) if is_dir_text else d_tail
                    if d_eff <= best_d:
                        best_d = d_eff
                        best_tip = tip
                        best_dir = _snap_arrow_dir(tip[0] - tail[0], tip[1] - tail[1])
                    elif (not is_dir_text) and d_tip <= best_d:
                        best_d = d_tip
                        best_tip = tip
                        best_dir = _snap_arrow_dir(tip[0] - tail[0], tip[1] - tail[1])
                else:
                    if d_tail <= best_d:
                        best_d = d_tail
                        best_tip = tip
                        best_dir = None
                    elif d_tip <= best_d:
                        best_d = d_tip
                        best_tip = tail
                        best_dir = None
            tip_out = [round(best_tip[0], 3), round(best_tip[1], 3)] if best_tip is not None else None
            return tip_out, best_dir

        def _match_leader_tip(tx: float, ty: float, th: float, text_len: int) -> Optional[List[float]]:
            tip_out, _ = _match_leader_tip_and_dir(tx, ty, th, text_len, is_dir_text=False)
            return tip_out

        combined_items: List[Tuple[TextAnnotation2D, Optional[List[float]]]] = [(t, None) for t in texts] + extra_texts

        for idx, (t, preset_tip) in enumerate(combined_items):
            # Exclude frame, signature, section layers (allow ECN only if semantic barcode/thermal/coating callout)
            if t.layer in frame_layers:
                continue
            lay_l = t.layer.lower()
            if any(tok in lay_l for tok in ("圖框", "图框", "簽名", "签名", "sign", "title", "border", "frame", "section", "剖面")):
                continue
            if "ecn" in lay_l and not re_proc_semantic.search(t.text_clean.strip()):
                continue
            # Exclude Title Block, Revisions table, General Tolerance table, Legend table, and main NOTES block
            if (
                _bbox_contains_pt(tb, t.x, t.y, pad=0.5)
                or _bbox_contains_pt(rev_b, t.x, t.y, pad=0.5)
                or _bbox_contains_pt(gtol_b, t.x, t.y, pad=0.5)
                or _bbox_contains_pt(legend_b, t.x, t.y, pad=0.5)
                or _bbox_contains_pt(notes_b, t.x, t.y, pad=1.0)
            ):
                continue

            txt = t.text_clean.strip()
            if not txt or len(txt) < 2 or len(txt) > 120:
                continue
            # Exclude numbered NOTES paragraphs and section/detail labels
            if re.match(r"^\d{1,2}\s*[\.、\)]", txt):
                continue
            if _RE_SECTION.search(txt) or _RE_DETAIL.search(txt):
                continue
            if re_noise_text.search(txt):
                continue
            if "無鹵" in txt and not re_coating_allow.search(txt):
                continue
            if self._is_valid_symbol_label(txt):
                continue
            if self._parse_range_bounds(txt) is not None:
                continue

            # 1. Geometric Chamfer leader callouts (e.g. "C or R0.1", "C0.3", "2-C0.5", "0.5x45°")
            m_ch = re_chamfer_txt.match(txt)
            if m_ch:
                pat_cnt = int(m_ch.group(1)) if m_ch.group(1) else 1
                ch_str = str(m_ch.group(2) or m_ch.group(3))
                val = float(ch_str)
                ch_dec = len(ch_str.split(".")[1]) if "." in ch_str else 0
                if 0.03 <= val <= 15.0 and round(val, 2) not in existing_chamfers and ("CHAMFER", round(val, 2)) not in seen_local:
                    seen_local.add(("CHAMFER", round(val, 2)))
                    out.append(
                        ParsedDimensionV3(
                            entity_handle=f"TXT_CH_{idx}",
                            dim_type="CHAMFER",
                            dimension_category="CHAMFER",
                            nominal_value=round(val, 4),
                            measured_value=round(val, 4),
                            prefix="C",
                            pattern_count=pat_cnt,
                            raw_text=t.raw_text,
                            clean_text=txt,
                            layer=t.layer,
                            is_reference=False,
                            is_critical_cpk=False,
                            cpk_marker="",
                            tol_mode="NONE",
                            fit_class=None,
                            upper_dev=None,
                            lower_dev=None,
                            tol_span=None,
                            tol_source="TEXT_CALLOUT",
                            is_explicit_tol=False,
                            points={"text_midpoint": [round(t.x, 4), round(t.y, 4)]},
                            dim_angle_deg=None,
                            dim_span_2d=round(val, 4),
                            dim_orientation="ALIGNED",
                            decimal_places=max(0, min(6, ch_dec)),
                        )
                    )
                continue

            # 2. Geometric Radius/Fillet leader callouts (e.g. "R0.2", "4-R0.5", excluding revision tags R00/R01)
            if re.match(r"^R0\d$", txt, re.IGNORECASE):
                continue
            m_rad = re_radius_txt.match(txt)
            if m_rad:
                pat_cnt = int(m_rad.group(1)) if m_rad.group(1) else 1
                rad_str = str(m_rad.group(2))
                val = float(rad_str)
                rad_dec = len(rad_str.split(".")[1]) if "." in rad_str else 0
                if 0.03 <= val <= 50.0 and round(val, 2) not in existing_radii and ("RADIUS", round(val, 2)) not in seen_local:
                    seen_local.add(("RADIUS", round(val, 2)))
                    out.append(
                        ParsedDimensionV3(
                            entity_handle=f"TXT_R_{idx}",
                            dim_type="RADIUS",
                            dimension_category="RADIUS",
                            nominal_value=round(val, 4),
                            measured_value=round(val, 4),
                            prefix="R",
                            pattern_count=pat_cnt,
                            raw_text=t.raw_text,
                            clean_text=txt,
                            layer=t.layer,
                            is_reference=False,
                            is_critical_cpk=False,
                            cpk_marker="",
                            tol_mode="NONE",
                            fit_class=None,
                            upper_dev=None,
                            lower_dev=None,
                            tol_span=None,
                            tol_source="TEXT_CALLOUT",
                            is_explicit_tol=False,
                            points={"text_midpoint": [round(t.x, 4), round(t.y, 4)]},
                            dim_angle_deg=None,
                            dim_span_2d=round(val * 2.0, 4),
                            dim_orientation="RADIUS",
                            decimal_places=max(0, min(6, rad_dec)),
                        )
                    )
                continue

            # 3. Local Manufacturing / Process / Surface / Feature Callouts (GAP-07)
            if len(txt) < 3:
                continue
            is_dir_callout = bool(
                re.search(r"(?:方向|BURR\s*DIR|GRAVITY|AIRFLOW)", txt, re.IGNORECASE)
            )
            if preset_tip is not None:
                leader_tip, arrow_dir_2d = preset_tip, None
            else:
                leader_tip, arrow_dir_2d = _match_leader_tip_and_dir(
                    t.x, t.y, t.height, len(txt), is_dir_text=is_dir_callout
                )
            has_semantic = bool(re_proc_semantic.search(txt))
            if (has_semantic or leader_tip is not None) and not re.search(
                r"(?:修正|更新|變更|發行|RELEASE|REV\.?|PROPRIETARY|CONFIDENTIAL)", txt, re.IGNORECASE
            ):
                # Skip plain person names (2-3 CJK chars with no digits/engineering tokens and no leader)
                if leader_tip is None and not has_semantic:
                    continue
                if re.fullmatch(r"[\u4e00-\u9fff]{2,3}", txt) and not has_semantic:
                    continue
                clean_proc = re.sub(r"%%[dD]", "°", txt)
                clean_proc = re.sub(r"%%[pP]", "±", clean_proc)
                clean_proc = re.sub(r"%%[cC]", "Ø", clean_proc)
                dedup_k = re.sub(r"\s+", "", clean_proc).lower()
                if dedup_k not in seen_proc_keys and len(process_callouts) < 20:
                    seen_proc_keys.add(dedup_k)
                    entry_pc: Dict[str, Any] = {
                        "text": clean_proc,
                        "x": round(t.x, 3),
                        "y": round(t.y, 3),
                        "leader_tip": leader_tip,
                        "view_type": "unknown",
                        "layer": t.layer,
                    }
                    if arrow_dir_2d is not None:
                        entry_pc["arrow_dir_2d"] = arrow_dir_2d
                    process_callouts.append(entry_pc)

        ctx.process_callouts = process_callouts
        return out

    @staticmethod
    def _lookup_iso_fit(nominal: float, fit_class: str) -> Optional[Tuple[float, float]]:
        """Lookup common ISO 286 shaft/hole fit deviations via V3 tolerance engine helper if available."""
        try:
            from drawing_v3_aag.engine.tolerance_engine import (
                lookup_iso_286,
            )
            res = lookup_iso_286(nominal, fit_class)
            if res:
                return (_norm_zero(res[0]), _norm_zero(res[1]))
        except Exception:
            pass
        return None
