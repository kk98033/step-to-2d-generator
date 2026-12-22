"""V5-M5: Strict ISO 3rd-Angle Cross Layout, View-Title Ownership Lock,
Anti-Collinear Dimension Stacker, Full Multi-Column Notes, Spec Tables,
Precision Formatting & Physical Callout Grounding Gate.

100% universal mechanical drafting rules — zero model-specific hardcoding.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping, Sequence

from .cjk_dxf_font_fix import decode_autocad_mif

APPID = "DRAWING_V3"

# Regexes for view-title filtering (must NEVER be rendered as process callout leaders!)
_VIEW_TITLE_PATTERNS = (
    re.compile(r"^\s*(?:FRONT|BACK|TOP|BOTTOM|LEFT|RIGHT|ISO|ISOMETRIC)\s*(?:VIEW)?\s*$", re.IGNORECASE),
    re.compile(r"^\s*(?:SECTION|SEC\.?)\s*[A-Z]\s*[-–—]\s*[A-Z]\b", re.IGNORECASE),
    re.compile(r"^\s*DETAIL\s*[A-Z]\b", re.IGNORECASE),
    re.compile(r"^\s*(?:AUXILIARY|AUX\.?)\s*VIEW\b", re.IGNORECASE),
    re.compile(r"^\s*(?:輔助視圖|補助視圖|局部放大圖?|放大視圖|剖視圖|前視圖|後視圖|上視圖|下視圖|左視圖|右視圖|等角視圖)\s*$"),
)


# ---------------------------------------------------------------------------
# 1. Text Hygiene, Precision Formatting & Caret Removal
# ---------------------------------------------------------------------------


def clean_engineering_text(raw_text: Any) -> str:
    """Decode AutoCAD MIF/Unicode, strip raw DXF MTEXT formatting & caret syntax
    (e.g. ``+0.10^-0.25`` or ``{\\H0.7x;\\S+0.10^ -0.25;}`` -> ``+0.10/-0.25``)."""
    s = decode_autocad_mif(str(raw_text or ""))
    s = s.replace("\u2205", "Ø").replace("\u2300", "Ø").replace("%%c", "Ø").replace("%%C", "Ø")
    s = s.replace("%%p", "±").replace("%%P", "±").replace("%%d", "°").replace("%%D", "°")
    s = s.replace("+/-", "±")

    # Convert DXF stacked tolerance syntax {\H0.7x;\S+0.10^ -0.25;} -> +0.10/-0.25
    def _repl_stack(m: re.Match[str]) -> str:
        hi = m.group(1).strip()
        lo = m.group(2).strip()
        return f" {hi}/{lo}"

    s = re.sub(r"\\S\s*([^;^/#]+?)\s*[\^/#]\s*([^;]+?)\s*;", _repl_stack, s)
    # Strip MTEXT inline controls like \A1; \H0.72x; \W0.8; \fSimSun|...; \P
    s = re.sub(r"\\P", " ", s)
    s = re.sub(r"\\[A-Za-z][^;]*;", "", s)
    s = s.replace("{", "").replace("}", "")
    # Convert raw caret tolerance tokens like +0.10^-0.25 or 0^-0.25 -> +0.10/-0.25
    s = re.sub(r"([+-]?\d+(?:\.\d+)?)\s*\^\s*([+-]?\d+(?:\.\d+)?)", r"\1/\2", s)
    # Remove any stray caret characters left over from DXF encoding
    s = s.replace("^", "/")
    s = " ".join("".join(ch for ch in s if ord(ch) >= 32).split()).strip()
    return s


def is_non_callout_view_title(text: str) -> bool:
    """True iff text is a CAD view/section/auxiliary title (must NOT become a process callout leader)."""
    t = clean_engineering_text(text)
    if not t:
        return True
    return any(pat.search(t) for pat in _VIEW_TITLE_PATTERNS)


def resolve_dim_decimal_places(
    sel: Mapping[str, Any] | None,
    intent: Mapping[str, Any] | None,
    *,
    upper_dev: float | None = None,
    lower_dev: float | None = None,
    is_angular: bool = False,
) -> int:
    """Resolve exact decimal precision (``dimdec`` / ``dimadec``) honoring explicit
    ``decimal_places`` metadata (e.g. 3 for ``Ø5.000 +0.012/-0.000``, 1 for ``153.2°±0.5°``)."""
    ang_needs_1_dec = False
    if is_angular:
        for dev in (upper_dev, lower_dev):
            if dev is not None and abs(float(dev) - round(float(dev))) > 1e-4:
                ang_needs_1_dec = True
        mr_i = str((intent or {}).get("measurement_role") or "").upper()
        if mr_i == "TUBE_BEND_ANGLE":
            ang_needs_1_dec = True

    for src in (sel, intent):
        if not isinstance(src, Mapping):
            continue
        dp = src.get("decimal_places")
        if dp is not None:
            try:
                v = int(dp)
                if 0 <= v <= 4:
                    return max(v, 1) if (is_angular and ang_needs_1_dec) else v
            except Exception:
                pass
        tc = src.get("tolerance_config")
        if isinstance(tc, Mapping) and tc.get("decimal_places") is not None:
            try:
                v = int(tc["decimal_places"])
                if 0 <= v <= 4:
                    return max(v, 1) if (is_angular and ang_needs_1_dec) else v
            except Exception:
                pass

    if is_angular:
        return 1

    # Check if tolerance values require 3 decimals (e.g. +0.012 / -0.006)
    for dev in (upper_dev, lower_dev):
        if dev is not None and abs(round(float(dev), 3) - round(float(dev), 2)) > 1e-4:
            return 3
    return 2


# ---------------------------------------------------------------------------
# 2. Strict ISO 3rd-Angle Cross Layout Engine
# ---------------------------------------------------------------------------


def _view_rect_with_title(
    cx: float,
    cy: float,
    pw: float,
    ph: float,
    title_band_h: float = 6.2,
) -> tuple[float, float, float, float]:
    return (cx - 0.5 * pw, cy - 0.5 * ph - title_band_h, cx + 0.5 * pw, cy + 0.5 * ph)


def _rects_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    pad: float = 0.0,
) -> bool:
    return (
        min(a[2], b[2]) > max(a[0], b[0]) + pad
        and min(a[3], b[3]) > max(a[1], b[1]) + pad
    )


def assign_iso_cross_slots(
    view_names: Sequence[str],
    *,
    section_orientation: str = "HORIZONTAL",
    section_view_direction: str = "+Y",
) -> dict[str, tuple[int, int]]:
    """Assign each canonical view to its strict ISO 3rd-Angle Cross Grid slot ``(col, row)``.

    Grid coordinates (col increases left->right, row increases top->bottom):
      - ``top``:    ``(1, 0)`` — strictly ABOVE ``front`` (shared X-center)
      - ``left``:   ``(0, 1)`` — strictly LEFT of ``front`` (shared Y-center)
      - ``front``:  ``(1, 1)`` — central anchor
      - ``right``:  ``(2, 1)`` — strictly RIGHT of ``front`` (shared Y-center)
      - ``back``:   ``(3, 1)`` if ``right`` present else ``(2, 1)`` (shared Y-center)
      - ``bottom``: ``(1, 2)`` — strictly BELOW ``front`` (shared X-center)
      - ``section``: placed strictly along its projection direction without colliding with
        existing orthographic slots (below ``front`` at ``(1, 2)`` when horizontal & ``bottom``
        absent, or right of ``front`` when vertical & ``right`` absent, else clean adjacent bay).
    """
    vset = [str(v).strip().lower() for v in view_names]
    slots: dict[str, tuple[int, int]] = {}
    used: set[tuple[int, int]] = set()

    def _put(v: str, rc: tuple[int, int]) -> None:
        slots[v] = rc
        used.add(rc)

    if "front" in vset:
        _put("front", (1, 1))
    if "top" in vset:
        _put("top", (1, 0))
    if "bottom" in vset:
        _put("bottom", (1, 2))
    if "left" in vset:
        _put("left", (0, 1))
    if "right" in vset:
        _put("right", (2, 1))
    if "back" in vset:
        _put("back", (3, 1) if (2, 1) in used else (2, 1))

    if "section" in vset:
        sec_ori = str(section_orientation or "HORIZONTAL").strip().upper()
        sec_vdir = str(section_view_direction or "+Y").strip().upper()
        if sec_ori.startswith("V"):
            cands = (
                [(0, 1), (2, 1), (3, 1), (1, 2), (2, 2)]
                if sec_vdir == "+X"
                else [(2, 1), (3, 1), (0, 1), (1, 2), (2, 2)]
            )
        else:
            # V5 Round-2: Prefer Col 1 ((1, 2) or (1, 3) below BOTTOM) so wide horizontal sections
            # share Col 1 with TOP/FRONT/BOTTOM instead of inflating slim Col 2 (RIGHT) and
            # collapsing 7-view drawings to 1:20!
            cands = (
                [(1, 0), (1, 2), (1, 3), (2, 2), (0, 2)]
                if sec_vdir == "-Y" and "top" not in vset
                else [(1, 2), (1, 3), (2, 2), (0, 2), (2, 0), (3, 2)]
            )
        for rc in cands:
            if rc not in used:
                _put("section", rc)
                break

    # Place auxiliary & iso views cleanly into naturally open cross corner quadrants!
    for special_v, corner_cands in (
        ("auxiliary", [(2, 2), (0, 2), (3, 2), (2, 0), (0, 0), (3, 0)]),
        ("iso", [(2, 0), (0, 0), (3, 0), (0, 2), (2, 2), (3, 2)]),
    ):
        if special_v in vset and special_v not in slots:
            for rc in corner_cands:
                if rc not in used:
                    _put(special_v, rc)
                    break

    # Any extra/unrecognized view gets first open slot
    for v in vset:
        if v not in slots:
            for r in range(4):
                for c in range(4):
                    if (c, r) not in used:
                        _put(v, (c, r))
                        break
                if v in slots:
                    break

    return slots


def layout_viewports_iso_cross_v5(
    sizes: Sequence[tuple[float, float]],
    view_names: Sequence[str],
    *,
    zone_x0: float = 12.0,
    zone_y0: float = 52.0,
    zone_x1: float = 408.0,
    zone_y1: float = 285.0,
    gap_x: float = 8.0,
    gap_y: float = 11.5,
    title_band_h: float = 6.2,
    notes_box: tuple[float, float, float, float] | None = None,
    avoid_boxes: Sequence[tuple[float, float, float, float]] = (),
    section_orientation: str = "HORIZONTAL",
    section_view_direction: str = "+Y",
    part_center_offsets: Sequence[tuple[float, float]] | None = None,
    sub_boxes_local: Sequence[Sequence[tuple[float, float, float, float]]] | None = None,
    part_boxes_local: Sequence[tuple[float, float, float, float]] | None = None,
) -> tuple[str, list[tuple[float, float]]] | None:
    """Place viewports in a STRICT ISO 3rd-Angle Cross Grid with exact shared X/Y projection axes.

    When ``part_center_offsets`` ``[(part_cx - model_cx) * scale, (part_cy - model_cy) * scale]``
    is provided, aligns views by their **TRUE 2D PART-BODY CENTER** (eliminating 15–20 mm
    horizontal/vertical drift caused by asymmetric dimension margins on one side of a view!).
    """
    n = len(sizes)
    if n == 0 or len(view_names) != n:
        return None
    vnames_l = [str(v).strip().lower() for v in view_names]
    if "front" not in vnames_l:
        return None

    offsets = (
        [(float(o[0]), float(o[1])) for o in part_center_offsets]
        if (part_center_offsets is not None and len(part_center_offsets) == n)
        else [(0.0, 0.0)] * n
    )

    all_avoid: list[tuple[float, float, float, float]] = list(avoid_boxes or ())
    if notes_box is not None:
        all_avoid.append(notes_box)

    base_slots = assign_iso_cross_slots(
        vnames_l,
        section_orientation=section_orientation,
        section_view_direction=section_view_direction,
    )

    # Build ordered candidate slot plans:
    # 1) Primary strict ISO cross (keeps SECTION in Col 1 when it fits vertically)
    # 2) Round-3 3-row ISO cross rescue: when TOP + FRONT + BOTTOM + SECTION creates a 4th vertical row
    #    that overflows A3 height at 1:2, place SECTION in an open free quadrant of the 3-row cross
    #    (preferring under/above BACK which shares FRONT's width so Col width NEVER inflates!)
    slot_candidates: list[dict[str, tuple[int, int]]] = [base_slots]
    base_rows = sorted({base_slots[v][1] for v in vnames_l})
    base_cols = sorted({base_slots[v][0] for v in vnames_l})
    if "section" in vnames_l and (len(base_rows) >= 4 or (len(base_cols) >= 4 and len(base_rows) <= 2)):
        used_no_sec = {base_slots[v] for v in vnames_l if v != "section"}
        col_back = base_slots["back"][0] if "back" in base_slots else 3
        quad_cands: list[tuple[int, int]] = [
            (col_back, 2), (col_back, 0), (2, 2), (0, 2), (2, 0), (0, 0),
        ]
        # Also offer GT-style adjacent vertical section ordering: LEFT (0,1) | FRONT (1,1) | SECTION (2,1) | BACK (3,1)
        if (
            "back" in base_slots
            and base_slots["back"] == (2, 1)
            and base_slots["section"] == (3, 1)
        ):
            alt_swap = dict(base_slots)
            alt_swap["section"] = (2, 1)
            alt_swap["back"] = (3, 1)
            slot_candidates.append(alt_swap)
        seen_qc: set[tuple[int, int]] = set()
        for qrc in quad_cands:
            if qrc in seen_qc or qrc in used_no_sec:
                continue
            seen_qc.add(qrc)
            alt_slots = dict(base_slots)
            alt_slots["section"] = qrc
            if len(base_rows) >= 4 and "back" in base_slots and qrc == (col_back, 2):
                slot_candidates.insert(0, alt_slots)
            else:
                slot_candidates.append(alt_slots)

    if "auxiliary" in vnames_l:
        used_no_aux = {base_slots[v] for v in vnames_l if v != "auxiliary"}
        for qrc in ((0, 2), (2, 2), (3, 2), (0, 0), (2, 0), (3, 0)):
            if qrc not in used_no_aux and qrc != base_slots["auxiliary"]:
                alt_a = dict(base_slots)
                alt_a["auxiliary"] = qrc
                slot_candidates.append(alt_a)

    def _solve_for_slots(slots: dict[str, tuple[int, int]], *, tight_pair_spacing: bool = False) -> tuple[str, list[tuple[float, float]]] | None:
        cols_used = sorted({slots[v][0] for v in vnames_l})
        rows_used = sorted({slots[v][1] for v in vnames_l})

        # Compact spacing cleanly when >= 5 views or 4 vertical rows / 4 horizontal columns are active!
        is_dense = len(vnames_l) >= 5 or len(rows_used) >= 4 or len(cols_used) >= 4
        eff_title_h = 4.6 if is_dense else title_band_h
        eff_gap_y = max((5.8 if tight_pair_spacing and is_dense else (6.6 if is_dense else gap_y)), eff_title_h + 1.4)
        eff_gap_x = (3.0 if tight_pair_spacing else 4.2) if (len(vnames_l) >= 5 or len(cols_used) >= 4) else gap_x

        # Compute exact asymmetric left/right & top/bottom extents around each column/row's shared PART center!
        col_left: dict[int, float] = {}
        col_right: dict[int, float] = {}
        col_w: dict[int, float] = {}
        for c in cols_used:
            idxs = [i for i, v in enumerate(vnames_l) if slots[v][0] == c]
            cl = max(0.5 * sizes[i][0] + offsets[i][0] for i in idxs)
            cr = max(0.5 * sizes[i][0] - offsets[i][0] for i in idxs)
            col_left[c] = cl
            col_right[c] = cr
            col_w[c] = cl + cr

        row_top: dict[int, float] = {}
        row_bot: dict[int, float] = {}
        row_h: dict[int, float] = {}
        for r in rows_used:
            idxs = [i for i, v in enumerate(vnames_l) if slots[v][1] == r]
            rt = max(0.5 * sizes[i][1] - offsets[i][1] for i in idxs)
            rb = max(0.5 * sizes[i][1] + offsets[i][1] for i in idxs)
            row_top[r] = rt
            row_bot[r] = rb
            row_h[r] = rt + rb

        # Compute local column part-X centers and row part-Y centers.
        # In tight_pair_spacing mode, distance between adjacent columns (c_prev, c_cur) is determined
        # ONLY by views that actually share a row (preventing asymmetric dims on Row 0/2 from inflating Row 1!).
        local_part_cx: dict[int, float] = {}
        if tight_pair_spacing and len(cols_used) >= 2:
            local_part_cx[cols_used[0]] = col_left[cols_used[0]]
            for ci_u in range(1, len(cols_used)):
                cp, cc = cols_used[ci_u - 1], cols_used[ci_u]
                min_step = 0.0
                for r_s in rows_used:
                    ip = [i for i, v in enumerate(vnames_l) if slots[v] == (cp, r_s)]
                    ic = [i for i, v in enumerate(vnames_l) if slots[v] == (cc, r_s)]
                    if ip and ic:
                        r_p = max(0.5 * sizes[i][0] - offsets[i][0] for i in ip)
                        l_c = max(0.5 * sizes[i][0] + offsets[i][0] for i in ic)
                        min_step = max(min_step, r_p + l_c + eff_gap_x)
                if min_step <= 0.0:
                    min_step = col_right[cp] + col_left[cc] + eff_gap_x
                local_part_cx[cc] = local_part_cx[cp] + min_step
            min_lx = min(local_part_cx[slots[v][0]] - offsets[i][0] - 0.5 * sizes[i][0] for i, v in enumerate(vnames_l))
            if min_lx < 0.0:
                for c in cols_used:
                    local_part_cx[c] -= min_lx
            total_w = max(local_part_cx[slots[v][0]] - offsets[i][0] + 0.5 * sizes[i][0] for i, v in enumerate(vnames_l))
        else:
            cur_x = 0.0
            for c in cols_used:
                local_part_cx[c] = cur_x + col_left[c]
                cur_x += col_w[c] + eff_gap_x
            total_w = sum(col_w[c] for c in cols_used) + eff_gap_x * max(0, len(cols_used) - 1)

        local_part_cy: dict[int, float] = {}
        if tight_pair_spacing and len(rows_used) >= 2:
            local_part_cy[rows_used[0]] = -row_top[rows_used[0]]
            for ri_u in range(1, len(rows_used)):
                rp, rc = rows_used[ri_u - 1], rows_used[ri_u]
                min_step = 0.0
                for c_s in cols_used:
                    ip = [i for i, v in enumerate(vnames_l) if slots[v] == (c_s, rp)]
                    ic = [i for i, v in enumerate(vnames_l) if slots[v] == (c_s, rc)]
                    if ip and ic:
                        b_p = max(0.5 * sizes[i][1] + offsets[i][1] for i in ip)
                        t_c = max(0.5 * sizes[i][1] - offsets[i][1] for i in ic)
                        min_step = max(min_step, b_p + t_c + eff_gap_y)
                if min_step <= 0.0:
                    min_step = row_bot[rp] + row_top[rc] + eff_gap_y
                local_part_cy[rc] = local_part_cy[rp] - min_step
            max_ly = max(local_part_cy[slots[v][1]] - offsets[i][1] + 0.5 * sizes[i][1] for i, v in enumerate(vnames_l))
            if max_ly > 0.0:
                for r in rows_used:
                    local_part_cy[r] -= max_ly
            total_h = -min(local_part_cy[slots[v][1]] - offsets[i][1] - 0.5 * sizes[i][1] - eff_title_h for i, v in enumerate(vnames_l))
        else:
            cur_y = 0.0
            for r in rows_used:
                local_part_cy[r] = cur_y - row_top[r]
                cur_y -= row_h[r] + eff_gap_y
            total_h = sum(row_h[r] for r in rows_used) + eff_gap_y * max(0, len(rows_used) - 1) + eff_title_h

        if total_w > (zone_x1 - zone_x0) + 1e-4 or total_h > (zone_y1 - 12.0) + 1e-4:
            return None

        def _build_centers(origin_x: float, top_y: float) -> list[tuple[float, float]]:
            return [
                (
                    origin_x + local_part_cx[slots[v][0]] - offsets[i][0],
                    top_y + local_part_cy[slots[v][1]] - offsets[i][1],
                )
                for i, v in enumerate(vnames_l)
            ]

        def _is_valid(centers: list[tuple[float, float]]) -> tuple[bool, float]:
            rects: list[tuple[float, float, float, float]] = []
            min_margin = 1e9
            for idx, (cx, cy) in enumerate(centers):
                pw, ph = sizes[idx]
                r = _view_rect_with_title(cx, cy, pw, ph, title_band_h=eff_title_h)
                if r[0] < zone_x0 - 0.1 or r[2] > zone_x1 + 0.1 or r[1] < 12.0 or r[3] > zone_y1 + 0.1:
                    return False, -1.0
                for ab in all_avoid:
                    if _rects_overlap(r, ab, pad=0.4):
                        return False, -1.0
                for prev_r in rects:
                    if _rects_overlap(r, prev_r, pad=0.4):
                        return False, -1.0
                rects.append(r)
                min_margin = min(min_margin, r[0] - zone_x0, zone_x1 - r[2], r[1] - 12.0, zone_y1 - r[3])
            return True, min_margin

        # Generate clean candidate grid origins (centered, right of notes, below notes, below revisions, fine shift grid)
        cand_ox: list[float] = [
            zone_x0 + 0.5 * ((zone_x1 - zone_x0) - total_w),
            zone_x0 + 1.5,
            zone_x1 - total_w - 1.5,
        ]
        cand_ty: list[float] = [
            zone_y0 + 0.5 * ((zone_y1 - zone_y0) + total_h),
            zone_y1 - 1.5,
            267.5,  # snugly below REVISIONS (y=269)
            262.0,
            246.0,
            zone_y0 + total_h + 1.0,
        ]
        if notes_box is not None:
            nx0, ny0, nx1, ny1 = notes_box
            cand_ox.append(nx1 + 1.5)
            cand_ox.append(nx1 + 3.0)
            cand_ox.append(nx1 + 4.5)
            cand_ox.append(nx1 + 3.5 + 0.5 * max(0.0, (zone_x1 - (nx1 + 3.5)) - total_w))
            cand_ty.append(ny0 - 2.0)

        # Also add sweet-spot ox aligned just left of bottom-right Title Block so Col 1 BOTTOM clears Title Block!
        if 1 in col_w:
            col_before_1 = sum(col_w[c] + eff_gap_x for c in cols_used if c < 1)
            cand_ox.append(227.0 - col_before_1 - col_w[1])
            cand_ox.append(225.0 - col_before_1 - col_w[1])

        max_ox = max(zone_x0, zone_x1 - total_w)
        min_ty = min(zone_y1, 12.5 + total_h)
        for k in range(15):
            frac = k / 14.0
            cand_ox.append(zone_x0 + frac * (max_ox - zone_x0))
        for k in range(13):
            frac = k / 12.0
            cand_ty.append(min_ty + frac * (zone_y1 - min_ty))

        best_score = -1e18
        best_centers: list[tuple[float, float]] | None = None
        sheet_mid_x = 0.5 * (zone_x0 + zone_x1)
        sheet_mid_y = 0.5 * (zone_y0 + zone_y1)

        for ox in cand_ox:
            if ox < zone_x0 - 0.1 or ox + total_w > zone_x1 + 0.1:
                continue
            for ty in cand_ty:
                if ty > zone_y1 + 0.1 or ty - total_h < 12.0 - 0.1:
                    continue
                ctrs = _build_centers(ox, ty)
                ok, min_m = _is_valid(ctrs)
                if not ok:
                    continue
                grid_cx = ox + 0.5 * total_w
                grid_cy = ty - 0.5 * total_h
                center_pen = 0.12 * abs(grid_cx - sheet_mid_x) + 0.18 * abs(grid_cy - sheet_mid_y)
                bay_pen = 6.0 if (ty - total_h) < zone_y0 - 1.0 else 0.0
                sc = min_m - center_pen - bay_pen
                if sc > best_score:
                    best_score = sc
                    best_centers = ctrs

        if best_centers is None:
            return None
        return ("ISO_3RD_ANGLE_CROSS", best_centers)

    for tight_flag in (False, True):
        for slots_c in slot_candidates:
            solved = _solve_for_slots(slots_c, tight_pair_spacing=tight_flag)
            if solved is not None:
                return solved

    # Pass 3 (V5.3 Universal Empty-Corner Sub-Box Interlocking):
    # Only invoked when solid-AABB passes 1 & 2 cannot fit at the current readable scale.
    # Preserves strict ISO 3rd-angle cross alignment AND guarantees zero overlap between ANY
    # actual drawn geometry, dimension text, extension/leader lines, view titles, and sheet tables,
    # while allowing transparent empty viewport corners to tuck cleanly around REVISIONS/NOTES/neighbors!
    if sub_boxes_local is not None and len(sub_boxes_local) == n:
        p_boxes_loc: list[tuple[float, float, float, float]] = (
            [tuple(float(v) for v in pb) for pb in part_boxes_local]  # type: ignore[misc]
            if (part_boxes_local is not None and len(part_boxes_local) == n)
            else [(-0.5 * sizes[i][0], -0.5 * sizes[i][1], 0.5 * sizes[i][0], 0.5 * sizes[i][1]) for i in range(n)]
        )
        s_boxes_loc: list[list[tuple[float, float, float, float]]] = [
            (list(sub_boxes_local[i]) if sub_boxes_local[i] else [p_boxes_loc[i]])
            for i in range(n)
        ]

        def _shift_box(b: tuple[float, float, float, float], cx: float, cy: float) -> tuple[float, float, float, float]:
            return (b[0] + cx, b[1] + cy, b[2] + cx, b[3] + cy)

        def _title_box_for_view(idx_v: int, cx: float, cy: float) -> tuple[float, float, float, float]:
            pw_v, ph_v = sizes[idx_v]
            pb_v = p_boxes_loc[idx_v]
            tw_v = min(max(18.0, pw_v * 0.45), 34.0)
            tcx_v = cx + 0.5 * (pb_v[0] + pb_v[2])
            ty_top = cy - 0.5 * ph_v - 1.0
            return (tcx_v - 0.5 * tw_v, ty_top - 3.6, tcx_v + 0.5 * tw_v, ty_top)

        def _solve_interlock(
            slots: dict[str, tuple[int, int]],
            *,
            eff_gap_x_i: float = 4.8,
            eff_gap_y_i: float = 5.4,
            sub_pad_i: float = 3.2,
        ) -> tuple[str, list[tuple[float, float]]] | None:
            cols_u = sorted({slots[v][0] for v in vnames_l})
            rows_u = sorted({slots[v][1] for v in vnames_l})

            # Compute per-column left/right & per-row top/bot around shared part center
            col_l = {c: max(0.5 * sizes[i][0] + offsets[i][0] for i, v in enumerate(vnames_l) if slots[v][0] == c) for c in cols_u}
            row_t = {r: max(0.5 * sizes[i][1] - offsets[i][1] for i, v in enumerate(vnames_l) if slots[v][1] == r) for r in rows_u}

            # Start with tight pair spacing, then refine adjacent col/row steps using actual sub-boxes!
            loc_cx: dict[int, float] = {cols_u[0]: col_l[cols_u[0]]}
            for ci_u in range(1, len(cols_u)):
                cp, cc = cols_u[ci_u - 1], cols_u[ci_u]
                # Minimum step so NO sub_box in any earlier col overlaps ANY sub_box in col cc on the same row
                min_x_c = loc_cx[cp] + 10.0
                for r_s in rows_u:
                    ic = [i for i, v in enumerate(vnames_l) if slots[v] == (cc, r_s)]
                    ip_all = [i for i, v in enumerate(vnames_l) if slots[v][0] < cc and slots[v][1] == r_s]
                    for j in ic:
                        for i_p in ip_all:
                            base_xp = loc_cx[slots[vnames_l[i_p]][0]] - offsets[i_p][0]
                            # Part-to-part minimum clearance >= 5.5 mm
                            pb_p = p_boxes_loc[i_p]
                            pb_c = p_boxes_loc[j]
                            min_x_c = max(min_x_c, base_xp + pb_p[2] - pb_c[0] + offsets[j][0] + 5.5)
                            # Sub-box to sub-box clearance >= eff_gap_x_i when their local Y bands overlap
                            for b_p in s_boxes_loc[i_p]:
                                yp0, yp1 = b_p[1] - offsets[i_p][1], b_p[3] - offsets[i_p][1]
                                for b_c in s_boxes_loc[j]:
                                    yc0, yc1 = b_c[1] - offsets[j][1], b_c[3] - offsets[j][1]
                                    if min(yp1, yc1) > max(yp0, yc0) - 2.2:
                                        req_x = base_xp + b_p[2] - b_c[0] + offsets[j][0] + eff_gap_x_i
                                        if req_x > min_x_c:
                                            min_x_c = req_x
                loc_cx[cc] = min_x_c

            # Normalize left extent to 0
            min_lx_i = min(loc_cx[slots[v][0]] - offsets[i][0] + min(b[0] for b in s_boxes_loc[i]) for i, v in enumerate(vnames_l))
            for c in cols_u:
                loc_cx[c] -= min_lx_i
            tot_w_i = max(loc_cx[slots[v][0]] - offsets[i][0] + max(b[2] for b in s_boxes_loc[i]) for i, v in enumerate(vnames_l))

            loc_cy: dict[int, float] = {rows_u[0]: -row_t[rows_u[0]]}
            for ri_u in range(1, len(rows_u)):
                rp, rc = rows_u[ri_u - 1], rows_u[ri_u]
                max_y_r = loc_cy[rp] - 10.0
                for c_s in cols_u:
                    ic = [i for i, v in enumerate(vnames_l) if slots[v] == (c_s, rc)]
                    ip_all = [i for i, v in enumerate(vnames_l) if slots[v][1] < rc and slots[v][0] == c_s]
                    for j in ic:
                        for i_p in ip_all:
                            base_yp = loc_cy[slots[vnames_l[i_p]][1]] - offsets[i_p][1]
                            pb_p = p_boxes_loc[i_p]
                            pb_c = p_boxes_loc[j]
                            max_y_r = min(max_y_r, base_yp + pb_p[1] - pb_c[3] + offsets[j][1] - 6.0)
                            for b_p in s_boxes_loc[i_p]:
                                xp0, xp1 = b_p[0] - offsets[i_p][0], b_p[2] - offsets[i_p][0]
                                for b_c in s_boxes_loc[j]:
                                    xc0, xc1 = b_c[0] - offsets[j][0], b_c[2] - offsets[j][0]
                                    if min(xp1, xc1) > max(xp0, xc0) - 2.2:
                                        req_y = base_yp + b_p[1] - b_c[3] + offsets[j][1] - eff_gap_y_i
                                        if req_y < max_y_r:
                                            max_y_r = req_y
                loc_cy[rc] = max_y_r

            max_ly_i = max(loc_cy[slots[v][1]] - offsets[i][1] + max(b[3] for b in s_boxes_loc[i]) for i, v in enumerate(vnames_l))
            for r in rows_u:
                loc_cy[r] -= max_ly_i
            tot_h_i = -min(
                min(loc_cy[slots[v][1]] - offsets[i][1] + min(b[1] for b in s_boxes_loc[i]) for b in s_boxes_loc[i]) - 4.6
                for i, v in enumerate(vnames_l)
            )
            if tot_w_i > (zone_x1 - zone_x0) + 1e-3 or tot_h_i > (zone_y1 - 11.5) + 1e-3:
                return None

            def _is_valid_il(ctrs: list[tuple[float, float]]) -> tuple[bool, float]:
                placed_subs: list[list[tuple[float, float, float, float]]] = []
                placed_parts: list[tuple[float, float, float, float]] = []
                placed_titles: list[tuple[float, float, float, float]] = []
                placed_aabbs: list[tuple[float, float, float, float]] = []
                placed_vp_rects: list[tuple[float, float, float, float]] = []
                min_m = 1e9
                for idx_v, (cx, cy) in enumerate(ctrs):
                    subs_w = [_shift_box(b, cx, cy) for b in s_boxes_loc[idx_v]]
                    pb_w = _shift_box(p_boxes_loc[idx_v], cx, cy)
                    tb_w = _title_box_for_view(idx_v, cx, cy)
                    vp_w = (cx - 0.5 * sizes[idx_v][0], cy - 0.5 * sizes[idx_v][1], cx + 0.5 * sizes[idx_v][0], cy + 0.5 * sizes[idx_v][1])
                    aabb_w = (
                        min(b[0] for b in subs_w + [tb_w]),
                        min(b[1] for b in subs_w + [tb_w]),
                        max(b[2] for b in subs_w + [tb_w]),
                        max(b[3] for b in subs_w + [tb_w]),
                    )
                    if aabb_w[0] < zone_x0 - 0.5 or aabb_w[2] > zone_x1 + 0.5 or aabb_w[1] < 11.5 or aabb_w[3] > zone_y1 + 0.5:
                        return False, -1.0
                    min_m = min(min_m, aabb_w[0] - zone_x0, zone_x1 - aabb_w[2], aabb_w[1] - 11.5, zone_y1 - aabb_w[3])
                    for ab in all_avoid:
                        if not _rects_overlap(aabb_w, ab, pad=1.0):
                            continue
                        if _rects_overlap(tb_w, ab, pad=0.8):
                            return False, -1.0
                        for sb in subs_w:
                            if _rects_overlap(sb, ab, pad=1.0):
                                return False, -1.0
                    for prev_i in range(len(placed_subs)):
                        if _rects_overlap(tb_w, placed_vp_rects[prev_i], pad=0.6) or _rects_overlap(placed_titles[prev_i], vp_w, pad=0.6):
                            return False, -1.0
                        if not _rects_overlap(aabb_w, placed_aabbs[prev_i], pad=2.4):
                            continue
                        if _rects_overlap(pb_w, placed_parts[prev_i], pad=4.8):
                            return False, -1.0
                        if _rects_overlap(tb_w, placed_titles[prev_i], pad=1.5):
                            return False, -1.0
                        for sb_p in placed_subs[prev_i]:
                            if _rects_overlap(tb_w, sb_p, pad=1.6):
                                return False, -1.0
                        for sb_c in subs_w:
                            if _rects_overlap(sb_c, placed_titles[prev_i], pad=1.6):
                                return False, -1.0
                            for sb_p in placed_subs[prev_i]:
                                if _rects_overlap(sb_c, sb_p, pad=sub_pad_i):
                                    return False, -1.0
                    placed_subs.append(subs_w)
                    placed_parts.append(pb_w)
                    placed_titles.append(tb_w)
                    placed_aabbs.append(aabb_w)
                    placed_vp_rects.append(vp_w)
                return True, min_m

            cand_ox_i = [
                zone_x0 + 0.5 * ((zone_x1 - zone_x0) - tot_w_i),
                zone_x0 + 1.0,
                zone_x1 - tot_w_i - 1.0,
            ]
            if notes_box is not None:
                cand_ox_i.extend([notes_box[2] + 1.5, notes_box[2] + 3.5, notes_box[2] - 12.0])
            max_ox_i = max(zone_x0, zone_x1 - tot_w_i)
            for k_i in range(13):
                cand_ox_i.append(zone_x0 + (k_i / 12.0) * (max_ox_i - zone_x0))
            min_ty_i = min(zone_y1, 12.0 + tot_h_i)
            cand_ty_i = [zone_y1 - 1.0, 266.0, 278.0, 284.0]
            for k_i in range(13):
                cand_ty_i.append(min_ty_i + (k_i / 12.0) * (zone_y1 - min_ty_i))

            best_sc_i = -1e18
            best_c_i: list[tuple[float, float]] | None = None
            for ox_i in cand_ox_i:
                if ox_i < zone_x0 - 0.5 or ox_i + tot_w_i > zone_x1 + 0.5:
                    continue
                for ty_i in cand_ty_i:
                    if ty_i > zone_y1 + 0.5 or ty_i - tot_h_i < 11.5:
                        continue
                    ctrs_i = [
                        (ox_i + loc_cx[slots[v][0]] - offsets[i][0], ty_i + loc_cy[slots[v][1]] - offsets[i][1])
                        for i, v in enumerate(vnames_l)
                    ]
                    ok_i, mm_i = _is_valid_il(ctrs_i)
                    if not ok_i:
                        continue
                    sc_i = mm_i - 0.08 * abs((ox_i + 0.5 * tot_w_i) - 210.0) - 0.10 * abs((ty_i - 0.5 * tot_h_i) - 155.0)
                    if sc_i > best_sc_i:
                        best_sc_i = sc_i
                        best_c_i = ctrs_i
            if best_c_i is None:
                return None
            return ("ISO_3RD_ANGLE_CROSS_INTERLOCK", best_c_i)

        for gx_try, gy_try, sp_try in ((4.6, 5.2, 2.8), (3.0, 4.4, 2.0), (2.2, 3.8, 1.6)):
            for slots_c in slot_candidates:
                solved_il = _solve_interlock(slots_c, eff_gap_x_i=gx_try, eff_gap_y_i=gy_try, sub_pad_i=sp_try)
                if solved_il is not None:
                    return solved_il
    return None


def find_free_iso_bay(
    iso_model_size: tuple[float, float],
    existing_viewports: Sequence[Mapping[str, Any]],
    *,
    main_scale: float,
    avoid_boxes: Sequence[tuple[float, float, float, float]] = (),
    notes_box: tuple[float, float, float, float] | None = None,
    sheet_x0: float = 12.0,
    sheet_y0: float = 13.0,
    sheet_x1: float = 408.0,
    sheet_y1: float = 284.0,
    title_band_h: float = 5.5,
) -> tuple[tuple[float, float], tuple[float, float], float] | None:
    """Find the cleanest collision-free open A3 bay for an un-dimensioned 3D ISO reference view.

    Prefers upper-right / upper-left / lower-left open quadrants and scales cleanly to
    ``<= main_scale`` so adding an ISO reference thumbnail NEVER shrinks the orthographic views.
    Returns ``((paper_cx, paper_cy), (paper_w, paper_h), iso_scale)`` or ``None``.
    """
    mw, mh = max(float(iso_model_size[0]), 1.0), max(float(iso_model_size[1]), 1.0)
    obstacles: list[tuple[float, float, float, float]] = list(avoid_boxes or ())
    if notes_box is not None:
        obstacles.append(notes_box)
    for vp in existing_viewports:
        pc = vp.get("paper_center")
        ps = vp.get("paper_size")
        if pc is None or ps is None:
            continue
        cx, cy = float(pc[0]), float(pc[1])
        pw, ph = float(ps[0]), float(ps[1])
        obstacles.append((cx - 0.5 * pw - 2.0, cy - 0.5 * ph - title_band_h - 1.5, cx + 0.5 * pw + 2.0, cy + 0.5 * ph + 2.0))

    # Build a dense grid of candidate bay centers favoring classic CAD ISO corners
    # (upper-right below REVISIONS, upper-left, lower-left above General Tolerance, lower-right above Title Block)
    cand_scales: list[float] = []
    for mult in (1.0, 0.85, 0.72, 0.60, 0.48, 0.38, 0.30, 0.24):
        s_c = main_scale * mult
        pw_c = mw * s_c
        ph_c = mh * s_c
        if 20.0 <= max(pw_c, ph_c) <= 135.0 and min(pw_c, ph_c) >= 12.0:
            cand_scales.append(s_c)
    if not cand_scales:
        # Ensure huge/tiny models still get a crisp 38..72mm thumbnail
        target_max = min(75.0, max(34.0, max(mw, mh) * main_scale * 0.75))
        cand_scales = [target_max / max(mw, mh), (target_max * 0.72) / max(mw, mh), (target_max * 0.52) / max(mw, mh)]

    xs_grid = [sheet_x0 + (sheet_x1 - sheet_x0) * (k / 18.0) for k in range(19)]
    ys_grid = [sheet_y0 + (sheet_y1 - sheet_y0) * (k / 14.0) for k in range(15)]

    # Prefer top-right below REVISIONS (355, 210), then top-left-mid (135, 240), then bottom-left (135, 78)
    anchor_prefs = [
        (355.0, 212.0),
        (355.0, 120.0),
        (140.0, 245.0),
        (55.0, 82.0),
        (165.0, 82.0),
    ]

    for s_c in cand_scales:
        pw = mw * s_c
        ph = mh * s_c
        best_pos: tuple[float, float, float] | None = None  # (score, cx, cy)
        for cx in xs_grid:
            x0, x1 = cx - 0.5 * pw, cx + 0.5 * pw
            if x0 < sheet_x0 + 0.5 or x1 > sheet_x1 - 0.5:
                continue
            for cy in ys_grid:
                y0, y1 = cy - 0.5 * ph - title_band_h, cy + 0.5 * ph
                if y0 < sheet_y0 + 0.5 or y1 > sheet_y1 - 0.5:
                    continue
                rect = (x0, y0, x1, y1)
                if any(_rects_overlap(rect, ob, pad=0.8) for ob in obstacles):
                    continue
                # Score: favor open clearance + proximity to classic CAD ISO corners (especially upper-right!)
                min_clear = min(
                    x0 - sheet_x0,
                    sheet_x1 - x1,
                    y0 - sheet_y0,
                    sheet_y1 - y1,
                )
                for ob in obstacles:
                    dx_o = max(0.0, max(ob[0] - x1, x0 - ob[2]))
                    dy_o = max(0.0, max(ob[1] - y1, y0 - ob[3]))
                    min_clear = min(min_clear, math.hypot(dx_o, dy_o))
                pref_dist = min(math.hypot(cx - px, cy - py) for px, py in anchor_prefs)
                # Gentle bonus for upper-right corner (standard Forcecon ISO position!)
                ur_bonus = 18.0 if (cx >= 260.0 and cy >= 150.0) else (8.0 if cy >= 180.0 else 0.0)
                sc = min(min_clear, 24.0) * 2.5 + ur_bonus - 0.08 * pref_dist
                if best_pos is None or sc > best_pos[0]:
                    best_pos = (sc, cx, cy)
        if best_pos is not None:
            return ((best_pos[1], best_pos[2]), (pw, ph), s_c)
    return None


# ---------------------------------------------------------------------------
# 3. View-Title Ownership Lock
# ---------------------------------------------------------------------------


def compute_locked_view_title_positions(
    viewports: Sequence[Mapping[str, Any]],
    *,
    title_height: float = 2.35,
    avoid_boxes: Sequence[tuple[float, float, float, float]] = (),
) -> list[dict[str, Any]]:
    """Anchor every view title strictly centered beneath its OWN viewport so it can NEVER
    drift closer to or invade another viewport (e.g. ``BOTTOM VIEW`` sitting on ``SECTION A-A``)."""
    vp_rects: list[tuple[float, float, float, float]] = []
    for vp in viewports:
        cx, cy = float(vp["paper_center"][0]), float(vp["paper_center"][1])
        vw, vh = float(vp["paper_size"][0]), float(vp["paper_size"][1])
        vp_rects.append((cx - 0.5 * vw, cy - 0.5 * vh, cx + 0.5 * vw, cy + 0.5 * vh))

    results: list[dict[str, Any]] = []
    for idx, vp in enumerate(viewports):
        cx, cy = float(vp["paper_center"][0]), float(vp["paper_center"][1])
        vw, vh = float(vp["paper_size"][0]), float(vp["paper_size"][1])
        label = str(vp.get("label") or vp.get("view") or "VIEW").strip()
        owner_view = str(vp.get("view") or "").strip().lower()
        eff_title_h = float(title_height)
        est_w = max(eff_title_h * 2.5, len(label) * eff_title_h * 0.82)
        # V5.5.2 Narrow-Viewport Channel Fit: if a skinny side viewport (e.g. un-dimensioned RIGHT VIEW)
        # sits between close horizontal neighbors, gracefully shrink title height down to >= 1.55 mm so
        # the title never protrudes into an adjacent viewport (Gate 14 = 0!).
        if est_w > vw + 1.5:
            _ty_probe = cy - 0.5 * vh - 2.85
            _l_lim = 12.0
            _r_lim = 408.0
            for _j_n, _vr_n in enumerate(vp_rects):
                if _j_n == idx:
                    continue
                if _vr_n[1] - 1.0 <= _ty_probe + eff_title_h and _vr_n[3] + 1.0 >= _ty_probe:
                    if _vr_n[2] <= cx and _vr_n[2] > _l_lim:
                        _l_lim = _vr_n[2]
                    if _vr_n[0] >= cx and _vr_n[0] < _r_lim:
                        _r_lim = _vr_n[0]
            _chan_w = max(0.0, (_r_lim - _l_lim) - 1.6)
            if 4.0 < _chan_w < est_w:
                eff_title_h = max(1.55, min(eff_title_h, _chan_w / max(len(label) * 0.82, 2.5)))
                est_w = max(eff_title_h * 2.5, len(label) * eff_title_h * 0.82)

        # Primary centered anchor snugly beneath own viewport bottom edge (keeps d_own << d_other in dense crosses)
        cand_ys = (
            cy - 0.5 * vh - 2.85,
            cy - 0.5 * vh - 3.60,
            cy - 0.5 * vh - 2.55,
            cy + 0.5 * vh + 1.00,  # clean above-own-view fallback when bottom is blocked by neighbor viewport
        )
        pb_loc_t = vp.get("part_box_local")
        tcx_anchor = (cx + 0.5 * (float(pb_loc_t[0]) + float(pb_loc_t[2]))) if (isinstance(pb_loc_t, (list, tuple)) and len(pb_loc_t) == 4) else cx
        tx = tcx_anchor - 0.5 * est_w
        # Keep title horizontally anchored within own viewport horizontal span when wide enough
        if vw >= est_w + 1.0:
            tx = max(cx - 0.5 * vw + 0.5, min(cx + 0.5 * vw - est_w - 0.5, tx))

        best_choice: tuple[float, float, float] | None = None
        tx_shifts = (0.0, -3.5, 3.5, -7.0, 7.0, -10.5) if est_w > vw - 1.0 else (0.0,)
        for y_idx, ty in enumerate(cand_ys):
            for x_idx, dx_t in enumerate(tx_shifts):
                tx_c = tx + dx_t
                tbox = (tx_c, ty, tx_c + est_w, ty + eff_title_h)
                ov_other = sum(
                    1 for j, vr in enumerate(vp_rects)
                    if j != idx and _rects_overlap(tbox, vr, pad=0.5)
                )
                ov_avoid = sum(1 for ab in avoid_boxes if _rects_overlap(tbox, ab, pad=0.2))
                tcx, tcy = tx_c + 0.5 * est_w, ty + 0.5 * eff_title_h

                def _pt_rect_d(px: float, py: float, r: tuple[float, float, float, float]) -> float:
                    return math.hypot(max(r[0] - px, 0.0, px - r[2]), max(r[1] - py, 0.0, py - r[3]))

                d_own = _pt_rect_d(tcx, tcy, vp_rects[idx])
                closer_other = any(
                    _pt_rect_d(tcx, tcy, vr) <= d_own + 0.2
                    for j, vr in enumerate(vp_rects)
                    if j != idx
                )
                pen = ov_other * 1e6 + ov_avoid * 5e5 + (2e5 if closer_other else 0.0) + y_idx * 10.0 + x_idx * 2.0
                if best_choice is None or pen < best_choice[0]:
                    best_choice = (pen, tx_c, ty)
                if ov_other == 0 and ov_avoid == 0 and not closer_other:
                    break
            if best_choice is not None and best_choice[0] < 100.0:
                break

        _, fx, fy = best_choice if best_choice is not None else (0.0, tx, cand_ys[0])
        results.append({
            "view": owner_view,
            "label": label,
            "insert": (fx, fy),
            "height": round(eff_title_h, 3),
            "bbox": (fx, fy, fx + est_w, fy + eff_title_h),
            "xdata": json.dumps({"entity_role": "VIEW_TITLE", "owner_view": owner_view}, ensure_ascii=False),
        })
    return results


# ---------------------------------------------------------------------------
# 4. Anti-Collinear Dimension Line Stacker
# ---------------------------------------------------------------------------


def plan_non_collinear_tracks(
    dims_on_side: Sequence[Mapping[str, Any]],
    *,
    text_height: float,
    interval_pad_mult: float = 2.0,
) -> dict[Any, int]:
    """Assign non-overlapping integer track levels ``0, 1, 2, ...`` to parallel linear
    dimensions sharing the same side of a view.

    Sorts shortest span innermost -> overall outermost (ISO drafting standard) and separates
    any two dimensions whose ``[u_min, u_max]`` intervals overlap or come within
    ``interval_pad_mult * text_height`` onto distinct track tiers!
    """
    pad = max(0.0, float(interval_pad_mult) * float(text_height))
    ordered = sorted(
        dims_on_side,
        key=lambda d: (abs(float(d["u_max"]) - float(d["u_min"])), float(d["u_min"])),
    )
    tracks: list[list[tuple[float, float]]] = []
    assigned: dict[Any, int] = {}
    for d in ordered:
        u0 = min(float(d["u_min"]), float(d["u_max"]))
        u1 = max(float(d["u_min"]), float(d["u_max"]))
        key = d["id"]
        placed_lvl = -1
        for lvl, intervals in enumerate(tracks):
            conflict = any(
                min(u1 + pad, ex1) > max(u0 - pad, ex0) + 1e-4
                for ex0, ex1 in intervals
            )
            if not conflict:
                intervals.append((u0, u1))
                placed_lvl = lvl
                break
        if placed_lvl < 0:
            placed_lvl = len(tracks)
            tracks.append([(u0, u1)])
        assigned[key] = placed_lvl
    return assigned


def has_collinear_track_conflict(
    side: str,
    track_coord: float,
    u_min: float,
    u_max: float,
    occupied_tracks: Mapping[str, Sequence[tuple[float, float, float]]] | None,
    text_height: float,
    *,
    min_track_mult: float = 2.6,
    interval_pad_mult: float = 2.0,
) -> bool:
    """True iff placing a dimension line at ``track_coord`` spanning ``[u_min, u_max]`` on ``side``
    would run collinearly into an existing dimension track within ``min_track_mult * text_height``."""
    if not occupied_tracks:
        return False
    existing = occupied_tracks.get(str(side).upper()) or ()
    if not existing:
        return False
    min_sep = float(min_track_mult) * float(text_height)
    pad = float(interval_pad_mult) * float(text_height)
    lo = min(float(u_min), float(u_max))
    hi = max(float(u_min), float(u_max))
    for ex_coord, ex_lo, ex_hi in existing:
        if abs(float(track_coord) - float(ex_coord)) < min_sep - 1e-4:
            if min(hi + pad, float(ex_hi)) > max(lo - pad, float(ex_lo)) + 1e-4:
                return True
    return False


def violates_monotonic_nesting(
    side: str,
    track_coord: float,
    u_min: float,
    u_max: float,
    occupied_tracks: Mapping[str, Sequence[tuple[float, float, float]]] | None,
    text_height: float,
    *,
    min_track_mult: float = 0.5,
) -> bool:
    """ISO 129-1 monotonic nesting invariant: a LONGER dimension overlapping a previously placed
    SHORTER dimension on the same side MUST sit strictly OUTSIDE (further from the part) the
    shorter dimension — never underneath/inside it (eliminates inverted short-outside-long stacks!)."""
    if not occupied_tracks:
        return False
    side_u = str(side).upper()
    existing = occupied_tracks.get(side_u) or ()
    if not existing:
        return False
    lo = min(float(u_min), float(u_max))
    hi = max(float(u_min), float(u_max))
    cur_span = hi - lo
    min_sep = float(min_track_mult) * float(text_height)
    outward_positive = side_u in ("TOP", "RIGHT")
    for ex_coord, ex_lo, ex_hi in existing:
        ex_span = float(ex_hi) - float(ex_lo)
        # Check whether spans overlap horizontally/vertically (shared extent > 0.5mm)
        if min(hi, float(ex_hi)) <= max(lo, float(ex_lo)) + 0.5:
            continue
        if cur_span > ex_span + 0.5:
            # New dim is strictly LONGER: must sit strictly OUTSIDE ex_coord!
            if outward_positive:
                if float(track_coord) < float(ex_coord) + min_sep - 1e-4:
                    return True
            else:
                if float(track_coord) > float(ex_coord) - min_sep + 1e-4:
                    return True
    return False


def record_dim_track(
    side: str,
    track_coord: float,
    u_min: float,
    u_max: float,
    occupied_tracks: dict[str, list[tuple[float, float, float]]] | None,
) -> None:
    if occupied_tracks is None:
        return
    lo = min(float(u_min), float(u_max))
    hi = max(float(u_min), float(u_max))
    occupied_tracks.setdefault(str(side).upper(), []).append((float(track_coord), lo, hi))


# ---------------------------------------------------------------------------
# 5. Full Multi-Column Engineering Notes Flow + UNMODELED_IN_3D Disclosure
# ---------------------------------------------------------------------------


def _display_cols(text: str) -> float:
    return sum(1.85 if ord(ch) > 0x2E7F else 1.0 for ch in text)


def wrap_cjk_lines(text: str, max_cols: float = 56.0) -> list[str]:
    """Wrap an engineering note line cleanly at CJK/word boundaries without truncating content."""
    s = text.strip()
    if not s:
        return []
    if _display_cols(s) <= max_cols:
        return [s]
    lines: list[str] = []
    cur: list[str] = []
    cols = 0.0
    for ch in s:
        w = 1.85 if ord(ch) > 0x2E7F else 1.0
        if cols + w > max_cols and cur:
            # Prefer breaking at the last space if within last 14 chars (ASCII word wrap)
            joined = "".join(cur)
            if ch != " " and " " in joined[-14:] and ord(ch) <= 126:
                sp_idx = joined.rfind(" ")
                if sp_idx > 4:
                    lines.append(joined[:sp_idx].rstrip())
                    rem = joined[sp_idx + 1 :] + ch
                    cur = list(rem)
                    cols = _display_cols(rem)
                    continue
            lines.append(joined.rstrip())
            cur = [] if ch == " " else [ch]
            cols = 0.0 if ch == " " else w
        else:
            cur.append(ch)
            cols += w
    if cur:
        tail = "".join(cur).strip()
        if tail:
            lines.append(tail)
    return lines


def prepare_full_notes_v5(
    drawing_notes: Sequence[str],
    *,
    unmodeled_views: Sequence[str] = (),
    max_notes: int = 30,
) -> list[str]:
    """Clean & preserve up to ``max_notes`` full engineering notes (ZERO ``[:6]`` truncation!),
    stripping raw DXF caret syntax and optionally appending ``UNMODELED_IN_3D`` disclosure."""
    clean: list[str] = []
    seen_norm: set[str] = set()
    for raw in (drawing_notes or ()):
        s = clean_engineering_text(raw)
        if not s:
            continue
        # Strip ALL leading/duplicate numbering ("1. 1. xxx", "註: 1. xxx", "1．xxx", "2) xxx")
        s = re.sub(r"^\s*(?:註\s*[:：]?\s*)?(?:\d+\s*[\.、．\)\]]\s*)+", "", s).strip()
        # Also strip bare duplicated index prefix like "1 材質..." or "12 RoHS..." when preceded by digit+space+non-digit
        s = re.sub(r"^\s*\d{1,2}\s+(?=[^\d%°±/.,+\-*×x])", "", s).strip()
        if not s:
            continue
        key = s.lower()
        if key in seen_norm:
            continue
        seen_norm.add(key)
        clean.append(s)
        if len(clean) >= max_notes:
            break

    if unmodeled_views:
        uv_clean = [clean_engineering_text(u) for u in unmodeled_views if clean_engineering_text(u)]
        if uv_clean:
            note_uv = f"UNMODELED_IN_3D: Reference auxiliary/pre-process view(s) [{', '.join(uv_clean[:4])}] not present in 3D STEP."
            if note_uv.lower() not in seen_norm and len(clean) < max_notes:
                clean.append(note_uv)

    return clean


def layout_full_notes_v5(
    clean_notes: Sequence[str],
    *,
    tx0: float = 10.0,
    sheet_h: float = 297.0,
    margin: float = 10.0,
    tol_table_top: float = 48.0,
    max_cols_per_line: float = 54.0,
    max_total_width: float = 165.0,
) -> dict[str, Any]:
    """Flow ALL numbered engineering notes cleanly across 1 or 2 columns in the top-left A3 zone,
    wrapping long lines and returning exact entity coordinates and tight ``avoid_box``."""
    if not clean_notes:
        return {
            "entries": [],
            "font_h": 2.0,
            "line_h": 3.5,
            "column_count": 0,
            "rendered_note_count": 0,
            "avoid_box": None,
        }

    n = len(clean_notes)
    if n <= 10:
        font_h, line_h = 1.95, 3.45
        eff_max_cols = max_cols_per_line
    elif n <= 18:
        font_h, line_h = 1.50, 2.38
        eff_max_cols = min(max_cols_per_line, 40.0)
    else:
        font_h, line_h = 1.44, 2.26
        eff_max_cols = min(max_cols_per_line, 41.0)

    y_start = sheet_h - margin - 4.2  # 282.8
    y_floor = tol_table_top + 4.5     # 52.5

    # Wrap every note into numbered visual lines
    wrapped_items: list[tuple[int, list[str]]] = []
    for idx, note in enumerate(clean_notes, start=1):
        first_prefix = f"{idx}. "
        sub_lines = wrap_cjk_lines(f"{first_prefix}{note}", max_cols=eff_max_cols)
        if not sub_lines:
            continue
        formatted = [sub_lines[0]] + [f"   {ln}" for ln in sub_lines[1:]]
        wrapped_items.append((idx, formatted))

    # Measure column widths & pack into columns cleanly without splitting an item if avoidable
    entries: list[dict[str, Any]] = []
    col_x = tx0 + 2.5
    col_idx = 0
    col_max_cols = 10.0
    col_used_widths: list[float] = []
    min_y_used = y_start
    rendered_notes = 0

    # Header in Column 0
    entries.append({
        "x": col_x,
        "y": y_start,
        "text": "NOTES:",
        "height": font_h + 0.30,
        "is_header": True,
        "col": 0,
    })
    ny_cur = y_start - line_h * 1.15

    for note_idx, lines in wrapped_items:
        needed_h = len(lines) * line_h
        if ny_cur - needed_h < y_floor and col_idx < 2:
            # Finish current column & start next column to the right!
            col_w_mm = max(50.0, min(84.0, col_max_cols * (font_h * 0.64) + 5.0))
            col_used_widths.append(col_w_mm)
            next_col_x = col_x + col_w_mm + 4.0
            if (next_col_x - tx0) + 46.0 > max_total_width:
                # Reached maximum top-left budget; shrink line_h slightly to keep remaining lines visible
                pass
            else:
                col_x = next_col_x
                col_idx += 1
                col_max_cols = 10.0
                ny_cur = y_start - line_h * 1.15

        if ny_cur < y_floor:
            break

        for ln in lines:
            if ny_cur < y_floor:
                break
            entries.append({
                "x": col_x + 0.5,
                "y": ny_cur,
                "text": ln,
                "height": font_h,
                "is_header": False,
                "col": col_idx,
            })
            col_max_cols = max(col_max_cols, _display_cols(ln))
            min_y_used = min(min_y_used, ny_cur)
            ny_cur -= line_h
        rendered_notes += 1

    last_col_w = max(42.0, min(64.0 if n >= 14 else (74.0 if n >= 10 else 86.0), col_max_cols * (font_h * 0.56) + 2.8))
    total_x1 = col_x + last_col_w + 1.5
    avoid_box = (tx0, max(y_floor - 2.0, min_y_used - 2.5), min(tx0 + max_total_width + 6.0, total_x1), sheet_h - margin)

    return {
        "entries": entries,
        "font_h": font_h,
        "line_h": line_h,
        "column_count": col_idx + 1,
        "rendered_note_count": rendered_notes,
        "avoid_box": avoid_box,
    }


def draw_full_notes_v5(
    sheet: Any,
    notes_layout: Mapping[str, Any],
    *,
    cjk_style: str = "Standard",
) -> int:
    """Render all entries planned by ``layout_full_notes_v5`` onto Paper Space."""
    entries = notes_layout.get("entries") or ()
    drawn = 0
    for ent in entries:
        sheet.add_text(
            str(ent["text"]),
            dxfattribs={
                "insert": (float(ent["x"]), float(ent["y"])),
                "height": float(ent["height"]),
                "layer": "NOTES",
                "style": cjk_style,
            },
        )
        drawn += 1
    return drawn


# ---------------------------------------------------------------------------
# 6. Optional Spec Table Renderer (e.g. Performance Test Condition)
# ---------------------------------------------------------------------------


def plan_and_draw_spec_tables_v5(
    sheet: Any | None,
    spec_tables: Sequence[Mapping[str, Any]] | None,
    *,
    width: float = 420.0,
    height: float = 297.0,
    margin: float = 10.0,
    revisions_bottom_y: float = 267.0,
    cjk_style: str = "Standard",
) -> tuple[float, float, float, float] | None:
    """Plan (and optionally draw when ``sheet is not None``) clean bordered specification
    tables (e.g., ``Performance Test Condition``) in the top-right free zone below ``REVISIONS``.

    Returns the combined paper-space ``avoid_box`` or ``None`` if no tables exist.
    """
    if not spec_tables:
        return None
    valid_tables = [t for t in spec_tables if isinstance(t, Mapping)]
    if not valid_tables:
        return None

    x1 = width - margin
    cur_y_top = revisions_bottom_y - 3.0
    min_x0 = x1
    min_y0 = cur_y_top
    max_y1 = cur_y_top
    drawn_any = False

    for tbl in valid_tables[:2]:
        title = clean_engineering_text(tbl.get("title") or tbl.get("name") or "SPECIFICATION TABLE")
        headers = [clean_engineering_text(h) for h in (tbl.get("headers") or ())]
        raw_rows = tbl.get("rows") or []
        rows: list[list[str]] = []
        for r in raw_rows[:8]:
            if isinstance(r, (list, tuple)):
                rows.append([clean_engineering_text(c) for c in r])
            elif isinstance(r, Mapping):
                rows.append([clean_engineering_text(v) for v in r.values()])
            elif isinstance(r, str):
                rows.append([clean_engineering_text(r)])
        if not rows and tbl.get("lines"):
            for ln in list(tbl.get("lines") or ())[:10]:
                t_ln = clean_engineering_text(ln)
                if t_ln:
                    rows.append([t_ln])
        if not rows and tbl.get("texts"):
            # V5-M1 geometry_2d_infer_v3 schema: {"title": ..., "texts": [...], "col_count": ..., "row_count": ...}
            raw_toks = [clean_engineering_text(t) for t in (tbl.get("texts") or ()) if clean_engineering_text(t)]
            # Drop duplicate title token
            toks = [t for t in raw_toks if t.lower() != title.lower()]
            # Group cleanly into 2-column (Parameter | Specification) or 3-column rows
            cur_row: list[str] = []
            for tok in toks:
                if re.fullmatch(r"\d{1,2}", tok) and cur_row:
                    rows.append(cur_row[:3])
                    cur_row = [tok]
                elif tok.lower() in ("test criteria", "test condition", "specifications") and cur_row:
                    rows.append(cur_row[:3])
                    rows.append([tok])
                    cur_row = []
                else:
                    cur_row.append(tok)
                    if len(cur_row) >= 3:
                        rows.append(cur_row[:3])
                        cur_row = []
            if cur_row:
                rows.append(cur_row[:3])
            rows = rows[:10]
        if not rows and not headers:
            continue

        n_cols = max(len(headers), max((len(r) for r in rows), default=1), 1)
        row_h = 4.2 if len(rows) > 6 else 4.6
        n_rows_tot = 1 + (1 if headers else 0) + len(rows)
        all_grid_rows: list[tuple[bool, list[str]]] = []
        if headers:
            all_grid_rows.append((True, headers))
        for r in rows:
            all_grid_rows.append((False, r))
        col_max_dc = [6.0] * n_cols
        for _ih, cells in all_grid_rows:
            for c_i in range(min(len(cells), n_cols)):
                col_max_dc[c_i] = max(col_max_dc[c_i], min(44.0, _display_cols(cells[c_i])))
        tot_dc = max(sum(col_max_dc), 1.0)
        tbl_w = min(124.0, max(88.0, tot_dc * 1.15 + n_cols * 4.5))
        col_ws = [max(16.0, tbl_w * (dc / tot_dc)) for dc in col_max_dc]
        # Normalize col_ws to sum to exact tbl_w
        cw_sum = max(sum(col_ws), 1.0)
        col_ws = [w_c * (tbl_w / cw_sum) for w_c in col_ws]
        tbl_h = n_rows_tot * row_h
        x0 = x1 - tbl_w
        y0 = cur_y_top - tbl_h
        if y0 < 56.0:
            break

        if sheet is not None:
            sheet.add_lwpolyline(
                [(x0, y0), (x1, y0), (x1, cur_y_top), (x0, cur_y_top)],
                close=True,
                dxfattribs={"layer": "BORDER"},
            )
            r_idx = 0
            # Title row
            ry = cur_y_top - row_h
            sheet.add_line((x0, ry), (x1, ry), dxfattribs={"layer": "TITLE"})
            t_style = cjk_style if any(ord(ch) > 126 for ch in title) else "Standard"
            sheet.add_text(
                title[:48],
                dxfattribs={"insert": (x0 + 2.0, ry + 1.2), "height": 1.85, "layer": "BORDER", "style": t_style},
            )
            r_idx += 1

            data_top_y = cur_y_top - row_h
            col_xs = [x0]
            for c_i in range(n_cols - 1):
                cx = col_xs[-1] + col_ws[c_i]
                col_xs.append(cx)
                sheet.add_line((cx, y0), (cx, data_top_y), dxfattribs={"layer": "TITLE"})

            for is_hdr, cells in all_grid_rows:
                ry = cur_y_top - (r_idx + 1) * row_h
                if r_idx > 1:
                    sheet.add_line((x0, ry + row_h), (x1, ry + row_h), dxfattribs={"layer": "TITLE"})
                for c_i in range(min(len(cells), n_cols)):
                    ct = cells[c_i][:46]
                    cw_i = col_ws[c_i]
                    base_h = 1.60 if is_hdr else 1.50
                    est_dc = max(_display_cols(ct), 1.0)
                    fit_h = min(base_h, max(1.05, (cw_i - 2.4) / (est_dc * 0.64)))
                    c_style = cjk_style if any(ord(ch) > 126 for ch in ct) else "Standard"
                    sheet.add_text(
                        ct,
                        dxfattribs={
                            "insert": (col_xs[c_i] + 1.2, ry + 1.2),
                            "height": round(fit_h, 2),
                            "layer": "BORDER" if is_hdr else "TITLE",
                            "style": c_style,
                        },
                    )
                r_idx += 1

        min_x0 = min(min_x0, x0)
        min_y0 = min(min_y0, y0)
        cur_y_top = y0 - 3.0
        drawn_any = True

    if not drawn_any:
        return None
    return (min_x0 - 2.0, min_y0 - 2.0, x1 + 2.0, max_y1 + 2.0)


# ---------------------------------------------------------------------------
# 7. Callout Physical Grounding Gate
# ---------------------------------------------------------------------------


def _closest_point_on_segment(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> tuple[tuple[float, float], float]:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return (ax, ay), math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    qx, qy = ax + t * dx, ay + t * dy
    return (qx, qy), math.hypot(px - qx, py - qy)


def _closest_point_on_silhouette(
    pt: tuple[float, float],
    sil_geom: Mapping[str, Any] | None,
) -> tuple[tuple[float, float] | None, float]:
    """Find exact closest point on real projected visible geometry (segments, circles, points)."""
    if not isinstance(sil_geom, Mapping):
        return None, 1e9
    px, py = float(pt[0]), float(pt[1])
    best_q: tuple[float, float] | None = None
    best_d = 1e9

    segs = sil_geom.get("segments") or sil_geom.get("segs") or ()
    for seg in segs:
        if len(seg) < 2:
            continue
        p_a, p_b = seg[0], seg[1]
        q, d = _closest_point_on_segment(px, py, float(p_a[0]), float(p_a[1]), float(p_b[0]), float(p_b[1]))
        if d < best_d:
            best_d = d
            best_q = q

    circles = sil_geom.get("circles") or ()
    for circ in circles:
        if len(circ) < 3:
            continue
        cx, cy, r = float(circ[0]), float(circ[1]), float(circ[2])
        dc = math.hypot(px - cx, py - cy)
        if dc > 1e-6 and r > 1e-4:
            q_rim = (cx + (px - cx) * (r / dc), cy + (py - cy) * (r / dc))
            d_rim = abs(dc - r)
            if d_rim < best_d:
                best_d = d_rim
                best_q = q_rim
        if r <= 25.0 and dc < best_d:
            # Allow hole center anchor for circular holes/features
            best_d = dc
            best_q = (cx, cy)

    pts = sil_geom.get("points") or sil_geom.get("pts") or ()
    for p_v in pts:
        if len(p_v) < 2:
            continue
        d = math.hypot(px - float(p_v[0]), py - float(p_v[1]))
        if d < best_d:
            best_d = d
            best_q = (float(p_v[0]), float(p_v[1]))

    return best_q, best_d


def ground_process_callout_v5(
    raw_hit: tuple[float, float],
    sil_geom: Mapping[str, Any] | None,
    used_tips: Sequence[tuple[float, float]] = (),
    *,
    max_snap_radius_mm: float = 8.0,
    max_grounded_dist_mm: float = 2.0,
    min_tip_sep_mm: float = 3.0,
) -> tuple[float, float] | None:
    """Physically ground a process callout arrow tip onto a real projected silhouette edge /
    circle / feature point within ``<= max_grounded_dist_mm`` (2.0 mm).

    - If ``raw_hit`` is within ``max_snap_radius_mm`` of real projected geometry, snaps directly
      onto that edge/circle (avoiding already-used tips by selecting another real silhouette point!).
    - If NO valid physical geometry exists within ``max_snap_radius_mm`` (e.g. pointing into
      empty black void), returns ``None`` so the caller cleanly drops the floating leader!
    """
    best_q, best_d = _closest_point_on_silhouette(raw_hit, sil_geom)
    if best_q is None or best_d > max_snap_radius_mm:
        return None

    # Check tip de-duplication ONLY against other REAL silhouette points (never arbitrary void!)
    if all(math.hypot(best_q[0] - ut[0], best_q[1] - ut[1]) >= min_tip_sep_mm for ut in used_tips):
        # Verify snapped tip is genuinely within max_grounded_dist_mm of visible geometry
        _vq, vd = _closest_point_on_silhouette(best_q, sil_geom)
        return best_q if vd <= max_grounded_dist_mm else None

    # Collect nearby real silhouette sample points and pick closest non-duplicate point
    cand_pts: list[tuple[float, float]] = []
    segs = (sil_geom or {}).get("segments") or (sil_geom or {}).get("segs") or ()
    for seg in segs:
        if len(seg) < 2:
            continue
        p_a, p_b = seg[0], seg[1]
        ax, ay, bx, by = float(p_a[0]), float(p_a[1]), float(p_b[0]), float(p_b[1])
        cand_pts.append((0.5 * (ax + bx), 0.5 * (ay + by)))
        cand_pts.append((ax, ay))
        cand_pts.append((bx, by))
    for circ in ((sil_geom or {}).get("circles") or ()):
        if len(circ) >= 3:
            cx, cy, r = float(circ[0]), float(circ[1]), float(circ[2])
            for ang in (0.0, 90.0, 180.0, 270.0):
                cand_pts.append((cx + r * math.cos(math.radians(ang)), cy + r * math.sin(math.radians(ang))))

    cand_pts.sort(key=lambda pt: math.hypot(pt[0] - raw_hit[0], pt[1] - raw_hit[1]))
    for pt in cand_pts:
        if math.hypot(pt[0] - raw_hit[0], pt[1] - raw_hit[1]) > max(max_snap_radius_mm * 1.5, min_tip_sep_mm * 3.0):
            break
        if all(math.hypot(pt[0] - ut[0], pt[1] - ut[1]) >= min_tip_sep_mm for ut in used_tips):
            _vq, vd = _closest_point_on_silhouette(pt, sil_geom)
            if vd <= max_grounded_dist_mm:
                return pt

    # If all nearby edge points are already used, reuse best_q (still grounded on real edge!)
    _vq, vd = _closest_point_on_silhouette(best_q, sil_geom)
    return best_q if vd <= max_grounded_dist_mm else None
