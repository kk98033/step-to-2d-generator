"""V4 Verified Parametric 2D Sheet DXF/SVG/PNG Generator.

Generates 1:1 mm native DXF drawings + CJK-verified SVG/PNG previews for simple
2D sheet, foam pad, thermal pad, mylar insulator, annular washer/gasket, and
label outline parts, followed by mandatory automated geometric & audit
verification (`verify_parametric_2d_sheet_dxf`).

Supported shapes:
- ``RECTANGLE``: ``length_mm``, ``width_mm``, optional ``corner_radius_mm``,
  optional ``thickness_mm``, optional circular ``holes=[(cx, cy, diameter_mm), ...]``.
- ``ANNULAR_RING``: ``outer_diameter_mm``, ``inner_diameter_mm`` (>= 0),
  optional ``bolt_circle_holes`` (`{pcd_mm, count, hole_diameter_mm, start_angle_deg}`)
  and/or explicit ``holes``.
- ``LABEL_OUTLINE``: rectangular (`length_mm`, `width_mm`, `corner_radius_mm`)
  or circular (`outer_diameter_mm`) outline.
  **STRICT MARKING GUARD**: NEVER copies legacy part numbers, customer barcodes,
  or safety marks unless ``engineer_confirmed_markings=True`` AND explicit
  user-supplied ``label_text_fields`` are passed; otherwise draws safe
  ``[待工程師確認料號]`` / ``[待確認條碼區]`` / ``[待確認安規標誌區]`` placeholders.

Verification gates (`verify_parametric_2d_sheet_dxf`):
1. ``ezdxf`` ``doc.audit()`` -> 0 errors and 0 fixes.
2. ``doc.units == ezdxf.units.MM`` (strict 1:1 mm modelspace).
3. Outer contour closed (`is_closed == True` or full `CIRCLE`) & bounding
   dimensions accurate within ``<= 0.01 mm``.
4. Every specified hole's center coordinate (``<= 0.01 mm``) and diameter
   (``<= 0.01 mm``) verified in modelspace `CIRCLE` entities + strictly inside
   the outer contour (and outside the inner bore for `ANNULAR_RING`).
5. Zero unconfirmed legacy part numbers, barcodes, or safety marks leaked.
6. Returns ``status = "GENERATED_VERIFIED"`` ONLY when ALL checks pass, plus
   explicit ``unknown_parameters_requiring_confirmation``.

Zero runtime imports from ``experimental_lab``.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import ezdxf

from .cjk_dxf_font_fix import (
    ensure_cjk_note_style,
    render_dxf_to_cjk_png,
    render_dxf_to_cjk_svg,
)

__all__ = [
    "SUPPORTED_SHAPES",
    "STATUS_GENERATED_VERIFIED",
    "STATUS_VERIFICATION_FAILED",
    "DIM_TOLERANCE_MM",
    "expand_expected_holes",
    "collect_unknown_parameters",
    "generate_parametric_2d_sheet",
    "verify_parametric_2d_sheet_dxf",
]

SUPPORTED_SHAPES = ("RECTANGLE", "ANNULAR_RING", "LABEL_OUTLINE")
STATUS_GENERATED_VERIFIED = "GENERATED_VERIFIED"
STATUS_VERIFICATION_FAILED = "VERIFICATION_FAILED"
DIM_TOLERANCE_MM = 0.01

_RE_LEGACY_PART_NO = re.compile(r"(?<![A-Za-z0-9])[0-9][A-Z][A-Z0-9]{7,12}(?:-[A-Z]\d{2})?(?![A-Za-z0-9])")
_RE_UNCONFIRMED_SAFETY_MARK = re.compile(
    r"(?<![A-Za-z0-9])(?:UL|cUL|CE|UKCA|TUV|TÜV|CCC|CSA|FCC|PSE|WEEE|EAC|KC|BSMI)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_UNCONFIRMED_BARCODE = re.compile(
    r"(?:BARCODE\s*[:：=]\s*[A-Za-z0-9\-_]{4,}|EAN-?13|CODE-?128|DATA\s*MATRIX|S/N\s*[:：]\s*[A-Za-z0-9\-]{4,})",
    re.IGNORECASE,
)


def _utc_date_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _normalize_hole_entry(h: Any) -> Tuple[float, float, float]:
    if isinstance(h, dict):
        cx = float(h.get("cx", h.get("x", 0.0)))
        cy = float(h.get("cy", h.get("y", 0.0)))
        dia = float(h.get("diameter_mm", h.get("diameter", h.get("d", 0.0))))
        return (cx, cy, dia)
    if isinstance(h, (list, tuple)) and len(h) >= 3:
        return (float(h[0]), float(h[1]), float(h[2]))
    raise ValueError(f"Invalid hole specification: {h!r}")


def expand_expected_holes(spec: Dict[str, Any]) -> List[Tuple[float, float, float]]:
    """Expand explicit `holes` and optional `bolt_circle_holes` into `(cx, cy, diameter_mm)` list."""
    out: List[Tuple[float, float, float]] = []
    for h in spec.get("holes") or ():
        cx, cy, dia = _normalize_hole_entry(h)
        if dia <= 0.0:
            raise ValueError(f"Hole diameter must be > 0, got {dia}")
        out.append((cx, cy, dia))

    bc = spec.get("bolt_circle_holes")
    if isinstance(bc, dict) and int(bc.get("count") or 0) > 0:
        cnt = int(bc["count"])
        pcd = float(bc.get("pcd_mm") or 0.0)
        dia = float(bc.get("hole_diameter_mm") or 0.0)
        start_deg = float(bc.get("start_angle_deg") or 0.0)
        if pcd <= 0.0 or dia <= 0.0:
            raise ValueError("bolt_circle_holes requires positive pcd_mm and hole_diameter_mm")
        r_pcd = pcd / 2.0
        for i in range(cnt):
            ang = math.radians(start_deg + (360.0 * i) / cnt)
            out.append((r_pcd * math.cos(ang), r_pcd * math.sin(ang), dia))
    return out


def collect_unknown_parameters(spec: Dict[str, Any]) -> List[str]:
    """Identify all engineering parameters not explicitly supplied and requiring engineer confirmation."""
    shape_type = str(spec.get("shape_type") or "RECTANGLE").strip().upper()
    unknown: List[str] = []

    if spec.get("thickness_mm") is None or float(spec.get("thickness_mm") or 0.0) <= 0.0:
        unknown.append("片材總厚度 T (mm)")
    if not str(spec.get("thickness_tolerance") or "").strip():
        unknown.append("厚度公差 (例如 ±0.10 mm)")
    if not str(spec.get("material") or "").strip():
        unknown.append("基材材質與硬度/壓縮率規格")
    if not str(spec.get("adhesive") or "").strip():
        unknown.append("背膠型號與厚度 (如無背膠請註明無背膠)")
    if not str(spec.get("release_liner_direction") or "").strip():
        unknown.append("離型紙捲向 / 撕手方向")
    if not str(spec.get("peel_strength") or "").strip():
        unknown.append("背膠剝離強度 / 持黏力規範")

    if shape_type == "LABEL_OUTLINE":
        if not bool(spec.get("engineer_confirmed_markings", False)):
            unknown.append("標籤料號/條碼/安規標誌內容 (尚未經工程師確認)")
        if not str(spec.get("print_ink") or "").strip():
            unknown.append("印刷油墨耐溫與耐溶劑擦拭規範")

    return list(dict.fromkeys(unknown))


def _setup_sheet_doc(ref_span: float) -> Tuple[ezdxf.document.Drawing, str]:
    """Create a clean R2010 1:1 mm DXF document with industrial CAD layers & CJK style."""
    doc = ezdxf.new("R2010", setup=True)
    doc.units = ezdxf.units.MM

    lt_scale = max(0.35, min(ref_span / 60.0, 2.5))
    for name, desc, pattern in (
        ("V4_CENTER", "Center dash-dot line", [8.0 * lt_scale, 4.8 * lt_scale, -1.1 * lt_scale, 1.0 * lt_scale, -1.1 * lt_scale]),
        ("V4_DASHED", "Dashed placeholder line", [3.0 * lt_scale, 1.8 * lt_scale, -1.2 * lt_scale]),
    ):
        if name not in doc.linetypes:
            doc.linetypes.add(name, pattern=pattern, description=desc)

    layers = [
        ("VISIBLE", 7, "CONTINUOUS", 35),
        ("CENTER", 1, "V4_CENTER", 18),
        ("DIM", 4, "CONTINUOUS", 18),
        ("MARKING_PLACEHOLDER", 2, "V4_DASHED", 18),
        ("MARKING_CONFIRMED", 3, "CONTINUOUS", 25),
        ("BORDER", 7, "CONTINUOUS", 35),
        ("TITLE", 7, "CONTINUOUS", 18),
    ]
    for lname, color, ltype, lw in layers:
        if lname in doc.layers:
            lyr = doc.layers.get(lname)
            lyr.dxf.color = color
            lyr.dxf.linetype = ltype
            lyr.dxf.lineweight = lw
        else:
            doc.layers.add(lname, color=color, linetype=ltype, lineweight=lw)

    cjk_style = ensure_cjk_note_style(doc, "CJK_NOTE")
    return doc, cjk_style


def _create_sheet_dimstyle(doc: ezdxf.document.Drawing, style_name: str, txt_h: float, text_style: str) -> str:
    if style_name in doc.dimstyles:
        ds = doc.dimstyles.get(style_name)
    else:
        ds = doc.dimstyles.new(style_name)
    ds.dxf.dimtxt = round(txt_h, 3)
    ds.dxf.dimasz = round(txt_h * 0.72, 3)
    ds.dxf.dimexo = round(txt_h * 0.45, 3)
    ds.dxf.dimexe = round(txt_h * 0.65, 3)
    ds.dxf.dimgap = round(txt_h * 0.35, 3)
    ds.dxf.dimdec = 2
    ds.dxf.dimdsep = ord(".")
    ds.dxf.dimzin = 0
    ds.dxf.dimtad = 1  # text above dim line
    ds.dxf.dimtih = 0
    ds.dxf.dimtoh = 0
    ds.dxf.dimtxsty = text_style
    ds.dxf.dimclrd = 4
    ds.dxf.dimclre = 4
    ds.dxf.dimclrt = 4
    return style_name


def _draw_rounded_rect_lwpolyline(
    msp: Any,
    length_mm: float,
    width_mm: float,
    corner_radius_mm: float,
    layer: str = "VISIBLE",
) -> None:
    """Draw a single closed exact 1:1 mm rectangle (with optional exact circular-arc corners)."""
    L = float(length_mm)
    W = float(width_mm)
    R = float(corner_radius_mm or 0.0)
    if R < 0.0:
        raise ValueError("corner_radius_mm cannot be negative")
    if R > 0.0 and 2.0 * R >= min(L, W) - 1e-6:
        raise ValueError(f"corner_radius_mm ({R}) must be strictly less than half of min(L, W)")

    if R <= 1e-6:
        pts = [(0.0, 0.0), (L, 0.0), (L, W), (0.0, W)]
        msp.add_lwpolyline(pts, close=True, dxfattribs={"layer": layer})
    else:
        bulge_90 = math.tan(math.pi / 8.0)  # exact quarter-circle CCW bulge
        pts = [
            (R, 0.0, 0.0),
            (L - R, 0.0, bulge_90),
            (L, R, 0.0),
            (L, W - R, bulge_90),
            (L - R, W, 0.0),
            (R, W, bulge_90),
            (0.0, W - R, 0.0),
            (0.0, R, bulge_90),
        ]
        msp.add_lwpolyline(pts, format="xyb", close=True, dxfattribs={"layer": layer})


def _draw_crosshair(msp: Any, cx: float, cy: float, radius: float, overhang: float) -> None:
    ext = radius + overhang
    msp.add_line((cx - ext, cy), (cx + ext, cy), dxfattribs={"layer": "CENTER"})
    msp.add_line((cx, cy - ext), (cx, cy + ext), dxfattribs={"layer": "CENTER"})


def _validate_spec_preconditions(spec: Dict[str, Any]) -> Tuple[str, List[Tuple[float, float, float]]]:
    """Validate geometric sanity of input spec before drawing."""
    shape_type = str(spec.get("shape_type") or "RECTANGLE").strip().upper()
    if shape_type not in SUPPORTED_SHAPES:
        raise ValueError(f"Unsupported shape_type '{shape_type}'; expected one of {SUPPORTED_SHAPES}")

    holes = expand_expected_holes(spec)

    if shape_type == "RECTANGLE" or (shape_type == "LABEL_OUTLINE" and spec.get("length_mm") is not None):
        L = float(spec.get("length_mm") or 0.0)
        W = float(spec.get("width_mm") or 0.0)
        R = float(spec.get("corner_radius_mm") or 0.0)
        if L <= 0.0 or W <= 0.0:
            raise ValueError("length_mm and width_mm must be > 0")
        if R < 0.0 or (R > 0.0 and 2.0 * R >= min(L, W)):
            raise ValueError("Invalid corner_radius_mm for rectangle extents")
        for cx, cy, dia in holes:
            hr = dia / 2.0
            if cx - hr <= 0.01 or cx + hr >= L - 0.01 or cy - hr <= 0.01 or cy + hr >= W - 0.01:
                raise ValueError(
                    f"Hole ({cx:.2f}, {cy:.2f}, Ø{dia:.2f}) violates rectangle outer boundary [0..{L:.2f}]x[0..{W:.2f}]"
                )
    else:
        od = float(spec.get("outer_diameter_mm") or 0.0)
        id_v = float(spec.get("inner_diameter_mm") or 0.0)
        if od <= 0.0:
            raise ValueError("outer_diameter_mm must be > 0")
        if id_v < 0.0 or id_v >= od - 0.02:
            raise ValueError("inner_diameter_mm must be >= 0 and strictly smaller than outer_diameter_mm")
        ro = od / 2.0
        ri = id_v / 2.0
        for cx, cy, dia in holes:
            hr = dia / 2.0
            dist = math.hypot(cx, cy)
            if dist + hr >= ro - 0.01:
                raise ValueError(f"Hole ({cx:.2f}, {cy:.2f}, Ø{dia:.2f}) escapes outer diameter Ø{od:.2f}")
            if ri > 0.0 and dist - hr <= ri + 0.01:
                raise ValueError(f"Hole ({cx:.2f}, {cy:.2f}, Ø{dia:.2f}) intersects inner bore Ø{id_v:.2f}")

    return shape_type, holes


def _add_clean_mtext(
    msp: Any,
    text: str,
    insert: Tuple[float, float],
    *,
    char_height: float,
    width: float,
    layer: str,
    style: str,
    attachment_point: int = 1,  # 1 = TOP_LEFT
) -> Any:
    mt = msp.add_mtext(
        text,
        dxfattribs={
            "layer": layer,
            "style": style,
            "char_height": round(char_height, 3),
            "width": 0.0 if width <= 0.0 else round(max(width, char_height * 4.0), 3),
            "attachment_point": attachment_point,
            "line_spacing_factor": 1.18,
        },
    )
    mt.set_location(insert=insert, attachment_point=attachment_point)
    return mt


def _draw_label_markings(
    msp: Any,
    *,
    is_circular: bool,
    bounds: Tuple[float, float, float, float],
    spec: Dict[str, Any],
    cjk_style: str,
) -> None:
    """Draw safe marking placeholder zones (or strictly engineer-confirmed user markings)."""
    x0, y0, x1, y1 = bounds
    w = x1 - x0
    h = y1 - y0
    cx = 0.5 * (x0 + x1)
    cy = 0.5 * (y0 + y1)

    confirmed = bool(spec.get("engineer_confirmed_markings", False))
    user_fields = spec.get("label_text_fields") if isinstance(spec.get("label_text_fields"), dict) else None

    if is_circular:
        r_inner = min(w, h) * 0.42
        msp.add_circle((cx, cy), r_inner, dxfattribs={"layer": "MARKING_PLACEHOLDER"})
        inner_w = r_inner * 1.45
        inner_h = r_inner * 1.20
    else:
        inset_x = max(0.8, min(w * 0.08, 3.0))
        inset_y = max(0.8, min(h * 0.10, 2.5))
        ix0, iy0, ix1, iy1 = x0 + inset_x, y0 + inset_y, x1 - inset_x, y1 - inset_y
        msp.add_lwpolyline(
            [(ix0, iy0), (ix1, iy0), (ix1, iy1), (ix0, iy1)],
            close=True,
            dxfattribs={"layer": "MARKING_PLACEHOLDER"},
        )
        inner_w = max(2.0, ix1 - ix0 - 1.0)
        inner_h = max(2.0, iy1 - iy0 - 0.8)

    if confirmed and user_fields:
        lines: List[str] = []
        for key in ("part_no_text", "barcode_text", "safety_marks"):
            val = str(user_fields.get(key) or "").strip()
            if val:
                lines.append(val)
        for extra in user_fields.get("custom_lines") or ():
            s = str(extra or "").strip()
            if s:
                lines.append(s)
        if not lines:
            lines = ["[已確認空白標籤]"]
        layer = "MARKING_CONFIRMED"
    else:
        # STRICT GUARD: NEVER copy legacy part numbers, barcodes, or safety marks!
        lines = ["[待工程師確認料號]", "[待確認條碼區]"]
        if inner_h >= 6.0:
            lines.append("[待確認安規標誌區]")
        layer = "MARKING_PLACEHOLDER"

    # Compute crisp font height that strictly fits inside the inner placeholder zone with margin
    max_units = max(_visual_text_units(ln) for ln in lines)
    h_by_height = (inner_h / max(1, len(lines))) * 0.46
    h_by_width = (inner_w * 0.86) / max(4.0, max_units)
    char_h = max(0.55, min(h_by_height, h_by_width, 3.0))
    step_y = char_h * 1.55
    total_block_h = step_y * (len(lines) - 1)
    start_y = cy + 0.5 * total_block_h

    for idx, ln in enumerate(lines):
        ly = start_y - idx * step_y
        _add_clean_mtext(
            msp,
            ln,
            (cx, ly),
            char_height=char_h,
            width=inner_w * 0.96,
            layer=layer,
            style=cjk_style,
            attachment_point=5,  # MIDDLE_CENTER
        )


def _visual_text_units(text: str) -> float:
    """Estimate character advance width in `char_height` units (CJK wide=1.22, ASCII=0.68)."""
    units = 0.0
    for ch in str(text or ""):
        units += 1.22 if ord(ch) > 0x7F else 0.68
    return units


_CJK_NO_LINE_START = frozenset("、。，；：！？）)】》」』,.!?;:)]}")


def _wrap_cjk_line(text: str, max_units: float) -> List[str]:
    """Deterministically wrap mixed CJK/ASCII lines with CJK punctuation Kinsoku guard."""
    if not text:
        return [""]
    lines: List[str] = []
    cur = ""
    cur_u = 0.0
    for ch in text:
        w = 1.22 if ord(ch) > 0x7F else 0.68
        if cur and cur_u + w > max_units:
            # Avoid starting a continuation line with CJK closing/enumeration punctuation
            if ch in _CJK_NO_LINE_START:
                lines.append((cur + ch).rstrip())
                cur = ""
                cur_u = 0.0
                continue
            lines.append(cur.rstrip())
            cur = ch.lstrip()
            cur_u = _visual_text_units(cur)
        else:
            cur += ch
            cur_u += w
    if cur:
        lines.append(cur.rstrip())
    return lines or [""]


def _sanitize_unconfirmed_text(text: str, *, engineer_confirmed_markings: bool) -> str:
    """Strip unconfirmed legacy part numbers, barcodes, and safety marks from unconfirmed text."""
    s = str(text or "").strip()
    if not s or engineer_confirmed_markings:
        return s
    s = _RE_LEGACY_PART_NO.sub("[待確認料號]", s)
    s = _RE_UNCONFIRMED_BARCODE.sub("[待確認條碼]", s)
    s = _RE_UNCONFIRMED_SAFETY_MARK.sub("[待確認安規]", s)
    return s


def _draw_sheet_border_notes_and_titleblock(
    msp: Any,
    *,
    part_bounds: Tuple[float, float, float, float],
    spec: Dict[str, Any],
    unknown_params: Sequence[str],
    cjk_style: str,
    dim_txt_h: float,
    dim_off: float,
    dim_step: float,
    has_holes: bool,
    ref_span: float,
) -> None:
    """Draw a balanced, zero-overlap industrial frame, engineering notes panel, and title block."""
    px0, py0, px1, py1 = part_bounds
    pw = px1 - px0

    note_h = max(1.15, min(dim_txt_h * 0.72, 2.5))
    left_pad = max(dim_off * 1.9, dim_txt_h * 7.5, ref_span * 0.36)
    right_pad = max(dim_off + (dim_step if has_holes else 0.0) + dim_txt_h * 8.5, ref_span * 0.56)
    # Guarantee generous gap between top outer dimension rail and top view header text
    top_pad = max(
        dim_off + (dim_step if has_holes else 0.0) + dim_txt_h * 3.8 + note_h * 3.2,
        ref_span * 0.44,
    )
    bot_gap = max(dim_off * 1.55 + (dim_txt_h * 3.5 if has_holes else dim_txt_h * 1.2), ref_span * 0.28)

    # Compose clean engineering notes
    shape_type = str(spec.get("shape_type") or "RECTANGLE").upper()
    confirmed_markings = bool(spec.get("engineer_confirmed_markings", False))
    thick = spec.get("thickness_mm")
    mat_str = _sanitize_unconfirmed_text(
        str(spec.get("material") or "[待工程師確認材質]"),
        engineer_confirmed_markings=confirmed_markings,
    )
    adh_str = _sanitize_unconfirmed_text(
        str(spec.get("adhesive") or "[待確認背膠/無背膠]"),
        engineer_confirmed_markings=confirmed_markings,
    )
    part_name = _sanitize_unconfirmed_text(
        str(spec.get("part_name") or f"2D_{shape_type}"),
        engineer_confirmed_markings=confirmed_markings,
    )

    raw_note_lines: List[str] = [
        "工程備註 (NOTES) — 單位: mm | 比例: 1:1 (Model Space)",
        f"1. 材質: {mat_str}；背膠: {adh_str}。",
    ]
    if thick is not None and float(thick) > 0:
        tol_t = str(spec.get("thickness_tolerance") or "公差待確認").strip()
        raw_note_lines.append(f"2. 標稱厚度: T = {float(thick):.2f} mm ({tol_t})；外形未註明公差依一般公差執行。")
    else:
        raw_note_lines.append("2. 標稱厚度: [待工程師確認厚度與公差]；外形未註明公差依一般公差執行。")

    if shape_type == "LABEL_OUTLINE":
        if confirmed_markings:
            raw_note_lines.append("3. 標籤印刷內容已由工程師明確核定，請依圖面核定字樣製作。")
        else:
            raw_note_lines.append("3. 標籤料號/條碼/安規標誌為預留佔位區，未經工程師確認禁止沿用歷史舊圖。")
    else:
        raw_note_lines.append("3. 須符合 RoHS 2.0 環保規範；切邊平整不得有殘膠、破損或毛刺。")

    if unknown_params:
        preview_unknown = "、".join(list(unknown_params)[:3])
        extra_cnt = max(0, len(unknown_params) - 3)
        suffix = f" 等共 {len(unknown_params)} 項" if extra_cnt > 0 else ""
        raw_note_lines.append(f"4. 待工程師確認項目: {preview_unknown}{suffix}。")

    for extra_n in (spec.get("notes") or ())[:2]:
        s = _sanitize_unconfirmed_text(
            str(extra_n or ""),
            engineer_confirmed_markings=confirmed_markings,
        )
        if s:
            raw_note_lines.append(f"• {s}")

    # Compute sheet width first so we know exact Notes column width for deterministic line wrapping
    frame_gap = max(0.8, min(ref_span * 0.02, 2.5))
    min_sheet_w = max(pw + left_pad + right_pad, note_h * 78.0, ref_span * 2.15)
    cx_part = 0.5 * (px0 + px1)
    sx0 = min(px0 - left_pad, cx_part - 0.5 * min_sheet_w)
    sx1 = sx0 + max(min_sheet_w, (px1 + right_pad) - sx0)
    bx0, bx1 = sx0 + frame_gap, sx1 - frame_gap

    tb_split_x = bx0 + (bx1 - bx0) * 0.60
    pad_n = note_h * 1.15
    note_char_h = note_h * 0.86
    note_col_w = (tb_split_x - bx0) - 2.0 * pad_n
    max_line_units = max(16.0, (note_col_w / max(note_char_h, 0.5)) * 0.86)

    wrapped_notes: List[str] = []
    for ln in raw_note_lines:
        wrapped_notes.extend(_wrap_cjk_line(ln, max_line_units))

    line_step = note_char_h * 1.56
    panel_h = max(len(wrapped_notes) * line_step + 2.2 * pad_n, note_h * 14.5, ref_span * 0.36)

    sy1 = py1 + top_pad
    panel_top_y = py0 - bot_gap
    sy0 = panel_top_y - panel_h
    by0, by1 = sy0 + frame_gap, sy1 - frame_gap

    # Outer border + inner neat margin
    msp.add_lwpolyline([(sx0, sy0), (sx1, sy0), (sx1, sy1), (sx0, sy1)], close=True, dxfattribs={"layer": "BORDER"})
    msp.add_lwpolyline([(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)], close=True, dxfattribs={"layer": "BORDER"})

    # Top view header label (cleanly separated from top dimension rail!)
    header_y = by1 - note_h * 1.1
    _add_clean_mtext(
        msp,
        f"參數化 2D 片材工程圖  |  {part_name}  ({shape_type})  |  1:1 mm",
        (bx0 + pad_n, header_y),
        char_height=note_h * 1.05,
        width=0.0,
        layer="TITLE",
        style=cjk_style,
        attachment_point=1,
    )

    # Bottom divider separating drawing viewport from Notes (left 60%) & Title Block (right 40%)
    msp.add_line((bx0, panel_top_y), (bx1, panel_top_y), dxfattribs={"layer": "TITLE"})
    msp.add_line((tb_split_x, by0), (tb_split_x, panel_top_y), dxfattribs={"layer": "TITLE"})

    # Left bottom: Engineering Notes rendered line-by-line (width=0 prevents DXF double-wrap overlap!)
    for idx, wline in enumerate(wrapped_notes):
        ly = (panel_top_y - pad_n) - idx * line_step
        _add_clean_mtext(
            msp,
            wline,
            (bx0 + pad_n, ly),
            char_height=note_char_h,
            width=0.0,
            layer="TITLE",
            style=cjk_style,
            attachment_point=1,
        )

    # Right bottom: Structured 4-row CAD Title Block
    tb_w = bx1 - tb_split_x
    tb_h = panel_top_y - by0
    row_h = tb_h / 4.0
    for r_i in range(1, 4):
        ry = by0 + r_i * row_h
        msp.add_line((tb_split_x, ry), (bx1, ry), dxfattribs={"layer": "TITLE"})

    tb_mid_x = tb_split_x + tb_w * 0.48
    msp.add_line((tb_mid_x, by0), (tb_mid_x, by0 + 2.0 * row_h), dxfattribs={"layer": "TITLE"})

    def _tb_cell(text: str, x_left: float, y_top: float, cell_w: float, scale: float = 0.90) -> None:
        avail_w = max(cell_w - note_h * 1.4, note_h * 4.0)
        base_h = note_h * scale
        # Auto-fit single-line text neatly inside cell width without overflowing
        vis_u = max(1.0, _visual_text_units(text))
        fit_h = min(base_h, (avail_w * 0.94) / vis_u, row_h * 0.46)
        fit_h = max(note_h * 0.62, fit_h)
        _add_clean_mtext(
            msp,
            text,
            (x_left + note_h * 0.7, y_top - row_h * 0.5),
            char_height=fit_h,
            width=avail_w,
            layer="TITLE",
            style=cjk_style,
            attachment_point=4,  # MIDDLE_LEFT
        )

    _tb_cell(f"品名: {part_name}", tb_split_x, panel_top_y, tb_w, scale=0.98)
    _tb_cell(f"型態: {shape_type}  |  材質: {mat_str}", tb_split_x, panel_top_y - row_h, tb_w, scale=0.86)
    _tb_cell("單位: mm", tb_split_x, panel_top_y - 2.0 * row_h, tb_mid_x - tb_split_x, scale=0.86)
    _tb_cell("比例: 1:1", tb_mid_x, panel_top_y - 2.0 * row_h, bx1 - tb_mid_x, scale=0.86)
    _tb_cell(f"日期: {_utc_date_str()}", tb_split_x, panel_top_y - 3.0 * row_h, tb_mid_x - tb_split_x, scale=0.84)
    _tb_cell("驗證: V4 參數化自動稽核", tb_mid_x, panel_top_y - 3.0 * row_h, bx1 - tb_mid_x, scale=0.84)


def generate_parametric_2d_sheet(
    spec: Dict[str, Any],
    out_dir: str | Path,
    *,
    stem: Optional[str] = None,
    render_visuals: bool = True,
) -> Dict[str, Any]:
    """Generate a 1:1 mm parametric 2D sheet DXF (+ CJK SVG/PNG) and run full automated verification."""
    shape_type, holes = _validate_spec_preconditions(spec)
    is_circular = shape_type == "ANNULAR_RING" or (
        shape_type == "LABEL_OUTLINE" and spec.get("length_mm") is None
    )

    if is_circular:
        od = float(spec["outer_diameter_mm"])
        id_v = float(spec.get("inner_diameter_mm") or 0.0)
        ro = od / 2.0
        part_bounds = (-ro, -ro, ro, ro)
        ref_span = max(od, 20.0)
    else:
        L = float(spec["length_mm"])
        W = float(spec["width_mm"])
        R = float(spec.get("corner_radius_mm") or 0.0)
        part_bounds = (0.0, 0.0, L, W)
        ref_span = max(L, W, 20.0)

    dim_txt_h = max(1.3, min(ref_span * 0.04, 4.2))
    dim_off = max(dim_txt_h * 2.8, ref_span * 0.14)
    dim_step = dim_txt_h * 2.4

    doc, cjk_style = _setup_sheet_doc(ref_span)
    dimstyle = _create_sheet_dimstyle(doc, "V4_SHEET_DIM", dim_txt_h, cjk_style)
    msp = doc.modelspace()

    # 1. Draw exact 1:1 mm part geometry on VISIBLE + centerlines on CENTER
    if is_circular:
        msp.add_circle((0.0, 0.0), ro, dxfattribs={"layer": "VISIBLE"})
        if id_v > 0.0:
            msp.add_circle((0.0, 0.0), id_v / 2.0, dxfattribs={"layer": "VISIBLE"})
        _draw_crosshair(msp, 0.0, 0.0, ro, max(1.5, ref_span * 0.06))

        bc = spec.get("bolt_circle_holes")
        if isinstance(bc, dict) and int(bc.get("count") or 0) > 0 and float(bc.get("pcd_mm") or 0.0) > 0:
            msp.add_circle((0.0, 0.0), float(bc["pcd_mm"]) / 2.0, dxfattribs={"layer": "CENTER"})

        for cx, cy, dia in holes:
            hr = dia / 2.0
            msp.add_circle((cx, cy), hr, dxfattribs={"layer": "VISIBLE"})
            _draw_crosshair(msp, cx, cy, hr, max(0.8, hr * 0.45))

        # Outside-body dimensions for circular part
        d_od = msp.add_linear_dim(
            base=(0.0, ro + dim_off),
            p1=(-ro, 0.0),
            p2=(ro, 0.0),
            dimstyle=dimstyle,
            override={"dimpost": "%%c<>"},
            dxfattribs={"layer": "DIM"},
        )
        d_od.render()

        if id_v > 0.0:
            ri = id_v / 2.0
            d_id = msp.add_linear_dim(
                base=(ro + dim_off, 0.0),
                p1=(0.0, -ri),
                p2=(0.0, ri),
                angle=90.0,
                dimstyle=dimstyle,
                override={"dimpost": "%%c<>"},
                dxfattribs={"layer": "DIM"},
            )
            d_id.render()

        if isinstance(bc, dict) and int(bc.get("count") or 0) > 0:
            pcd = float(bc["pcd_mm"])
            cnt = int(bc["count"])
            hd = float(bc["hole_diameter_mm"])
            r_pcd = pcd / 2.0
            d_pcd = msp.add_linear_dim(
                base=(0.0, -(ro + dim_off)),
                p1=(-r_pcd, 0.0),
                p2=(r_pcd, 0.0),
                dimstyle=dimstyle,
                override={"dimpost": "PCD %%c<>"},
                dxfattribs={"layer": "DIM"},
            )
            d_pcd.render()
            # Clean two-line hole callout strictly inside upper-right margin
            _add_clean_mtext(
                msp,
                f"{cnt}×Ø{hd:.2f} 均佈",
                (ro + dim_off * 0.45, ro + dim_off * 0.72),
                char_height=dim_txt_h * 0.88,
                width=ref_span * 0.45,
                layer="DIM",
                style=cjk_style,
                attachment_point=7,  # BOTTOM_LEFT
            )
            _add_clean_mtext(
                msp,
                f"PCD Ø{pcd:.2f}",
                (ro + dim_off * 0.45, ro + dim_off * 0.72 - dim_txt_h * 1.45),
                char_height=dim_txt_h * 0.88,
                width=ref_span * 0.45,
                layer="DIM",
                style=cjk_style,
                attachment_point=7,
            )
        elif holes:
            h_summary = ", ".join(f"Ø{d:.2f}@({x:.1f},{y:.1f})" for x, y, d in holes[:4])
            _add_clean_mtext(
                msp,
                f"開孔: {h_summary}",
                (ro + dim_off * 0.55, ro + dim_off * 0.4),
                char_height=dim_txt_h * 0.85,
                width=ref_span * 0.85,
                layer="DIM",
                style=cjk_style,
                attachment_point=7,
            )

    else:
        _draw_rounded_rect_lwpolyline(msp, L, W, R, layer="VISIBLE")
        # Symmetry centerlines across rectangle
        ov = max(1.2, ref_span * 0.05)
        msp.add_line((-ov, W / 2.0), (L + ov, W / 2.0), dxfattribs={"layer": "CENTER"})
        msp.add_line((L / 2.0, -ov), (L / 2.0, W + ov), dxfattribs={"layer": "CENTER"})

        for cx, cy, dia in holes:
            hr = dia / 2.0
            msp.add_circle((cx, cy), hr, dxfattribs={"layer": "VISIBLE"})
            _draw_crosshair(msp, cx, cy, hr, max(0.8, hr * 0.45))

        # Overall Length (top rail) and Overall Width (right rail)
        top_rail_y = W + dim_off + (dim_step if holes else 0.0)
        right_rail_x = L + dim_off + (dim_step if holes else 0.0)

        d_len = msp.add_linear_dim(
            base=(L / 2.0, top_rail_y),
            p1=(0.0, W),
            p2=(L, W),
            dimstyle=dimstyle,
            dxfattribs={"layer": "DIM"},
        )
        d_len.render()

        d_wid = msp.add_linear_dim(
            base=(right_rail_x, W / 2.0),
            p1=(L, 0.0),
            p2=(L, W),
            angle=90.0,
            dimstyle=dimstyle,
            dxfattribs={"layer": "DIM"},
        )
        d_wid.render()

        # Hole coordinate dimensions (first distinct X & Y on inner stepped rails) + clean callout
        if holes:
            hx0, hy0, hd0 = holes[0]
            d_hx = msp.add_linear_dim(
                base=(hx0 / 2.0, W + dim_off * 0.72),
                p1=(0.0, W),
                p2=(hx0, hy0),
                dimstyle=dimstyle,
                dxfattribs={"layer": "DIM"},
            )
            d_hx.render()
            d_hy = msp.add_linear_dim(
                base=(-dim_off * 0.85, hy0 / 2.0),
                p1=(0.0, 0.0),
                p2=(hx0, hy0),
                angle=90.0,
                dimstyle=dimstyle,
                dxfattribs={"layer": "DIM"},
            )
            d_hy.render()

            # Group identical-diameter holes for crisp callout
            by_d: Dict[float, List[Tuple[float, float]]] = {}
            for cx, cy, d in holes:
                by_d.setdefault(round(d, 2), []).append((cx, cy))
            callout_lines = []
            for d_val, coords in sorted(by_d.items()):
                coord_txt = "  ".join(f"({x:.2f}, {y:.2f})" for x, y in coords[:4])
                if len(coords) > 4:
                    coord_txt += f" ...共{len(coords)}孔"
                callout_lines.append(f"{len(coords)}×Ø{d_val:.2f} 基準(左下角): {coord_txt}")
            _add_clean_mtext(
                msp,
                "\\P".join(callout_lines),
                (0.0, -dim_off * 0.65),
                char_height=dim_txt_h * 0.82,
                width=max(L * 1.35, dim_txt_h * 34.0),
                layer="DIM",
                style=cjk_style,
                attachment_point=1,
            )

        if R > 0.0:
            _add_clean_mtext(
                msp,
                f"4×R{R:.2f}",
                (L + dim_off * 0.4, W + dim_off * 0.55),
                char_height=dim_txt_h * 0.9,
                width=dim_txt_h * 12.0,
                layer="DIM",
                style=cjk_style,
                attachment_point=7,
            )

    # 2. Label outline marking guard (placeholders unless explicitly engineer-confirmed)
    if shape_type == "LABEL_OUTLINE":
        _draw_label_markings(
            msp,
            is_circular=is_circular,
            bounds=part_bounds,
            spec=spec,
            cjk_style=cjk_style,
        )

    # 3. Frame, Notes Panel, and Title Block
    unknown_params = collect_unknown_parameters(spec)
    _draw_sheet_border_notes_and_titleblock(
        msp,
        part_bounds=part_bounds,
        spec=spec,
        unknown_params=unknown_params,
        cjk_style=cjk_style,
        dim_txt_h=dim_txt_h,
        dim_off=dim_off,
        dim_step=dim_step,
        has_holes=bool(holes),
        ref_span=ref_span,
    )

    # 4. Save DXF
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", str(stem or spec.get("part_name") or f"sheet_{shape_type.lower()}"))[:64].strip("_") or "parametric_2d_sheet"
    dxf_path = out_path / f"{safe_stem}.dxf"
    doc.saveas(str(dxf_path))

    # 5. Mandatory Automated Verification
    verification = verify_parametric_2d_sheet_dxf(dxf_path, spec)

    # 6. Render crisp CJK SVG & PNG previews
    svg_path: Optional[Path] = None
    png_path: Optional[Path] = None
    cjk_telemetry: Dict[str, Any] = {}
    if render_visuals:
        svg_path = out_path / f"{safe_stem}.svg"
        png_path = out_path / f"{safe_stem}.png"
        svg_str, cjk_telemetry = render_dxf_to_cjk_svg(
            dxf_path,
            width_px=1600,
            height_px=1130,
            margin_px=24,
            bg_color="#121820",
        )
        svg_path.write_text(svg_str, encoding="utf-8")
        render_dxf_to_cjk_png(
            dxf_path,
            png_path,
            width_px=1600,
            height_px=1130,
            margin_px=24,
            bg_color="#121820",
            dpi_scale=1.5,
        )

    # Save verification sidecar JSON for pack auditability
    ver_json_path = out_path / f"{safe_stem}_verification.json"
    ver_json_path.write_text(json.dumps(verification, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "status": verification["status"],
        "passed": verification["passed"],
        "dxf_path": str(dxf_path),
        "svg_path": str(svg_path) if svg_path else None,
        "png_path": str(png_path) if png_path else None,
        "verification_json_path": str(ver_json_path),
        "verification": verification,
        "unknown_parameters_requiring_confirmation": verification["unknown_parameters_requiring_confirmation"],
        "cjk_render_telemetry": cjk_telemetry,
    }


def _extract_entity_text(entity: Any) -> str:
    dxftype = entity.dxftype()
    if dxftype == "MTEXT":
        try:
            return str(entity.plain_text() or "")
        except Exception:
            return str(getattr(entity, "text", "") or "")
    if dxftype == "TEXT":
        return str(getattr(entity.dxf, "text", "") or "")
    return ""


def verify_parametric_2d_sheet_dxf(
    dxf_path: str | Path,
    spec: Dict[str, Any],
    *,
    tol_mm: float = DIM_TOLERANCE_MM,
) -> Dict[str, Any]:
    """Independently verify a generated parametric 2D sheet DXF against all engineering & governance gates."""
    path = Path(dxf_path)
    failures: List[str] = []
    checks: Dict[str, Dict[str, Any]] = {}
    measured: Dict[str, Any] = {}

    if not path.is_file():
        return {
            "status": STATUS_VERIFICATION_FAILED,
            "passed": False,
            "failures": [f"DXF file not found: {path}"],
            "checks": {},
            "measured_summary": {},
            "unknown_parameters_requiring_confirmation": collect_unknown_parameters(spec),
        }

    doc = ezdxf.readfile(str(path))
    msp = doc.modelspace()

    # -------------------------------------------------------------------------
    # Check 1: ezdxf audit -> 0 errors and 0 fixes
    # -------------------------------------------------------------------------
    auditor = doc.audit()
    n_err = len(auditor.errors)
    n_fix = len(auditor.fixes)
    audit_ok = (n_err == 0 and n_fix == 0)
    checks["dxf_audit"] = {"passed": audit_ok, "errors": n_err, "fixes": n_fix}
    if not audit_ok:
        failures.append(f"DXF audit failed: {n_err} errors, {n_fix} fixes")

    # -------------------------------------------------------------------------
    # Check 2: 1:1 mm units
    # -------------------------------------------------------------------------
    units_val = int(doc.units)
    units_ok = units_val == int(ezdxf.units.MM)
    checks["units_mm_1to1"] = {"passed": units_ok, "doc_units": units_val, "expected": int(ezdxf.units.MM)}
    if not units_ok:
        failures.append(f"DXF units must be MM ({int(ezdxf.units.MM)}), got {units_val}")

    # -------------------------------------------------------------------------
    # Check 3: Closed outer contour + exact dimensions (<= 0.01 mm)
    # -------------------------------------------------------------------------
    shape_type = str(spec.get("shape_type") or "RECTANGLE").strip().upper()
    is_circular = shape_type == "ANNULAR_RING" or (
        shape_type == "LABEL_OUTLINE" and spec.get("length_mm") is None
    )

    visible_lwpolys = [e for e in msp.query("LWPOLYLINE") if (e.dxf.get("layer", "") or "").upper() == "VISIBLE"]
    visible_circles = [e for e in msp.query("CIRCLE") if (e.dxf.get("layer", "") or "").upper() == "VISIBLE"]

    outer_bounds: Optional[Tuple[float, float, float, float]] = None
    outer_circle_used: Optional[Any] = None
    inner_circle_used: Optional[Any] = None
    outer_center: Tuple[float, float] = (0.0, 0.0)
    outer_r = 0.0
    inner_r = 0.0

    if not is_circular:
        exp_l = float(spec.get("length_mm") or 0.0)
        exp_w = float(spec.get("width_mm") or 0.0)
        contour_ok = False
        if not visible_lwpolys:
            failures.append("Missing VISIBLE outer LWPOLYLINE contour")
            checks["outer_contour_closed_and_dimensions"] = {"passed": False, "reason": "no_visible_lwpolyline"}
        else:
            # Pick largest-area visible polyline as outer contour
            best_poly = None
            best_area = -1.0
            best_bb = None
            from ezdxf import path as ezdxf_path

            for poly in visible_lwpolys:
                pts = list(ezdxf_path.make_path(poly).flattening(distance=0.0005))
                if len(pts) < 3:
                    continue
                xs = [float(p.x) for p in pts]
                ys = [float(p.y) for p in pts]
                bb = (min(xs), min(ys), max(xs), max(ys))
                area = (bb[2] - bb[0]) * (bb[3] - bb[1])
                if area > best_area:
                    best_area = area
                    best_poly = poly
                    best_bb = bb

            if best_poly is None or best_bb is None:
                failures.append("Outer LWPOLYLINE has degenerate geometry")
                checks["outer_contour_closed_and_dimensions"] = {"passed": False, "reason": "degenerate_contour"}
            else:
                is_closed = bool(best_poly.closed or best_poly.is_closed)
                act_l = best_bb[2] - best_bb[0]
                act_w = best_bb[3] - best_bb[1]
                err_l = abs(act_l - exp_l)
                err_w = abs(act_w - exp_w)
                outer_bounds = best_bb
                contour_ok = is_closed and (err_l <= tol_mm) and (err_w <= tol_mm)
                measured["outer_length_mm"] = round(act_l, 4)
                measured["outer_width_mm"] = round(act_w, 4)
                checks["outer_contour_closed_and_dimensions"] = {
                    "passed": contour_ok,
                    "is_closed": is_closed,
                    "expected_length_mm": exp_l,
                    "actual_length_mm": round(act_l, 4),
                    "error_length_mm": round(err_l, 5),
                    "expected_width_mm": exp_w,
                    "actual_width_mm": round(act_w, 4),
                    "error_width_mm": round(err_w, 5),
                    "tolerance_mm": tol_mm,
                }
                if not is_closed:
                    failures.append("Outer contour LWPOLYLINE is NOT closed")
                if err_l > tol_mm:
                    failures.append(f"Outer length error {err_l:.4f} mm exceeds {tol_mm} mm (expected {exp_l}, actual {act_l:.4f})")
                if err_w > tol_mm:
                    failures.append(f"Outer width error {err_w:.4f} mm exceeds {tol_mm} mm (expected {exp_w}, actual {act_w:.4f})")
    else:
        exp_od = float(spec.get("outer_diameter_mm") or 0.0)
        exp_id = float(spec.get("inner_diameter_mm") or 0.0)
        if not visible_circles:
            failures.append("Missing VISIBLE outer CIRCLE contour")
            checks["outer_contour_closed_and_dimensions"] = {"passed": False, "reason": "no_visible_circle"}
        else:
            sorted_circs = sorted(visible_circles, key=lambda c: float(c.dxf.radius), reverse=True)
            outer_circle_used = sorted_circs[0]
            outer_r = float(outer_circle_used.dxf.radius)
            outer_center = (float(outer_circle_used.dxf.center.x), float(outer_circle_used.dxf.center.y))
            act_od = 2.0 * outer_r
            err_od = abs(act_od - exp_od)
            measured["outer_diameter_mm"] = round(act_od, 4)

            id_ok = True
            act_id = 0.0
            err_id = 0.0
            if exp_id > 0.0:
                id_ok = False
                for c in sorted_circs[1:]:
                    dist_c = math.hypot(float(c.dxf.center.x) - outer_center[0], float(c.dxf.center.y) - outer_center[1])
                    if dist_c <= tol_mm:
                        cand_id = 2.0 * float(c.dxf.radius)
                        if abs(cand_id - exp_id) <= tol_mm:
                            inner_circle_used = c
                            inner_r = float(c.dxf.radius)
                            act_id = cand_id
                            err_id = abs(cand_id - exp_id)
                            id_ok = True
                            break
                if not id_ok:
                    failures.append(f"Concentric inner diameter Ø{exp_id:.2f} mm not found within {tol_mm} mm")
                else:
                    measured["inner_diameter_mm"] = round(act_id, 4)

            contour_ok = (err_od <= tol_mm) and id_ok
            checks["outer_contour_closed_and_dimensions"] = {
                "passed": contour_ok,
                "is_closed": True,
                "expected_od_mm": exp_od,
                "actual_od_mm": round(act_od, 4),
                "error_od_mm": round(err_od, 5),
                "expected_id_mm": exp_id,
                "actual_id_mm": round(act_id, 4),
                "error_id_mm": round(err_id, 5),
                "tolerance_mm": tol_mm,
            }
            if err_od > tol_mm:
                failures.append(f"Outer diameter error {err_od:.4f} mm exceeds {tol_mm} mm (expected {exp_od}, actual {act_od:.4f})")

    # -------------------------------------------------------------------------
    # Check 4: Hole center coordinates (<= 0.01 mm), diameters (<= 0.01 mm), and boundary containment
    # -------------------------------------------------------------------------
    expected_holes = expand_expected_holes(spec)
    actual_hole_circles = [
        c for c in visible_circles
        if c is not outer_circle_used and c is not inner_circle_used
    ]

    holes_ok = True
    hole_reports: List[Dict[str, Any]] = []
    if len(actual_hole_circles) != len(expected_holes):
        holes_ok = False
        failures.append(f"Hole count mismatch: expected {len(expected_holes)}, found {len(actual_hole_circles)}")

    used_actual_idx: set[int] = set()
    for h_idx, (ex_x, ex_y, ex_d) in enumerate(expected_holes):
        best_i = -1
        best_dist = float("inf")
        for a_idx, c in enumerate(actual_hole_circles):
            if a_idx in used_actual_idx:
                continue
            d_pos = math.hypot(float(c.dxf.center.x) - ex_x, float(c.dxf.center.y) - ex_y)
            if d_pos < best_dist:
                best_dist = d_pos
                best_i = a_idx

        if best_i < 0:
            holes_ok = False
            failures.append(f"Missing expected hole #{h_idx + 1} at ({ex_x:.3f}, {ex_y:.3f}) Ø{ex_d:.3f}")
            hole_reports.append({"index": h_idx, "passed": False, "reason": "missing"})
            continue

        used_actual_idx.add(best_i)
        ac = actual_hole_circles[best_i]
        ac_x = float(ac.dxf.center.x)
        ac_y = float(ac.dxf.center.y)
        ac_r = float(ac.dxf.radius)
        ac_d = 2.0 * ac_r
        err_pos = math.hypot(ac_x - ex_x, ac_y - ex_y)
        err_dia = abs(ac_d - ex_d)

        inside_ok = True
        if not is_circular and outer_bounds is not None:
            bx0, by0, bx1, by1 = outer_bounds
            if ac_x - ac_r <= bx0 + tol_mm or ac_x + ac_r >= bx1 - tol_mm or ac_y - ac_r <= by0 + tol_mm or ac_y + ac_r >= by1 - tol_mm:
                inside_ok = False
        elif is_circular and outer_r > 0.0:
            dist_c = math.hypot(ac_x - outer_center[0], ac_y - outer_center[1])
            if dist_c + ac_r >= outer_r - tol_mm:
                inside_ok = False
            if inner_r > 0.0 and dist_c - ac_r <= inner_r + tol_mm:
                inside_ok = False

        h_pass = (err_pos <= tol_mm) and (err_dia <= tol_mm) and inside_ok
        if not h_pass:
            holes_ok = False
            if err_pos > tol_mm:
                failures.append(f"Hole #{h_idx + 1} center error {err_pos:.4f} mm exceeds {tol_mm} mm")
            if err_dia > tol_mm:
                failures.append(f"Hole #{h_idx + 1} diameter error {err_dia:.4f} mm exceeds {tol_mm} mm (expected {ex_d}, actual {ac_d:.4f})")
            if not inside_ok:
                failures.append(f"Hole #{h_idx + 1} at ({ac_x:.2f}, {ac_y:.2f}) Ø{ac_d:.2f} escapes part boundary")

        hole_reports.append(
            {
                "index": h_idx,
                "passed": h_pass,
                "expected": [round(ex_x, 4), round(ex_y, 4), round(ex_d, 4)],
                "actual": [round(ac_x, 4), round(ac_y, 4), round(ac_d, 4)],
                "error_pos_mm": round(err_pos, 5),
                "error_dia_mm": round(err_dia, 5),
                "inside_boundary": inside_ok,
            }
        )

    checks["holes_verified"] = {
        "passed": holes_ok,
        "expected_count": len(expected_holes),
        "actual_count": len(actual_hole_circles),
        "holes": hole_reports,
    }
    measured["holes_count"] = len(actual_hole_circles)

    # -------------------------------------------------------------------------
    # Check 5: Unconfirmed legacy part-no / barcode / safety-mark leak guard
    # -------------------------------------------------------------------------
    engineer_confirmed_markings = bool(spec.get("engineer_confirmed_markings", False))
    leaks: List[str] = []
    if not engineer_confirmed_markings:
        for ent in msp:
            if ent.dxftype() not in ("TEXT", "MTEXT"):
                continue
            txt = _extract_entity_text(ent)
            if not txt:
                continue
            m_pno = _RE_LEGACY_PART_NO.search(txt)
            if m_pno:
                leaks.append(f"unconfirmed_part_no:{m_pno.group(0)}")
            m_safe = _RE_UNCONFIRMED_SAFETY_MARK.search(txt)
            if m_safe:
                leaks.append(f"unconfirmed_safety_mark:{m_safe.group(0)}")
            m_bar = _RE_UNCONFIRMED_BARCODE.search(txt)
            if m_bar:
                leaks.append(f"unconfirmed_barcode:{m_bar.group(0)}")

    marking_ok = len(leaks) == 0
    checks["marking_safety_guard"] = {
        "passed": marking_ok,
        "engineer_confirmed_markings": engineer_confirmed_markings,
        "leaks_detected": leaks,
    }
    if not marking_ok:
        failures.append(f"Unconfirmed legacy marking/part-no/safety mark leaked into DXF: {', '.join(leaks)}")

    passed = all(bool(c.get("passed")) for c in checks.values()) and len(failures) == 0
    return {
        "status": STATUS_GENERATED_VERIFIED if passed else STATUS_VERIFICATION_FAILED,
        "passed": passed,
        "dxf_path": str(path),
        "checks": checks,
        "failures": failures,
        "measured_summary": measured,
        "unknown_parameters_requiring_confirmation": collect_unknown_parameters(spec),
    }
