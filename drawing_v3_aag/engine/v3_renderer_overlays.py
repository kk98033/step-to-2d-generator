"""V5.7 Modular Overlays, Callouts, Circular/Angular Dimensions, Title Block & Detail-B Helpers.

Split out of ``v3_renderer.py`` to keep ``v3_renderer.py`` cleanly modular (< 480 KB)
and host the V5.7 universal surface-zone / paint / thermal hatch overlay renderer.
"""

from __future__ import annotations

import datetime
import json
import math
import re
from typing import Any, Mapping, Sequence

import ezdxf
from ezdxf import bbox
from ezdxf.enums import TextEntityAlignment

from .brep_aag import BRepAAG, _dot, _unit
from .cjk_dxf_font_fix import (
    decode_autocad_mif,
    ensure_cjk_note_style,
)
from .iso_layout_v5 import (
    clean_engineering_text,
    compute_locked_view_title_positions,
    draw_full_notes_v5,
    ground_process_callout_v5,
    is_non_callout_view_title,
    layout_full_notes_v5,
    plan_and_draw_spec_tables_v5,
    prepare_full_notes_v5,
)
from .primitive_extractors import LogicalCylinder
from .quality_audit import (
    APPID,
    STANDARD_SCALES,
    _point_to_segment_dist,
    format_standard_scale,
)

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
    part_bbox: tuple[float, float, float, float] | None = None,
    future_ext_coords: Mapping[str, Sequence[tuple[float, float]]] | None = None,
    typo_scale: float = 1.0,
    require_collision_free: bool = False,
    balloon_color_scheme: str = "dual",
    extra_avoid_boxes: Sequence[tuple[float, float, float, float]] = (),
    raw_text_box: tuple[float, float, float, float] | None = None,
) -> list[Any]:
    """Draw a Forcecon-authentic CPK elongated beveled capsule (<01>) or FAI circle ((01)) adjacent to a
    dimension text, strictly avoiding part_bbox, ALL occupied annotation boxes, ALL segments, and pending ext lines."""
    parsed = _parse_cpk_symbol(cpk_symbol, is_critical_cpk=is_critical_cpk)
    if parsed is None or text_box is None:
        return []
    kind, inner = parsed
    inv_s = 1.0 / max(paper_scale, 0.05)
    ts_b = max(0.72, min(1.0, float(typo_scale)))
    scheme_norm = str(balloon_color_scheme or "dual").strip().lower()
    target_layer = "CPK_SYMBOL" if (kind == "HEX" or scheme_norm == "yellow") else "FAI_BALLOON"

    # V5.9.1 Forcecon-Authentic Geometry:
    # - FAI (XX): crisp larger circle (r = 1.85/2.05/2.25 * ts_b * inv_s, text_h = 0.84 * r)
    # - CPK <XX>: 6-pt elongated beveled hexagon/capsule (width:height ≈ 1.67:1, rx=2.40, ry=1.44, sx=0.56*rx)
    if kind == "CIRCLE":
        r = (1.85 if len(inner) <= 1 else (2.05 if len(inner) == 2 else 2.25)) * ts_b * inv_s
        hx = r
        hy = r
        sx = 0.0
    else:
        rx = (2.40 if len(inner) <= 2 else 2.75) * ts_b * inv_s
        ry = 1.44 * ts_b * inv_s
        sx = 0.56 * rx
        hx = rx
        hy = ry

    pad_x = 1.15 * inv_s
    pad_y = 0.35 * inv_s
    x0 = text_box[0] - pad_x
    y0 = text_box[1] - pad_y
    x1 = text_box[2] + pad_x
    y1 = text_box[3] + pad_y
    cx_t = 0.5 * (x0 + x1)
    cy_t = 0.5 * (y0 + y1)

    from .quality_audit import _box_distance, _segments_intersect_box

    # V5.9.1 Forcecon Preferred Inline Attachment Order:
    # - Horizontal text: LEFT inline FIRST, then RIGHT inline, then TOP, then BOTTOM, then diagonals
    # - Vertical rotated text: BOTTOM inline FIRST, then TOP inline, then LEFT/RIGHT, then diagonals
    _is_vert_tb = (y1 - y0) > (x1 - x0) * 1.15
    candidates: list[tuple[float, float, float]] = []
    gap_steps = (1.35, 1.85, 2.45, 3.15, 4.00, 5.00, 6.20)
    span_x = max(x1 - x0, 1.0 * inv_s)
    span_y = max(y1 - y0, 1.0 * inv_s)
    for gap_mm in gap_steps:
        g = gap_mm * inv_s
        if _is_vert_tb:
            candidates.extend([
                (cx_t, y0 - hy - g, gap_mm),
                (cx_t, y1 + hy + g, gap_mm + 0.15),
                (x0 - hx - g, cy_t, gap_mm + 0.35),
                (x1 + hx + g, cy_t, gap_mm + 0.40),
                (x0 - hx - g, y0 - hy * 0.45 - g * 0.25, gap_mm + 0.6),
                (x1 + hx + g, y0 - hy * 0.45 - g * 0.25, gap_mm + 0.6),
                (x0 - hx - g, y1 + hy * 0.45 + g * 0.25, gap_mm + 0.6),
                (x1 + hx + g, y1 + hy * 0.45 + g * 0.25, gap_mm + 0.6),
                (x0 - hx - g, cy_t - 0.35 * span_y, gap_mm + 0.8),
                (x0 - hx - g, cy_t + 0.35 * span_y, gap_mm + 0.8),
                (x1 + hx + g, cy_t - 0.35 * span_y, gap_mm + 0.8),
                (x1 + hx + g, cy_t + 0.35 * span_y, gap_mm + 0.8),
            ])
        else:
            candidates.extend([
                (x0 - hx - g, cy_t, gap_mm),
                (x1 + hx + g, cy_t, gap_mm + 0.15),
                (cx_t, y1 + hy + g, gap_mm + 0.35),
                (cx_t, y0 - hy - g, gap_mm + 0.40),
                (x0 - hx - g, y1 + hy * 0.45 + g * 0.25, gap_mm + 0.6),
                (x1 + hx + g, y1 + hy * 0.45 + g * 0.25, gap_mm + 0.6),
                (x0 - hx - g, y0 - hy * 0.45 - g * 0.25, gap_mm + 0.6),
                (x1 + hx + g, y0 - hy * 0.45 - g * 0.25, gap_mm + 0.6),
                (cx_t - 0.35 * span_x, y1 + hy + g, gap_mm + 0.8),
                (cx_t + 0.35 * span_x, y1 + hy + g, gap_mm + 0.8),
                (cx_t - 0.35 * span_x, y0 - hy - g, gap_mm + 0.8),
                (cx_t + 0.35 * span_x, y0 - hy - g, gap_mm + 0.8),
            ])

    # Flatten future extension-line coordinates for soft/hard avoidance
    fut_x_coords: list[float] = []
    fut_y_coords: list[float] = []
    if future_ext_coords:
        for sk in ("TOP", "BOTTOM"):
            for f_item in future_ext_coords.get(sk, ()):
                fut_x_coords.append(float(f_item[0]))
        for sk in ("LEFT", "RIGHT"):
            for f_item in future_ext_coords.get(sk, ()):
                fut_y_coords.append(float(f_item[0]))

    all_avoid_boxes: list[tuple[float, float, float, float]] = list(occupied_text_boxes)
    if extra_avoid_boxes:
        all_avoid_boxes.extend(extra_avoid_boxes)

    chosen_center = (candidates[0][0], candidates[0][1])
    chosen_box = (chosen_center[0] - hx, chosen_center[1] - hy, chosen_center[0] + hx, chosen_center[1] + hy)
    best_pen = 1e18
    best_clean = False
    seg_pad = 0.72 * inv_s
    box_pad = 0.68 * inv_s
    eff_ps = max(paper_scale, 0.05)
    for idx_c, (bcx, bcy, gap_est_mm) in enumerate(candidates):
        bbox_c = (bcx - hx, bcy - hy, bcx + hx, bcy + hy)
        # Gate 5 guard: never drift > 10.5 mm paper-space from owning dim text box (nor > 11.2 mm from raw ezdxf bbox)!
        dist_own_mm = _box_distance(bbox_c, text_box) * eff_ps
        if dist_own_mm > 10.5:
            continue
        if raw_text_box is not None and (_box_distance(bbox_c, raw_text_box) * eff_ps) > 11.2:
            continue
        seg_box = (bcx - hx - seg_pad, bcy - hy - seg_pad, bcx + hx + seg_pad, bcy + hy + seg_pad)
        on_body = 0 if (part_bbox is None or _is_box_clear_of_part(bbox_c, part_bbox, inv_s, pad_mm=1.8)) else 1
        ov_cnt = sum(1 for ob in all_avoid_boxes if _boxes_overlap(bbox_c, ob, pad=box_pad))
        seg_cnt = sum(1 for s0, s1 in occupied_dim_segments if _segments_intersect_box(s0, s1, seg_box))
        fut_cnt = 0
        if part_bbox is not None:
            if bcy > part_bbox[3] or bcy < part_bbox[1]:
                fut_cnt += sum(1 for fx in fut_x_coords if bbox_c[0] - 0.55 * inv_s <= fx <= bbox_c[2] + 0.55 * inv_s)
            if bcx > part_bbox[2] or bcx < part_bbox[0]:
                fut_cnt += sum(1 for fy in fut_y_coords if bbox_c[1] - 0.55 * inv_s <= fy <= bbox_c[3] + 0.55 * inv_s)
        far_pen = 6e4 if gap_est_mm > 4.2 else 0.0
        pen = on_body * 1e7 + ov_cnt * 1e6 + seg_cnt * 8e5 + far_pen + fut_cnt * 4e4 + gap_est_mm * 120.0 + idx_c * 2.0
        is_clean = (on_body == 0 and ov_cnt == 0 and seg_cnt == 0 and fut_cnt == 0)
        if pen < best_pen:
            best_pen = pen
            chosen_center = (bcx, bcy)
            chosen_box = bbox_c
            best_clean = is_clean
        if is_clean and gap_est_mm <= 2.45:
            break

    if require_collision_free and not best_clean:
        return []

    bcx, bcy = chosen_center
    created: list[Any] = []
    if kind == "HEX":
        hex_pts = [
            (bcx - hx, bcy),
            (bcx - sx, bcy + hy),
            (bcx + sx, bcy + hy),
            (bcx + hx, bcy),
            (bcx + sx, bcy - hy),
            (bcx - sx, bcy - hy),
        ]
        created.append(msp.add_lwpolyline(hex_pts, close=True, dxfattribs={"layer": target_layer}))
        th = (1.65 if len(inner) <= 2 else 1.40) * ts_b * inv_s
    else:
        created.append(msp.add_circle((bcx, bcy), radius=hx, dxfattribs={"layer": target_layer}))
        th = 0.84 * hx

    tw_est = len(inner) * th * 0.62
    created.append(
        msp.add_text(
            inner,
            dxfattribs={
                "insert": (bcx - 0.5 * tw_est, bcy - 0.46 * th),
                "height": th,
                "layer": target_layer,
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
    max_callouts: int = 22,
    view_silhouette_geom: Mapping[str, dict[str, Any]] | None = None,
    cylinders: Sequence[LogicalCylinder] | None = None,
    canonical_frame: Mapping[str, Any] | None = None,
    view_offsets: Mapping[str, tuple[float, float]] | None = None,
    aag: BRepAAG | None = None,
    typo_scale: float = 1.0,
) -> int:
    """Render approved local process callouts STRICTLY outside part_bbox with physical grounding,
    datum-axis hole-center binding, standalone directional arrows (重力方向/開口方向/毛邊方向),
    local feature test-direction arrows (拔出/推力強度測試方向), multi-branch leader fans,
    through-vs-blind semantic coloring, accurate CJK widths, filled arrowheads, and strict zero-collision placement."""
    if not callouts or not view_order:
        return 0
    inv_s = 1.0 / max(paper_scale, 0.05)
    from .quality_audit import _segments_intersect_box

    _DIR_CALLOUT_KEYS = (
        "重力方向", "開口方向", "毛邊方向", "出風方向", "進風方向",
        "GRAVITY", "AIRFLOW", "FLOW DIRECTION", "BURR DIRECTION",
    )
    _LOCAL_DIR_CALLOUT_KEYS = (
        "拔出強度測試方向", "推力強度測試方向", "拉拔力測試方向",
    )
    _DATUM_CALLOUT_RE = re.compile(r"(?:基準軸|基準孔|定位孔|DATUM)\s*([A-Z])?", re.IGNORECASE)

    def _datum_hole_centers_in_view(vname: str) -> list[tuple[float, float, float, tuple[float, float, float] | None]]:
        """Collect projected primary circular hole / bore centers (cx, cy, radius, center_3d) preferring concave holes."""
        out_c: list[tuple[float, float, float, tuple[float, float, float] | None]] = []
        ox_d, oy_d = (view_offsets or {}).get(vname, (0.0, 0.0))
        if cylinders and vname != "section":
            vnorm_d = tuple(float(x) for x in _view_basis_6(vname, canonical_frame)["normal"])
            has_concave_h = any(
                c.is_concave and c.radius >= 0.5 and c.total_angular_span_deg >= 150.0
                and abs(_dot(_unit(c.axis_dir), vnorm_d)) >= 0.92
                for c in cylinders
            )
            for c_obj in sorted(cylinders, key=lambda c: (0 if c.is_concave else 1, -c.radius)):
                if c_obj.radius < 0.5 or c_obj.total_angular_span_deg < 150.0:
                    continue
                if has_concave_h and not c_obj.is_concave:
                    continue
                if abs(_dot(_unit(c_obj.axis_dir), vnorm_d)) < 0.92:
                    continue
                p2 = _project_point_6(c_obj.center, vname, canonical_frame)
                cx_d, cy_d = p2[0] + ox_d, p2[1] + oy_d
                if all(math.hypot(cx_d - ex, cy_d - ey) > 0.6 for ex, ey, _, _ in out_c):
                    c3 = (float(c_obj.center[0]), float(c_obj.center[1]), float(c_obj.center[2]))
                    out_c.append((cx_d, cy_d, float(c_obj.radius), c3))
        sil_v = (view_silhouette_geom or {}).get(vname) or {}
        for ccx, ccy, ccr in sorted((sil_v.get("circles") or ()), key=lambda t: -float(t[2])):
            if all(math.hypot(float(ccx) - ex, float(ccy) - ey) > 0.6 for ex, ey, _, _ in out_c):
                out_c.append((float(ccx), float(ccy), float(ccr), None))
        return out_c

    drawn = 0
    seen_texts_pos: dict[tuple[str, str], list[tuple[tuple[float, float] | None, tuple[float, float] | None]]] = {}
    used_tips_by_view: dict[str, list[tuple[float, float]]] = {}
    quad_cycle = (("R", "T"), ("L", "T"), ("R", "B"), ("L", "B"))

    # C4-3 Universal 3D-Verified Multi-Branch Hole Cluster Helper (full closed holes >= 300° ONLY — never corner fillets!)
    def _matching_3d_hole_clusters_in_view(
        vname: str,
        *,
        want_through: bool | None = None,
        tap_d_major: float | None = None,
        tap_pitch: float | None = None,
        exclude_diam_mm: float | None = None,
    ) -> tuple[list[tuple[float, float]], list[float]]:
        if not cylinders or vname not in view_part_bboxes:
            return [], []
        vnorm_h = tuple(float(x) for x in _view_basis_6(vname, canonical_frame)["normal"])
        ox_h, oy_h = (view_offsets or {}).get(vname, (0.0, 0.0))
        pts_h: list[tuple[float, float]] = []
        depths_h: list[float] = []
        closed_cyls = [
            c_o for c_o in cylinders
            if c_o.is_concave and c_o.radius >= 0.45 and c_o.total_angular_span_deg >= 300.0
            and abs(_dot(_unit(c_o.axis_dir), vnorm_h)) >= 0.92
        ]
        max_ax_len = max((float(c_o.axial_length) for c_o in closed_cyls), default=0.0)
        for c_o in closed_cyls:
            d_o = 2.0 * float(c_o.radius)
            ax_l = float(c_o.axial_length)
            if exclude_diam_mm is not None and abs(d_o - exclude_diam_mm) <= 0.14:
                continue
            if tap_d_major is not None:
                # Metric tap core bore (e.g. M2*P0.4 -> Ø1.60mm) — chamfered/countersunk through taps may have
                # raw LogicalCylinder.is_through=False yet full cylindrical wall depth >= 0.55 * plate thickness!
                exp_core = (tap_d_major - tap_pitch) if tap_pitch is not None else (0.80 * tap_d_major)
                if not (abs(d_o - exp_core) <= 0.15):
                    continue
                if want_through is True and max_ax_len > 1.5 and ax_l < 0.52 * max_ax_len:
                    continue
            else:
                is_bl = (
                    (bool(getattr(c_o, "is_blind", False)) or (max_ax_len > 1.5 and ax_l < 0.82 * max_ax_len))
                    and ax_l >= 1.0
                )
                if want_through is True and is_bl:
                    continue
                if want_through is False and not is_bl:
                    continue
            p2h = _project_point_6(c_o.center, vname, canonical_frame)
            hx, hy = p2h[0] + ox_h, p2h[1] + oy_h
            if all(math.hypot(hx - ex, hy - ey) > 0.6 for ex, ey in pts_h):
                pts_h.append((hx, hy))
                depths_h.append(ax_l)

        # C4.5 Universal 3D Blind Oblong-Slot Detection: when looking for blind features (want_through=False),
        # also pair opposing ~180° concave half-cylinders of equal radius & blind depth into blind slot centers
        # (distinguishes blind round hole + blind oblong slot cleanly from through M2 taps!)
        if want_through is False and tap_d_major is None and max_ax_len > 1.5:
            half_cyls = [
                c_o for c_o in cylinders
                if c_o.is_concave and c_o.radius >= 0.45
                and 135.0 <= c_o.total_angular_span_deg <= 225.0
                and abs(_dot(_unit(c_o.axis_dir), vnorm_h)) >= 0.92
                and 0.8 <= float(c_o.axial_length) < 0.82 * max_ax_len
            ]
            used_hc: set[int] = set()
            for hi in range(len(half_cyls)):
                if hi in used_hc:
                    continue
                ca = half_cyls[hi]
                pa2 = _project_point_6(ca.center, vname, canonical_frame)
                best_hj = None
                best_hd = 1e9
                for hj in range(hi + 1, len(half_cyls)):
                    if hj in used_hc:
                        continue
                    cb = half_cyls[hj]
                    if abs(float(ca.radius) - float(cb.radius)) > 0.12:
                        continue
                    if abs(float(ca.axial_length) - float(cb.axial_length)) > 0.25:
                        continue
                    pb2 = _project_point_6(cb.center, vname, canonical_frame)
                    d_ab = math.hypot(pb2[0] - pa2[0], pb2[1] - pa2[1])
                    if 0.4 * float(ca.radius) <= d_ab <= 5.5 * float(ca.radius) and d_ab < best_hd:
                        best_hd = d_ab
                        best_hj = hj
                if best_hj is not None:
                    used_hc.add(hi)
                    used_hc.add(best_hj)
                    cb = half_cyls[best_hj]
                    pb2 = _project_point_6(cb.center, vname, canonical_frame)
                    sx = 0.5 * (pa2[0] + pb2[0]) + ox_h
                    sy = 0.5 * (pa2[1] + pb2[1]) + oy_h
                    if all(math.hypot(sx - ex, sy - ey) > 0.6 for ex, ey in pts_h):
                        pts_h.append((sx, sy))
                        depths_h.append(0.5 * (float(ca.axial_length) + float(cb.axial_length)))
        return pts_h, depths_h

    # Auto-augment companion 3D blind-hole/slot callout when a view has BOTH a through-tap callout & distinct 3D blind features!
    eff_callouts: list[Any] = list(callouts)
    # Prioritize datum-axis, tap/blind hole clusters, & groove callouts ahead of general notes so cap never drops Datum A!
    def _callout_prio(rc_item: Any) -> int:
        ts = str((rc_item.get("text") if isinstance(rc_item, dict) else rc_item) or "")
        has_rt = isinstance(rc_item, dict) and bool(rc_item.get("rel_tip"))
        if any(k in ts for k in ("基準軸", "基準面", "DATUM")):
            # Process GT-anchored datum callouts (with rel_tip) BEFORE synthesized opposite-view copies
            # so opposite views inherit the EXACT SAME resolved 3D datum hole center!
            return 0 if has_rt else 1
        if any(k in ts for k in ("通孔", "非通孔", "盲孔", "溢錫槽", "溝槽", "條碼", "BARCODE")):
            return 2
        return 3
    resolved_datum_3d: dict[str, tuple[float, float, float]] = {}
    eff_callouts.sort(key=_callout_prio)
    has_blind_callout_already = any(
        any(k in str((rc.get("text") if isinstance(rc, dict) else rc) or "") for k in ("非通孔", "盲孔", "下沉"))
        for rc in eff_callouts
    )
    if not has_blind_callout_already and cylinders:
        for rc in list(eff_callouts):
            if not isinstance(rc, dict):
                continue
            t_rc = clean_engineering_text(str(rc.get("text") or ""))
            v_rc = str(rc.get("view_type") or view_order[0]).strip().lower()
            m_t_rc = re.search(r"M(\d+(?:\.\d+)?)\s*[*×xX]\s*P?(\d+(?:\.\d+)?)", t_rc, re.IGNORECASE)
            if m_t_rc and "通孔" in t_rc and v_rc in view_part_bboxes:
                tap_core_excl = float(m_t_rc.group(1)) - float(m_t_rc.group(2))
                bl_pts, bl_deps = _matching_3d_hole_clusters_in_view(
                    v_rc, want_through=False, exclude_diam_mm=tap_core_excl
                )
                if len(bl_pts) >= 2 and bl_deps:
                    avg_d = sum(bl_deps) / len(bl_deps)
                    if avg_d >= 1.0:
                        d_lbl = f"{int(round(avg_d))}" if abs(avg_d - round(avg_d)) < 0.2 else f"{avg_d:.1f}"
                        eff_callouts.append({
                            "text": f"非通孔, 下沉{d_lbl}mm",
                            "view_type": v_rc,
                            "rel_pos": [1.22, 0.28],
                            "rel_tip": [0.50, 0.50],
                            "_auto_blind_tips": bl_pts,
                        })
                        break

    # Detect per-view mixed through-hole & blind-hole callouts so they get distinct contrasting colors!
    _views_with_mixed_holes: set[str] = set()
    for _vw_mh in view_order:
        _has_th_m = any(
            str((rc.get("view_type") if isinstance(rc, dict) else view_order[0]) or view_order[0]).strip().lower() == _vw_mh
            and ("通孔" in str((rc.get("text") if isinstance(rc, dict) else rc) or ""))
            and ("非通孔" not in str((rc.get("text") if isinstance(rc, dict) else rc) or ""))
            for rc in eff_callouts
        )
        _has_bl_m = any(
            str((rc.get("view_type") if isinstance(rc, dict) else view_order[0]) or view_order[0]).strip().lower() == _vw_mh
            and any(k in str((rc.get("text") if isinstance(rc, dict) else rc) or "") for k in ("非通孔", "盲孔", "下沉"))
            for rc in eff_callouts
        )
        if _has_th_m and _has_bl_m:
            _views_with_mixed_holes.add(_vw_mh)

    for raw_c in eff_callouts:
        if drawn >= max_callouts + 1:
            break
        rel_pos = None
        rel_tip = None
        rel_tips_raw: list[tuple[float, float]] = []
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
            rts = raw_c.get("rel_tips")
            if isinstance(rts, (list, tuple)):
                for _rt_i in rts:
                    if isinstance(_rt_i, (list, tuple)) and len(_rt_i) >= 2 and _rt_i[0] is not None and _rt_i[1] is not None:
                        rel_tips_raw.append((float(_rt_i[0]), float(_rt_i[1])))
        else:
            continue
        txt = clean_engineering_text(raw_txt)
        if is_non_callout_view_title(txt):
            continue
        if any(k in txt.upper() for k in ("條碼", "BARCODE")):
            txt = re.sub(r"(條碼|BARCODE)\s*[-_:：]?\s*[A-Z0-9]{6,}", r"\1-[待確認料號]", txt, flags=re.IGNORECASE)
        txt = _truncate_cjk_line(txt, max_cols=40.0)
        target_v = v_req if v_req in view_part_bboxes else view_order[0]
        seen_key = (target_v, txt)
        if not txt:
            continue
        prev_pts_k = seen_texts_pos.get(seen_key)
        if prev_pts_k is not None:
            is_dup_k = False
            for pp_pos, pp_tip in prev_pts_k:
                if rel_pos is not None and pp_pos is not None and math.hypot(rel_pos[0] - pp_pos[0], rel_pos[1] - pp_pos[1]) < 0.15:
                    is_dup_k = True
                    break
                if rel_tip is not None and pp_tip is not None and math.hypot(rel_tip[0] - pp_tip[0], rel_tip[1] - pp_tip[1]) < 0.16:
                    is_dup_k = True
                    break
                if (rel_pos is None and rel_tip is None) or (pp_pos is None and pp_tip is None):
                    is_dup_k = True
                    break
            if is_dup_k:
                continue
        seen_texts_pos.setdefault(seen_key, []).append((rel_pos, rel_tip))
        pbox = view_part_bboxes[target_v]
        pw_b = max(pbox[2] - pbox[0], 1e-3)
        ph_b = max(pbox[3] - pbox[1], 1e-3)
        pcx = 0.5 * (pbox[0] + pbox[2])
        pcy = 0.5 * (pbox[1] + pbox[3])
        is_circ_v = abs(pw_b - ph_b) / max(pw_b, ph_b) < 0.14
        r_outer_v = 0.5 * max(pw_b, ph_b)
        occ_boxes = view_occupied_boxes.setdefault(target_v, [])
        occ_segs = view_occupied_segs.setdefault(target_v, [])
        used_tips = used_tips_by_view.setdefault(target_v, [])

        ts_c = max(0.74, min(1.0, float(typo_scale)))
        txt_h = 2.05 * ts_c * inv_s
        # Accurate CJK width multiplier (1.95x) so CJK notes clear dimensions without over-inflating sheet width!
        txt_w = max(9.5, _display_cols_estimate(txt) * 1.92 * ts_c) * inv_s
        has_cjk = any(ord(ch) > 126 for ch in txt)
        use_style = cjk_style if has_cjk else "Standard"

        # V5 Round-2 + Round-3 Fix 6E + V5.1 C1: Directional Vector Callouts (重力方向 / 開口方向 / 毛邊方向) ->
        # Prefer exact parsed GT arrow_dir_2d vector when available; fallback to geometric profile heuristic.
        txt_upper = txt.upper()
        if any(k in txt or k in txt_upper for k in _DIR_CALLOUT_KEYS):
            raw_adir = raw_c.get("arrow_dir_2d") if isinstance(raw_c, dict) else None
            if isinstance(raw_adir, (list, tuple)) and len(raw_adir) >= 2 and math.hypot(float(raw_adir[0]), float(raw_adir[1])) > 0.1:
                ad_n = math.hypot(float(raw_adir[0]), float(raw_adir[1]))
                dir_dx, dir_dy = float(raw_adir[0]) / ad_n, float(raw_adir[1]) / ad_n
            else:
                is_burr = ("毛邊" in txt) or ("BURR" in txt_upper)
                if "重力" in txt or "GRAVITY" in txt_upper:
                    dir_dx, dir_dy = 0.0, -1.0
                elif is_burr and target_v in ("left", "right") and ph_b > 2.0 * pw_b:
                    dir_dx, dir_dy = (-1.0, 0.0) if (rel_pos is None or rel_pos[0] >= 0.5) else (1.0, 0.0)
                elif is_burr and target_v in ("top", "bottom") and pw_b > 2.0 * ph_b:
                    dir_dx, dir_dy = (0.0, -1.0) if (rel_pos is None or rel_pos[1] >= 0.5) else (0.0, 1.0)
                elif rel_pos is not None and abs(rel_pos[0] - 0.5) >= abs(rel_pos[1] - 0.5):
                    dir_dx, dir_dy = (1.0, 0.0) if rel_pos[0] >= 0.5 else (-1.0, 0.0)
                else:
                    dir_dx, dir_dy = 0.0, -1.0
            arr_len = 8.0 * inv_s
            dir_cands = [
                (pbox[2] + 9.0 * inv_s, pcy),
                (pbox[0] - 9.0 * inv_s - txt_w, pcy),
                (pcx, pbox[3] + 9.0 * inv_s),
                (pcx, pbox[1] - 11.0 * inv_s),
                (pbox[2] + 15.0 * inv_s, pbox[3] - 4.0 * inv_s),
                (pbox[0] - 15.0 * inv_s - txt_w, pbox[3] - 4.0 * inv_s),
            ]
            chosen_dir_pos = dir_cands[0]
            for dcx, dcy in dir_cands:
                d_box = (dcx - 2.0 * inv_s, dcy - 0.5 * arr_len - txt_h, dcx + txt_w + 3.0 * inv_s, dcy + 0.5 * arr_len + txt_h)
                if (
                    _is_box_clear_of_part(d_box, pbox, inv_s, pad_mm=3.0)
                    and not any(_boxes_overlap(d_box, ob, pad=1.0 * inv_s) for ob in occ_boxes)
                    and not any(_segments_intersect_box(s0, s1, d_box) for s0, s1 in occ_segs)
                ):
                    chosen_dir_pos = (dcx, dcy)
                    break
            ax0, ay0 = chosen_dir_pos
            tail_pt = (ax0 - 0.5 * arr_len * dir_dx, ay0 - 0.5 * arr_len * dir_dy)
            tip_pt = (ax0 + 0.5 * arr_len * dir_dx, ay0 + 0.5 * arr_len * dir_dy)
            dir_xdata = [(1000, json.dumps({"entity_role": "DIRECTION_ARROW"}, ensure_ascii=False))]
            before_dir = len(msp)
            sh_ent = msp.add_line(tail_pt, tip_pt, dxfattribs={"layer": "CALLOUT"})
            sh_ent.set_xdata(APPID, dir_xdata)
            hd_ent = _add_filled_arrowhead(msp, tip_pt, tail_pt, 2.6 * inv_s, layer="CALLOUT")
            try:
                hd_ent.set_xdata(APPID, dir_xdata)
            except Exception:
                pass
            t_x_d = (ax0 + 2.4 * inv_s) if abs(dir_dy) > 0.5 else (ax0 - 0.5 * txt_w)
            t_y_d = (ay0 - 0.5 * txt_h) if abs(dir_dy) > 0.5 else (ay0 + 2.2 * inv_s)
            msp.add_text(txt, dxfattribs={"insert": (t_x_d, t_y_d), "height": txt_h, "layer": "CALLOUT", "style": use_style})
            new_d_ents = list(msp)[before_dir:]
            view_entity_lists.setdefault(target_v, []).extend(new_d_ents)
            occ_boxes.append((min(tail_pt[0], tip_pt[0], t_x_d), min(tail_pt[1], tip_pt[1], t_y_d), max(tail_pt[0], tip_pt[0], t_x_d + txt_w), max(tail_pt[1], tip_pt[1], t_y_d + txt_h)))
            occ_segs.append((tail_pt, tip_pt))
            drawn += 1
            continue

        # Map normalized rel_tip -> exact 2D anchor inside the view's part bbox when provided!
        if rel_tip is not None:
            tx_n = min(0.98, max(0.02, rel_tip[0]))
            ty_n = min(0.98, max(0.02, rel_tip[1]))
            raw_base_hit = (pbox[0] + tx_n * pw_b, pbox[1] + ty_n * ph_b)
        else:
            cqx_d, cqy_d = quad_cycle[drawn % 4]
            raw_base_hit = (
                pbox[2] - 0.12 * pw_b if cqx_d == "R" else pbox[0] + 0.12 * pw_b,
                pbox[3] - 0.12 * ph_b if cqy_d == "T" else pbox[1] + 0.12 * ph_b,
            )

        # V5 Round-2 Fix 6A + C4-3 Universal 3D-Verified Tap/Blind Multi-Branch Callout Binding:
        datum_bound_hit: tuple[float, float] | None = None
        extra_branch_tips: list[tuple[float, float]] = []
        m_dat = _DATUM_CALLOUT_RE.search(txt)
        m_tap_c = re.search(r"(\d+)\s*[-xX×個]\s*M(\d+(?:\.\d+)?)(?:\s*[*×xX]\s*P?(\d+(?:\.\d+)?))?", txt, re.IGNORECASE)
        if isinstance(raw_c, dict) and raw_c.get("_auto_blind_tips"):
            b_tips = list(raw_c["_auto_blind_tips"])
            datum_bound_hit = b_tips[0]
            extra_branch_tips = b_tips[1:4]
        elif len(rel_tips_raw) >= 2:
            # Universal multi-branch DXF leader fan (e.g. '導管基準端' pointing to all 4 heatpipe ends!)
            _sil_fan = (view_silhouette_geom or {}).get(target_v)
            _fan_pts: list[tuple[float, float]] = []
            for _ftx, _fty in rel_tips_raw[:6]:
                _raw_ft = (
                    pbox[0] + min(0.99, max(0.01, _ftx)) * pw_b,
                    pbox[1] + min(0.99, max(0.01, _fty)) * ph_b,
                )
                if _sil_fan is not None:
                    _g_ft = ground_process_callout_v5(
                        _raw_ft, _sil_fan, [], max_snap_radius_mm=max(8.0, 0.16 * min(pw_b, ph_b)), max_grounded_dist_mm=5.0, min_tip_sep_mm=0.0
                    )
                    _fan_pts.append(_g_ft if _g_ft is not None else _raw_ft)
                else:
                    _fan_pts.append(_raw_ft)
            if _fan_pts:
                datum_bound_hit = _fan_pts[0]
                extra_branch_tips = _fan_pts[1:6]
        elif m_tap_c and cylinders:
            t_major = float(m_tap_c.group(2))
            t_pitch = float(m_tap_c.group(3)) if m_tap_c.group(3) else None
            want_thru_c = True if ("通孔" in txt and "非通孔" not in txt) else (False if "非通孔" in txt else None)
            tap_pts, _ = _matching_3d_hole_clusters_in_view(
                target_v, want_through=want_thru_c, tap_d_major=t_major, tap_pitch=t_pitch
            )
            if tap_pts:
                # Overwrite stale DB hole count with TRUE 3D B-Rep hole count (e.g. 8-M2*P0.4 -> 6-M2*P0.4!)
                true_cnt = len(tap_pts)
                if true_cnt != int(m_tap_c.group(1)):
                    txt = txt[: m_tap_c.start(1)] + str(true_cnt) + txt[m_tap_c.end(1) :]
                    txt_w = max(11.0, _display_cols_estimate(txt) * 1.95) * inv_s
                    # Dedupe AFTER rewriting stale DB hole count -> true 3D count so identical tap callouts never double-draw!
                    _rew_key = (target_v, txt)
                    if _rew_key != seen_key and _rew_key in seen_texts_pos:
                        continue
                    seen_texts_pos.setdefault(_rew_key, []).append((rel_pos, rel_tip))
                # Sort tips cleanly so primary tip is nearest the callout side & up to 5 extra branches draw cleanly!
                tap_pts_sorted = sorted(tap_pts, key=lambda p: (-(p[0] + p[1]) if (rel_pos and rel_pos[0] >= 0.5) else (p[0] + p[1])))
                datum_bound_hit = tap_pts_sorted[0]
                extra_branch_tips = tap_pts_sorted[1:6]
        elif any(k in txt for k in ("非通孔", "盲孔")) and cylinders:
            bl_pts_c, _ = _matching_3d_hole_clusters_in_view(target_v, want_through=False)
            if bl_pts_c:
                datum_bound_hit = bl_pts_c[0]
                extra_branch_tips = bl_pts_c[1:4]
        elif m_dat:
            dat_lt = str(m_dat.group(1) or "A").upper()
            raw_a3 = raw_c.get("anchor_3d") if isinstance(raw_c, dict) else None
            # Prefer already-resolved 3D datum hole center from an explicitly GT-anchored view (guarantees TOP <-> BOTTOM parity!)
            if rel_tip is None and dat_lt in resolved_datum_3d:
                ox_d3, oy_d3 = (view_offsets or {}).get(target_v, (0.0, 0.0))
                p2_d3 = _project_point_6(resolved_datum_3d[dat_lt], target_v, canonical_frame)
                datum_bound_hit = (p2_d3[0] + ox_d3, p2_d3[1] + oy_d3)
            elif isinstance(raw_a3, (list, tuple)) and len(raw_a3) >= 3:
                ox_d3, oy_d3 = (view_offsets or {}).get(target_v, (0.0, 0.0))
                p3_d = (float(raw_a3[0]), float(raw_a3[1]), float(raw_a3[2]))
                p2_d3 = _project_point_6(p3_d, target_v, canonical_frame)
                datum_bound_hit = (p2_d3[0] + ox_d3, p2_d3[1] + oy_d3)
                resolved_datum_3d.setdefault(dat_lt, p3_d)
            hole_ctrs = [] if datum_bound_hit is not None else _datum_hole_centers_in_view(target_v)
            if hole_ctrs:
                if rel_tip is not None:
                    best_hc = min(hole_ctrs, key=lambda h: math.hypot(h[0] - raw_base_hit[0], h[1] - raw_base_hit[1]))
                else:
                    dat_idx = max(0, min(len(hole_ctrs) - 1, ord(dat_lt) - ord("A")))
                    best_hc = hole_ctrs[dat_idx]
                datum_bound_hit = (best_hc[0], best_hc[1])
                if best_hc[3] is not None:
                    resolved_datum_3d[dat_lt] = best_hc[3]

        # V5-M5 Physical Grounding Gate: snap arrow tip strictly onto a real projected silhouette
        # edge / circle / feature point within <= 2.0 mm (and NEVER into empty black void!).
        sil_g = (view_silhouette_geom or {}).get(target_v)
        if datum_bound_hit is not None:
            base_hit = datum_bound_hit
        elif sil_g is not None:
            snap_search = max(6.0, min(20.0, 0.24 * min(pw_b, ph_b)))
            _is_label_zone_c = any(k in txt.upper() for k in ("條碼", "BARCODE", "貼齊", "標籤"))
            grounded = ground_process_callout_v5(
                raw_base_hit,
                sil_g,
                used_tips,
                max_snap_radius_mm=(max(snap_search, 28.0) if _is_label_zone_c else snap_search),
                max_grounded_dist_mm=(6.5 if _is_label_zone_c else 2.5),
                min_tip_sep_mm=3.0 * inv_s,
            )
            if grounded is None and used_tips:
                # Retry allowing shared feature corner when two distinct callouts legitimately target the same boss/edge
                grounded = ground_process_callout_v5(
                    raw_base_hit,
                    sil_g,
                    [],
                    max_snap_radius_mm=(max(snap_search, 28.0) if _is_label_zone_c else snap_search),
                    max_grounded_dist_mm=(6.5 if _is_label_zone_c else 2.5),
                    min_tip_sep_mm=0.0,
                )
            if grounded is None:
                # No valid physical geometry near callout anchor: drop floating leader cleanly!
                continue
            base_hit = grounded
        else:
            base_hit = raw_base_hit

        # C4.5 Universal 3D Symmetric Twin Recessed Groove/Slot Multi-Arrow Binding (e.g. 溢錫槽 upper+lower twin channels!)
        if (not extra_branch_tips) and aag is not None and any(k in txt for k in ("溢錫槽", "溝槽", "槽寬", "GROOVE")):
            try:
                vn_g = tuple(float(x) for x in _view_basis_6(target_v, canonical_frame)["normal"])
                ox_g, oy_g = (view_offsets or {}).get(target_v, (0.0, 0.0))
                p_faces_g = [
                    f for f in aag.faces_by_type("PLANE")
                    if f.outward_normal is not None and abs(_dot(_unit(f.outward_normal), vn_g)) >= 0.96 and f.area >= 4.0
                ]
                if len(p_faces_g) >= 2:
                    max_pa_g = max(f.area for f in p_faces_g)
                    cand_grv = [f for f in p_faces_g if f.area <= 0.25 * max_pa_g]
                    if cand_grv:
                        f_near = min(
                            cand_grv,
                            key=lambda f: math.hypot(
                                (_project_point_6(f.center, target_v, canonical_frame)[0] + ox_g) - base_hit[0],
                                (_project_point_6(f.center, target_v, canonical_frame)[1] + oy_g) - base_hit[1],
                            ),
                        )
                        p_fn = _project_point_6(f_near.center, target_v, canonical_frame)
                        p_fn_xy = (p_fn[0] + ox_g, p_fn[1] + oy_g)
                        if math.hypot(p_fn_xy[0] - base_hit[0], p_fn_xy[1] - base_hit[1]) <= max(12.0, 0.22 * min(pw_b, ph_b)):
                            z_fn = _dot(f_near.center, vn_g)
                            for f_tw in cand_grv:
                                if f_tw is f_near:
                                    continue
                                if abs(_dot(f_tw.center, vn_g) - z_fn) > 0.20:
                                    continue
                                if not (0.85 * f_near.area <= f_tw.area <= 1.18 * f_near.area):
                                    continue
                                p_tw = _project_point_6(f_tw.center, target_v, canonical_frame)
                                p_tw_xy = (p_tw[0] + ox_g, p_tw[1] + oy_g)
                                if math.hypot(p_tw_xy[0] - p_fn_xy[0], p_tw_xy[1] - p_fn_xy[1]) >= 6.0:
                                    base_hit = p_fn_xy
                                    extra_branch_tips.append(p_tw_xy)
                                    break
            except Exception:
                pass

        # Build preferred radial angle list (12 angles x dynamic outside-body rings, favoring outward hemisphere!)
        dx_c0, dy_c0 = base_hit[0] - pcx, base_hit[1] - pcy
        out_r_c = math.hypot(dx_c0, dy_c0)
        _is_thin_strip_c = max(pw_b, ph_b) >= 3.5 * min(pw_b, ph_b)
        _strip_want_vy = 0.0
        if _is_thin_strip_c and pw_b > ph_b and rel_pos is not None:
            if rel_pos[1] < -0.10:
                _strip_want_vy = -1.0
            elif rel_pos[1] > 1.10:
                _strip_want_vy = 1.0
        is_off_c = (out_r_c > 0.18 * min(pw_b, ph_b)) and not (_is_thin_strip_c and rel_pos is not None)
        out_ux_c = (dx_c0 / out_r_c) if out_r_c > 1e-6 else 0.0
        out_uy_c = (dy_c0 / out_r_c) if out_r_c > 1e-6 else 0.0
        if rel_pos is not None:
            raw_px = pbox[0] + rel_pos[0] * pw_b
            raw_py = pbox[1] + rel_pos[1] * ph_b
            pref_ang = math.degrees(math.atan2(raw_py - base_hit[1], raw_px - base_hit[0]))
        else:
            pref_ang = math.degrees(math.atan2(dy_c0, dx_c0)) if out_r_c >= 1e-3 else (45.0 + drawn * 90.0)
        if is_off_c and (math.cos(math.radians(pref_ang)) * out_ux_c + math.sin(math.radians(pref_ang)) * out_uy_c) < -0.10:
            pref_ang = math.degrees(math.atan2(out_uy_c, out_ux_c))

        padded_pbox = (pbox[0] - 3.5 * inv_s, pbox[1] - 3.5 * inv_s, pbox[2] + 3.5 * inv_s, pbox[3] + 3.5 * inv_s)
        min_exit_any = _min_dist_to_exit_box(base_hit, padded_pbox)
        cand_angles = [
            pref_ang + d
            for d in (
                0.0, 30.0, -30.0, 60.0, -60.0, 90.0, -90.0, 120.0, -120.0, 150.0, -150.0, 180.0,
                15.0, -15.0, 45.0, -45.0, 75.0, -75.0, 105.0, -105.0, 135.0, -135.0, 165.0, -165.0,
            )
        ]
        if _strip_want_vy != 0.0:
            _v_base_a = 90.0 if _strip_want_vy > 0.0 else -90.0
            cand_angles = [
                _v_base_a + d
                for d in (0.0, -5.0, 5.0, -10.0, 10.0, -15.0, 15.0, -22.0, 22.0, -30.0, 30.0, -40.0, 40.0, -50.0, 50.0, -58.0, 58.0)
            ] + cand_angles
        ring_extras_mm = (
            (0.0, 3.8, 7.8, 12.2, 17.0, 22.5, 29.0, 36.0, 44.0, 54.0, 64.0)
            if ts_c < 0.95
            else (0.0, 5.0, 10.5, 16.5, 23.0, 30.0, 38.0, 48.0, 58.0, 70.0, 82.0)
        )

        best_choice: tuple[float, tuple[float, float], tuple[float, float], tuple[float, float], float, tuple[float, float, float, float]] | None = None

        # Ring-outer / angle-inner search: always prefer a compact nearby angle over shooting 45mm into orbit!
        for r_idx, extra_mm in enumerate(ring_extras_mm):
            for a_idx, ang_deg in enumerate(cand_angles):
                ra = math.radians(ang_deg)
                cos_a, sin_a = math.cos(ra), math.sin(ra)
                wrong_hemi_c = (
                    3e5 if (is_off_c and (cos_a * out_ux_c + sin_a * out_uy_c) < -0.05) else 0.0
                ) + (
                    4.5e6 if (_strip_want_vy != 0.0 and (sin_a * _strip_want_vy) < 0.45) else 0.0
                )
                exit_d = _ray_exit_dist_box(base_hit, cos_a, sin_a, padded_pbox)
                if is_circ_v:
                    exit_d = max(exit_d, _ray_exit_dist_circle(base_hit, cos_a, sin_a, (pcx, pcy), r_outer_v + 4.5 * inv_s))
                bot_extra = ((txt_h + 1.4 * inv_s) / max(abs(sin_a), 0.35)) if sin_a < -0.25 else 0.0
                base_ring = max((4.5 if ts_c < 0.95 else 6.0) * inv_s, exit_d + 1.4 * inv_s + bot_extra)
                dir_max_ldr = max((22.0 if ts_c < 0.95 else 32.0) * inv_s, min_exit_any + 9.0 * inv_s, exit_d + 9.0 * inv_s)
                s_dirs = (1.0, -1.0) if abs(cos_a) < 0.40 else ((1.0,) if cos_a >= 0.0 else (-1.0,))
                for s_dir in s_dirs:
                    c_land = s_dir * (txt_w + 1.6 * inv_s)
                    step_m = base_ring + extra_mm * inv_s
                    # Only enforce short-leader skip once a collision-free candidate already exists!
                    if r_idx > 0 and step_m > dir_max_ldr + 8.0 * inv_s and best_choice is not None and best_choice[0] < 1e5:
                        continue
                    ex_base = base_hit[0] + step_m * cos_a
                    ey_base = base_hit[1] + step_m * sin_a
                    for y_sh_idx, dy_sh_mm in enumerate((0.0, 5.0, -5.0)):
                        ex = ex_base
                        ey = ey_base + dy_sh_mm * inv_s
                        tx = (ex + 1.0 * inv_s) if s_dir > 0 else (ex + c_land + 1.0 * inv_s)
                        # Round-3 Shelf Clearance: text baseline strictly >= +1.05 mm above horizontal shelf (NEVER grazes shelf!)
                        cbox = (tx, ey + 0.85 * inv_s, tx + txt_w, ey + 1.15 * inv_s + txt_h)
                        ep = (ex, ey)
                        lp = (ex + c_land, ey)
                        ldr_len = math.hypot(ep[0] - base_hit[0], ep[1] - base_hit[1])
                        outside_ok = _is_box_clear_of_part(cbox, pbox, inv_s, pad_mm=3.5)
                        ov_b = sum(1 for ob in occ_boxes if _boxes_overlap(cbox, ob, pad=1.25 * inv_s))
                        cut_pad = (0.95 if _strip_want_vy != 0.0 else 1.70) * inv_s
                        cut_l = 0
                        for ob in occ_boxes:
                            _cp_ob = max(cut_pad, 1.35 * inv_s) if ((ob[3] - ob[1]) > 1.15 * max(ob[2] - ob[0], 1e-6)) else cut_pad
                            if (
                                _segments_intersect_box(base_hit, ep, (ob[0] - _cp_ob, ob[1] - _cp_ob, ob[2] + _cp_ob, ob[3] + _cp_ob))
                                or _segments_intersect_box(ep, lp, (ob[0] - _cp_ob, ob[1] - _cp_ob, ob[2] + _cp_ob, ob[3] + _cp_ob))
                            ):
                                cut_l += 1
                        if extra_branch_tips:
                            br_cut_l = sum(
                                1 for bt in extra_branch_tips for ob in occ_boxes
                                if _segments_intersect_box(bt, ep, (ob[0] - 1.10 * inv_s, ob[1] - 1.10 * inv_s, ob[2] + 1.10 * inv_s, ob[3] + 1.10 * inv_s))
                            )
                        else:
                            br_cut_l = 0
                        seg_pad = 1.05 * inv_s
                        cbox_seg = (cbox[0] - seg_pad, cbox[1] - seg_pad, cbox[2] + seg_pad, cbox[3] + seg_pad)
                        hit_s = sum(1 for s0, s1 in occ_segs if _segments_intersect_box(s0, s1, cbox_seg))
                        # Also check whether shelf/elbow sits on or crosses existing dim/extension lines/boxes
                        # (keeps multi-branch tap hubs like 6-M2*P0.4 cleanly clear of narrow top dims like 2.00±0.05!)
                        ep_pad_h = (3.8 if len(extra_branch_tips) >= 2 else 1.4) * inv_s
                        ep_box = (ep[0] - ep_pad_h, ep[1] - ep_pad_h, ep[0] + ep_pad_h, ep[1] + ep_pad_h)
                        hub_hit_s = sum(1 for s0, s1 in occ_segs if _segments_intersect_box(s0, s1, ep_box))
                        hub_hit_b = sum(1 for ob in occ_boxes if _boxes_overlap(ep_box, ob, pad=1.2 * inv_s))
                        over_len_pen = 5e4 if ldr_len > dir_max_ldr + 1e-3 else 0.0
                        horiz_bloat_c = 0.0
                        if pw_b >= 1.45 * ph_b:
                            _hx_exc = max(0.0, cbox[2] - (pbox[2] + 18.0 * inv_s)) + max(0.0, (pbox[0] - 18.0 * inv_s) - cbox[0])
                            if _hx_exc > 0.0:
                                horiz_bloat_c = (_hx_exc / inv_s) * 45.0
                        pen = (
                            (0.0 if outside_ok else 1e7)
                            + ov_b * 2e6
                            + hit_s * 2e6
                            + cut_l * 2e6
                            + br_cut_l * 1.4e6
                            + hub_hit_s * 1.8e6
                            + horiz_bloat_c
                            + hub_hit_b * 2.0e6
                            + wrong_hemi_c
                            + over_len_pen
                            + (ldr_len / inv_s) * 0.6
                            + a_idx * 3.5
                            + r_idx * 2.2
                            + y_sh_idx * 1.5
                        )
                        if best_choice is None or pen < best_choice[0]:
                            best_choice = (pen, base_hit, ep, (tx, ey + 1.05 * inv_s), c_land, cbox)
                        if outside_ok and wrong_hemi_c == 0.0 and ov_b == 0 and hit_s == 0 and hub_hit_s == 0 and cut_l == 0 and br_cut_l == 0 and ldr_len <= dir_max_ldr + 1e-3:
                            break
                    if best_choice is not None and best_choice[0] < 80.0:
                        break
            if best_choice is not None and best_choice[0] < 80.0:
                break

        if best_choice is None:
            continue
        _pen, p_hit, ep, t_ins, c_land, cbox = best_choice
        lp = (ep[0] + c_land, ep[1])
        # Semantic callout layer: separate through-hole (Yellow) vs blind-hole (Cyan) when both occur in one view!
        callout_lyr = "CALLOUT"
        if target_v in _views_with_mixed_holes:
            if any(k in txt for k in ("非通孔", "盲孔", "下沉")):
                callout_lyr = "CALLOUT_BLIND"
            elif "通孔" in txt:
                callout_lyr = "CALLOUT_THROUGH"
        before = len(msp)
        _add_filled_arrowhead(msp, p_hit, ep, 2.6 * inv_s, layer=callout_lyr)
        msp.add_line(p_hit, ep, dxfattribs={"layer": callout_lyr})
        # Draw collision-safe multi-branch secondary leader arrows from shared elbow ep!
        for br_tip in extra_branch_tips:
            if math.hypot(br_tip[0] - p_hit[0], br_tip[1] - p_hit[1]) < 1.5:
                continue
            br_cuts = any(
                _segments_intersect_box(br_tip, ep, (ob[0] - 0.65 * inv_s, ob[1] - 0.65 * inv_s, ob[2] + 0.65 * inv_s, ob[3] + 0.65 * inv_s))
                for ob in occ_boxes
            )
            if not br_cuts:
                _add_filled_arrowhead(msp, br_tip, ep, 2.3 * inv_s, layer=callout_lyr)
                msp.add_line(br_tip, ep, dxfattribs={"layer": callout_lyr})
                occ_segs.append((br_tip, ep))
        msp.add_line(ep, lp, dxfattribs={"layer": callout_lyr})
        msp.add_text(
            txt,
            dxfattribs={"insert": t_ins, "height": txt_h, "layer": callout_lyr, "style": use_style},
        )
        new_ents = list(msp)[before:]
        view_entity_lists.setdefault(target_v, []).extend(new_ents)
        occ_boxes.append(cbox)
        occ_segs.append((p_hit, ep))
        occ_segs.append((ep, lp))
        used_tips.append(p_hit)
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
    decimal_places: int | None = None,
    gt_nominal: float | None = None,
    measured_nominal: float | None = None,
    gt_raw_text: str | None = None,
    typo_scale: float = 1.0,
) -> Any:
    """Place a native 1:1 mm circular diameter with crisp AutoCAD green arrows (<=34mm leader) outside the part."""
    inv_s = 1.0 / max(paper_scale, 0.05)
    ts_d = max(0.70, min(1.0, float(typo_scale)))
    txt_h = max(1.75, 2.6 * ts_d) * inv_s
    asz = max(1.35, 2.05 * ts_d) * inv_s
    _is_dense_diam = (ts_d < 0.95) or (len(occupied_text_boxes) >= 8)
    max_leader_model = (17.5 if _is_dense_diam else 34.0) * inv_s
    eff_dec = max(0, min(4, int(decimal_places))) if decimal_places is not None else 2
    override: dict[str, Any] = {
        "dimlfac": 1.0,
        "dimdec": eff_dec,
        "dimrnd": 10.0 ** (-eff_dec),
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
        "dimlwd": -1,
        "dimlwe": -1,
        "dimclrd": 3,
        "dimclre": 3,
        "dimclrt": 3,
    }
    cad_text = _apply_native_tolerance(
        prefix, upper_dev, lower_dev, override, inv_s,
        is_circular_diameter=True, is_reference=is_reference,
        decimal_places=decimal_places,
        gt_nominal=gt_nominal,
        measured_nominal=measured_nominal,
        gt_raw_text=gt_raw_text,
    )

    # Accurate plain-text width estimate including BOTH \S...^ ...; AND native dimtol=1 (+0.1/0, ±0.05) widths!
    def _est_cad_text_width(raw_s: str, nom_val: float) -> float:
        s_val = raw_s.replace("<>", f"{nom_val:.2f}").replace("%%c", "Ø").replace("%%C", "Ø")
        m_stack = re.search(r"\{\\H[^;]*;\\S([^;^]+)\^\s*([^;]+);\}", s_val)
        extra_w = 0.0
        if m_stack:
            extra_w = max(len(m_stack.group(1).strip()), len(m_stack.group(2).strip())) * 0.72 * 0.72 * txt_h + 1.5 * inv_s
            s_val = s_val[:m_stack.start()] + s_val[m_stack.end():]
        elif (not is_reference) and upper_dev is not None and lower_dev is not None:
            up_w = _format_adaptive_tol_value(float(upper_dev), int(override.get("dimtdec", 2)))
            lo_w = _format_adaptive_tol_value(float(lower_dev), int(override.get("dimtdec", 2)))
            extra_w = (max(len(up_w), len(lo_w)) + 1.0) * 0.72 * 0.72 * txt_h + 1.5 * inv_s
        s_plain = re.sub(r"\\[A-Za-z0-9;]+|[{}]", "", s_val)
        return len(s_plain) * 0.72 * txt_h + extra_w

    has_tol_d = (not is_reference) and (upper_dev is not None and lower_dev is not None)
    est_diam_w = _est_cad_text_width(cad_text, 2.0 * radius)
    land_len = max(
        (8.0 if _is_dense_diam else 9.5) * inv_s,
        min(((18.5 if _is_dense_diam else 24.0) if has_tol_d else (13.5 if _is_dense_diam else 16.5)) * inv_s, est_diam_w + (1.8 if _is_dense_diam else (2.4 if has_tol_d else 1.8)) * inv_s),
    )

    # R2-3: Dynamic outside-body leader budget so inner-hub diameters cleanly clear outer blades/housing!
    pw_p = max(part_bbox[2] - part_bbox[0], 1e-3)
    ph_p = max(part_bbox[3] - part_bbox[1], 1e-3)
    pcx_p = 0.5 * (part_bbox[0] + part_bbox[2])
    pcy_p = 0.5 * (part_bbox[1] + part_bbox[3])
    is_circ_view = abs(pw_p - ph_p) / max(pw_p, ph_p) < 0.14
    r_outer_circ = 0.5 * max(pw_p, ph_p)
    padded_pbox = (
        part_bbox[0] - 3.5 * inv_s,
        part_bbox[1] - 3.5 * inv_s,
        part_bbox[2] + 3.5 * inv_s,
        part_bbox[3] + 3.5 * inv_s,
    )

    dim_entity = None
    chosen_elbow: tuple[float, float] | None = None
    chosen_rim: tuple[float, float] | None = None
    chosen_cos: float = 1.0
    best_fb: tuple[float, float, float, tuple[float, float], tuple[float, float], float, float] | None = None
    dim_segs = occupied_dim_segments or []
    wedges = list(angular_wedges or ())
    # Try exact clock_angle_deg FIRST (or outward hemisphere first if circle is off-center so leaders NEVER cross the whole part!),
    # then step symmetrically (+/-15, +/-30, ...) so GT quadrant is preserved whenever clean!
    off_cx = center[0] - pcx_p
    off_cy = center[1] - pcy_p
    off_r = math.hypot(off_cx, off_cy)
    is_off_center_hole = off_r > 0.18 * min(pw_p, ph_p)
    out_ux = (off_cx / off_r) if off_r > 1e-6 else 0.0
    out_uy = (off_cy / off_r) if off_r > 1e-6 else 0.0
    start_ang_eff = angle_deg
    if is_off_center_hole:
        ca0, sa0 = math.cos(math.radians(angle_deg)), math.sin(math.radians(angle_deg))
        if ca0 * out_ux + sa0 * out_uy < -0.10:
            start_ang_eff = math.degrees(math.atan2(out_uy, out_ux))
    angle_deltas = [0.0]
    for k_d in range(1, 13):
        angle_deltas.append(k_d * 15.0)
        if k_d < 12:
            angle_deltas.append(-k_d * 15.0)
    from .quality_audit import _segments_intersect_box

    diam_rings_mm = (0.0, 2.8, 5.8, 9.2, 13.0, 17.5) if _is_dense_diam else (0.0, 5.5, 11.0, 16.5, 23.0, 30.0, 38.0)
    # Ring-outer / angle-inner search: always pick a short compact leader at a clean nearby angle
    # instead of launching a 50 mm fly-away leader that doubles the viewport bounding box!
    for ring_idx, ring_mm in enumerate(diam_rings_mm):
        for step_idx, delta_ang in enumerate(angle_deltas):
            ang = start_ang_eff + delta_ang
            # Exclude radial leader directions that would cut across any drawn angular-arc wedge sector!
            if wedges and any(
                math.hypot(wc[0] - center[0], wc[1] - center[1]) <= max(radius * 0.5, 12.0)
                and _angle_in_wedge(ang, wa0, wa1, pad_deg=11.0)
                for wc, wa0, wa1 in wedges
            ):
                continue
            rad_a = math.radians(ang)
            cos_a, sin_a = math.cos(rad_a), math.sin(rad_a)
            wrong_hemi_pen = 3e5 if (is_off_center_hole and (cos_a * out_ux + sin_a * out_uy) < -0.05) else 0.0
            mpoint = (center[0] + radius * cos_a, center[1] + radius * sin_a)
            exit_d = _ray_exit_dist_box(mpoint, cos_a, sin_a, padded_pbox)
            if is_circ_view:
                exit_d = max(exit_d, _ray_exit_dist_circle(mpoint, cos_a, sin_a, (pcx_p, pcy_p), r_outer_circ + 4.5 * inv_s))
            bot_extra = ((txt_h * (2.4 if upper_dev is not None else 1.9)) / max(abs(sin_a), 0.35)) if sin_a < -0.25 else 0.0
            base_out_r = max(radius + (2.6 if _is_dense_diam else 4.5) * inv_s, radius + exit_d + (1.0 if _is_dense_diam else 1.4) * inv_s + bot_extra)
            min_exit_any = _min_dist_to_exit_box(mpoint, padded_pbox)
            dir_r_cap = radius + max((15.0 if _is_dense_diam else 32.0) * inv_s, min_exit_any + (6.5 if _is_dense_diam else 9.0) * inv_s, exit_d + (6.5 if _is_dense_diam else 9.0) * inv_s)
            land_dir = 1.0 if cos_a >= 0 else -1.0
            out_r = base_out_r + ring_mm * inv_s
            if ring_idx > 0 and out_r > dir_r_cap + 6.0 * inv_s and best_fb is not None and best_fb[0] < 1e5:
                continue
            dim = msp.add_diameter_dim(
                center=center,
                mpoint=mpoint,
                text=cad_text,
                dimstyle="EZDXF",
                override=dict(override),
                dxfattribs={"layer": "DIM"},
            )
            elbow_x = center[0] + out_r * cos_a
            elbow_y = center[1] + out_r * sin_a
            tx = elbow_x + land_dir * (land_len * 0.52)
            ty = elbow_y + txt_h * (1.28 if upper_dev is not None else 0.92)
            dim.set_location((tx, ty), leader=False, relative=False)
            _safe_render_dim(dim, inv_s=inv_s)
            virt = list(dim.dimension.virtual_entities())
            t_ents = [e for e in virt if e.dxftype() in ("TEXT", "MTEXT")]
            ext = bbox.extents(t_ents)
            # Compensate ezdxf DiameterDimension MTEXT raw-tag width offset (e.g. stacked \S...^ ...; or dimtol=1 +0.1/0)
            # AND enforce strict clearance past elbow_x so the diagonal leader NEVER slashes upward through stacked tol text!
            if ext.has_data:
                rx0_c, rx1_c = float(ext.extmin.x), float(ext.extmax.x)
                mid_actual_x = 0.5 * (rx0_c + rx1_c)
                tx_new = tx
                if abs(mid_actual_x - tx) > 0.8 * inv_s:
                    tx_new = tx - (mid_actual_x - tx)
                # Ensure text near-edge sits strictly past elbow_x by >= 1.1 mm (never clipped by diagonal leader!)
                half_actual_w = 0.5 * max(rx1_c - rx0_c, est_diam_w)
                if land_dir > 0:
                    tx_new = max(tx_new, elbow_x + half_actual_w + 1.1 * inv_s)
                else:
                    tx_new = min(tx_new, elbow_x - half_actual_w - 1.1 * inv_s)
                if abs(tx_new - tx) > 0.4 * inv_s and math.hypot(tx_new - center[0], ty - center[1]) >= radius + 2.5 * inv_s:
                    tx = tx_new
                    dim.set_location((tx, ty), leader=False, relative=False)
                    _safe_render_dim(dim, inv_s=inv_s)
                    virt = list(dim.dimension.virtual_entities())
                    t_ents = [e for e in virt if e.dxftype() in ("TEXT", "MTEXT")]
                    ext = bbox.extents(t_ents)
            if ext.has_data:
                raw_x0, raw_y0, raw_x1, raw_y1 = float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y)
                est_w = max(raw_x1 - raw_x0, est_diam_w)
                mid_x = 0.5 * (raw_x0 + raw_x1)
                tbox = (min(raw_x0, mid_x - 0.52 * est_w), raw_y0, max(raw_x1, mid_x + 0.52 * est_w), raw_y1)
                # Anchor horizontal landing strictly to the ACTUAL rendered MTEXT baseline (prevents detached text!)
                actual_land_y = raw_y0 - 0.55 * inv_s
                if abs(actual_land_y - elbow_y) > 1.2 * inv_s:
                    elbow_x_use = (raw_x0 - 0.85 * inv_s) if land_dir > 0 else (raw_x1 + 0.85 * inv_s)
                    elbow_pt = (elbow_x_use, actual_land_y)
                else:
                    elbow_pt = (elbow_x, elbow_y)
                far_land_x = (max(elbow_pt[0] + land_len, raw_x1 + 0.9 * inv_s) if land_dir > 0 else min(elbow_pt[0] - land_len, raw_x0 - 0.9 * inv_s))
                eff_land_len = min(abs(far_land_x - elbow_pt[0]), (26.0 if has_tol_d else 17.8) * inv_s)
                land_pt = (elbow_pt[0] + land_dir * eff_land_len, elbow_pt[1])
                outside_ok = _is_box_clear_of_part(tbox, part_bbox, inv_s, pad_mm=3.5)
                ov_cnt = sum(1 for ob in occupied_text_boxes if _boxes_overlap(tbox, ob, pad=1.4 * inv_s))
                virt_lines = [
                    ((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)))
                    for e in virt
                    if e.dxftype() == "LINE"
                ]
                all_cand_segs = virt_lines + [(mpoint, elbow_pt), (elbow_pt, land_pt)]
                self_pad = 0.35 * inv_s
                tbox_self = (tbox[0] - self_pad, tbox[1] - self_pad, tbox[2] + self_pad, tbox[3] + self_pad)
                self_cut = sum(1 for s0, s1 in [(mpoint, elbow_pt)] + virt_lines if _segments_intersect_box(s0, s1, tbox_self))
                self_cut += sum(1 for s0, s1 in [(elbow_pt, land_pt)] if _segments_intersect_box(s0, s1, tbox))
                l_pad = 1.15 * inv_s
                leader_cuts = sum(
                    1 for ob in occupied_text_boxes
                    if any(
                        _segments_intersect_box(s0, s1, (ob[0] - l_pad, ob[1] - l_pad, ob[2] + l_pad, ob[3] + l_pad))
                        for s0, s1 in all_cand_segs
                    )
                )
                tbox_hit_by_existing_line = sum(
                    1 for s0, s1 in dim_segs if _segments_intersect_box(s0, s1, tbox)
                )
                over_cap_pen = 5e4 if out_r > dir_r_cap + 1e-3 else 0.0
                horiz_exc_d = 0.0
                if _is_dense_diam and pw_p >= 1.45 * ph_p:
                    _hx_d = max(0.0, tbox[2] - (part_bbox[2] + 22.0 * inv_s)) + max(0.0, (part_bbox[0] - 22.0 * inv_s) - tbox[0])
                    if _hx_d > 0.0:
                        horiz_exc_d = (_hx_d / inv_s) * 42.0
                if (
                    outside_ok
                    and wrong_hemi_pen == 0.0
                    and ov_cnt == 0
                    and leader_cuts == 0
                    and tbox_hit_by_existing_line == 0
                    and self_cut == 0
                    and out_r <= dir_r_cap + 1e-3
                    and horiz_exc_d == 0.0
                ):
                    occupied_text_boxes.append(tbox)
                    dim_entity = dim.dimension
                    chosen_rim = mpoint
                    chosen_elbow = elbow_pt
                    chosen_cos = land_dir
                    land_len = eff_land_len
                    break
                pen_d = (
                    (0.0 if outside_ok else 1e7)
                    + ov_cnt * 2e6
                    + self_cut * 3e6
                    + leader_cuts * 2e6
                    + tbox_hit_by_existing_line * 1e6
                    + wrong_hemi_pen
                    + over_cap_pen
                    + horiz_exc_d
                    + ((out_r - radius) / inv_s) * 0.8
                    + step_idx * 2.5
                    + ring_idx * 4.5
                )
                if best_fb is None or pen_d < best_fb[0]:
                    best_fb = (pen_d, ang, out_r, (tx, ty), elbow_pt, land_dir, eff_land_len)
                msp.delete_entity(dim.dimension)
            else:
                dim_entity = dim.dimension
                break
        if dim_entity is not None:
            break

    if dim_entity is None:
        if best_fb is not None:
            _, fb_ang, _fb_out_r, (fb_tx, fb_ty), fb_elbow, fb_dir, fb_land_len = best_fb
            rad_a = math.radians(fb_ang)
            mpoint = (center[0] + radius * math.cos(rad_a), center[1] + radius * math.sin(rad_a))
            dim = msp.add_diameter_dim(
                center=center, mpoint=mpoint, text=cad_text,
                dimstyle="EZDXF", override=dict(override), dxfattribs={"layer": "DIM"},
            )
            dim.set_location((fb_tx, fb_ty), leader=False, relative=False)
            _safe_render_dim(dim, inv_s=inv_s)
            dim_entity = dim.dimension
            chosen_rim = mpoint
            chosen_elbow = fb_elbow
            chosen_cos = fb_dir
            land_len = fb_land_len
        else:
            rad_a = math.radians(angle_deg)
            mpoint = (center[0] + radius * math.cos(rad_a), center[1] + radius * math.sin(rad_a))
            dim = msp.add_diameter_dim(
                center=center, mpoint=mpoint, text=cad_text,
                dimstyle="EZDXF", override=dict(override), dxfattribs={"layer": "DIM"},
            )
            _safe_render_dim(dim, inv_s=inv_s)
            dim_entity = dim.dimension
        # Always register fallback text bbox into occupied_text_boxes so subsequent entities never collide with it!
        t_ents_fb = [e for e in dim_entity.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")]
        ext_fb = bbox.extents(t_ents_fb)
        if ext_fb.has_data:
            raw_x0, raw_y0, raw_x1, raw_y1 = float(ext_fb.extmin.x), float(ext_fb.extmin.y), float(ext_fb.extmax.x), float(ext_fb.extmax.y)
            est_w = max(raw_x1 - raw_x0, est_diam_w)
            mid_x = 0.5 * (raw_x0 + raw_x1)
            occupied_text_boxes.append((min(raw_x0, mid_x - 0.52 * est_w), raw_y0, max(raw_x1, mid_x + 0.52 * est_w), raw_y1))

    _recolor_dim_block(dim_entity)
    if chosen_rim is not None and chosen_elbow is not None:
        # Draw crisp connected radial extension + horizontal landing under the text (no floating labels!)
        dr_ent = msp.add_line(chosen_rim, chosen_elbow, dxfattribs={"layer": "DIM"})
        try:
            dr_ent.set_xdata(APPID, [(1000, json.dumps({"entity_role": "DIAM_LEADER", "owner_handle": dim_entity.dxf.handle}, ensure_ascii=False))])
        except Exception:
            pass
        dl_ent = msp.add_line(chosen_elbow, (chosen_elbow[0] + chosen_cos * land_len, chosen_elbow[1]), dxfattribs={"layer": "DIM"})
        try:
            dl_ent.set_xdata(APPID, [(1000, json.dumps({"entity_role": "DIAM_LANDING", "owner_handle": dim_entity.dxf.handle}, ensure_ascii=False))])
        except Exception:
            pass
        if occupied_dim_segments is not None:
            occupied_dim_segments.append((chosen_rim, chosen_elbow))
            occupied_dim_segments.append((chosen_elbow, (chosen_elbow[0] + chosen_cos * land_len, chosen_elbow[1])))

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
    max_r_arc: float | None = None,
    prefer_text_clock_deg: float | None = None,
    decimal_places: int | None = None,
    upper_dev: float | None = None,
    lower_dev: float | None = None,
    preserve_interior_side: bool = False,
    silhouette_segs: Sequence[tuple[tuple[float, float], tuple[float, float]]] | None = None,
) -> Any:
    inv_s = 1.0 / max(paper_scale, 0.05)
    txt_h = 2.6 * inv_s
    eff_adec = max(0, min(3, int(decimal_places))) if decimal_places is not None else 1
    override = {
        "dimadec": eff_adec,
        "dimazin": 0,
        "dimtxt": txt_h,
        "dimasz": 2.05 * inv_s,
        "dimtsz": 0.0,
        "dimblk": "",
        "dimgap": 0.65 * inv_s,
        "dimexo": 0.35 * inv_s,
        "dimexe": 1.15 * inv_s,
        "dimlwd": -1,
        "dimlwe": -1,
        "dimtmove": 2,
        "dimtad": 1,
        "dimtih": 1,
        "dimtoh": 1,
        "dimclrd": 3,
        "dimclre": 3,
        "dimclrt": 3,
    }
    base_txt = f"{pattern_count}-<>" if pattern_count >= 2 else "<>"
    if (not is_reference) and upper_dev is not None and lower_dev is not None:
        up_a, lo_a = float(upper_dev), float(lower_dev)
        if abs(up_a + lo_a) < 1e-6 and abs(up_a) > 1e-6:
            base_txt = f"{base_txt}±{abs(up_a):.{eff_adec}f}°"
        else:
            base_txt = f"{base_txt} {up_a:+.{eff_adec}f}°/{lo_a:+.{eff_adec}f}°"
    ang_txt = f"({base_txt})" if is_reference else base_txt
    from .quality_audit import _segments_intersect_box
    dim_segs = occupied_dim_segments or []
    span_deg = abs((angle_end_deg - angle_start_deg) % 360.0)
    if span_deg > 180.0:
        span_deg = 360.0 - span_deg
    is_narrow_angle = span_deg < 16.0
    # Build candidate angle pairs: original (a0, a1), plus for perimeter corner angles (off-center vertex),
    # the geometrically identical opposite vertical angle ((a0+180)%360, (a1+180)%360) which points cleanly OUTSIDE part_bbox!
    angle_pairs: list[tuple[float, float, float]] = []
    padded_pb_a: tuple[float, float, float, float] | None = None
    max_cap_r: float | None = None
    if part_bbox is not None:
        padded_pb_a = (
            part_bbox[0] - 3.5 * inv_s,
            part_bbox[1] - 3.5 * inv_s,
            part_bbox[2] + 3.5 * inv_s,
            part_bbox[3] + 3.5 * inv_s,
        )
        pw_a = max(part_bbox[2] - part_bbox[0], 1.0)
        ph_a = max(part_bbox[3] - part_bbox[1], 1.0)
        pcx_a = 0.5 * (part_bbox[0] + part_bbox[2])
        pcy_a = 0.5 * (part_bbox[1] + part_bbox[3])
        if max_r_arc is not None:
            max_cap_r = max(max_r_arc, 0.78 * max(pw_a, ph_a))

        def _bisector_exit(a_s: float, a_e: float) -> float:
            sw = (a_e - a_s) % 360.0
            if sw > 180.0:
                mid = (a_e + 0.5 * (360.0 - sw)) % 360.0
            else:
                mid = (a_s + 0.5 * sw) % 360.0
            return _ray_exit_dist_box(center, math.cos(math.radians(mid)), math.sin(math.radians(mid)), padded_pb_a)

        ex_orig = _bisector_exit(angle_start_deg, angle_end_deg)
        angle_pairs.append((ex_orig, angle_start_deg, angle_end_deg))
        # Off-center corner angle: test opposite vertical angle ONLY when NOT preserving exact interior tube bend legs!
        if (not preserve_interior_side) and math.hypot(center[0] - pcx_a, center[1] - pcy_a) > 0.22 * min(pw_a, ph_a):
            opp_s = (angle_start_deg + 180.0) % 360.0
            opp_e = (angle_end_deg + 180.0) % 360.0
            ex_opp = _bisector_exit(opp_s, opp_e)
            if ex_opp + 3.0 < ex_orig:
                angle_pairs.insert(0, (ex_opp, opp_s, opp_e))
            else:
                angle_pairs.append((ex_opp, opp_s, opp_e))
    else:
        angle_pairs.append((0.0, angle_start_deg, angle_end_deg))

    # Step arc radius outward starting >= r_exit + 4.5*inv_s until ZERO text collision, ZERO part overlap,
    # ZERO self-cut, ZERO cross-cut, and ZERO old-line-cut!
    # For TUBE_BEND_ANGLE (preserve_interior_side=True), start directly at the interior bend arc radius
    # (anchored onto BOTH real 2D spine centerline legs!) instead of jumping past the far L-pipe bbox corner!
    chosen_dim = None
    best_ang_fb: tuple[float, float, float, float, float, tuple[float, float] | None] | None = None
    step_inc = 2.8 if max_r_arc is not None else 4.8
    for pair_idx, (r_exit, cur_a0, cur_a1) in enumerate(angle_pairs):
        base_r_start = max(radius, r_exit + 4.5 * inv_s) if r_exit > 0.0 else radius
        for step_r in range(18):
            r_arc = base_r_start + (2.0 + (step_r // 2 if is_narrow_angle else step_r) * step_inc) * inv_s
            if max_cap_r is not None:
                r_arc = min(r_arc, max(base_r_start + 6.0 * inv_s, max_cap_r))
            if r_anchor is not None and pair_idx == 0 and 0.5 < r_anchor < r_arc - 2.0 * inv_s:
                use_r = r_anchor
                use_dist = r_arc - r_anchor
            else:
                use_r = r_arc
                use_dist = 3.8 * inv_s
            dim = msp.add_angular_dim_cra(
                center=center,
                radius=use_r,
                start_angle=cur_a0,
                end_angle=cur_a1,
                distance=use_dist,
                text=ang_txt,
                dimstyle="EZDXF",
                override=dict(override),
                dxfattribs={"layer": "DIM"},
            )
            loc_pt: tuple[float, float] | None = None
            if is_narrow_angle:
                # Choose exterior side for narrow angular text: prefer GT text_clock_deg side first if supplied!
                pref_sign = -1.0
                if prefer_text_clock_deg is not None:
                    d_to_a0 = _circ_dist_deg(prefer_text_clock_deg, cur_a0)
                    d_to_a1 = _circ_dist_deg(prefer_text_clock_deg, cur_a1)
                    pref_sign = -1.0 if d_to_a0 <= d_to_a1 else 1.0
                side_sign = pref_sign if (step_r % 2 == 0) else -pref_sign
                a_ref = cur_a0 if side_sign < 0 else cur_a1
                ang_off = math.degrees((txt_h * 3.1 + 3.2 * inv_s) / max(r_arc, 10.0))
                a_txt = math.radians(a_ref + side_sign * ang_off)
                tx = center[0] + (r_arc + 1.2 * inv_s) * math.cos(a_txt)
                ty = center[1] + (r_arc + 1.2 * inv_s) * math.sin(a_txt)
                loc_pt = (tx, ty)
                dim.set_location(loc_pt, leader=False, relative=False)
            _safe_render_dim(dim, inv_s=inv_s)
            virt = list(dim.dimension.virtual_entities())
            t_ents = [e for e in virt if e.dxftype() in ("TEXT", "MTEXT")]
            ext = bbox.extents(t_ents)
            if ext.has_data:
                tbox = (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
                collides = sum(1 for ob in occupied_text_boxes if _boxes_overlap(tbox, ob, pad=0.9 * inv_s))
                if preserve_interior_side and silhouette_segs:
                    # Bent-tube / L-shaped interior angle: check ACTUAL HLR tube edges, NOT inflated rectangular bbox void!
                    tb_pad = (tbox[0] - 1.6 * inv_s, tbox[1] - 1.6 * inv_s, tbox[2] + 1.6 * inv_s, tbox[3] + 1.6 * inv_s)
                    inside_part = any(_segments_intersect_box(sa, sb, tb_pad) for sa, sb in silhouette_segs)
                else:
                    inside_part = (not _is_box_clear_of_part(tbox, part_bbox, inv_s, pad_mm=2.5)) if part_bbox is not None else False
                virt_lines = [
                    ((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)))
                    for e in virt
                    if e.dxftype() == "LINE"
                ]
                self_cut = sum(1 for s, en in virt_lines if _segments_intersect_box(s, en, tbox))
                cross_cut = sum(1 for s, en in virt_lines for ob in occupied_text_boxes if _segments_intersect_box(s, en, ob))
                old_line_cut = sum(1 for s, en in dim_segs if _segments_intersect_box(s, en, tbox))
                if collides == 0 and not inside_part and self_cut == 0 and cross_cut == 0 and old_line_cut == 0:
                    occupied_text_boxes.append(tbox)
                    chosen_dim = dim.dimension
                    break
                pen_a = (
                    (1e7 if inside_part else 0.0)
                    + collides * 1e6
                    + (self_cut + cross_cut + old_line_cut) * 5e5
                    + pair_idx * 10.0
                    + step_r * 2.0
                )
                if best_ang_fb is None or pen_a < best_ang_fb[0]:
                    best_ang_fb = (pen_a, cur_a0, cur_a1, use_r, use_dist, loc_pt)
                msp.delete_entity(dim.dimension)
            else:
                chosen_dim = dim.dimension
                break
        if chosen_dim is not None:
            break
    if chosen_dim is None:
        if best_ang_fb is not None:
            _, a0_fb, a1_fb, use_r_fb, use_dist_fb, loc_fb = best_ang_fb
        else:
            a0_fb, a1_fb = angle_pairs[0][1], angle_pairs[0][2]
            r_arc_fb = max(radius, angle_pairs[0][0] + 4.5 * inv_s) + 8.0 * inv_s
            use_r_fb = r_anchor if (r_anchor is not None and 0.5 < r_anchor < r_arc_fb - 2.0 * inv_s) else r_arc_fb
            use_dist_fb = (r_arc_fb - r_anchor) if (r_anchor is not None and 0.5 < r_anchor < r_arc_fb - 2.0 * inv_s) else 5.5 * inv_s
            loc_fb = None
        dim = msp.add_angular_dim_cra(
            center=center,
            radius=use_r_fb,
            start_angle=a0_fb,
            end_angle=a1_fb,
            distance=use_dist_fb,
            text=ang_txt,
            dimstyle="EZDXF",
            override=dict(override),
            dxfattribs={"layer": "DIM"},
        )
        if loc_fb is not None:
            dim.set_location(loc_fb, leader=False, relative=False)
        _safe_render_dim(dim, inv_s=inv_s)
        chosen_dim = dim.dimension
        # Always register fallback text bbox into occupied_text_boxes so subsequent entities never collide with it!
        t_ents_fb = [e for e in chosen_dim.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")]
        ext_fb = bbox.extents(t_ents_fb)
        if ext_fb.has_data:
            occupied_text_boxes.append(
                (float(ext_fb.extmin.x), float(ext_fb.extmin.y), float(ext_fb.extmax.x), float(ext_fb.extmax.y))
            )
    _recolor_dim_block(chosen_dim)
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
        is_cpk = bool(sel.get("is_critical_cpk") or sel.get("cpk_symbol"))
        has_gt_src = bool(str(sel.get("source_view_type") or "").strip())
        lbl = str(sel.get("label") or intent.get("label") or "")
        tc = sel.get("tolerance_config") or {}
        _, up_d, lo_d = _parse_tolerance_label(lbl, tc)
        tol_sig = f"{round(up_d, 4) if up_d is not None else ''}/{round(lo_d, 4) if lo_d is not None else ''}"
        has_exp_tol = (
            (up_d is not None)
            or (lo_d is not None)
            or (str(tc.get("mode") or "NONE").upper() not in ("NONE", "REFERENCE", ""))
        )
        tier_rank = 3 if is_overall else (2 if (is_cpk or has_gt_src) else (1 if has_exp_tol else 0))
        raw_ps_b = str(sel.get("placement_side") or "").strip().upper()
        has_ref_ps = raw_ps_b in ("TOP", "BOTTOM", "LEFT", "RIGHT")
        buckets[orient].append({
            "orig_idx": orig_idx,
            "pair": pair,
            "nom": nom,
            "tol_sig": tol_sig,
            "tier_rank": tier_rank,
            "is_cpk": is_cpk,
            "src_case_id": str(sel.get("source_case_id") or "").strip(),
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
        # Rank highest engineering value first and dedupe identical (nom, tol_sig) ONLY for same feature/case;
        # NEVER drop explicit-CPK (e.g. 0.10 (E)) or distinct GT-matched cases!
        entries.sort(key=lambda e: (-e["tier_rank"], -e["priority"], -e["nom"]))
        deduped: list[dict[str, Any]] = []
        for e in entries:
            is_dup_e = any(
                abs(e["nom"] - d["nom"]) <= max(0.05, e["nom"] * 0.008)
                and e["tol_sig"] == d["tol_sig"]
                and (not (e["src_case_id"] and d["src_case_id"] and e["src_case_id"] != d["src_case_id"]))
                and math.hypot(e["mx"] - d["mx"], e["my"] - d["my"]) <= max(2.5, 0.14 * max(vw, vh))
                for d in deduped
            )
            if is_dup_e and not e["is_cpk"]:
                continue
            if len(deduped) >= 2 * max_per_side and not e["is_cpk"]:
                continue
            deduped.append(e)

        # Balance ONLY entries without an explicit reference placement_side (never flip GT BOTTOM -> TOP!)
        # Respect strong physical side affinity: never fling a feature anchored within the outer 28% of
        # one end all the way across the part to the opposite side (eliminates full-width interior lines!).
        free_entries = [e for e in deduped if not e["has_ref_ps"]]
        if len(free_entries) >= 4:
            ax_lo = pbox[0] if coord_key == "mx" else pbox[1]
            ax_hi = pbox[2] if coord_key == "mx" else pbox[3]
            ax_sp = max(ax_hi - ax_lo, 1e-6)
            low_aff = [e for e in free_entries if (e[coord_key] - ax_lo) <= 0.28 * ax_sp]
            high_aff = [e for e in free_entries if (ax_hi - e[coord_key]) <= 0.28 * ax_sp and e not in low_aff]
            mid_aff = [e for e in free_entries if e not in low_aff and e not in high_aff]
            if (low_aff or high_aff) and len(low_aff) <= max_per_side and len(high_aff) <= max_per_side:
                for e in low_aff:
                    side_overrides[id(e["pair"][0])] = side_low
                for e in high_aff:
                    side_overrides[id(e["pair"][0])] = side_high
                rem_low = max(0, min(max_per_side - len(low_aff), (len(free_entries) // 2) - len(low_aff)))
                for idx_m, e in enumerate(sorted(mid_aff, key=lambda x: (x[coord_key], x["nom"]))):
                    side_overrides[id(e["pair"][0])] = side_low if idx_m < rem_low else side_high
            else:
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
    spec_tables: Sequence[dict[str, Any]] | None = None,
    unmodeled_views: Sequence[str] = (),
    notes_layout_override: dict[str, Any] | None = None,
    width: float = 420.0,
    height: float = 297.0,
) -> Any:
    """Build corporate-grade A3 Paper Space engineering sheet (ISO 5457 zone grid, top-left Notes,
    bottom-left General Tolerance table, top-right Revisions table, bottom-right Corporate Title Block
    + ISO/CNS Third-Angle Projection symbol). Zero company names or PII.
    """
    if "Layout1" in doc.layouts and "V3_ENGINEERING_SHEET" not in doc.layouts:
        doc.layouts.rename("Layout1", "V3_ENGINEERING_SHEET")
        sheet = doc.layouts.get("V3_ENGINEERING_SHEET")
    elif "V3_ENGINEERING_SHEET" in doc.layouts:
        sheet = doc.layouts.get("V3_ENGINEERING_SHEET")
    else:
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

    # 4. Top-Left Engineering NOTES Zone (V5-M5: Full multi-column flow up to 30+ notes, zero truncation!)
    clean_notes = prepare_full_notes_v5(drawing_notes, unmodeled_views=unmodeled_views, max_notes=30)
    has_cjk_title = any(ord(ch) > 126 for ch in f"{part_name}{material_note}")
    has_cjk_spec = bool(spec_tables and any(ord(ch) > 126 for ch in str(spec_tables)))
    cjk_style = ensure_cjk_note_style(doc) if (clean_notes or has_cjk_title or has_cjk_spec) else "Standard"
    notes_layout_used = notes_layout_override or layout_full_notes_v5(
        clean_notes,
        tx0=tx0,
        sheet_h=height,
        margin=m,
        tol_table_top=ty0 + th + 2.0,
    )
    if clean_notes:
        draw_full_notes_v5(sheet, notes_layout_used, cjk_style=cjk_style)

    # 4B. Optional Top-Right Specification Tables below REVISIONS (e.g. Performance Test Condition)
    spec_table_avoid = plan_and_draw_spec_tables_v5(
        sheet,
        spec_tables,
        width=width,
        height=height,
        margin=m,
        revisions_bottom_y=rev_y0,
        cjk_style=cjk_style,
    )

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
    clean_fam = str(part_family or "GENERAL").strip().rstrip("_")
    proj_line = f"ISO 3RD ANGLE · {clean_fam} · SHEET 1 OF 1"
    # Auto-scale height so full family names (e.g. ASSEMBLY_MODULE, COLDPLATE_PLATE) fit inside 86mm cell without truncation!
    proj_h = max(1.35, min(1.90, 85.0 / max(len(proj_line) * 0.68, 1.0)))
    sheet.add_text(proj_line, dxfattribs={"insert": (col1_x + 2.2, by0 + 2.6), "height": round(proj_h, 2), "layer": "TITLE"})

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

    # 6. Add viewports (main equal-scale + optional magnified DETAIL B inset) with ownership-locked centered titles
    title_avoid = [
        (rev_x0, rev_y0, rev_x1, rev_y1),
        (tx0, ty0, tx0 + tw, ty0 + th),
        (bx0, by0, bx1, by1),
    ]
    if notes_layout_used.get("avoid_box"):
        title_avoid.append(notes_layout_used["avoid_box"])
    if spec_table_avoid is not None:
        title_avoid.append(spec_table_avoid)

    locked_titles = compute_locked_view_title_positions(viewports, title_height=2.35, avoid_boxes=title_avoid)
    for vp, tinfo in zip(viewports, locked_titles):
        cx, cy = vp["paper_center"]
        vw, vh = vp["paper_size"]
        vp_scale = float(vp.get("scale") or scale)
        vp_ent = sheet.add_viewport(
            center=(cx, cy),
            size=(vw, vh),
            view_center_point=vp["model_center"],
            view_height=vh / max(vp_scale, 0.05),
        )
        try:
            vp_ent.set_xdata(
                APPID,
                [(1000, json.dumps({"entity_role": "VIEWPORT", "view": str(vp.get("view") or "").lower()}, ensure_ascii=False))],
            )
        except Exception:
            pass
        t_ent = sheet.add_text(
            tinfo["label"],
            dxfattribs={"insert": tinfo["insert"], "height": tinfo["height"], "layer": "BORDER"},
        )
        try:
            t_ent.set_xdata(APPID, [(1000, tinfo["xdata"])])
        except Exception:
            pass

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


def _plan_detail_b_micro_cluster(
    view_order: Sequence[str],
    grouped_sels: Mapping[str, Sequence[tuple[dict[str, Any], dict[str, Any]]]],
    view_offsets: Mapping[str, tuple[float, float]],
    view_part_bboxes: Mapping[str, tuple[float, float, float, float]],
    *,
    paper_scale: float,
    sec_proj_view: str = "",
    sec_rot90: bool = False,
    sec_flip_y: bool = False,
    view_silhouette_geom: Mapping[str, dict[str, Any]] | None = None,
    view_section_core_geom: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Pre-detect whether ``DETAIL B`` will be created BEFORE drawing main-view dimensions.

    Triggers universally when:
      1. ``>= 2`` selected intents on a parent view carry ``source_view_type == "detail"`` (explicit detail dims), OR
      2. A section/profile view (or any reduced-scale view ``paper_scale <= 0.85``) has ``>= 2`` micro-features
         (``nom <= 4.5 mm`` — shallow grooves, small fillets/chamfers, tight step thicknesses) clustered inside ``roi_max``.
    """
    parent_order = (["section"] if "section" in view_order else []) + [v for v in view_order if v != "section"]
    best_plan: tuple[int, int, float, dict[str, Any]] | None = None

    for pv in parent_order:
        pbox = view_part_bboxes.get(pv)
        ox_oy = view_offsets.get(pv)
        items_pv = list(grouped_sels.get(pv) or ())
        if not pbox or not ox_oy or len(items_pv) < 2:
            continue
        ox, oy = ox_oy
        pw = max(pbox[2] - pbox[0], 1e-3)
        ph = max(pbox[3] - pbox[1], 1e-3)
        p_span = max(pw, ph, 1.0)
        is_profile_or_section = (pv == "section") or ((min(pw, ph) / max(pw, ph)) < 0.48)
        roi_max = max(5.5, min(14.0, 0.22 * p_span))
        lookup_v = (sec_proj_view or "right") if pv == "section" else pv

        explicit_pts: list[tuple[tuple[float, float], list[tuple[float, float]], tuple[dict[str, Any], dict[str, Any]]]] = []
        micro_pts: list[tuple[tuple[float, float], list[tuple[float, float]], tuple[dict[str, Any], dict[str, Any]]]] = []

        for pair in items_pv:
            sel, it = pair
            nom = float(it.get("nominal_value") or 0.0)
            dt = str(it.get("dim_type") or "").upper()
            src_vt = str(sel.get("source_view_type") or "").strip().lower()
            is_exp_det = (src_vt == "detail")
            is_micro = bool(
                (nom > 1e-4 and nom <= 4.5)
                or (dt in ("RADIUS", "CHAMFER") and nom <= 3.0)
            )
            if not (is_exp_det or is_micro):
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
            pt_xy: tuple[float, float] | None = None
            req_pts: list[tuple[float, float]] = []
            if anc.get("p1") and anc.get("p2"):
                p1_a = (float(anc["p1"][0]) + ox, float(anc["p1"][1]) + oy)
                p2_a = (float(anc["p2"][0]) + ox, float(anc["p2"][1]) + oy)
                sil_pv = (view_silhouette_geom or {}).get(pv)
                core_pv = (view_section_core_geom or {}).get(pv)
                _segs_src = (
                    (core_pv.get("segments") if isinstance(core_pv, dict) and core_pv.get("segments") else None)
                    or (sil_pv.get("segments") if isinstance(sil_pv, dict) and sil_pv.get("segments") else None)
                    or ()
                )
                _ddx, _ddy = abs(p2_a[0] - p1_a[0]), abs(p2_a[1] - p1_a[1])
                _step_found = False
                if _segs_src and (_ddy > _ddx * 1.25 or _ddx > _ddy * 1.25):
                    _is_vert = (_ddy > _ddx * 1.25)
                    _pb_cx = 0.5 * (pbox[0] + pbox[2])
                    _pb_cy = 0.5 * (pbox[1] + pbox[3])
                    _c_tol = 0.45
                    _scope_a = str(anc.get("anchor_scope") or "ENVELOPE").upper()

                    def _plane_intervals(coord_val: float, raw_span: Any) -> list[tuple[float, float]]:
                        lo_cap = hi_cap = None
                        if _scope_a == "LOCAL_FEATURE" and isinstance(raw_span, (list, tuple)) and len(raw_span) == 4:
                            if _is_vert:
                                lo_cap = min(float(raw_span[0]), float(raw_span[2])) + ox - 1.5
                                hi_cap = max(float(raw_span[0]), float(raw_span[2])) + ox + 1.5
                            else:
                                lo_cap = min(float(raw_span[1]), float(raw_span[3])) + oy - 1.5
                                hi_cap = max(float(raw_span[1]), float(raw_span[3])) + oy + 1.5
                        par_ivs: list[tuple[float, float]] = []
                        cross_ivs: list[tuple[float, float]] = []
                        for _sa, _sb in _segs_src:
                            u_a = _sa[1] if _is_vert else _sa[0]
                            u_b = _sb[1] if _is_vert else _sb[0]
                            v_a = _sa[0] if _is_vert else _sa[1]
                            v_b = _sb[0] if _is_vert else _sb[1]
                            if min(u_a, u_b) - _c_tol <= coord_val <= max(u_a, u_b) + _c_tol:
                                is_par = (abs(u_b - u_a) < 0.25 and abs(v_b - v_a) > 0.15)
                                if is_par:
                                    v0, v1 = min(v_a, v_b), max(v_a, v_b)
                                else:
                                    if abs(u_b - u_a) < 1e-6:
                                        v0, v1 = min(v_a, v_b), max(v_a, v_b)
                                    else:
                                        _t = max(0.0, min(1.0, (coord_val - u_a) / (u_b - u_a)))
                                        v0 = v1 = v_a + _t * (v_b - v_a)
                                if lo_cap is not None and hi_cap is not None:
                                    if v1 < lo_cap or v0 > hi_cap:
                                        continue
                                    v0 = max(v0, lo_cap)
                                    v1 = min(v1, hi_cap)
                                if is_par:
                                    par_ivs.append((v0, v1))
                                else:
                                    cross_ivs.append((v0, v1))
                        # Prefer true parallel planar face edges over unrelated crossing perpendicular walls!
                        return par_ivs if par_ivs else cross_ivs

                    _ivs1 = _plane_intervals(p1_a[1] if _is_vert else p1_a[0], anc.get("p1_span_2d"))
                    _ivs2 = _plane_intervals(p2_a[1] if _is_vert else p2_a[0], anc.get("p2_span_2d"))
                    if _ivs1 and _ivs2:
                        _pref_c = _pb_cx if _is_vert else _pb_cy
                        _orig_c = 0.5 * ((p1_a[0] + p2_a[0]) if _is_vert else (p1_a[1] + p2_a[1]))
                        _best_pair: tuple[float, int, float, float, float] | None = None
                        for _a1, _b1 in _ivs1:
                            for _a2, _b2 in _ivs2:
                                _ov_lo, _ov_hi = max(_a1, _a2), min(_b1, _b2)
                                if _ov_lo <= _ov_hi + 1e-6:
                                    _gap = 0.0
                                    _cand_vs = (_ov_hi, _ov_lo)
                                    for _cv in _cand_vs:
                                        _side_pen = 0 if _cv >= _pref_c - 0.5 else 1
                                        _key = (0.0, _side_pen, abs(_cv - _orig_c), _cv, _cv)
                                        if _best_pair is None or _key[:3] < _best_pair[:3]:
                                            _best_pair = _key
                                else:
                                    if _b1 < _a2:
                                        _gap, _v1c, _v2c = (_a2 - _b1), _b1, _a2
                                    else:
                                        _gap, _v1c, _v2c = (_a1 - _b2), _a1, _b2
                                    _vm = 0.5 * (_v1c + _v2c)
                                    _side_pen = 0 if _vm >= _pref_c - 0.5 else 1
                                    _key = (round(_gap, 2), _side_pen, abs(_vm - _orig_c), _v1c, _v2c)
                                    if _best_pair is None or _key[:3] < _best_pair[:3]:
                                        _best_pair = _key
                        if _best_pair is not None and _best_pair[0] <= max(roi_max * 0.8, 6.0):
                            if _is_vert:
                                p1_a = (_best_pair[3], p1_a[1])
                                p2_a = (_best_pair[4], p2_a[1])
                            else:
                                p1_a = (p1_a[0], _best_pair[3])
                                p2_a = (p2_a[0], _best_pair[4])
                            _step_found = True
                if not _step_found and (sil_pv or core_pv):
                    _snap_side = "RIGHT" if _ddy > _ddx * 1.25 else "TOP"
                    p1_a, p2_a = _snap_linear_pair_to_silhouette(
                        p1_a, p2_a, _snap_side, sil_pv or {}, pbox,
                        anchor_meta=anc, section_core_geom=core_pv, ox=ox, oy=oy,
                    )
                pt_xy = (0.5 * (p1_a[0] + p2_a[0]), 0.5 * (p1_a[1] + p2_a[1]))
                req_pts = [p1_a, p2_a]
            elif anc.get("center"):
                c_a = (float(anc["center"][0]) + ox, float(anc["center"][1]) + oy)
                pt_xy = c_a
                rad_a = float(anc.get("radius") or 0.0)
                if dt == "DIAMETER" and rad_a > 0.25:
                    req_pts = [(c_a[0] - rad_a, c_a[1]), (c_a[0] + rad_a, c_a[1]), (c_a[0], c_a[1] - rad_a), (c_a[0], c_a[1] + rad_a)]
                else:
                    req_pts = [c_a]
            elif anc.get("p1"):
                p1_a = (float(anc["p1"][0]) + ox, float(anc["p1"][1]) + oy)
                pt_xy = p1_a
                req_pts = [p1_a]
            if pt_xy is None or not req_pts:
                continue
            if is_exp_det:
                explicit_pts.append((pt_xy, req_pts, pair))
            if is_micro or is_exp_det:
                micro_pts.append((pt_xy, req_pts, pair))

        def _strict_filter_cluster(
            raw_nbrs: list[tuple[tuple[float, float], list[tuple[float, float]], tuple[dict[str, Any], dict[str, Any]]]],
            max_r: float,
            min_r: float,
        ) -> tuple[tuple[float, float], float, list[tuple[dict[str, Any], dict[str, Any]]]] | None:
            """Keep ONLY micro-dims whose ALL anchor points (both p1 & p2!) lie strictly within 0.88 * r_roi."""
            if not raw_nbrs:
                return None
            cx_m = sum(p[0] for p, _, _ in raw_nbrs) / len(raw_nbrs)
            cy_m = sum(p[1] for p, _, _ in raw_nbrs) / len(raw_nbrs)
            # Compute r_req from endpoints inside max_r, then strictly filter by <= 0.88 * r_req!
            kept_init = [
                (p, rpts, pr)
                for p, rpts, pr in raw_nbrs
                if all(math.hypot(rp[0] - cx_m, rp[1] - cy_m) <= 0.88 * max_r for rp in rpts)
            ]
            if len(kept_init) < 2:
                return None
            cx_m = sum(p[0] for p, _, _ in kept_init) / len(kept_init)
            cy_m = sum(p[1] for p, _, _ in kept_init) / len(kept_init)
            max_end_d = max(math.hypot(rp[0] - cx_m, rp[1] - cy_m) for _, rpts, _ in kept_init for rp in rpts)
            r_req = max(min_r, min(max_r, max_end_d / 0.86 + 0.6))
            kept_final = [
                pr
                for _, rpts, pr in kept_init
                if all(math.hypot(rp[0] - cx_m, rp[1] - cy_m) <= 0.88 * r_req for rp in rpts)
            ]
            if len(kept_final) < 2:
                return None
            return ((cx_m, cy_m), r_req, kept_final)

        # Trigger A: >= 2 explicit source_view_type == "detail" intents
        if len(explicit_pts) >= 2:
            lim_a = max(roi_max, 12.0)
            for pt_c, _, _ in explicit_pts:
                nbrs = [item for item in micro_pts if math.hypot(item[0][0] - pt_c[0], item[0][1] - pt_c[1]) <= lim_a]
                filt = _strict_filter_cluster(nbrs, max_r=lim_a, min_r=5.2)
                if filt is None:
                    continue
                (cx_m, cy_m), r_req, kept_prs = filt
                exp_in = sum(1 for s_i, _ in kept_prs if str(s_i.get("source_view_type") or "").strip().lower() == "detail")
                if exp_in >= 2:
                    plan_obj = {
                        "parent_view": pv,
                        "roi_center": (cx_m, cy_m),
                        "r_roi": r_req,
                        "routed_items": kept_prs,
                        "routed_sel_ids": {id(pr[0]) for pr in kept_prs},
                        "explicit_detail": True,
                    }
                    rank = (2, len(kept_prs), -r_req)
                    if best_plan is None or rank > best_plan[:3]:
                        best_plan = (*rank, plan_obj)

        # Trigger B: crowded micro-feature cluster on section/profile view or reduced-scale view
        if (paper_scale <= 0.85 or is_profile_or_section) and len(micro_pts) >= 2:
            min_cnt = 2 if is_profile_or_section else 3
            for pt_c, _, _ in micro_pts:
                nbrs = [item for item in micro_pts if math.hypot(item[0][0] - pt_c[0], item[0][1] - pt_c[1]) <= roi_max]
                filt = _strict_filter_cluster(nbrs, max_r=roi_max, min_r=5.2)
                if filt is None:
                    continue
                (cx_m, cy_m), r_req, kept_prs = filt
                if len(kept_prs) >= min_cnt:
                    if len(kept_prs) == 2 and paper_scale > 1.25:
                        continue
                    plan_obj = {
                        "parent_view": pv,
                        "roi_center": (cx_m, cy_m),
                        "r_roi": r_req,
                        "routed_items": kept_prs,
                        "routed_sel_ids": {id(pr[0]) for pr in kept_prs},
                        "explicit_detail": False,
                    }
                    rank = (1, len(kept_prs), -r_req)
                    if best_plan is None or rank > best_plan[:3]:
                        best_plan = (*rank, plan_obj)

    return best_plan[3] if best_plan is not None else None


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
    detail_plan: Mapping[str, Any] | None = None,
    view_occupied_segs: Mapping[str, list[tuple[tuple[float, float], tuple[float, float]]]] | None = None,
    detail_circle_reserved_box: tuple[float, float, float, float] | None = None,
) -> dict[str, Any] | None:
    """Build a magnified ``DETAIL B`` inset viewport in a clean free A3 bay WITHOUT shrinking the main scale,
    copying clipped multi-solid geometry and registering the parent ``DETAIL B`` callout in the collision registry."""
    if not vp_specs:
        return None

    plan = dict(detail_plan) if isinstance(detail_plan, Mapping) else _plan_detail_b_micro_cluster(
        view_order,
        grouped_sels,
        view_offsets,
        view_part_bboxes,
        paper_scale=paper_scale,
        sec_proj_view=sec_proj_view,
        sec_rot90=sec_rot90,
        sec_flip_y=sec_flip_y,
    )
    if not plan:
        return None

    pv = str(plan["parent_view"])
    roi_center = (float(plan["roi_center"][0]), float(plan["roi_center"][1]))
    r_roi = float(plan["r_roi"])
    has_routed_dims = bool(plan.get("routed_items"))

    # 2. Find a clean free A3 paper-space rectangle (>= 52 x 46 mm) colliding with NOTHING!
    occupied_paper: list[tuple[float, float, float, float]] = list(fixed_avoid_boxes)
    if notes_avoid_box is not None:
        occupied_paper.append(notes_avoid_box)
    for spec in vp_specs:
        pcx, pcy = spec["paper_center"]
        pw, ph = spec["paper_size"]
        occupied_paper.append((pcx - pw * 0.5 - 4.0, pcy - ph * 0.5 - 8.5, pcx + pw * 0.5 + 4.0, pcy + ph * 0.5 + 4.0))

    free_box: tuple[float, float, float, float] | None = None
    for target_w, target_h in ((68.0, 56.0), (60.0, 50.0), (52.0, 46.0)):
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

    # 3. Pick largest standard detail scale >= max(2x main scale, 1.5) fitting cleanly inside (fw, fh).
    #    Skip pointless unmagnified insets (require det_scale > 1.25 * paper_scale)!
    min_det_scale = max(paper_scale * 2.0, 1.5)
    dim_pad_paper = 26.0 if has_routed_dims else 6.0
    max_fit_scale = min((fw - dim_pad_paper) / max(2.2 * r_roi, 1.0), (fh - dim_pad_paper) / max(2.2 * r_roi, 1.0))
    det_scale = None
    for s in STANDARD_SCALES:
        if s >= min_det_scale - 1e-4 and s <= max_fit_scale + 1e-4:
            det_scale = s
    if det_scale is None and has_routed_dims:
        max_fit_loose = min((fw - 8.0) / max(2.2 * r_roi, 1.0), (fh - 8.0) / max(2.2 * r_roi, 1.0))
        for s in STANDARD_SCALES:
            if s >= max(paper_scale * 1.35, 1.5) - 1e-4 and s <= max_fit_loose + 1e-4:
                det_scale = s
    if det_scale is None or det_scale <= paper_scale * 1.25 + 1e-4:
        return None

    # 4. Clip parent view's VISIBLE / VISIBLE_SOLID_* / SECTION_HATCH / CENTER geometry inside r_roi
    det_island_x = (len(view_order) + 2) * island_stride
    det_island_y = 0.0
    dx_shift = det_island_x - roi_center[0]
    dy_shift = det_island_y - roi_center[1]
    clip_r = r_roi * 1.02

    before_det_ents = len(msp)
    copied_cnt = 0

    def _copy_clipped_polyline(pts_seq: Sequence[tuple[float, float]], lyr_c: str, closed: bool = False) -> None:
        nonlocal copied_cnt
        if len(pts_seq) < 2:
            return
        seg_pairs = [(pts_seq[k], pts_seq[k + 1]) for k in range(len(pts_seq) - 1)]
        if closed:
            seg_pairs.append((pts_seq[-1], pts_seq[0]))
        cur_chain: list[tuple[float, float]] = []
        for pa, pb in seg_pairs:
            clipped = _clip_segment_to_circle(pa, pb, roi_center, clip_r)
            if clipped is not None:
                a_s = (clipped[0][0] + dx_shift, clipped[0][1] + dy_shift)
                b_s = (clipped[1][0] + dx_shift, clipped[1][1] + dy_shift)
                if not cur_chain:
                    cur_chain = [a_s, b_s]
                elif math.hypot(cur_chain[-1][0] - a_s[0], cur_chain[-1][1] - a_s[1]) <= 0.05:
                    cur_chain.append(b_s)
                else:
                    if len(cur_chain) >= 2:
                        msp.add_lwpolyline(cur_chain, dxfattribs={"layer": lyr_c})
                        copied_cnt += 1
                    cur_chain = [a_s, b_s]
            else:
                if len(cur_chain) >= 2:
                    msp.add_lwpolyline(cur_chain, dxfattribs={"layer": lyr_c})
                    copied_cnt += 1
                cur_chain = []
        if len(cur_chain) >= 2:
            msp.add_lwpolyline(cur_chain, dxfattribs={"layer": lyr_c})
            copied_cnt += 1

    for ent in view_entity_lists.get(pv) or ():
        lyr = str(getattr(ent.dxf, "layer", "") or "").upper()
        if not (
            lyr in ("VISIBLE", "SECTION_HATCH", "SECTION_HATCH_INSERT", "CENTER", "CENTER_PITCH")
            or lyr.startswith("VISIBLE_SOLID_")
            or lyr.startswith("SECTION_SOLID_")
        ):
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
            _copy_clipped_polyline(pts, lyr, closed=bool(getattr(ent, "closed", False)))
        elif et == "SPLINE":
            try:
                pts_sp = [(float(pt.x), float(pt.y)) for pt in ent.flattening(0.25)]
                _copy_clipped_polyline(pts_sp, lyr, closed=False)
            except Exception:
                pass
        elif et == "CIRCLE":
            c = ent.dxf.center
            r_e = float(ent.dxf.radius)
            dist_c = math.hypot(float(c.x) - roi_center[0], float(c.y) - roi_center[1])
            if dist_c + r_e <= clip_r:
                msp.add_circle((float(c.x) + dx_shift, float(c.y) + dy_shift), r_e, dxfattribs={"layer": lyr})
                copied_cnt += 1
            elif dist_c - r_e <= clip_r and r_e > 1e-4:
                # Partial circle intersecting DETAIL B boundary: clip arc segments cleanly!
                n_c = 72
                c_pts = [
                    (float(c.x) + r_e * math.cos(2.0 * math.pi * k / n_c), float(c.y) + r_e * math.sin(2.0 * math.pi * k / n_c))
                    for k in range(n_c)
                ]
                _copy_clipped_polyline(c_pts, lyr, closed=True)
        elif et == "ARC":
            c = ent.dxf.center
            r_e = float(ent.dxf.radius)
            a0 = float(ent.dxf.start_angle)
            a1 = float(ent.dxf.end_angle)
            sweep = (a1 - a0) % 360.0 or 360.0
            n_seg = max(8, int(math.ceil(sweep / 8.0)))
            a_pts = [
                (
                    float(c.x) + r_e * math.cos(math.radians(a0 + sweep * (k / n_seg))),
                    float(c.y) + r_e * math.sin(math.radians(a0 + sweep * (k / n_seg))),
                )
                for k in range(n_seg + 1)
            ]
            _copy_clipped_polyline(a_pts, lyr, closed=False)

    if copied_cnt < 3:
        for stale_e in list(msp)[before_det_ents:]:
            msp.delete_entity(stale_e)
        return None

    # Crisp circular boundary on magnified DETAIL B island
    msp.add_circle((det_island_x, det_island_y), clip_r, dxfattribs={"layer": "CUTLINE"})
    det_entities = list(msp)[before_det_ents:]

    # 5. Draw dashed circular ROI + "DETAIL B" callout strictly OUTSIDE parent view part body
    #    avoiding ALL occupied_boxes AND occupied_dim_segs, and registering its box & segs!
    inv_s = 1.0 / max(paper_scale, 0.05)
    from .quality_audit import _segments_intersect_box
    msp.add_circle(roi_center, r_roi, dxfattribs={"layer": "CUTLINE"})
    occ_pv = view_occupied_boxes.get(pv)
    if occ_pv is None:
        occ_pv = []
    occ_segs_pv = (view_occupied_segs.get(pv) if view_occupied_segs else None) or []
    pbox_pv = view_part_bboxes.get(pv)
    txt_h_b = 2.2 * inv_s
    lbl_b = "DETAIL B"
    lbl_w_b = len(lbl_b) * 1.55 * inv_s
    padded_pb_b = (
        (pbox_pv[0] - 2.5 * inv_s, pbox_pv[1] - 2.5 * inv_s, pbox_pv[2] + 2.5 * inv_s, pbox_pv[3] + 2.5 * inv_s)
        if pbox_pv is not None
        else None
    )
    chosen_b: tuple[float, tuple[float, float], tuple[float, float], tuple[float, float], float, tuple[float, float, float, float]] | None = None
    cand_ang_b = (55.0, 125.0, -55.0, -125.0, 35.0, 145.0, -35.0, -145.0, 75.0, 105.0, -75.0, -105.0, 15.0, 165.0, -15.0, -165.0)
    for ring_b, ring_add_mm in enumerate((5.5, 10.0, 15.0, 20.5, 26.0, 32.0)):
        for ang_b in cand_ang_b:
            ra = math.radians(ang_b)
            cos_b, sin_b = math.cos(ra), math.sin(ra)
            p_rim = (roi_center[0] + r_roi * cos_b, roi_center[1] + r_roi * sin_b)
            exit_b = _ray_exit_dist_box(roi_center, cos_b, sin_b, padded_pb_b) if padded_pb_b is not None else 0.0
            bot_b_ext = ((txt_h_b + 1.5 * inv_s) / max(abs(sin_b), 0.35)) if sin_b < -0.25 else 0.0
            min_r_out = max(r_roi + ring_add_mm * inv_s, exit_b + (2.0 + ring_b * 3.8) * inv_s + bot_b_ext)
            min_r_out = min(min_r_out, max(r_roi + 32.0 * inv_s, exit_b + 16.0 * inv_s))
            p_elb = (roi_center[0] + min_r_out * cos_b, roi_center[1] + min_r_out * sin_b)
            s_dir = 1.0 if cos_b >= 0.0 else -1.0
            land_w = lbl_w_b + 1.4 * inv_s
            p_land = (p_elb[0] + s_dir * land_w, p_elb[1])
            tx_b = p_elb[0] + (0.8 * inv_s if s_dir > 0 else -(lbl_w_b + 0.8 * inv_s))
            ty_b = p_elb[1] + 0.45 * inv_s
            desc_pad_b = 0.38 * txt_h_b
            clr_pad_b = 0.9 * inv_s
            b_box = (tx_b, ty_b - desc_pad_b, tx_b + lbl_w_b, ty_b + txt_h_b)
            seg_box_b = (b_box[0] - clr_pad_b, b_box[1] - clr_pad_b, b_box[2] + clr_pad_b, b_box[3] + clr_pad_b)
            outside_b = True if pbox_pv is None else _is_box_clear_of_part(b_box, pbox_pv, inv_s, pad_mm=2.5)
            ov_b = sum(1 for ob in occ_pv if ob != detail_circle_reserved_box and _boxes_overlap(b_box, ob, pad=0.8 * inv_s))
            seg_b = sum(1 for s0, s1 in occ_segs_pv if _segments_intersect_box(s0, s1, seg_box_b))
            cut_b = sum(
                1 for ob in occ_pv
                if ob != detail_circle_reserved_box
                and (_segments_intersect_box(p_rim, p_elb, ob) or _segments_intersect_box(p_elb, p_land, ob))
            )
            pen_b = (0.0 if outside_b else 1e7) + ov_b * 1e6 + seg_b * 1e6 + cut_b * 3e5 + (min_r_out / inv_s) * 0.5 + ring_b * 5.0
            if chosen_b is None or pen_b < chosen_b[0]:
                chosen_b = (pen_b, p_rim, p_elb, p_land, tx_b, b_box)
            if outside_b and ov_b == 0 and seg_b == 0 and cut_b == 0:
                break
        if chosen_b is not None and chosen_b[0] < 100.0:
            break
    if chosen_b is not None:
        _, p_rim, p_elb, p_land, tx_b, b_box = chosen_b
        msp.add_line(p_rim, p_elb, dxfattribs={"layer": "CUTLINE", "linetype": "Continuous"})
        msp.add_line(p_elb, p_land, dxfattribs={"layer": "CUTLINE", "linetype": "Continuous"})
        msp.add_text(lbl_b, dxfattribs={"insert": (tx_b, p_elb[1] + 0.45 * inv_s), "height": txt_h_b, "layer": "CUTLINE"})
        occ_pv.append(b_box)
        if view_occupied_segs is not None and pv in view_occupied_segs:
            view_occupied_segs[pv].append((p_rim, p_elb))
            view_occupied_segs[pv].append((p_elb, p_land))
        # Expand parent viewport slightly if needed so "DETAIL B" callout text is NEVER clipped by parent VP edge!
        for sp_pv in vp_specs:
            if sp_pv.get("view") == pv:
                mcx_p, mcy_p = sp_pv["model_center"]
                pw_p, ph_p = sp_pv["paper_size"]
                mw_p = pw_p / max(paper_scale, 0.05)
                mh_p = ph_p / max(paper_scale, 0.05)
                vx0_p, vx1_p = mcx_p - 0.5 * mw_p, mcx_p + 0.5 * mw_p
                vy0_p, vy1_p = mcy_p - 0.5 * mh_p, mcy_p + 0.5 * mh_p
                nx0_p = min(vx0_p, b_box[0] - 2.0 * inv_s, p_rim[0] - 1.5 * inv_s, p_land[0] - 1.5 * inv_s)
                nx1_p = max(vx1_p, b_box[2] + 2.0 * inv_s, p_rim[0] + 1.5 * inv_s, p_land[0] + 1.5 * inv_s)
                ny0_p = min(vy0_p, b_box[1] - 2.0 * inv_s, p_rim[1] - 1.5 * inv_s, p_land[1] - 1.5 * inv_s)
                ny1_p = max(vy1_p, b_box[3] + 2.0 * inv_s, p_rim[1] + 1.5 * inv_s, p_land[1] + 1.5 * inv_s)
                sp_pv["model_center"] = (0.5 * (nx0_p + nx1_p), 0.5 * (ny0_p + ny1_p))
                sp_pv["paper_size"] = ((nx1_p - nx0_p) * paper_scale, (ny1_p - ny0_p) * paper_scale)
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
        "bay_size": (fw, fh),
        "parent_view": pv,
        "roi_center": roi_center,
        "clip_r": clip_r,
        "dx_shift": dx_shift,
        "dy_shift": dy_shift,
        "det_entities": det_entities,
    }

def draw_surface_zones_overlay(
    msp: Any,
    surface_zones: Sequence[Mapping[str, Any]],
    view_name: str,
    view_offset_x: float,
    view_offset_y: float,
    part_bbox: tuple[float, float, float, float],
    paper_scale: float,
    occupied_boxes: list[tuple[float, float, float, float]],
    occupied_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    *,
    aag: BRepAAG | None = None,
    canonical_frame: Mapping[str, Any] | None = None,
    cjk_style: str = "Standard",
    existing_callouts: Sequence[Mapping[str, Any]] = (),
) -> int:
    """V5.7 Universal Surface Zone Hatch & Callout Renderer.

    Draws crisp ANSI31 / ANSI37 hatched regions for painted/coated areas, barcode/label
    attachments, heat-source contact islands, and user-picked 3D face zones cleanly
    underneath contour and dimension lines, with 0.000 mm alignment to ``active_frame``.
    """
    if not surface_zones:
        return 0
    v_low = str(view_name or "").strip().lower()
    active_zones = [
        z for z in surface_zones
        if isinstance(z, Mapping)
        and z.get("enabled", True) is not False
        and str(z.get("view_type") or "front").strip().lower() == v_low
    ]
    if not active_zones:
        return 0

    from .quality_audit import _segments_intersect_box
    from .surface_zones_v5 import extract_face_2d_loops
    from .view_alignment import DEFAULT_CANONICAL_FRAME, _frame_axes, canonical_view_basis

    inv_s = 1.0 / max(paper_scale, 0.05)
    px0, py0, px1, py1 = part_bbox
    pw, ph = max(px1 - px0, 1.0), max(py1 - py0, 1.0)
    pcx, pcy = 0.5 * (px0 + px1), 0.5 * (py0 + py1)
    cf = canonical_frame or DEFAULT_CANONICAL_FRAME
    _, _, _, orig = _frame_axes(cf)
    _, ur, vu = canonical_view_basis(cf, v_low)

    existing_txt_norm = {
        re.sub(r"\s+", "", str(c.get("text") or "")).lower()
        for c in (existing_callouts or ())
        if isinstance(c, Mapping) and str(c.get("view_type") or "").strip().lower() in ("", v_low)
    }

    added = 0

    def _emit_hatch_group(
        loops_model: list[list[tuple[float, float]]],
        layer_name: str,
        pattern: str,
        scale_base: float,
        angle_deg: float,
        *,
        draw_border: bool = False,
    ) -> tuple[float, float, float, float] | None:
        nonlocal added
        valid_loops = [lp for lp in loops_model if len(lp) >= 3]
        if not valid_loops:
            return None
        xs = [p[0] for lp in valid_loops for p in lp]
        ys = [p[1] for lp in valid_loops for p in lp]
        hbb = (min(xs), min(ys), max(xs), max(ys))
        if (hbb[2] - hbb[0]) < 1.5 or (hbb[3] - hbb[1]) < 1.5:
            return None
        pat_u = str(pattern or "ANSI31").upper()
        if pat_u != "NONE":
            try:
                h_ent = msp.add_hatch(dxfattribs={"layer": layer_name})
                eff_sc = max(0.65, float(scale_base or 1.6) * max(1.0, inv_s * 0.72))
                h_ent.set_pattern_fill(pat_u, scale=eff_sc, angle=float(angle_deg or 0.0))
                # Outer boundary flag = 1 (EXTERNAL), inner hole/keepout flag = 16 (OUTERMOST)
                for l_idx, lp in enumerate(valid_loops):
                    p_flags = 1 if l_idx == 0 else 16
                    h_ent.paths.add_polyline_path(lp, is_closed=True, flags=p_flags)
                added += 1
            except Exception:
                pass
        if draw_border:
            for lp in valid_loops:
                msp.add_lwpolyline(lp + [lp[0]], dxfattribs={"layer": layer_name})
                added += 1
        return hbb

    def _emit_zone_callout(
        zbb: tuple[float, float, float, float],
        label: str,
        layer_name: str,
    ) -> None:
        nonlocal added
        lbl = clean_engineering_text(label)
        if not lbl:
            return
        lbl_norm = re.sub(r"\s+", "", lbl).lower()
        if any(lbl_norm in ex_t or ex_t in lbl_norm for ex_t in existing_txt_norm if len(ex_t) >= 3):
            return
        existing_txt_norm.add(lbl_norm)
        txt_h = 2.05 * inv_s
        # CJK-aware text width estimate
        tw = sum(1.75 if ord(ch) > 127 else 1.15 for ch in lbl) * (txt_h * 0.62) + 2.0 * inv_s
        zcx, zcy = 0.5 * (zbb[0] + zbb[2]), 0.5 * (zbb[1] + zbb[3])
        # Anchor near top-right or bottom-left corner of the zone facing exterior
        dx_o = 1.0 if zcx >= pcx else -1.0
        dy_o = 1.0 if zcy >= pcy else -1.0
        anc = (
            zbb[2] - 0.12 * (zbb[2] - zbb[0]) if dx_o > 0 else zbb[0] + 0.12 * (zbb[2] - zbb[0]),
            zbb[3] - 0.12 * (zbb[3] - zbb[1]) if dy_o > 0 else zbb[1] + 0.12 * (zbb[3] - zbb[1]),
        )
        best: tuple[float, tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float, float, float]] | None = None
        for dist_mm in (14.0, 22.0, 30.0, 40.0):
            for ux, uy in ((dx_o, dy_o), (dx_o, -dy_o), (-dx_o, dy_o), (0.0, -1.0), (0.0, 1.0), (1.0, 0.0), (-1.0, 0.0)):
                un = math.hypot(ux, uy) or 1.0
                vx_d, vy_d = ux / un, uy / un
                # Push elbow strictly past part_bbox edge!
                ep = (anc[0] + vx_d * dist_mm * inv_s, anc[1] + vy_d * dist_mm * inv_s)
                if px0 - 2.0 * inv_s <= ep[0] <= px1 + 2.0 * inv_s and py0 - 2.0 * inv_s <= ep[1] <= py1 + 2.0 * inv_s:
                    if abs(vx_d) >= abs(vy_d):
                        ep = ((px1 + 8.0 * inv_s) if vx_d >= 0 else (px0 - 8.0 * inv_s), ep[1])
                    else:
                        ep = (ep[0], (py1 + 8.0 * inv_s) if vy_d >= 0 else (py0 - 8.0 * inv_s))
                s_dir = 1.0 if (ep[0] - anc[0]) >= -0.05 else -1.0
                lp = (ep[0] + s_dir * (tw + 1.2 * inv_s), ep[1])
                tx = ep[0] + (0.6 * inv_s if s_dir > 0 else -(tw + 0.6 * inv_s))
                ty = ep[1] + 0.45 * inv_s
                tbox = (tx, ty - 0.35 * txt_h, tx + tw, ty + txt_h)
                in_part = _boxes_overlap(tbox, (px0 - 1.5 * inv_s, py0 - 1.5 * inv_s, px1 + 1.5 * inv_s, py1 + 1.5 * inv_s))
                ov_occ = sum(1 for ob in occupied_boxes if _boxes_overlap(tbox, ob, pad=1.0 * inv_s))
                seg_hit = sum(1 for s0, s1 in occupied_segs if _segments_intersect_box(s0, s1, tbox))
                pen = (1e6 if in_part else 0.0) + ov_occ * 8e5 + seg_hit * 5e5 + dist_mm * 12.0
                if best is None or pen < best[0]:
                    best = (pen, ep, lp, (tx, ty), tbox)
                if not in_part and ov_occ == 0 and seg_hit == 0:
                    break
            if best is not None and best[0] < 600.0:
                break
        if best is None:
            return
        _, ep, lp, tpos, tbox = best
        msp.add_line(anc, ep, dxfattribs={"layer": layer_name})
        msp.add_line(ep, lp, dxfattribs={"layer": layer_name})
        msp.add_text(
            lbl,
            dxfattribs={"insert": tpos, "height": txt_h, "layer": layer_name, "style": cjk_style},
        )
        occupied_boxes.append(tbox)
        occupied_segs.append((anc, ep))
        occupied_segs.append((ep, lp))
        added += 3

    for z in active_zones:
        ztype = str(z.get("zone_type") or "PAINT_COATING").upper()
        lyr = str(z.get("dxf_layer") or "SURFACE_ZONE_PAINT")
        pat = str(z.get("hatch_pattern") or "ANSI31")
        sc_b = float(z.get("hatch_scale") or 1.6)
        ang = float(z.get("hatch_angle") or 0.0)
        src_tier = str(z.get("source_tier") or "")
        draw_border = ztype in ("PAINT_ASM_ZONE", "FIN_PAINT_ZONE", "BARCODE_LABEL", "HEAT_SOURCE_CONTACT", "KEEP_OUT_MASK")

        last_bb: tuple[float, float, float, float] | None = None

        # Path A: Re-project exact 3D B-Rep face_ids using current active_frame (0.000 mm precision!)
        fids = z.get("face_ids") or ()
        use_3d_faces = bool(
            aag is not None
            and fids
            and src_tier in (
                "TIER_1_STEP_ATTACHMENT",
                "TIER_2_3D_CONTACT_ISLAND",
                "TIER_3_REF_POLICY_ON_3D_FACES",
                "TIER_4_USER_3D_PICK",
            )
        )
        if use_3d_faces:
            # For barcode thin solids (multiple faces on 1 solid), pick the largest planar face facing view
            reproj_fids = list(fids)
            if src_tier == "TIER_1_STEP_ATTACHMENT" and len(reproj_fids) > 1:
                best_fid = max(
                    (fid for fid in reproj_fids if fid in aag.faces and aag.faces[fid].surface_type == "PLANE"),
                    key=lambda fid: aag.faces[fid].area,
                    default=reproj_fids[0],
                )
                reproj_fids = [best_fid]
            for fid in reproj_fids:
                lps_local = extract_face_2d_loops(aag, str(fid), orig, ur, vu)
                if not lps_local:
                    continue
                lps_ms = [
                    [(float(pt[0]) + view_offset_x, float(pt[1]) + view_offset_y) for pt in lp]
                    for lp in lps_local
                ]
                bb_cur = _emit_hatch_group(lps_ms, lyr, pat, sc_b, ang, draw_border=draw_border)
                if bb_cur is not None:
                    last_bb = bb_cur
        # Path B: Reference assembly normalized rel_bbox anchored strictly to actual part_bbox!
        elif isinstance(z.get("rel_bbox"), (list, tuple)) and len(z["rel_bbox"]) == 4:
            ru0, rv0, ru1, rv1 = [float(x) for x in z["rel_bbox"]]
            zu0, zv0 = px0 + ru0 * pw, py0 + rv0 * ph
            zu1, zv1 = px0 + ru1 * pw, py0 + rv1 * ph
            outer_lp = [(zu0, zv0), (zu1, zv0), (zu1, zv1), (zu0, zv1)]
            lps_ms = [outer_lp]
            # Preserve any keepout holes normalized to part_bbox
            for kb in (z.get("keepout_rel_boxes") or ()):
                if isinstance(kb, (list, tuple)) and len(kb) == 4:
                    ku0, kv0 = px0 + float(kb[0]) * pw, py0 + float(kb[1]) * ph
                    ku1, kv1 = px0 + float(kb[2]) * pw, py0 + float(kb[3]) * ph
                    if (ku1 - ku0) >= 2.0 and (kv1 - kv0) >= 2.0:
                        lps_ms.append([(ku0, kv0), (ku1, kv0), (ku1, kv1), (ku0, kv1)])
            last_bb = _emit_hatch_group(lps_ms, lyr, pat, sc_b, ang, draw_border=draw_border)
        # Path C: Pre-computed face_loop_groups / loops_2d translated by view_offset
        elif z.get("face_loop_groups"):
            for grp in z["face_loop_groups"]:
                lps_ms = [
                    [(float(pt[0]) + view_offset_x, float(pt[1]) + view_offset_y) for pt in lp]
                    for lp in grp
                ]
                bb_cur = _emit_hatch_group(lps_ms, lyr, pat, sc_b, ang, draw_border=draw_border)
                if bb_cur is not None:
                    last_bb = bb_cur
        elif z.get("loops_2d"):
            lps_ms = [
                [(float(pt[0]) + view_offset_x, float(pt[1]) + view_offset_y) for pt in lp]
                for lp in z["loops_2d"]
            ]
            last_bb = _emit_hatch_group(lps_ms, lyr, pat, sc_b, ang, draw_border=draw_border)

        if last_bb is not None and bool(z.get("draw_callout")) and z.get("label"):
            _emit_zone_callout(last_bb, str(z["label"]), lyr)

    return added


# ==============================================================================
# V5.9 DEMO-1A Sequential FAI/CPK Balloons, DEMO-1B Assembly BOM Item Balloons,
# UX-3 A3 PaperSpace Dimension Hotspots & Interactive 2D Edges, and
# Phase 4 Blind-Hole Visual Layer Routing
# ==============================================================================

def _segments_intersect_seg(
    a0: tuple[float, float],
    a1: tuple[float, float],
    b0: tuple[float, float],
    b1: tuple[float, float],
    eps: float = 1e-6,
) -> bool:
    """Return True if closed 2D segments ``a0-a1`` and ``b0-b1`` intersect or touch."""
    ax0, ay0 = float(a0[0]), float(a0[1])
    ax1, ay1 = float(a1[0]), float(a1[1])
    bx0, by0 = float(b0[0]), float(b0[1])
    bx1, by1 = float(b1[0]), float(b1[1])
    if (
        max(ax0, ax1) < min(bx0, bx1) - eps
        or max(bx0, bx1) < min(ax0, ax1) - eps
        or max(ay0, ay1) < min(by0, by1) - eps
        or max(by0, by1) < min(ay0, ay1) - eps
    ):
        return False

    def _orient(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def _on_seg(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> bool:
        return (
            min(p[0], r[0]) - eps <= q[0] <= max(p[0], r[0]) + eps
            and min(p[1], r[1]) - eps <= q[1] <= max(p[1], r[1]) + eps
        )

    pa, pb, pc, pd = (ax0, ay0), (ax1, ay1), (bx0, by0), (bx1, by1)
    o1 = _orient(pa, pb, pc)
    o2 = _orient(pa, pb, pd)
    o3 = _orient(pc, pd, pa)
    o4 = _orient(pc, pd, pb)
    if ((o1 > eps and o2 < -eps) or (o1 < -eps and o2 > eps)) and (
        (o3 > eps and o4 < -eps) or (o3 < -eps and o4 > eps)
    ):
        return True
    if abs(o1) <= eps and _on_seg(pa, pc, pb):
        return True
    if abs(o2) <= eps and _on_seg(pa, pd, pb):
        return True
    if abs(o3) <= eps and _on_seg(pc, pa, pd):
        return True
    if abs(o4) <= eps and _on_seg(pc, pb, pd):
        return True
    return False


def _place_view_sequential_balloons(
    msp: Any,
    pending_dims: Sequence[dict[str, Any]],
    *,
    balloon_mode: str,
    paper_scale: float,
    occupied_text_boxes: list[tuple[float, float, float, float]],
    occupied_dim_segments: Sequence[tuple[tuple[float, float], tuple[float, float]]],
    part_bbox: tuple[float, float, float, float] | None,
    ent_list_v: list[Any],
    typo_scale: float,
    used_balloon_nums: set[int],
    seq_balloon_state: dict[str, int],
    fai_balloon_table: list[dict[str, Any]],
    balloon_color_scheme: str = "dual",
    balloon_numbering_mode: str = "dual",
) -> int:
    """Place Forcecon-authentic CPK capsules (<01>..<K>) and FAI circles ((01)..(N)) AFTER all
    dimensions & callouts in a view, sorted in clockwise perimeter reading order with strict
    continuous numbering (ZERO orphan reference numbers, ZERO 14-Gate regressions)."""
    if balloon_mode == "off" or not pending_dims:
        return 0

    eff_num_mode = (
        "unified"
        if str(balloon_numbering_mode or "dual").strip().lower() == "unified"
        else "dual"
    )
    eff_color_scheme = (
        "yellow"
        if str(balloon_color_scheme or "dual").strip().lower() == "yellow"
        else "dual"
    )

    valid_recs = [rec for rec in pending_dims if rec.get("dim_tbox") is not None]
    if not valid_recs:
        return 0

    # Compute view center for clockwise perimeter reading order (12 o'clock clockwise: Top L->R -> Right T->B -> Bottom R->L -> Left B->T)
    if part_bbox is not None:
        pcx = 0.5 * (float(part_bbox[0]) + float(part_bbox[2]))
        pcy = 0.5 * (float(part_bbox[1]) + float(part_bbox[3]))
    else:
        pcx = sum(0.5 * (r["dim_tbox"][0] + r["dim_tbox"][2]) for r in valid_recs) / len(valid_recs)
        pcy = sum(0.5 * (r["dim_tbox"][1] + r["dim_tbox"][3]) for r in valid_recs) / len(valid_recs)

    def _cw_sort_key(rec: dict[str, Any]) -> tuple[float, float, str]:
        tb = rec["dim_tbox"]
        cx = 0.5 * (float(tb[0]) + float(tb[2]))
        cy = 0.5 * (float(tb[1]) + float(tb[3]))
        theta = math.atan2(cy - pcy, cx - pcx)
        cw_deg = (90.0 - math.degrees(theta)) % 360.0
        dist_r = math.hypot(cx - pcx, cy - pcy)
        return (cw_deg, dist_r, str(rec.get("intent_id") or ""))

    ordered_recs = sorted(valid_recs, key=_cw_sort_key)

    # All expanded analytical dim_tboxes in this view so balloons NEVER touch any neighbor's stacked tolerance!
    all_dim_tboxes: list[tuple[float, float, float, float]] = [
        tuple(float(v) for v in r["dim_tbox"]) for r in ordered_recs if r.get("dim_tbox") is not None
    ]

    placed = 0
    for rec in ordered_recs:
        explicit_sym = rec.get("explicit_cpk_sym")
        is_ref_dim = bool(rec.get("is_ref_dim"))
        parsed_exp = _parse_cpk_symbol(explicit_sym, is_critical_cpk=False) if explicit_sym else None
        is_cpk_dim = bool(
            (parsed_exp is not None and parsed_exp[0] == "HEX")
            or (bool(rec.get("is_crit_cpk")) and not (parsed_exp is not None and parsed_exp[0] == "CIRCLE"))
        )
        dim_tbox = rec.get("dim_tbox")
        raw_dim_tbox = rec.get("raw_dim_tbox")
        if dim_tbox is None:
            continue

        if balloon_mode == "cpk_only":
            if not is_cpk_dim:
                continue
        elif balloon_mode == "all_sequential":
            # Reference dims are ALWAYS skipped unless explicitly marked critical CPK
            if is_ref_dim and not is_cpk_dim:
                continue
        else:
            continue

        shape_kind = "HEX" if is_cpk_dim else "CIRCLE"
        if eff_num_mode == "dual":
            if shape_kind == "HEX":
                counter_key = "cpk_next"
                num_val = max(1, int(seq_balloon_state.get(counter_key, 1)))
                balloon_no = f"{num_val:02d}"
                sym_str = f"<{balloon_no}>"
            else:
                counter_key = "fai_next"
                num_val = max(1, int(seq_balloon_state.get(counter_key, 1)))
                balloon_no = f"{num_val:02d}"
                sym_str = f"({balloon_no})"
        else:
            counter_key = "unified_next"
            num_val = max(1, int(seq_balloon_state.get(counter_key, 1)))
            balloon_no = f"{num_val:02d}"
            sym_str = f"<{balloon_no}>" if shape_kind == "HEX" else f"({balloon_no})"

        require_free = not is_cpk_dim

        badge_ents = _draw_cpk_symbol_badge(
            msp,
            dim_tbox,
            sym_str,
            is_critical_cpk=(shape_kind == "HEX"),
            paper_scale=paper_scale,
            occupied_text_boxes=occupied_text_boxes,
            occupied_dim_segments=occupied_dim_segments,
            part_bbox=part_bbox,
            future_ext_coords=None,
            typo_scale=typo_scale,
            require_collision_free=require_free,
            balloon_color_scheme=eff_color_scheme,
            extra_avoid_boxes=all_dim_tboxes,
            raw_text_box=raw_dim_tbox,
        )
        if not badge_ents:
            continue

        seq_balloon_state[counter_key] = num_val + 1
        used_balloon_nums.add(num_val)
        ent_list_v.extend(badge_ents)
        hs_ref = rec.get("hotspot_ref")
        if isinstance(hs_ref, dict):
            hs_ref["balloon_symbol"] = sym_str
        fai_balloon_table.append({
            "balloon_no": balloon_no,
            "symbol": sym_str,
            "shape": shape_kind,
            "category": "CPK" if shape_kind == "HEX" else "FAI",
            "numbering_mode": eff_num_mode,
            "view": str(rec.get("view") or ""),
            "intent_id": str(rec.get("intent_id") or ""),
            "name": str(rec.get("name") or ""),
            "nominal_value": round(float(rec.get("nominal_value") or 0.0), 3),
            "tolerance_str": str(rec.get("tolerance_str") or ""),
            "is_critical_cpk": bool(shape_kind == "HEX"),
        })
        placed += 1
    return placed


def _collect_blind_holes_3d(
    aag: BRepAAG | None,
    cylinders: Sequence[LogicalCylinder] | None,
    intents_by_id: Mapping[str, Mapping[str, Any]] | None,
) -> list[tuple[tuple[float, float, float], tuple[float, float, float], float]]:
    """Dynamically identify verified 3D blind holes & counterbores from AAG cylinders and intents."""
    blind_list: list[tuple[tuple[float, float, float], tuple[float, float, float], float]] = []

    def _add_unique(c3: Sequence[float], ax3: Sequence[float], r_val: float) -> None:
        if r_val < 0.35:
            return
        au = _unit((float(ax3[0]), float(ax3[1]), float(ax3[2])))
        pt = (float(c3[0]), float(c3[1]), float(c3[2]))
        for ec, eax, er in blind_list:
            if abs(er - r_val) <= max(0.18, 0.04 * r_val) and abs(_dot(au, eax)) >= 0.94:
                dv = (pt[0] - ec[0], pt[1] - ec[1], pt[2] - ec[2])
                proj = _dot(dv, eax)
                perp_sq = max(0.0, dv[0] ** 2 + dv[1] ** 2 + dv[2] ** 2 - proj * proj)
                if math.sqrt(perp_sq) <= max(0.30, 0.06 * r_val):
                    return
        blind_list.append((pt, au, float(r_val)))

    # 1. Inspect AAG concave closed cylinders via universal B-Rep bottom-cap depth classifier
    if aag is not None and cylinders:
        try:
            from .primitive_extractors import _classify_hole_station_depth_and_tap
        except Exception:
            _classify_hole_station_depth_and_tap = None
        for cyl in cylinders:
            if not cyl.is_concave or cyl.radius < 0.40 or cyl.total_angular_span_deg < 270.0:
                continue
            if _classify_hole_station_depth_and_tap is not None:
                try:
                    dmeta = _classify_hole_station_depth_and_tap(aag, cyl)
                    if bool(dmeta.get("is_blind")):
                        _add_unique(cyl.center, cyl.axis_dir, float(cyl.radius))
                except Exception:
                    pass

    # 2. Inspect analysis intents explicitly tagged is_blind / BLIND_HOLE / COUNTERBORE
    if aag is not None and intents_by_id:
        for it in intents_by_id.values():
            role_u = str(it.get("measurement_role") or "").upper()
            depth_u = str(it.get("hole_depth_type") or "").upper()
            is_blind_it = (
                bool(it.get("is_blind"))
                or "BLIND_HOLE" in role_u
                or "COUNTERBORE" in role_u
                or depth_u == "BLIND"
            )
            if not is_blind_it:
                continue
            for fid in (it.get("face_ids") or ()):
                fn = aag.faces.get(str(fid))
                if fn is None or fn.surface_type != "CYLINDER":
                    continue
                if fn.axis_origin is None or fn.axis_dir is None or fn.radius is None:
                    continue
                _add_unique(fn.axis_origin, fn.axis_dir, float(fn.radius))
    return blind_list


def _tag_blind_hole_edges_for_view(
    vis_edges: Sequence[dict[str, Any]],
    view_name: str,
    blind_holes_3d: Sequence[tuple[tuple[float, float, float], tuple[float, float, float], float]],
    canonical_frame: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Route projected visible circles/arcs belonging to verified blind holes / counterbores
    onto the ``VISIBLE_BLIND_HOLE`` layer while leaving through-holes on ``VISIBLE``."""
    if not vis_edges or not blind_holes_3d:
        return list(vis_edges)
    vnorm = tuple(float(x) for x in _view_basis_6(view_name, canonical_frame)["normal"])
    projected_blinds: list[tuple[float, float, float]] = []
    for c3, ax3, r3 in blind_holes_3d:
        if abs(_dot(ax3, vnorm)) < 0.90:
            continue
        p2 = _project_point_6(c3, view_name, canonical_frame)
        projected_blinds.append((float(p2[0]), float(p2[1]), float(r3)))
    if not projected_blinds:
        return list(vis_edges)

    out_edges: list[dict[str, Any]] = []
    for edge in vis_edges:
        if edge.get("type") == "circle" and edge.get("center"):
            cx, cy = float(edge["center"][0]), float(edge["center"][1])
            r_e = float(edge.get("radius") or 0.0)
            matched = False
            for bcx, bcy, br in projected_blinds:
                if abs(r_e - br) <= max(0.22, 0.045 * br) and math.hypot(cx - bcx, cy - bcy) <= max(0.35, 0.05 * br):
                    matched = True
                    break
            if matched:
                ec = dict(edge)
                ec["layer"] = "VISIBLE_BLIND_HOLE"
                out_edges.append(ec)
                continue
        out_edges.append(edge)
    return out_edges


def _draw_assembly_bom_balloons(
    msp: Any,
    primary_view: str,
    vis_edges: Sequence[dict[str, Any]],
    ox: float,
    oy: float,
    part_bbox: tuple[float, float, float, float],
    occupied_boxes: list[tuple[float, float, float, float]],
    occupied_segs: list[tuple[tuple[float, float], tuple[float, float]]],
    ent_list_v: list[Any],
    *,
    paper_scale: float,
    aag: BRepAAG | None = None,
    canonical_frame: Mapping[str, Any] | None = None,
    solid_names: Any = None,
    max_items: int = 16,
) -> list[dict[str, Any]]:
    """Render clean BOM Item Balloons (r = 2.4 mm * inv_s) on ``BOM_BALLOON`` layer for multi-solid
    assemblies (>= 2 distinct visible solids), avoiding part_bbox and all occupied annotations."""
    from .quality_audit import _segments_intersect_box

    solid_count_aag = int(getattr(aag, "solid_count", 0) or 0) if aag is not None else 0
    inv_s = 1.0 / max(paper_scale, 0.05)

    # 1. Group HLR visible edge points by solid_index (if tagged)
    hlr_by_solid: dict[int, list[tuple[float, float]]] = {}
    for edge in vis_edges:
        sidx_raw = edge.get("solid_index")
        if sidx_raw is None:
            continue
        sidx = int(sidx_raw)
        et = edge.get("type")
        pts_acc = hlr_by_solid.setdefault(sidx, [])
        if et == "line" and edge.get("p1") and edge.get("p2"):
            p1, p2 = edge["p1"], edge["p2"]
            pts_acc.append((float(p1[0]) + ox, float(p1[1]) + oy))
            pts_acc.append((0.5 * (float(p1[0]) + float(p2[0])) + ox, 0.5 * (float(p1[1]) + float(p2[1])) + oy))
            pts_acc.append((float(p2[0]) + ox, float(p2[1]) + oy))
        elif et == "circle" and edge.get("center"):
            cx_c, cy_c = float(edge["center"][0]) + ox, float(edge["center"][1]) + oy
            r_c = float(edge.get("radius") or 0.0)
            pts_c = edge.get("points") or ()
            if pts_c:
                for pt in pts_c[:: max(1, len(pts_c) // 4)]:
                    pts_acc.append((float(pt[0]) + ox, float(pt[1]) + oy))
            elif r_c > 0.1:
                pts_acc.extend([(cx_c + r_c, cy_c), (cx_c - r_c, cy_c), (cx_c, cy_c + r_c), (cx_c, cy_c - r_c)])
        elif edge.get("points"):
            pts_s = edge["points"]
            for pt in pts_s[:: max(1, len(pts_s) // 4)]:
                pts_acc.append((float(pt[0]) + ox, float(pt[1]) + oy))

    # Build normalized candidate solid entries: list of (solid_idx, area_2d, bbox_2d, candidate_anchors)
    solid_entries: list[tuple[int, float, tuple[float, float, float, float], list[tuple[float, float]]]] = []

    if len(hlr_by_solid) >= 2:
        for sidx, pts in hlr_by_solid.items():
            if len(pts) < 2:
                continue
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            sb = (min(xs), min(ys), max(xs), max(ys))
            w_s = sb[2] - sb[0]
            h_s = sb[3] - sb[1]
            area_s = w_s * h_s
            if max(w_s, h_s) < 1.5 or area_s < 2.5:
                continue
            cx_s = sum(xs) / len(xs)
            cy_s = sum(ys) / len(ys)
            # Build safe anchor points: centroid plus interior-nudged points on visible silhouette
            cands_a: list[tuple[float, float]] = []
            # Pick visible edge points closest to centroid and along quadrants nudged slightly inward
            pts_sorted = sorted(pts, key=lambda p: math.hypot(p[0] - cx_s, p[1] - cy_s))
            if pts_sorted:
                nearest_p = pts_sorted[0]
                if math.hypot(nearest_p[0] - cx_s, nearest_p[1] - cy_s) <= 0.25 * max(w_s, h_s):
                    cands_a.append((cx_s, cy_s))
                for pt_k in pts_sorted[: min(12, len(pts_sorted))]:
                    # Nudge 15% toward centroid so anchor dot sits strictly on/inside the solid
                    ax_k = pt_k[0] + 0.15 * (cx_s - pt_k[0])
                    ay_k = pt_k[1] + 0.15 * (cy_s - pt_k[1])
                    if all(math.hypot(ax_k - ex, ay_k - ey) > 1.5 for ex, ey in cands_a):
                        cands_a.append((ax_k, ay_k))
            if not cands_a:
                cands_a.append((cx_s, cy_s))
            solid_entries.append((sidx, area_s, sb, cands_a))
    elif solid_count_aag >= 2 and aag is not None:
        # Fallback for >24-solid assemblies (e.g. 50-fin thermal modules): group aag.faces by solid_index
        vnorm = tuple(float(x) for x in _view_basis_6(primary_view, canonical_frame)["normal"])
        faces_by_solid: dict[int, list[Any]] = {}
        for fn in aag.faces.values():
            faces_by_solid.setdefault(int(fn.solid_index), []).append(fn)
        raw_aag_entries: list[tuple[int, float, float, float, float, tuple[float, float, float, float], list[tuple[float, float]]]] = []
        for sidx, flist in faces_by_solid.items():
            pts_2d: list[tuple[float, float]] = []
            front_anchors: list[tuple[float, float, float, float]] = []  # (depth_z, area, px, py)
            for fn in flist:
                b0, b1 = fn.bbox_min, fn.bbox_max
                for cx_b in (b0[0], b1[0]):
                    for cy_b in (b0[1], b1[1]):
                        for cz_b in (b0[2], b1[2]):
                            p2 = _project_point_6((cx_b, cy_b, cz_b), primary_view, canonical_frame)
                            pts_2d.append((float(p2[0]) + ox, float(p2[1]) + oy))
                c2 = _project_point_6(fn.center, primary_view, canonical_frame)
                z_d = _dot(fn.center, vnorm)
                ndot = _dot(fn.outward_normal, vnorm) if fn.outward_normal else 0.0
                if ndot > 0.10 or fn.surface_type in ("CYLINDER", "CONE", "TORUS"):
                    front_anchors.append((z_d, float(fn.area), float(c2[0]) + ox, float(c2[1]) + oy))
            if not pts_2d:
                continue
            xs = [p[0] for p in pts_2d]
            ys = [p[1] for p in pts_2d]
            sb = (min(xs), min(ys), max(xs), max(ys))
            w_s = sb[2] - sb[0]
            h_s = sb[3] - sb[1]
            area_s = w_s * h_s
            if max(w_s, h_s) < 2.0 or area_s < 4.0:
                continue
            front_anchors.sort(key=lambda t: (round(t[0], 1), t[1]), reverse=True)
            cands_a: list[tuple[float, float]] = []
            for _z, _ar, ax_f, ay_f in front_anchors[:10]:
                if all(math.hypot(ax_f - ex, ay_f - ey) > 1.5 for ex, ey in cands_a):
                    cands_a.append((ax_f, ay_f))
            if not cands_a:
                cands_a.append((0.5 * (sb[0] + sb[2]), 0.5 * (sb[1] + sb[3])))
            vol_s = float(getattr(aag, "solid_volumes", {}).get(sidx, 0.0) or 0.0)
            raw_aag_entries.append((sidx, area_s, w_s, h_s, vol_s, sb, cands_a))

        # Collapse identical periodic fin arrays (same w/h/vol within 6%) to 1 representative fin solid
        raw_aag_entries.sort(key=lambda item: item[1], reverse=True)
        seen_periodic_sigs: dict[tuple[int, int, int], int] = {}
        for sidx, area_s, w_s, h_s, vol_s, sb, cands_a in raw_aag_entries:
            sig = (int(round(w_s / 1.5)), int(round(h_s / 1.5)), int(round(vol_s / max(50.0, vol_s * 0.06))))
            is_thin_fin = min(w_s, h_s) <= 2.5 and max(w_s, h_s) >= 12.0
            if is_thin_fin:
                cnt_sig = seen_periodic_sigs.get(sig, 0)
                if cnt_sig >= 1:
                    continue
                seen_periodic_sigs[sig] = cnt_sig + 1
            solid_entries.append((sidx, area_s, sb, cands_a))

    if len(solid_entries) < 2:
        return []

    # Sort descending by projected 2D area and cap cleanly to max_items (16)
    solid_entries.sort(key=lambda item: item[1], reverse=True)
    solid_entries = solid_entries[: max(2, int(max_items))]

    def _resolve_solid_name(sidx: int, item_no: int) -> str:
        if isinstance(solid_names, Mapping):
            for k in (sidx, str(sidx), sidx + 1, str(sidx + 1), sidx - 1, str(sidx - 1)):
                val = solid_names.get(k)
                if val and str(val).strip():
                    return str(val).strip()
        elif isinstance(solid_names, (list, tuple)):
            for idx_k in (sidx, sidx - 1, item_no - 1):
                if 0 <= idx_k < len(solid_names) and str(solid_names[idx_k]).strip():
                    return str(solid_names[idx_k]).strip()
        return f"Part {item_no}"

    pcx_v = 0.5 * (part_bbox[0] + part_bbox[2])
    pcy_v = 0.5 * (part_bbox[1] + part_bbox[3])
    r_bom = 2.4 * inv_s
    dot_r = 0.48 * inv_s
    bom_table: list[dict[str, Any]] = []
    used_anchors: list[tuple[float, float]] = []
    bom_leader_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []

    # Compute current view annotation halo bounds so BOM balloons sit cleanly outside dims/callouts
    hx0, hy0, hx1, hy1 = part_bbox
    for ob in occupied_boxes:
        hx0 = min(hx0, ob[0])
        hy0 = min(hy0, ob[1])
        hx1 = max(hx1, ob[2])
        hy1 = max(hy1, ob[3])

    for sidx, _area_s, sb, cands_a in solid_entries:
        item_no = len(bom_table) + 1
        # Pick anchor strictly inside/on solid, well separated from prior BOM anchors
        anchor_pt = cands_a[0]
        for ca in cands_a:
            if all(math.hypot(ca[0] - ua[0], ca[1] - ua[1]) >= 3.2 * inv_s for ua in used_anchors):
                anchor_pt = ca
                break
        ax, ay = anchor_pt

        # Preferred outward direction from view center through anchor
        dx_out = ax - pcx_v
        dy_out = ay - pcy_v
        if math.hypot(dx_out, dy_out) < 1e-3:
            dx_out, dy_out = 1.0, 1.0
        base_ang_deg = math.degrees(math.atan2(dy_out, dx_out))

        best_cand: tuple[float, float, tuple[float, float, float, float], tuple[float, float]] | None = None
        best_pen = 1e18
        seg_pad = 0.70 * inv_s
        box_pad = 0.85 * inv_s
        ldr_pad = 0.55 * inv_s

        # Search radial directions outward beyond part_bbox & annotation halo
        angle_offsets = (0.0, 18.0, -18.0, 36.0, -36.0, 55.0, -55.0, 75.0, -75.0, 100.0, -100.0, 130.0, -130.0, 160.0, -160.0)
        for ang_off in angle_offsets:
            ang_rad = math.radians(base_ang_deg + ang_off)
            ux, uy = math.cos(ang_rad), math.sin(ang_rad)
            exit_part = _ray_exit_dist_box((ax, ay), ux, uy, part_bbox)
            exit_halo = _ray_exit_dist_box((ax, ay), ux, uy, (hx0, hy0, hx1, hy1))
            base_exit = max(exit_part, 0.0)
            step_dists = [
                base_exit + r_bom + 4.5 * inv_s,
                base_exit + r_bom + 8.5 * inv_s,
                max(exit_halo, base_exit) + r_bom + 3.2 * inv_s,
                max(exit_halo, base_exit) + r_bom + 7.5 * inv_s,
                max(exit_halo, base_exit) + r_bom + 12.5 * inv_s,
            ]
            for dist_m in step_dists:
                bx = ax + ux * dist_m
                by = ay + uy * dist_m
                bbox_b = (bx - r_bom, by - r_bom, bx + r_bom, by + r_bom)
                if not _is_box_clear_of_part(bbox_b, part_bbox, inv_s, pad_mm=2.2):
                    continue
                if any(_boxes_overlap(bbox_b, ob, pad=box_pad) for ob in occupied_boxes):
                    continue
                seg_box_b = (bx - r_bom - seg_pad, by - r_bom - seg_pad, bx + r_bom + seg_pad, by + r_bom + seg_pad)
                if any(_segments_intersect_box(s0, s1, seg_box_b) for s0, s1 in occupied_segs):
                    continue
                # Leader stops strictly at circle rim
                rim_pt = (bx - ux * r_bom, by - uy * r_bom)
                # V5.9.1: Reject candidate BOM leader intersecting ANY existing BOM leader!
                if any(_segments_intersect_seg((ax, ay), rim_pt, ls0, ls1) for ls0, ls1 in bom_leader_segs):
                    continue
                # Leader must NEVER slice through any existing dimension/section/callout/balloon text box!
                ldr_box_hits = sum(
                    1
                    for ob in occupied_boxes
                    if _segments_intersect_box(
                        (ax, ay),
                        rim_pt,
                        (ob[0] - ldr_pad, ob[1] - ldr_pad, ob[2] + ldr_pad, ob[3] + ldr_pad),
                    )
                )
                if ldr_box_hits > 0:
                    continue
                ldr_len_mm = math.hypot(rim_pt[0] - ax, rim_pt[1] - ay) * max(paper_scale, 0.05)
                pen = abs(ang_off) * 1.5 + ldr_len_mm * 2.2
                if pen < best_pen:
                    best_pen = pen
                    best_cand = (bx, by, bbox_b, rim_pt)
            if best_cand is not None and best_pen < 35.0:
                break

        if best_cand is None:
            continue

        bx, by, bbox_b, rim_pt = best_cand
        created: list[Any] = []
        # Small filled anchor dot at (ax, ay) using crisp 4-pt DXF SOLID diamond + enclosing dot circle
        created.append(
            msp.add_solid(
                [(ax - dot_r, ay), (ax, ay + dot_r), (ax + dot_r, ay), (ax, ay - dot_r)],
                dxfattribs={"layer": "BOM_BALLOON"},
            )
        )
        created.append(msp.add_circle((ax, ay), radius=dot_r, dxfattribs={"layer": "BOM_BALLOON"}))
        # Leader line from anchor dot to balloon rim
        created.append(msp.add_line((ax, ay), rim_pt, dxfattribs={"layer": "BOM_BALLOON"}))
        # Circular Item Balloon (r = 2.4 mm * inv_s)
        created.append(msp.add_circle((bx, by), radius=r_bom, dxfattribs={"layer": "BOM_BALLOON"}))
        lbl = str(item_no)
        th_b = (2.10 if len(lbl) <= 1 else 1.75) * inv_s
        tw_b = len(lbl) * th_b * 0.62
        created.append(
            msp.add_text(
                lbl,
                dxfattribs={
                    "insert": (bx - 0.5 * tw_b, by - 0.45 * th_b),
                    "height": th_b,
                    "layer": "BOM_BALLOON",
                },
            )
        )
        ent_list_v.extend(created)
        occupied_boxes.append(bbox_b)
        occupied_segs.append(((ax, ay), rim_pt))
        bom_leader_segs.append(((ax, ay), rim_pt))
        used_anchors.append((ax, ay))
        bom_table.append({
            "item_no": item_no,
            "solid_index": int(sidx),
            "part_name": _resolve_solid_name(int(sidx), item_no),
            "view": primary_view,
        })

    return bom_table


def _build_dimension_hotspots_paper(
    rendered_dim_hotspots_ms: Sequence[dict[str, Any]],
    vp_specs: Sequence[Mapping[str, Any]],
    paper_scale: float,
) -> list[dict[str, Any]]:
    """Convert Model Space dimension text bboxes to exact A3 Paper Space mm coordinates (DXF Y-up)."""
    vp_by_view: dict[str, Mapping[str, Any]] = {}
    for sp in vp_specs:
        vk = str(sp.get("view") or "").strip().lower()
        if vk:
            vp_by_view[vk] = sp

    out: list[dict[str, Any]] = []
    for rec in rendered_dim_hotspots_ms:
        v_key = str(rec.get("view") or "").strip().lower()
        vspec = vp_by_view.get(v_key)
        mbox = rec.get("model_bbox")
        if vspec is None or mbox is None or len(mbox) != 4:
            continue
        mcx, mcy = vspec["model_center"]
        pcx, pcy = vspec["paper_center"]
        vs = float(vspec.get("scale") or paper_scale)
        mx0, my0, mx1, my1 = float(mbox[0]), float(mbox[1]), float(mbox[2]), float(mbox[3])
        px0 = pcx + (mx0 - mcx) * vs
        py0 = pcy + (my0 - mcy) * vs
        px1 = pcx + (mx1 - mcx) * vs
        py1 = pcy + (my1 - mcy) * vs
        if px0 > px1:
            px0, px1 = px1, px0
        if py0 > py1:
            py0, py1 = py1, py0
        # Clamp within A3 physical sheet bounds
        px0 = max(0.0, min(420.0, px0))
        px1 = max(0.0, min(420.0, px1))
        py0 = max(0.0, min(297.0, py0))
        py1 = max(0.0, min(297.0, py1))
        if px1 <= px0 + 0.05 or py1 <= py0 + 0.05:
            continue
        out.append({
            "intent_id": str(rec.get("intent_id") or ""),
            "view": v_key,
            "name": str(rec.get("name") or ""),
            "nominal_value": round(float(rec.get("nominal_value") or 0.0), 3),
            "balloon_symbol": rec.get("balloon_symbol"),
            "paper_bbox_mm": [round(px0, 2), round(py0, 2), round(px1, 2), round(py1, 2)],
        })
    return out


def _build_interactive_2d_edges_paper(
    projected: Mapping[str, Mapping[str, Any]],
    view_order: Sequence[str],
    view_offsets: Mapping[str, tuple[float, float]],
    vp_specs: Sequence[Mapping[str, Any]],
    paper_scale: float,
    *,
    aag: BRepAAG | None = None,
    cylinders: Sequence[LogicalCylinder] | None = None,
    canonical_frame: Mapping[str, Any] | None = None,
    max_edges: int = 600,
) -> list[dict[str, Any]]:
    """Build compact (<= 600) highest-significance interactive visible 2D lines & circles/arcs
    across rendered orthographic views in exact A3 Paper Space mm + 1:1 mm Model Space coordinates."""
    from .v3_renderer import CANONICAL_ORTHO_VIEWS, _is_full_circle_hlr_edge

    vp_by_view: dict[str, Mapping[str, Any]] = {}
    for sp in vp_specs:
        vk = str(sp.get("view") or "").strip().lower()
        if vk:
            vp_by_view[vk] = sp

    ortho_views = [v for v in view_order if v in CANONICAL_ORTHO_VIEWS and v in projected and v in vp_by_view and v in view_offsets]
    if not ortho_views:
        return []

    # Collect per-view candidate lists: (score, view, kind_bucket, payload_without_id)
    per_view_cands: dict[str, list[tuple[float, str, dict[str, Any]]]] = {v: [] for v in ortho_views}

    for v_key in ortho_views:
        vd = projected[v_key]
        vis_edges = vd.get("visible") or ()
        if not vis_edges:
            continue
        ox, oy = view_offsets[v_key]
        vspec = vp_by_view[v_key]
        mcx, mcy = vspec["model_center"]
        pcx, pcy = vspec["paper_center"]
        vs = float(vspec.get("scale") or paper_scale)
        vnorm = tuple(float(x) for x in _view_basis_6(v_key, canonical_frame)["normal"])

        def _m2p(mx: float, my: float) -> tuple[float, float]:
            return (pcx + ((mx + ox) - mcx) * vs, pcy + ((my + oy) - mcy) * vs)

        # Precompute fast 2D cylinder lookup (for circle/arc face_ids)
        cyl_lookup: list[tuple[float, float, float, list[str]]] = []
        if cylinders:
            for c_obj in cylinders:
                if c_obj.radius < 0.45:
                    continue
                if abs(_dot(_unit(c_obj.axis_dir), vnorm)) < 0.90:
                    continue
                c2 = _project_point_6(c_obj.center, v_key, canonical_frame)
                cyl_lookup.append((float(c2[0]), float(c2[1]), float(c_obj.radius), list(c_obj.face_ids)))

        # Precompute fast 2D edge-on planar face lookup (for straight line face_ids)
        plane_lookup: list[tuple[float, float, float, float, float, str]] = []  # (nx, ny, d_n, t_lo, t_hi, face_id)
        if aag is not None:
            for fn in aag.faces.values():
                if fn.surface_type != "PLANE" or fn.outward_normal is None:
                    continue
                if abs(_dot(fn.outward_normal, vnorm)) > 0.14:
                    continue
                # Project normal onto 2D view plane
                p_o = _project_point_6(fn.center, v_key, canonical_frame)
                p_n = _project_point_6(
                    (fn.center[0] + fn.outward_normal[0], fn.center[1] + fn.outward_normal[1], fn.center[2] + fn.outward_normal[2]),
                    v_key,
                    canonical_frame,
                )
                nx, ny = float(p_n[0] - p_o[0]), float(p_n[1] - p_o[1])
                nl = math.hypot(nx, ny)
                if nl < 1e-4:
                    continue
                nx, ny = nx / nl, ny / nl
                tx, ty = -ny, nx
                d_n = float(p_o[0]) * nx + float(p_o[1]) * ny
                b0, b1 = fn.bbox_min, fn.bbox_max
                ts_f: list[float] = []
                for cx_b in (b0[0], b1[0]):
                    for cy_b in (b0[1], b1[1]):
                        for cz_b in (b0[2], b1[2]):
                            q2 = _project_point_6((cx_b, cy_b, cz_b), v_key, canonical_frame)
                            ts_f.append(float(q2[0]) * tx + float(q2[1]) * ty)
                if ts_f:
                    plane_lookup.append((nx, ny, d_n, min(ts_f), max(ts_f), str(fn.face_id)))

        seen_circs: list[tuple[float, float, float]] = []
        seen_arcs: list[tuple[float, float, float, tuple[float, float], tuple[float, float]]] = []
        seen_lines: list[tuple[float, float, float, float]] = []

        for edge in vis_edges:
            et = edge.get("type")
            if et == "circle" and edge.get("center"):
                r = float(edge.get("radius") or 0.0)
                if r < 0.5:
                    continue
                cx, cy = float(edge["center"][0]), float(edge["center"][1])
                p_cx, p_cy = _m2p(cx, cy)
                p_r = r * vs
                if not (0.0 <= p_cx <= 420.0 and 0.0 <= p_cy <= 297.0):
                    continue
                is_full, _span = _is_full_circle_hlr_edge(edge)
                kind_c = "circle" if is_full else "arc"
                arc_pts_paper: list[list[float]] | None = None
                if kind_c == "arc":
                    raw_pts = edge.get("points") or []
                    valid_pts: list[list[float]] = []
                    for pt in raw_pts:
                        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                            try:
                                px_a, py_a = _m2p(float(pt[0]), float(pt[1]))
                            except Exception:
                                continue
                            if (
                                math.isfinite(px_a)
                                and math.isfinite(py_a)
                                and 0.0 <= px_a <= 420.0
                                and 0.0 <= py_a <= 297.0
                            ):
                                valid_pts.append([round(px_a, 2), round(py_a, 2)])
                    if len(valid_pts) < 2:
                        continue
                    if len(valid_pts) > 20:
                        target_n = 16
                        last_i = len(valid_pts) - 1
                        idxs = [int(round(k * last_i / (target_n - 1))) for k in range(target_n)]
                        arc_pts_paper = [valid_pts[i] for i in idxs]
                    else:
                        arc_pts_paper = valid_pts
                    a_p0 = (arc_pts_paper[0][0], arc_pts_paper[0][1])
                    a_p1 = (arc_pts_paper[-1][0], arc_pts_paper[-1][1])
                    dup_arc = False
                    for acx, acy, ar, ep0, ep1 in seen_arcs:
                        if math.hypot(cx - acx, cy - acy) <= 0.18 and abs(r - ar) <= 0.12:
                            if (
                                (math.hypot(a_p0[0] - ep0[0], a_p0[1] - ep0[1]) <= 0.35 and math.hypot(a_p1[0] - ep1[0], a_p1[1] - ep1[1]) <= 0.35)
                                or (math.hypot(a_p0[0] - ep1[0], a_p0[1] - ep1[1]) <= 0.35 and math.hypot(a_p1[0] - ep0[0], a_p1[1] - ep0[1]) <= 0.35)
                            ):
                                dup_arc = True
                                break
                    if dup_arc:
                        continue
                    seen_arcs.append((cx, cy, r, a_p0, a_p1))
                else:
                    if any(math.hypot(cx - scx, cy - scy) <= 0.18 and abs(r - sr) <= 0.12 for scx, scy, sr in seen_circs):
                        continue
                    seen_circs.append((cx, cy, r))

                # Best-effort cylinder face_ids lookup
                fids_c: list[str] = []
                for ccx, ccy, cr, cfids in cyl_lookup:
                    if abs(r - cr) <= max(0.25, 0.045 * r) and math.hypot(cx - ccx, cy - ccy) <= max(0.35, 0.05 * r):
                        for fid_k in cfids:
                            if fid_k not in fids_c:
                                fids_c.append(fid_k)
                        if len(fids_c) >= 4:
                            break
                score_c = (500.0 if is_full else 300.0) + min(r, 80.0) * 6.0 + (40.0 if fids_c else 0.0)
                edge_payload_c: dict[str, Any] = {
                    "view": v_key,
                    "kind": kind_c,
                    "center_paper_mm": [round(p_cx, 2), round(p_cy, 2)],
                    "center_model_mm": [round(cx, 3), round(cy, 3)],
                    "radius_paper_mm": round(p_r, 2),
                    "radius_mm": round(r, 3),
                    "diameter_mm": round(2.0 * r, 3),
                    "face_ids": fids_c[:4],
                }
                if kind_c == "arc" and arc_pts_paper is not None:
                    edge_payload_c["arc_points_paper_mm"] = arc_pts_paper
                per_view_cands[v_key].append((score_c, "c", edge_payload_c))
            elif et == "line" and edge.get("p1") and edge.get("p2"):
                x1, y1 = float(edge["p1"][0]), float(edge["p1"][1])
                x2, y2 = float(edge["p2"][0]), float(edge["p2"][1])
                seg_l = math.hypot(x2 - x1, y2 - y1)
                if seg_l < 1.0:
                    continue
                # Deduplicate overlapping segments
                dup = False
                for lx1, ly1, lx2, ly2 in seen_lines:
                    if (
                        (math.hypot(x1 - lx1, y1 - ly1) <= 0.25 and math.hypot(x2 - lx2, y2 - ly2) <= 0.25)
                        or (math.hypot(x1 - lx2, y1 - ly2) <= 0.25 and math.hypot(x2 - lx1, y2 - ly1) <= 0.25)
                    ):
                        dup = True
                        break
                if dup:
                    continue
                px1, py1 = _m2p(x1, y1)
                px2, py2 = _m2p(x2, y2)
                if not (
                    0.0 <= px1 <= 420.0 and 0.0 <= py1 <= 297.0
                    and 0.0 <= px2 <= 420.0 and 0.0 <= py2 <= 297.0
                ):
                    continue
                if abs(y2 - y1) <= max(0.05, 0.035 * seg_l):
                    orient = "H"
                elif abs(x2 - x1) <= max(0.05, 0.035 * seg_l):
                    orient = "V"
                else:
                    orient = "O"
                # Best-effort planar face_ids match
                ux_l, uy_l = (x2 - x1) / seg_l, (y2 - y1) / seg_l
                fids_l: list[str] = []
                for nx, ny, d_n, t_lo, t_hi, fid_p in plane_lookup:
                    if abs(ux_l * nx + uy_l * ny) > 0.07:
                        continue
                    d1 = x1 * nx + y1 * ny
                    d2 = x2 * nx + y2 * ny
                    if abs(d1 - d_n) > 0.35 or abs(d2 - d_n) > 0.35:
                        continue
                    tx, ty = -ny, nx
                    t1_l = x1 * tx + y1 * ty
                    t2_l = x2 * tx + y2 * ty
                    if max(t1_l, t2_l) >= t_lo - 0.5 and min(t1_l, t2_l) <= t_hi + 0.5:
                        fids_l.append(fid_p)
                        if len(fids_l) >= 3:
                            break
                seen_lines.append((x1, y1, x2, y2))
                score_l = seg_l + (50.0 if orient in ("H", "V") else 0.0) + (30.0 if fids_l else 0.0)
                per_view_cands[v_key].append((
                    score_l,
                    "e",
                    {
                        "view": v_key,
                        "kind": "line",
                        "p1_paper_mm": [round(px1, 2), round(py1, 2)],
                        "p2_paper_mm": [round(px2, 2), round(py2, 2)],
                        "p1_model_mm": [round(x1, 3), round(y1, 3)],
                        "p2_model_mm": [round(x2, 3), round(y2, 3)],
                        "length_mm": round(seg_l, 3),
                        "orientation": orient,
                        "face_ids": fids_l,
                    },
                ))

    # Fair per-view quota allocation + global fill up to max_edges (<= 260)
    cap = max(1, int(max_edges))
    for vk in ortho_views:
        per_view_cands[vk].sort(key=lambda item: item[0], reverse=True)

    selected: list[tuple[str, str, dict[str, Any]]] = []
    base_quota = max(1, cap // len(ortho_views))
    leftovers: list[tuple[float, str, str, dict[str, Any]]] = []
    for vk in ortho_views:
        clist = per_view_cands[vk]
        for _sc, prefix_k, payload in clist[:base_quota]:
            selected.append((vk, prefix_k, payload))
        for sc, prefix_k, payload in clist[base_quota:]:
            leftovers.append((sc, vk, prefix_k, payload))

    rem = cap - len(selected)
    if rem > 0 and leftovers:
        leftovers.sort(key=lambda item: item[0], reverse=True)
        for _sc, vk, prefix_k, payload in leftovers[:rem]:
            selected.append((vk, prefix_k, payload))

    # Assign crisp deterministic edge_ids (`e_{view}_{idx}` / `c_{view}_{idx}`)
    counters: dict[tuple[str, str], int] = {}
    out_edges: list[dict[str, Any]] = []
    for vk, prefix_k, payload in selected[:cap]:
        idx_k = counters.get((vk, prefix_k), 0)
        counters[(vk, prefix_k)] = idx_k + 1
        out_edges.append({"edge_id": f"{prefix_k}_{vk}_{idx_k}", **payload})
    return out_edges


# Bind shared low-level geometry/DXF primitives from v3_renderer after all defs
# (guarantees zero circular-import hazard regardless of which module is imported first).
from .v3_renderer import (  # noqa: E402
    _add_filled_arrowhead,
    _apply_native_tolerance,
    _boxes_overlap,
    _circ_dist_deg,
    _flip_y_anchor,
    _format_adaptive_tol_value,
    _is_box_clear_of_part,
    _min_dist_to_exit_box,
    _parse_tolerance_label,
    _project_point_6,
    _ray_exit_dist_box,
    _ray_exit_dist_circle,
    _recolor_dim_block,
    _rot90_ccw_anchor,
    _safe_render_dim,
    _snap_linear_pair_to_silhouette,
    _view_basis_6,
)
