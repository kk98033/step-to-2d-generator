"""V3 DXF Native Tolerance & Drawing Context Parser.

Key fixes over legacy dxf_tolerance_extractor.py:
1. Preserves exact signs on AutoCAD DIMTP / DIMTM (fixes dual-negative & dual-positive bug,
   and fixes the `dimtm == 0.0` Python `or` fallback bug).
2. Extracts Forcecon Title Block (TITLE, part_family, MATERIAL, material_process, drawn_by)
   and Notes / CPK / FAI / Section / Detail markers with their 2D coordinates.
3. Distinguishes critical CPK inspection markers like `(E)%%C<>` from reference dims `( <> )`,
   and properly classifies linear-drawn diameters (`%%C<>` / `Φ<>` / `dimpost`).
"""

from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import ezdxf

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
    section_labels: List[Dict[str, Any]] = field(default_factory=list)
    detail_labels: List[Dict[str, Any]] = field(default_factory=list)
    process_callouts: List[str] = field(default_factory=list)
    title_block_bbox: Optional[Tuple[float, float, float, float]] = None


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


# =============================================================================
# Rules for Part Family & Material Classification
# =============================================================================

# 4-tier Drawing Domain Gate (prevents labels, foams, wires, screws, PCBs, and final
# assembly envelopes from polluting single-part mechanical CAD tolerance recommendations).
_DOMAIN_NON_MECHANICAL_TOKENS: Tuple[str, ...] = (
    "泡棉", "棉貼片", "膠帶", "胶带", "背膠", "導熱膠", "矽膠片", "標籤", "标签", "貼紙", "贴纸", "條碼", "条码",
    "薄膜", "麥拉", "麦拉", "mylar", "導線", "导线", "線材", "线材", "端子", "連接器",
    "connector", "wire", "harness", "pcb", "pcba", "電路板", "格盤", "吸塑", "紙箱",
    "外箱", "內箱", "包裝", "包材", "說明書", "磁石", "磁鐵", "磁铁", "磁環", "magnet",
    "label", "tape", "foam", "film", "tray", "packing", "carton", "box", "絕緣片",
)

_DOMAIN_STANDARD_HARDWARE_TOKENS: Tuple[str, ...] = (
    "螺絲", "螺丝", "螺釘", "螺帽", "螺母", "螺栓", "screw", "bolt", "nut",
    "扣環", "扣环", "e環", "c環", "卡簧", "circlip", "e-ring", "c-ring",
    "彈簧", "弹簧", "spring", "墊片", "垫片", "華司", "华司", "軸受片",
    "washer", "gasket", "o-ring", "o環", "滾珠軸承", "滚珠轴承", "ball bearing",
    "鉚釘", "rivet", "銷釘",
)

_DOMAIN_ASSEMBLY_MODULE_TOKENS: Tuple[str, ...] = (
    "風扇成品", "风扇成品", "成品", "半成品", "風扇組合", "風扇總成", "定子組合", "定子",
    "磁鐵組合", "貼件組合", "錫銲組合", "錫焊組合", "烤漆組合", "鉚合組合", "線圈", "繞線",
    "馬達組合", "散熱器", "模組",
    "stator", "coil", "module", "fan assy",
)

_TITLE_FAMILY_RULES: List[Tuple[str, Tuple[str, ...], float]] = [
    ("SHAFT", ("軸心", "转轴", "轉軸", "主軸", "心軸", "shaft", "spindle"), 0.96),
    ("BUSHING", ("套筒", "壓環", "压环", "襯套", "軸套", "銅套", "bushing", "sleeve", "collar", "spacer"), 0.95),
    ("BEARING", ("含油軸承", "燒結軸承", "sintered bearing", "oilite", "含油"), 0.95),
    ("BLADE_IMPELLER", ("葉輪", "叶轮", "葉片", "叶片", "扇葉", "扇叶", "風葉", "impeller", "blade", "rotor", "轉子", "hub"), 0.95),
    ("COVER", ("上蓋", "上盖", "下蓋", "蓋板", "底蓋", "頂蓋", "鐵蓋", "鋁蓋", "背蓋", "蓋子", "cover", "lid", "cap", "plate", "dish"), 0.93),
    ("CASING", ("外殼", "外壳", "底殼", "下殼", "上殼", "底座", "馬達外殼", "馬達殼", "鐵殼", "鋁殼", "風扇殼", "框體", "風扇框", "casing", "frame", "housing", "shell", "case", "base"), 0.93),
    ("LAMINATION", ("矽鋼片", "硅钢片", "鐵芯", "铁芯", "lamination"), 0.94),
    ("BRACKET", ("支架", "固定座", "扣具", "彈片", "背板", "bracket", "clip", "holder", "retainer", "mount"), 0.90),
    ("HEATSINK", ("散熱片", "鰭片", "熱管", "導熱", "均溫板", "銅塊", "fin", "heatsink", "heatpipe", "heat pipe", "vapor", "thermal"), 0.92),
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
_RE_CPK_MARKER = re.compile(r"^\s*[\(\[]\s*([A-Za-z]{1,2}\d?|\d{1,2})\s*[\)\]]")
_RE_PATTERN_PREFIX = re.compile(r"(?:^|\s)(\d{1,2})\s*[-xX×*]\s*(?:%%[cC]|Φ|Ø|∅|R|M|C|\(|\d|<)")
_RE_PATTERN_SUFFIX = re.compile(r"[xX×*]\s*(\d{1,2})\s*$")
_RE_CHAMFER = re.compile(r"(?:^|\s)(?:C\s*(\d*\.?\d+)|(\d*\.?\d+)\s*[xX×*]\s*45)", re.IGNORECASE)
_RE_THREAD = re.compile(r"(?:^|\s)M(\d+(?:\.\d+)?)(?:\s*[xX×]\s*\d+(?:\.\d+)?)?(?![A-Za-z])")
_RE_SECTION = re.compile(r"(?:SECTION|SEC\.?|剖面)\s*([A-Z]\s*-\s*[A-Z]|[A-Z])", re.IGNORECASE)
_RE_DETAIL = re.compile(r"(?:DETAIL|局部放大|放大圖)\s*([A-Z0-9])?", re.IGNORECASE)


def _clean_mtext(text: str) -> str:
    if not text:
        return ""
    s = str(text)
    s = s.replace("\\P", " ").replace("\\p", " ")
    s = re.sub(r"\\f[^;]+;", "", s)
    s = re.sub(r"\\F[^;]+;", "", s)
    s = re.sub(r"\\H[^;]+;", "", s)
    s = re.sub(r"\\C\d+;", "", s)
    s = re.sub(r"\\W[^;]+;", "", s)
    s = re.sub(r"\\A\d+;", "", s)
    s = re.sub(r"\\px[^;]+;", "", s)
    s = re.sub(r"\\S([^;]+);", r" \1 ", s)
    s = s.replace("{", "").replace("}", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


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
    """Parse DXF context (Title Block/Notes/Sections) and all Dimensions cleanly."""

    def parse_file(
        self,
        dxf_path: str,
        step_path: str = "",
    ) -> Tuple[Any, DrawingContextV3, List[ParsedDimensionV3]]:
        doc = ezdxf.readfile(dxf_path)
        msp = doc.modelspace()
        texts = self._collect_texts(doc, msp)
        ctx = self._extract_drawing_context(dxf_path, step_path, texts)
        dims = self._extract_dimensions(msp, doc)
        callout_dims = self._extract_text_callouts(ctx, texts, dims)
        if callout_dims:
            dims.extend(callout_dims)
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
                if pt and raw.strip():
                    out.append(
                        TextAnnotation2D(
                            text_clean=_clean_mtext(raw),
                            raw_text=raw,
                            x=pt[0],
                            y=pt[1],
                            layer=str(getattr(e.dxf, "layer", "") or ""),
                            height=float(getattr(e.dxf, "height", 0.0) or 0.0),
                        )
                    )
            elif t == "MTEXT":
                raw = str(e.text if hasattr(e, "text") else getattr(e.dxf, "text", "") or "")
                pt = _pt_xy(getattr(e.dxf, "insert", None))
                if pt and raw.strip():
                    out.append(
                        TextAnnotation2D(
                            text_clean=_clean_mtext(raw),
                            raw_text=raw,
                            x=pt[0],
                            y=pt[1],
                            layer=str(getattr(e.dxf, "layer", "") or ""),
                            height=float(getattr(e.dxf, "char_height", 0.0) or 0.0),
                        )
                    )
            elif t == "INSERT":
                # Also collect ATTRIB entities attached to title-block inserts
                try:
                    for attrib in getattr(e, "attribs", []) or []:
                        raw = str(getattr(attrib.dxf, "text", "") or "")
                        pt = _pt_xy(getattr(attrib.dxf, "insert", None))
                        if pt and raw.strip():
                            out.append(
                                TextAnnotation2D(
                                    text_clean=_clean_mtext(raw),
                                    raw_text=raw,
                                    x=pt[0],
                                    y=pt[1],
                                    layer=str(getattr(attrib.dxf, "layer", "") or ""),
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

            # Extract explicit material snippet
            m_mat = re.search(r"(?:材料|材質|MATERIAL)\s*[:：]?\s*([^\n;。]{2,40})", s, re.IGNORECASE)
            if m_mat and not ctx.material_raw:
                ctx.material_raw = m_mat.group(1).strip()

            # Section / Detail labels with coordinates
            m_sec = _RE_SECTION.search(s)
            if m_sec and len(s) < 35:
                ctx.section_labels.append({"label": m_sec.group(0).strip(), "x": t.x, "y": t.y})
            m_det = _RE_DETAIL.search(s)
            if m_det and len(s) < 35:
                ctx.detail_labels.append({"label": m_det.group(0).strip(), "x": t.x, "y": t.y})

        ctx.notes_excerpt = " | ".join(notes_chunks[:4])[:500]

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
        return ctx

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
            "COVER", "CASING", "LAMINATION", "BRACKET", "HEATSINK",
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
                        elif bt == "TEXT":
                            s = str(getattr(be.dxf, "text", "") or "")
                            if s.strip():
                                parts.append(s)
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

        # Measurement:
        # CRITICAL: For ANGULAR dimensions, ezdxf's entity.get_measurement() recomputes an undirected/
        # opposite-quadrant angle (e.g. 160° instead of 20°, 350° instead of 10°, 315° instead of 45°),
        # whereas AutoCAD/Creo writes the exact true angle (in radians) into entity.dxf.actual_measurement!
        measured = 0.0
        if dim_type == "ANGULAR":
            am = getattr(entity.dxf, "actual_measurement", None)
            if am is not None:
                try:
                    am_f = float(am)
                    if math.isfinite(am_f) and 1e-6 < abs(am_f) <= 2.0 * math.pi + 0.02:
                        measured = math.degrees(abs(am_f))
                except Exception:
                    measured = 0.0
            if measured <= 1e-4:
                try:
                    measured = float(entity.get_measurement())
                except Exception:
                    measured = 0.0
        else:
            try:
                measured = float(entity.get_measurement())
            except Exception:
                measured = float(getattr(entity.dxf, "actual_measurement", 0.0) or 0.0)
        if not math.isfinite(measured):
            measured = 0.0

        # Read dimstyle overrides cleanly (NO `or` bug on 0.0!)
        dimpost = ""
        dimlfac = 1.0
        dimstyle_tol: Optional[Tuple[str, float, float, str]] = None
        try:
            ov = entity.override()
            dimpost = str(ov.get("dimpost", "") or "")
            lf = ov.get("dimlfac", 1.0)
            if lf is not None and float(lf) != 0.0:
                dimlfac = abs(float(lf))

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

        # CPK marker & Reference dimension detection (check both raw_text and rendered block text)
        cpk_marker = ""
        is_critical_cpk = False
        m_cpk = _RE_CPK_MARKER.search(clean_text) or (_RE_CPK_MARKER.search(block_clean_text) if block_clean_text else None)
        cpk_src = clean_text if _RE_CPK_MARKER.search(clean_text) else block_clean_text
        if m_cpk:
            candidate_mark = m_cpk.group(1)
            # Distinguish "(E)%%C<>" (CPK marker) from "(12.5)" (reference dim)
            remainder = cpk_src[m_cpk.end():].strip()
            if remainder:
                cpk_marker = candidate_mark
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

        # Pattern count (e.g. "4-%%C3.2", "4x Ø3.2", "9-40°", "6*(60°)", "2-M3")
        pattern_count = 1
        for pat_src in (stripped_no_cpk, block_no_cpk):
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
        text_plus_post = f"{stripped_no_cpk} {dimpost}"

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

        # Parse nominal value (override number ONLY if raw_text explicitly replaced <>; else use exact measured)
        nominal = abs(measured)
        if ((raw_text.strip() and "<>" not in raw_text) or nominal <= 1e-4) and stripped_no_cpk:
            # Look for explicit numeric value in text (e.g. "C0.3", "M3", "Ø3.00 h6")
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
            else:
                # Strip tolerance substrings first so we don't grab tolerance as nominal
                base_str = _RE_STACK.sub(" ", effective_raw)
                base_str = _RE_SYM.sub(" ", base_str)
                base_str = _RE_DUAL.sub(" ", base_str)
                base_str = _clean_mtext(base_str)
                if is_critical_cpk and m_cpk:
                    base_str = _RE_CPK_MARKER.sub("", base_str).strip()
                base_str = re.sub(r"^\d{1,2}\s*[-xX×*]\s*", "", base_str)
                m_num = re.search(r"(\d+(?:\.\d+)?)", base_str)
                if m_num:
                    try:
                        cand = float(m_num.group(1))
                        if cand > 0:
                            nominal = cand
                    except Exception:
                        pass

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

        # Geometry points & 2D span
        pts: Dict[str, List[float]] = {}
        for attr in ("defpoint", "defpoint2", "defpoint3", "defpoint4", "defpoint5", "text_midpoint"):
            xy = _pt_xy(getattr(entity.dxf, attr, None))
            if xy is not None:
                pts[attr] = [round(xy[0], 4), round(xy[1], 4)]

        dim_angle_deg: Optional[float] = None
        dim_span_2d = 0.0
        if "defpoint2" in pts and "defpoint3" in pts and dim_type in ("LINEAR", "ALIGNED"):
            dx = pts["defpoint3"][0] - pts["defpoint2"][0]
            dy = pts["defpoint3"][1] - pts["defpoint2"][1]
            # Respect dimension rotation angle if LINEAR (horizontal/vertical projection)
            rot = float(getattr(entity.dxf, "angle", 0.0) or 0.0) % 180.0
            if dim_type == "LINEAR":
                rad = math.radians(rot)
                ux, uy = math.cos(rad), math.sin(rad)
                dim_span_2d = abs(dx * ux + dy * uy)
                dim_angle_deg = round(rot, 1)
            else:
                dim_span_2d = math.hypot(dx, dy)
                if dim_span_2d > 1e-5:
                    dim_angle_deg = round(math.degrees(math.atan2(dy, dx)) % 180.0, 1)
        elif "defpoint" in pts and "defpoint4" in pts and dim_type in ("DIAMETER", "RADIUS"):
            dx = pts["defpoint4"][0] - pts["defpoint"][0]
            dy = pts["defpoint4"][1] - pts["defpoint"][1]
            dim_span_2d = math.hypot(dx, dy)
            if dim_type == "RADIUS":
                dim_span_2d *= 2.0

        # If dim_span_2d couldn't be computed cleanly, approximate with nominal / dimlfac
        if dim_span_2d < 1e-4:
            dim_span_2d = nominal / max(1e-4, dimlfac)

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
        )

    def _extract_text_callouts(
        self,
        ctx: DrawingContextV3,
        texts: List[TextAnnotation2D],
        existing_dims: List[ParsedDimensionV3],
    ) -> List[ParsedDimensionV3]:
        """Universal extractor for view-area MTEXT/TEXT leader callouts (chamfers like C0.1 / C or R0.1,
        fillets like R0.2 / 4-R0.5, and process callouts like Ra0.08S / NO BURR / 壓花 P0.5).
        Strictly excludes Title Block, REVISIONS table, and numbered NOTES paragraphs.
        """
        tb = ctx.title_block_bbox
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
        re_proc_rough = re.compile(r"\bR[azy]\s*\d+(?:\.\d+)?[A-Za-z]?\b", re.IGNORECASE)
        re_proc_knurl = re.compile(r"(?:壓花|压花|KNURL|P\s*0\.\d+)", re.IGNORECASE)
        re_proc_burr = re.compile(r"(?:NO\s*BURR|去毛邊|去毛刺|不可有毛邊)", re.IGNORECASE)

        out: List[ParsedDimensionV3] = []
        seen_local: set[Tuple[str, float]] = set()
        seen_proc: List[str] = []

        for idx, t in enumerate(texts):
            # Exclude Title Block region
            if tb is not None and tb[0] <= t.x <= tb[2] and tb[1] <= t.y <= tb[3]:
                continue
            txt = t.text_clean.strip()
            if not txt or len(txt) > 48:
                continue
            # Exclude numbered NOTES paragraphs and table headers
            if re.match(r"^\d{1,2}\s*[\.、\)]", txt) or any(
                k in txt.upper() for k in ("NOTES", "REVISIONS", "FORCECON", "TOLERANCE", "RANGE", "SHEET", "SCALE")
            ):
                continue

            # 1. Manufacturing / Process callouts (saved on DrawingContextV3 for reference/notes; skip revision logs)
            if (re_proc_rough.search(txt) or re_proc_burr.search(txt) or re_proc_knurl.search(txt)) and not re.search(
                r"(?:修正|更新|變更|發行|RELEASE|REV\.?)", txt, re.IGNORECASE
            ):
                clean_proc = re.sub(r"%%[dD]", "°", txt)
                if clean_proc not in seen_proc and len(seen_proc) < 8:
                    seen_proc.append(clean_proc)

            # 2. Geometric Chamfer leader callouts (e.g. "C or R0.1", "C0.3", "2-C0.5", "0.5x45°")
            m_ch = re_chamfer_txt.match(txt)
            if m_ch:
                pat_cnt = int(m_ch.group(1)) if m_ch.group(1) else 1
                val = float(m_ch.group(2) or m_ch.group(3))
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
                        )
                    )
                continue

            # 3. Geometric Radius/Fillet leader callouts (e.g. "R0.2", "4-R0.5", excluding revision tags R00/R01)
            if re.match(r"^R0\d$", txt, re.IGNORECASE):
                continue
            m_rad = re_radius_txt.match(txt)
            if m_rad:
                pat_cnt = int(m_rad.group(1)) if m_rad.group(1) else 1
                val = float(m_rad.group(2))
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
                        )
                    )

        ctx.process_callouts = seen_proc
        return out

    @staticmethod
    def _lookup_iso_fit(nominal: float, fit_class: str) -> Optional[Tuple[float, float]]:
        """Lookup common ISO 286 shaft/hole fit deviations via V3 tolerance engine helper if available."""
        try:
            from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.engine.tolerance_engine import (
                lookup_iso_286,
            )
            res = lookup_iso_286(nominal, fit_class)
            if res:
                return (_norm_zero(res[0]), _norm_zero(res[1]))
        except Exception:
            pass
        return None
