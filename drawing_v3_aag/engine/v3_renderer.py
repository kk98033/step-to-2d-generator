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
from .frame_alignment_v5 import (
    align_plan_frame_to_v5_ortho,
    compute_orthogonal_frame_v5,
    enforce_keyhole_upright_v5,
)
from .iso_layout_v5 import (
    clean_engineering_text,
    compute_locked_view_title_positions,
    draw_full_notes_v5,
    find_free_iso_bay,
    ground_process_callout_v5,
    has_collinear_track_conflict,
    violates_monotonic_nesting,
    is_non_callout_view_title,
    layout_full_notes_v5,
    layout_viewports_iso_cross_v5,
    plan_and_draw_spec_tables_v5,
    plan_non_collinear_tracks,
    prepare_full_notes_v5,
    record_dim_track,
    resolve_dim_decimal_places,
)
from .primitive_extractors import LogicalCylinder, merge_logical_cylinders
from .quality_audit import (
    APPID,
    STANDARD_SCALES,
    _point_to_segment_dist,
    audit_v3_dxf,
    format_standard_scale,
)
from .special_views_v5 import (
    build_oblique_auxiliary_view,
    detect_cold_start_extra_views,
    detect_oblique_subbodies_for_frame,
    project_isometric_view,
    render_heatpipe_overlays_v5,
    rotate_section_view_90,
)
from .stepped_section_renderer import (
    build_stepped_section_geometry,
    draw_stepped_cutting_plane_indicator,
    normalize_stepped_section_spec,
    should_allow_detail_b,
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
CANONICAL_VIEWS: tuple[str, ...] = ("front", "back", "top", "bottom", "left", "right", "section", "auxiliary", "iso")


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


def apply_continuous_frame_roll(
    frame: Mapping[str, Any],
    roll_deg: float,
) -> dict[str, Any]:
    """Rotate a canonical frame's in-plane ``(ex, ey)`` axes around ``ez`` by arbitrary ``roll_deg``.

    Uses the exact same right-handed sign convention as ``view_alignment.apply_frame_rotation``:
    ``ex' = cos(t)*ex + sin(t)*ey``, ``ey' = -sin(t)*ex + cos(t)*ey``, ``ez' = ez``.
    On ``front`` this rotates projected points by ``-roll_deg``; on ``back`` (mirrored X)
    it rotates projected points by ``+roll_deg``.
    """
    ang = float(roll_deg or 0.0) % 360.0
    if abs(ang) < 1e-6 or abs(ang - 360.0) < 1e-6:
        return dict(frame)
    ex, ey, ez, origin = _frame_axes(frame)
    rad = math.radians(ang)
    c, s = math.cos(rad), math.sin(rad)
    ex_n = (c * ex[0] + s * ey[0], c * ex[1] + s * ey[1], c * ex[2] + s * ey[2])
    ey_n = (-s * ex[0] + c * ey[0], -s * ex[1] + c * ey[1], -s * ex[2] + c * ey[2])
    ex_u = _unit(ex_n)
    ey_u = _unit(ey_n)
    ez_u = _unit(ez)
    out = dict(frame)
    out["ex"] = [round(ex_u[0], 8), round(ex_u[1], 8), round(ex_u[2], 8)]
    out["ey"] = [round(ey_u[0], 8), round(ey_u[1], 8), round(ey_u[2], 8)]
    out["ez"] = [round(ez_u[0], 8), round(ez_u[1], 8), round(ez_u[2], 8)]
    out["origin"] = [round(origin[0], 6), round(origin[1], 6), round(origin[2], 6)]
    return out


def _resolve_active_frame(
    shape: Any,
    aag: BRepAAG,
    analysis: Mapping[str, Any] | None,
    view_alignment_plan: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Resolve ``(base_frame, active_frame, effective_plan)`` without EVER double-applying rotation.

    ``view_alignment.align_3d_to_reference_views()`` (and ``refine_view_alignment_plan()``) returns
    ``canonical_axes`` ALREADY rotated by ``flip_front_back``, ``front_rot_deg``, and ``front_roll_deg``.
    When ``canonical_axes`` is present we use it directly; only when a caller supplies rotation flags
    WITHOUT ``canonical_axes`` do we apply ``apply_frame_rotation()`` / ``apply_continuous_frame_roll()``.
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
    tube_spine_ana = ana.get("tube_spine") if isinstance(ana.get("tube_spine"), Mapping) else None
    if isinstance(canon_axes, Mapping) and all(k in canon_axes for k in ("ex", "ey", "ez")):
        active_frame = dict(base_frame)
        active_frame["ex"] = list(canon_axes["ex"])
        active_frame["ey"] = list(canon_axes["ey"])
        active_frame["ez"] = list(canon_axes["ez"])
        if canon_axes.get("origin") is not None:
            active_frame["origin"] = list(canon_axes["origin"])
        if eff_plan.get("orientation_kind"):
            active_frame["orientation_kind"] = eff_plan["orientation_kind"]
        # V5 Round-2: Strip oblique PCA roll (> 2.0°) from plan frames on non-rotational parts
        # (fixes PLATE 9° & NB_MODULE 7.48° roll) AND enforce FIN_STACK keyhole +Y upright!
        active_frame = align_plan_frame_to_v5_ortho(
            shape,
            aag,
            active_frame,
            classification,
            tube_spine=tube_spine_ana,
            view_alignment_plan=eff_plan,
        )
    else:
        # V5-M5: Apply Dominant-Face & Straight-Leg Orthogonal Alignment universally
        # (preserves rotational parts verbatim; fixes HEATPIPE 45°, NB_MODULE 7.48°, PLATE 9°, FIN 180°!)
        active_frame = compute_orthogonal_frame_v5(
            shape,
            aag,
            classification,
            tube_spine=tube_spine_ana,
            base_frame=base_frame,
            view_alignment_plan=eff_plan,
        )
        if eff_plan and (bool(eff_plan.get("flip_front_back")) or int(eff_plan.get("front_rot_deg") or 0) % 360 != 0):
            active_frame = apply_frame_rotation(
                active_frame,
                flip_front_back=bool(eff_plan.get("flip_front_back")),
                front_rot_deg=int(eff_plan.get("front_rot_deg") or 0),
            )
        roll_f = float(eff_plan.get("front_roll_deg") or 0.0)
        if abs(roll_f % 360.0) > 1e-4 and abs((roll_f % 360.0) - 360.0) > 1e-4:
            active_frame = apply_continuous_frame_roll(active_frame, roll_f)
        active_frame = enforce_keyhole_upright_v5(aag, active_frame, view_alignment_plan=eff_plan)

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
    *,
    tube_spine_bends: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a shallow copy of ``intent`` whose ``anchors_by_view`` are 0.000 mm exact in ``active_frame``.

    - Intents with 3D anchors (``center_3d``/``axis_dir``/``radius`` or ``p1_3d``/``p2_3d``) are
      re-projected directly from 3D via ``project_point_canonical(pt3d, active_frame, view_name)``.
    - ``TUBE_BEND_ANGLE`` intents ALWAYS project their exact 3D leg tangents ``(-t_in, +t_out)``
      at ``vertex_3d`` onto ``active_frame`` so bend rays ride cleanly along the real tube legs!
    - 2D-only intents (e.g. ``LAYER_2B_RADIAL`` or ``PLANAR_DIHEDRAL``) are mapped via the exact
      orthogonal 2D basis transform between matching view planes of ``base_frame`` and ``active_frame``.
    """
    out = dict(intent)
    orig_ancs = dict(intent.get("anchors_by_view") or {})
    mr_role = str(intent.get("measurement_role") or "").upper()
    dt = str(intent.get("dim_type") or "").upper()

    # Resolve exact 3D bend vertex + leg tangents for TUBE_BEND_ANGLE from intent OR tube_spine_bends
    bend_v3: tuple[float, float, float] | None = None
    bend_tin: tuple[float, float, float] | None = None
    bend_tout: tuple[float, float, float] | None = None
    if dt == "ANGULAR" and mr_role == "TUBE_BEND_ANGLE":
        if intent.get("vertex_3d") and intent.get("t_in") and intent.get("t_out"):
            bend_v3 = tuple(float(x) for x in intent["vertex_3d"][:3])
            bend_tin = _unit(tuple(float(x) for x in intent["t_in"][:3]))
            bend_tout = _unit(tuple(float(x) for x in intent["t_out"][:3]))
        elif tube_spine_bends:
            p1_ref = intent.get("p1_3d") or intent.get("vertex_3d")
            nom_b = float(intent.get("nominal_value") or 0.0)
            best_b = None
            best_bd = 1e18
            for b in tube_spine_bends:
                bv = b.get("vertex_3d")
                if not (bv and b.get("t_in") and b.get("t_out")):
                    continue
                d_pos = (
                    math.sqrt(sum((float(bv[k]) - float(p1_ref[k])) ** 2 for k in range(3)))
                    if (p1_ref and len(p1_ref) >= 3)
                    else 0.0
                )
                d_ang = abs(float(b.get("interior_angle_deg") or 0.0) - nom_b)
                sc_b = d_pos + d_ang * 0.5
                if sc_b < best_bd and d_pos <= 5.0 and d_ang <= 5.0:
                    best_bd = sc_b
                    best_b = b
            if best_b is not None:
                bend_v3 = tuple(float(x) for x in best_b["vertex_3d"][:3])
                bend_tin = _unit(tuple(float(x) for x in best_b["t_in"][:3]))
                bend_tout = _unit(tuple(float(x) for x in best_b["t_out"][:3]))

    if (not _frames_differ(base_frame, active_frame)) and bend_v3 is None:
        return out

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
    elif dt in ("RADIUS", "CHAMFER") and (p1_3 is not None or c3 is not None):
        p1_src = p1_3 if p1_3 is not None else c3
        p2_src = p2_3 if p2_3 is not None else (c3 if c3 is not None else p1_src)
        p1_t = (float(p1_src[0]), float(p1_src[1]), float(p1_src[2]))
        p2_t = (float(p2_src[0]), float(p2_src[1]), float(p2_src[2]))
        c3_t = (float(c3[0]), float(c3[1]), float(c3[2])) if (c3 is not None and len(c3) >= 3) else None
        for vn in CANONICAL_ORTHO_VIEWS:
            q1 = project_point_canonical(p1_t, active_frame, vn)
            q2 = project_point_canonical(p2_t, active_frame, vn)
            proj_len = math.hypot(q2[0] - q1[0], q2[1] - q1[1])
            if nom > 1e-6:
                r_anc_d: dict[str, Any] = {
                    "mode": dt,
                    "p1": [q1[0], q1[1]],
                    "p2": [q2[0], q2[1]],
                    "projected_length": proj_len,
                }
                if c3_t is not None:
                    qc = project_point_canonical(c3_t, active_frame, vn)
                    r_anc_d["center"] = [qc[0], qc[1]]
                new_ancs[vn] = r_anc_d
    elif dt == "ANGULAR" and bend_v3 is not None and bend_tin is not None and bend_tout is not None:
        # V5 Round-2: Direct exact 3D-to-2D ray projection for TUBE_BEND_ANGLE (153.1° / 63.1° / 177.1°)
        # Outward leg rays from bend vertex V are (-t_in) along incoming leg and (+t_out) along outgoing leg!
        v3 = bend_v3
        ray1_3d = (-bend_tin[0], -bend_tin[1], -bend_tin[2])
        ray2_3d = (bend_tout[0], bend_tout[1], bend_tout[2])
        for vn in CANONICAL_ORTHO_VIEWS:
            _vd, u_v, v_v = canonical_view_basis(active_frame, vn)
            r1x, r1y = _dot(ray1_3d, u_v), _dot(ray1_3d, v_v)
            r2x, r2y = _dot(ray2_3d, u_v), _dot(ray2_3d, v_v)
            n1, n2 = math.hypot(r1x, r1y), math.hypot(r2x, r2y)
            if n1 < 0.25 or n2 < 0.25:
                continue
            a1_deg = math.degrees(math.atan2(r1y, r1x)) % 360.0
            a2_deg = math.degrees(math.atan2(r2y, r2x)) % 360.0
            sw = (a2_deg - a1_deg) % 360.0
            if sw > 180.0:
                a1_deg, a2_deg = a2_deg, a1_deg
                sw = (a2_deg - a1_deg) % 360.0
            if sw <= 1.0 or (nom > 1.0 and abs(sw - nom) > max(4.0, 0.08 * nom)):
                continue
            v2 = project_point_canonical(v3, active_frame, vn)
            a_end = a1_deg + sw
            new_ancs[vn] = {
                "mode": "ANGULAR_RAYS",
                "center": [round(v2[0], 4), round(v2[1], 4)],
                "angle_start_deg": round(a1_deg, 3),
                "angle_end_deg": round(a_end, 3),
                "radius": 18.0,
                "r_anchor": 0.0,
                "candidate_ray_pairs": [[round(a1_deg, 3), round(a2_deg % 360.0, 3)]],
            }
    elif dt == "LINEAR" and p1_3 is not None and p2_3 is not None:
        p1_t = (float(p1_3[0]), float(p1_3[1]), float(p1_3[2]))
        p2_t = (float(p2_3[0]), float(p2_3[1]), float(p2_3[2]))
        p1_fb = intent.get("p1_face_bbox_3d")
        p2_fb = intent.get("p2_face_bbox_3d")
        is_int_f = intent.get("is_internal_feature")
        anc_scope_i = intent.get("anchor_scope")
        if anc_scope_i is None and is_int_f is not None:
            anc_scope_i = "LOCAL_FEATURE" if bool(is_int_f) else "ENVELOPE"

        def _proj_bbox_2d(bb3: Sequence[float], vname: str) -> list[float]:
            us_b: list[float] = []
            vs_b: list[float] = []
            for bx in (float(bb3[0]), float(bb3[3])):
                for by in (float(bb3[1]), float(bb3[4])):
                    for bz in (float(bb3[2]), float(bb3[5])):
                        bu, bv = project_point_canonical((bx, by, bz), active_frame, vname)
                        us_b.append(bu)
                        vs_b.append(bv)
            return [min(us_b), min(vs_b), max(us_b), max(vs_b)]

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
                lin_a: dict[str, Any] = {
                    "mode": "TRUE_LINEAR",
                    "p1": [q1[0], q1[1]],
                    "p2": [q2[0], q2[1]],
                    "projected_length": proj_len,
                }
                if isinstance(p1_fb, (list, tuple)) and len(p1_fb) == 6:
                    lin_a["p1_span_2d"] = _proj_bbox_2d(p1_fb, vn)
                if isinstance(p2_fb, (list, tuple)) and len(p2_fb) == 6:
                    lin_a["p2_span_2d"] = _proj_bbox_2d(p2_fb, vn)
                if anc_scope_i is not None:
                    lin_a["anchor_scope"] = str(anc_scope_i)
                new_ancs[vn] = lin_a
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
            if isinstance(anc_new.get("candidate_ray_pairs"), (list, tuple)):
                xf_pairs: list[list[float]] = []
                for rp in anc_new["candidate_ray_pairs"]:
                    if isinstance(rp, (list, tuple)) and len(rp) >= 2:
                        pa_n = _xform_ang(float(rp[0]))
                        pb_n = _xform_ang(float(rp[1]))
                        if is_mirrored:
                            pa_n, pb_n = pb_n, pa_n
                        sw_p = (pb_n - pa_n) % 360.0
                        if sw_p > 180.0:
                            pa_n, pb_n = pb_n, pa_n
                            sw_p = (pb_n - pa_n) % 360.0
                        xf_pairs.append([round(pa_n, 4), round((pa_n + sw_p) % 360.0, 4)])
                anc_new["candidate_ray_pairs"] = xf_pairs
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


def _solid_layer_name(solid_idx: int) -> str:
    """Deterministic multi-solid CAD layer assignment (largest outer body = VISIBLE white)."""
    if solid_idx <= 0:
        return "VISIBLE"
    if solid_idx == 1:
        return "VISIBLE_SOLID_1"
    if solid_idx == 2:
        return "VISIBLE_SOLID_2"
    return "VISIBLE_SOLID_3"


def _extract_sorted_solids(shape: Any) -> list[Any]:
    """Extract all B-Rep solids sorted deterministically descending by (volume, bbox_diagonal)."""
    try:
        from OCC.Core.Bnd import Bnd_Box
        from OCC.Core.BRepBndLib import brepbndlib
        from OCC.Core.BRepGProp import brepgprop
        from OCC.Core.GProp import GProp_GProps
        from OCC.Core.TopAbs import TopAbs_SOLID
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopoDS import topods
    except Exception:
        return []

    raw_solids: list[tuple[float, float, int, Any]] = []
    sexp = TopExp_Explorer(shape, TopAbs_SOLID)
    idx_raw = 0
    while sexp.More():
        sol = topods.Solid(sexp.Current())
        sexp.Next()
        vol = 0.0
        diag = 0.0
        try:
            props = GProp_GProps()
            brepgprop.VolumeProperties(sol, props)
            vol = abs(float(props.Mass()))
        except Exception:
            vol = 0.0
        try:
            bb = Bnd_Box()
            brepbndlib.Add(sol, bb)
            x0, y0, z0, x1, y1, z1 = bb.Get()
            diag = math.sqrt((x1 - x0) ** 2 + (y1 - y0) ** 2 + (z1 - z0) ** 2)
        except Exception:
            diag = 0.0
        raw_solids.append((vol, diag, -idx_raw, sol))
        idx_raw += 1
    raw_solids.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [item[3] for item in raw_solids]


def _pt_seg_dist_2d(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _tag_orthographic_edges_by_solid(
    vp: Any,
    solids: Sequence[Any],
    view_name: str,
    vis_edges: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Tag combined-HLR visible edges with their owning solid's layer while keeping 100% exact occlusion."""
    if not vis_edges or not (2 <= len(solids) <= 24):
        return vis_edges

    from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
    from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_FACE
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopoDS import topods

    frame = getattr(vp, "canonical_frame", None) or DEFAULT_CANONICAL_FRAME
    cell_sz = 4.0
    tol_match = 0.18

    # Build fast 2D segment/circle index for each secondary solid (solids[1:9]); unmatched edges default to solid_0 ("VISIBLE").
    sec_indices: list[tuple[int, dict[tuple[int, int], list[tuple[float, float, float, float]]], list[tuple[float, float, float]]]] = []
    for s_idx in range(1, min(len(solids), 10)):
        sol = solids[s_idx]
        n_faces = 0
        fe = TopExp_Explorer(sol, TopAbs_FACE)
        while fe.More():
            n_faces += 1
            fe.Next()
        s_edges: list[dict[str, Any]] = []
        if n_faces <= 250:
            try:
                vc, _hc, ovc, _ohc = vp.project(sol, view_name)
                s_edges = vp.extract_edges(vc) + vp.extract_edges(ovc)
            except Exception:
                s_edges = []
        if not s_edges:
            try:
                ee = TopExp_Explorer(sol, TopAbs_EDGE)
                while ee.More():
                    ed = topods.Edge(ee.Current())
                    ee.Next()
                    try:
                        crv = BRepAdaptor_Curve(ed)
                        t0, t1 = crv.FirstParameter(), crv.LastParameter()
                        if not (math.isfinite(t0) and math.isfinite(t1)):
                            continue
                        pts2 = [
                            _project_point_6(
                                (crv.Value(t0 + (t1 - t0) * k / 6.0).X(),
                                 crv.Value(t0 + (t1 - t0) * k / 6.0).Y(),
                                 crv.Value(t0 + (t1 - t0) * k / 6.0).Z()),
                                view_name,
                                frame,
                            )
                            for k in range(7)
                        ]
                        s_edges.append({"type": "spline", "points": pts2})
                    except Exception:
                        continue
            except Exception:
                pass

        seg_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]] = {}
        circs: list[tuple[float, float, float]] = []

        def _add_seg(ax: float, ay: float, bx: float, by: float) -> None:
            gx0 = int(math.floor((min(ax, bx) - tol_match) / cell_sz))
            gx1 = int(math.floor((max(ax, bx) + tol_match) / cell_sz))
            gy0 = int(math.floor((min(ay, by) - tol_match) / cell_sz))
            gy1 = int(math.floor((max(ay, by) + tol_match) / cell_sz))
            seg = (ax, ay, bx, by)
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    seg_grid.setdefault((gx, gy), []).append(seg)

        for se in s_edges:
            et = se.get("type")
            if et == "line" and se.get("p1") and se.get("p2"):
                _add_seg(float(se["p1"][0]), float(se["p1"][1]), float(se["p2"][0]), float(se["p2"][1]))
            elif et == "circle" and se.get("center"):
                r_s = float(se.get("radius") or 0.0)
                cx_s, cy_s = float(se["center"][0]), float(se["center"][1])
                if r_s > 1e-4:
                    circs.append((cx_s, cy_s, r_s))
                pts_c = se.get("points") or ()
                for k in range(len(pts_c) - 1):
                    _add_seg(float(pts_c[k][0]), float(pts_c[k][1]), float(pts_c[k + 1][0]), float(pts_c[k + 1][1]))
            elif se.get("points"):
                pts_p = se["points"]
                for k in range(len(pts_p) - 1):
                    _add_seg(float(pts_p[k][0]), float(pts_p[k][1]), float(pts_p[k + 1][0]), float(pts_p[k + 1][1]))
        sec_indices.append((s_idx, seg_grid, circs))

    def _pt_near_solid(
        pt: tuple[float, float],
        seg_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]],
        circs: list[tuple[float, float, float]],
    ) -> bool:
        px, py = pt
        gx, gy = int(math.floor(px / cell_sz)), int(math.floor(py / cell_sz))
        for ax, ay, bx, by in seg_grid.get((gx, gy), ()):
            if _pt_seg_dist_2d(px, py, ax, ay, bx, by) <= tol_match:
                return True
        for cx_s, cy_s, r_s in circs:
            if abs(math.hypot(px - cx_s, py - cy_s) - r_s) <= tol_match:
                return True
        return False

    # Match in reverse solid order (innermost secondary solid takes priority on shared seams)
    sec_rev = list(reversed(sec_indices))
    tagged: list[dict[str, Any]] = []
    for e in vis_edges:
        et = e.get("type")
        matched_idx = 0
        if et == "circle" and e.get("center"):
            cx_e, cy_e = float(e["center"][0]), float(e["center"][1])
            r_e = float(e.get("radius") or 0.0)
            for s_idx, _sg, circs in sec_rev:
                if any(math.hypot(cx_e - scx, cy_e - scy) <= tol_match and abs(r_e - sr) <= tol_match for scx, scy, sr in circs):
                    matched_idx = s_idx
                    break
        else:
            sample_pts: list[tuple[float, float]] = []
            if et == "line" and e.get("p1") and e.get("p2"):
                p1, p2 = e["p1"], e["p2"]
                sample_pts = [
                    (float(p1[0]), float(p1[1])),
                    (0.5 * (float(p1[0]) + float(p2[0])), 0.5 * (float(p1[1]) + float(p2[1]))),
                    (float(p2[0]), float(p2[1])),
                ]
            elif e.get("points"):
                pts = e["points"]
                if len(pts) >= 2:
                    sample_pts = [
                        (float(pts[0][0]), float(pts[0][1])),
                        (float(pts[len(pts) // 2][0]), float(pts[len(pts) // 2][1])),
                        (float(pts[-1][0]), float(pts[-1][1])),
                    ]
            if sample_pts:
                for s_idx, sg, circs in sec_rev:
                    if all(_pt_near_solid(sp, sg, circs) for sp in sample_pts):
                        matched_idx = s_idx
                        break
        if matched_idx > 0:
            e_copy = dict(e)
            e_copy["layer"] = _solid_layer_name(matched_idx)
            tagged.append(e_copy)
        else:
            tagged.append(e)
    return tagged


class V3ViewProjector(ViewProjector):
    """6-face ISO/CNS third-angle canonical HLR projector driven by ``view_alignment.canonical_view_basis``."""

    def __init__(self, canonical_frame: Mapping[str, Any] | None = None):
        self.canonical_frame: dict[str, Any] = (
            dict(canonical_frame) if isinstance(canonical_frame, Mapping) else dict(DEFAULT_CANONICAL_FRAME)
        )

    def project(self, shape: Any, view_name: str, *, include_smooth_tangents: bool = False):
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
        if include_smooth_tangents:
            try:
                rg1_v = hs.Rg1LineVCompound()
            except Exception:
                rg1_v = None
            return vis, hid, outline_v, outline_h, rg1_v
        return vis, hid, outline_v, outline_h

    @staticmethod
    def _filter_smooth_tangent_edges(
        rg1_edges: Sequence[dict[str, Any]],
        vis_edges: Sequence[dict[str, Any]],
        *,
        min_len_mm: float = 0.85,
    ) -> list[dict[str, Any]]:
        """Keep meaningful G1 smooth tangent contours (stamped domes, bend lines, tube flatten
        transitions) while discarding tiny micro-fillet speckles and duplicates of sharp edges."""
        kept: list[dict[str, Any]] = []
        vis_line_mids: list[tuple[float, float]] = []
        for ve in vis_edges:
            if ve.get("type") == "line" and ve.get("p1") and ve.get("p2"):
                p1, p2 = ve["p1"], ve["p2"]
                vis_line_mids.append((0.5 * (float(p1[0]) + float(p2[0])), 0.5 * (float(p1[1]) + float(p2[1]))))
        for e in rg1_edges:
            et = e.get("type")
            if et == "line" and e.get("p1") and e.get("p2"):
                p1, p2 = e["p1"], e["p2"]
                elen = math.hypot(float(p2[0]) - float(p1[0]), float(p2[1]) - float(p1[1]))
                if elen < min_len_mm:
                    continue
                mx, my = 0.5 * (float(p1[0]) + float(p2[0])), 0.5 * (float(p1[1]) + float(p2[1]))
                if any(math.hypot(mx - vx, my - vy) <= 0.12 for vx, vy in vis_line_mids):
                    continue
                kept.append(e)
            elif et in ("circle", "arc"):
                rad = float(e.get("radius") or 0.0)
                if rad < 0.35:
                    continue
                pts = e.get("points") or ()
                if bool(e.get("is_arc")) and len(pts) >= 2:
                    alen = sum(
                        math.hypot(float(pts[k + 1][0]) - float(pts[k][0]), float(pts[k + 1][1]) - float(pts[k][1]))
                        for k in range(len(pts) - 1)
                    )
                    if alen < min_len_mm:
                        continue
                kept.append(e)
            elif e.get("points") and len(e["points"]) >= 2:
                pts = e["points"]
                plen = sum(
                    math.hypot(float(pts[k + 1][0]) - float(pts[k][0]), float(pts[k + 1][1]) - float(pts[k][1]))
                    for k in range(len(pts) - 1)
                )
                if plen < min_len_mm:
                    continue
                kept.append(e)
        return kept

    def project_all_views(
        self,
        shape: Any,
        view_names: Sequence[str] | None = None,
        *,
        include_smooth_tangents: bool = False,
    ) -> dict[str, dict[str, Any]]:
        names = list(view_names) if view_names else ["front", "top", "right"]
        solids = _extract_sorted_solids(shape)
        results: dict[str, dict[str, Any]] = {}
        for vn in names:
            try:
                if include_smooth_tangents:
                    vis_c, hid_c, ov_c, oh_c, rg1_c = self.project(shape, vn, include_smooth_tangents=True)
                else:
                    vis_c, hid_c, ov_c, oh_c = self.project(shape, vn)
                    rg1_c = None
                vis_edges = self.extract_edges(vis_c) + self.extract_edges(ov_c)
                if rg1_c is not None:
                    rg1_edges = self.extract_edges(rg1_c)
                    if rg1_edges:
                        vis_edges = vis_edges + self._filter_smooth_tangent_edges(rg1_edges, vis_edges)
                hid_edges = self.extract_edges(hid_c) + self.extract_edges(oh_c)
                if 2 <= len(solids) <= 24 and vis_edges:
                    vis_edges = _tag_orthographic_edges_by_solid(self, solids, vn, vis_edges)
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
    "VISIBLE": "#ffffff",
    "VISIBLE_SOLID_1": "#ffffff",
    "VISIBLE_SOLID_2": "#f1f5f9",
    "VISIBLE_SOLID_3": "#e2e8f0",
    "HIDDEN": "#64748b",
    "CENTER": "#ef4444",
    "CENTER_PITCH": "#3b82f6",
    "CUTLINE": "#e879f9",
    "SECTION_HATCH": "#e879f9",
    "DIM": "#00f040",
    "BORDER": "#38bdf8",
    "TITLE": "#38bdf8",
    "NOTES": "#facc15",
    "CPK_SYMBOL": "#facc15",
    "CALLOUT": "#00f040",
    "THERMAL_HEAT": "#ff3b30",
    "THERMAL_COOL": "#38bdf8",
    "0": "#e2e8f0",
}

_LIGHT_THEME_PALETTE: dict[str, str] = {
    "VISIBLE": "#111827",
    "VISIBLE_SOLID_1": "#111827",
    "VISIBLE_SOLID_2": "#1f2937",
    "VISIBLE_SOLID_3": "#334155",
    "HIDDEN": "#64748b",
    "CENTER": "#dc2626",
    "CENTER_PITCH": "#1d4ed8",
    "CUTLINE": "#9333ea",
    "SECTION_HATCH": "#64748b",
    "DIM": "#047857",
    "BORDER": "#0f172a",
    "TITLE": "#1e293b",
    "NOTES": "#1e293b",
    "CPK_SYMBOL": "#b45309",
    "CALLOUT": "#047857",
    "THERMAL_HEAT": "#dc2626",
    "THERMAL_COOL": "#0284c7",
    "0": "#111827",
}


class _ThemedRenderContext(RenderContext):
    """Per-layer true-color RenderContext for authentic CAD dark & crisp light exports without mutating DXF."""

    def __init__(self, doc: ezdxf.document.Drawing, palette: dict[str, str], *, paper_scale: float = 1.0):
        super().__init__(doc)
        self._palette = palette
        self._paper_scale = max(float(paper_scale or 1.0), 0.05)

    def resolve_linetype_scale(self, entity: Any) -> float:
        base = super().resolve_linetype_scale(entity)
        # Compensate ezdxf PaperSpace VIEWPORT rendering dividing ModelSpace linetype patterns by paper_scale
        # on top of our 1/paper_scale DXF linetype definitions, keeping dashes 100% uniform in paper mm across all scales!
        if abs(self._paper_scale - 1.0) > 1e-4 and int(entity.dxf.get("paperspace", 0) or 0) == 0:
            return base * (self._paper_scale * self._paper_scale)
        return base

    def resolve_all(self, entity: Any, *, state: Any = None):
        props = super().resolve_all(entity)
        ent_lyr = str(getattr(getattr(entity, "dxf", None), "layer", "") or "").upper()
        lyr = str(getattr(props, "layer", "") or "").upper()
        if ent_lyr in self._palette and ent_lyr != "0":
            props.color = self._palette[ent_lyr]
        elif lyr in self._palette:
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
    dpi: int = 300,
    png_scale: float | None = None,
    paper_scale: float = 1.0,
) -> bool:
    """Render PaperSpace sheet with authentic CAD dark or light palette to SVG -> vector PDF -> crisp PNG."""
    is_dark = str(theme or "dark").strip().lower() != "light"
    bg_hex = "#0b0f14" if is_dark else "#ffffff"
    palette = _DARK_THEME_PALETTE if is_dark else _LIGHT_THEME_PALETTE

    ctx = _ThemedRenderContext(doc, palette, paper_scale=paper_scale)
    cfg = ez_draw_config.Configuration(
        background_policy=ez_draw_config.BackgroundPolicy.CUSTOM,
        custom_bg_color=bg_hex,
        lineweight_scaling=1.0,
        min_lineweight=0.05,
    )
    try:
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
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            from ezdxf.addons.drawing.matplotlib import MatplotlibBackend

            fig = plt.figure(figsize=(16.54, 11.69), facecolor=bg_hex)
            ax = fig.add_axes([0, 0, 1, 1], facecolor=bg_hex)
            Frontend(_ThemedRenderContext(doc, palette, paper_scale=paper_scale), MatplotlibBackend(ax), config=cfg).draw_layout(sheet, finalize=True)
            ax.autoscale()
            ax.set_aspect("equal", adjustable="box")
            ax.axis("off")
            fig.savefig(str(pdf_path), facecolor=bg_hex)
            plt.close(fig)
            pdf_ok = pdf_path.is_file()
        except Exception:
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
                scale_factor = max(1.0, float(png_scale)) if png_scale is not None else max(2.5, dpi / 72.0)
                pil_image = page.render(scale=scale_factor).to_pil()
                pil_image.save(str(png_path), format="PNG")
                png_ok = png_path.is_file()
            pdf.close()
        except Exception:
            png_ok = False

    if not png_ok:
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            from ezdxf.addons.drawing.matplotlib import MatplotlibBackend

            fig = plt.figure(figsize=(16.54, 11.69), facecolor=bg_hex)
            ax = fig.add_axes([0, 0, 1, 1], facecolor=bg_hex)
            Frontend(_ThemedRenderContext(doc, palette, paper_scale=paper_scale), MatplotlibBackend(ax), config=cfg).draw_layout(sheet, finalize=True)
            ax.autoscale()
            ax.set_aspect("equal", adjustable="box")
            ax.axis("off")
            fig.savefig(str(png_path), dpi=dpi, facecolor=bg_hex)
            plt.close(fig)
            png_ok = png_path.is_file()
        except Exception:
            export_png(doc, sheet, str(png_path), dpi=dpi, dark_bg=is_dark)
            png_ok = png_path.is_file()
    return png_ok


TOL_PATTERN = re.compile(
    r"^(?P<prefix>%%[cC]|[Øø⌀]|R|C|\d+x%%[cC]|PCD\s+%%[cC])?"
    r"(?P<value>[-+]?\d+(?:\.\d+)?)"
    r"(?:\s*\((?P<upper>[+-]\d+(?:\.\d+)?)/(?P<lower>[+-]\d+(?:\.\d+)?)\))?$"
)


def _setup_v3_document(paper_scale: float, *, fine_lineweight: bool = False) -> ezdxf.document.Drawing:
    """Create R2010 mm DXF document with standard industrial layers & linetypes."""
    doc = ezdxf.new("R2010", setup=True)
    doc.units = ezdxf.units.MM
    if APPID not in doc.appids:
        doc.appids.add(APPID)

    # Scale linetype dash patterns inversely with paper_scale so dashes look uniform on A3 paper
    lt_scale = 1.0 / max(paper_scale, 0.05)
    for name, desc, pattern in (
        ("V3_DASHED", "Hidden dashed line", [4.6 * lt_scale, 2.6 * lt_scale, -2.0 * lt_scale]),
        ("V3_CENTER", "Center dash-dot line", [11.0 * lt_scale, 6.5 * lt_scale, -1.5 * lt_scale, 1.5 * lt_scale, -1.5 * lt_scale]),
        ("V3_CENTER_PITCH", "Pitch circle center dash-dot line", [7.6 * lt_scale, 4.4 * lt_scale, -1.1 * lt_scale, 1.0 * lt_scale, -1.1 * lt_scale]),
    ):
        if name not in doc.linetypes:
            doc.linetypes.add(name, pattern=pattern, description=desc)

    pitch_ltype = "V3_CENTER_PITCH" if "V3_CENTER_PITCH" in doc.linetypes else "V3_CENTER"
    # V5.4 ISO 128-20 Lineweight Hierarchy: VISIBLE outline MUST stay >=2.2x thicker than DIM/CALLOUT/CENTER!
    vis_lw = 20 if fine_lineweight else 30
    dim_lw = 9 if fine_lineweight else 13
    hair_lw = 5 if fine_lineweight else 9
    cut_lw = 25 if fine_lineweight else 30
    thm_lw = 13 if fine_lineweight else 18
    # Industrial CAD layers (ACI colors for AutoCAD + themed true-color overrides for PNG/PDF exports)
    layer_specs = [
        ("VISIBLE", 7, "CONTINUOUS", vis_lw),
        ("VISIBLE_SOLID_1", 7, "CONTINUOUS", vis_lw),
        ("VISIBLE_SOLID_2", 7, "CONTINUOUS", vis_lw),
        ("VISIBLE_SOLID_3", 7, "CONTINUOUS", vis_lw),
        ("HIDDEN", 8, "V3_DASHED", hair_lw),
        ("CENTER", 1, "V3_CENTER", hair_lw),
        ("CENTER_PITCH", 5, pitch_ltype, hair_lw),
        ("CUTLINE", 6, "V3_CENTER", cut_lw),
        ("DIM", 3, "CONTINUOUS", dim_lw),
        ("SECTION_HATCH", 6, "CONTINUOUS", dim_lw),
        ("BORDER", 4, "CONTINUOUS", 30),
        ("TITLE", 4, "CONTINUOUS", 15),
        ("NOTES", 2, "CONTINUOUS", 15),
        ("CPK_SYMBOL", 2, "CONTINUOUS", dim_lw),
        ("CALLOUT", 3, "CONTINUOUS", dim_lw),
        ("THERMAL_HEAT", 1, "V3_DASHED", thm_lw),
        ("THERMAL_COOL", 5, "V3_DASHED", thm_lw),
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

    # Preserve per-solid layer assignment (VISIBLE / VISIBLE_SOLID_1 / VISIBLE_SOLID_2 / ...) cleanly
    # without ever chaining edges belonging to different solids into a single polyline.
    distinct_layers = {str(e.get("layer") or "") for e in edges}
    if len(distinct_layers) > 1:
        by_lyr: dict[str, list[dict[str, Any]]] = {}
        for e in edges:
            by_lyr.setdefault(str(e.get("layer") or ""), []).append(e)
        merged_cleaned: list[dict[str, Any]] = []
        for lyr_k, sub_edges in by_lyr.items():
            sub_clean = _clean_hlr_edges(
                sub_edges,
                part_max_dim=part_max_dim,
                chain_tol=chain_tol,
                dedupe_tol=dedupe_tol,
            )
            if lyr_k:
                for ce in sub_clean:
                    ce["layer"] = lyr_k
            merged_cleaned.extend(sub_clean)
        return merged_cleaned
    only_layer = next(iter(distinct_layers), "")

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
            item_e: dict[str, Any] = {"type": "line", "p1": pts[0], "p2": pts[1]}
        else:
            item_e = {"type": "spline", "points": pts}
        if only_layer:
            item_e["layer"] = only_layer
        cleaned.append(item_e)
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
    """Draw cleaned projected HLR edges in 1:1 mm preserving native CIRCLE, ARC & multi-solid layers."""
    cleaned_edges = _clean_hlr_edges(edges, part_max_dim=part_max_dim)
    allow_per_edge_layer = str(layer or "").upper() == "VISIBLE"
    circle_arcs = 0
    total = 0
    for edge in cleaned_edges:
        ent_layer = str(edge.get("layer") or layer) if allow_per_edge_layer else layer
        etype = edge.get("type")
        if etype == "line":
            p1, p2 = edge["p1"], edge["p2"]
            if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-4:
                msp.add_line((p1[0] + ox, p1[1] + oy), (p2[0] + ox, p2[1] + oy), dxfattribs={"layer": ent_layer})
                total += 1
        elif etype == "circle":
            r = float(edge.get("radius") or 0.0)
            cx, cy = edge["center"]
            pts = edge.get("points") or []
            truly_full_circle, pts_span = _is_full_circle_hlr_edge(edge)
            if truly_full_circle:
                msp.add_circle((cx + ox, cy + oy), r, dxfattribs={"layer": ent_layer})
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
                            dxfattribs={"layer": ent_layer},
                        )
                        circle_arcs += 1
                        total += 1
                        continue
                except Exception:
                    pass
                msp.add_lwpolyline([(p[0] + ox, p[1] + oy) for p in pts], dxfattribs={"layer": ent_layer})
                total += 1
            elif len(pts) >= 2:
                msp.add_lwpolyline([(p[0] + ox, p[1] + oy) for p in pts], dxfattribs={"layer": ent_layer})
                total += 1
        elif etype == "spline":
            pts = edge.get("points") or []
            if len(pts) >= 2:
                msp.add_lwpolyline([(p[0] + ox, p[1] + oy) for p in pts], dxfattribs={"layer": ent_layer})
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
    *,
    anchor_meta: Mapping[str, Any] | None = None,
    section_core_geom: dict[str, Any] | None = None,
    ox: float = 0.0,
    oy: float = 0.0,
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Snap linear dimension endpoints orthogonally onto visible geometry facing ``side``
    WITHOUT altering the measured span along ``(p2 - p1)``.

    When ``anchor_meta["anchor_scope"] == "LOCAL_FEATURE"``, snaps strictly inside the
    3D feature face's projected lateral band (``p1_span_2d`` / ``p2_span_2d``) and/or
    ``section_core_geom`` so internal hub/step extension lines NEVER leap across empty
    space onto outer blade tips!
    """
    if not silhouette_geom and not section_core_geom:
        return p1, p2

    def _unpack_geom(g: Any) -> tuple[Any, Any, Any]:
        if not g:
            return (), (), ()
        if isinstance(g, dict):
            return (g.get("points") or ()), (g.get("segments") or ()), (g.get("circles") or ())
        return g, (), ()

    full_pts, full_segs, full_circles = _unpack_geom(silhouette_geom)
    core_pts, core_segs, core_circles = _unpack_geom(section_core_geom)
    has_core = bool(core_pts or core_segs or core_circles)
    if not (full_pts or full_segs or full_circles or has_core):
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
    pb_corners = [
        (part_bbox[0], part_bbox[1]),
        (part_bbox[2], part_bbox[1]),
        (part_bbox[2], part_bbox[3]),
        (part_bbox[0], part_bbox[3]),
    ]
    part_lat_span = max(
        max(c[0] * nx + c[1] * ny for c in pb_corners) - min(c[0] * nx + c[1] * ny for c in pb_corners),
        1.0,
    )

    anchor_scope = str((anchor_meta or {}).get("anchor_scope") or "ENVELOPE").upper()
    mr_snap = str((anchor_meta or {}).get("measurement_role") or "").upper()
    iid_snap = str((anchor_meta or {}).get("intent_id") or "").lower()
    is_envelope_role = (
        mr_snap.startswith("OVERALL_")
        or mr_snap.startswith("ENVELOPE_")
        or mr_snap in ("SHAFT_OVERALL_LENGTH", "REVOLVED_ENVELOPE_OD")
        or iid_snap.startswith("overall_")
    )
    raw_p1_span = (anchor_meta or {}).get("p1_span_2d")
    raw_p2_span = (anchor_meta or {}).get("p2_span_2d")

    # V5.2 Group-1 Universal Near-Side Uniform Wall-Thickness Flange Anchoring:
    # For a thin uniform sheet-metal wall thickness (0.25..3.2 mm) drawn on an explicit side
    # (TOP/BOTTOM/LEFT/RIGHT) of a tall bent bracket/channel, if the matched 3D wall pair sits
    # on the FAR leg (>30% away from the requested side edge), relocate BOTH anchors onto the
    # matching-thickness parallel silhouette flange directly facing `side`!
    if (
        0.25 <= span <= 3.2
        and not is_envelope_role
        and mr_snap in ("PLANAR_WALL_THICKNESS", "PLATE_THICKNESS", "WALL_THICKNESS", "DATUM_Z_STEP", "STEP_HEIGHT")
        and part_lat_span >= 4.0 * span
        and full_segs
    ):
        pb_n_max_w = max(c[0] * nx + c[1] * ny for c in pb_corners)
        cur_n_max_w = max(p1[0] * nx + p1[1] * ny, p2[0] * nx + p2[1] * ny)
        if (pb_n_max_w - cur_n_max_w) > 0.30 * part_lat_span:
            near_band_lo = pb_n_max_w - 0.28 * part_lat_span
            wall_segs: list[tuple[float, float, float]] = []  # (u_coord, n_lo, n_hi)
            for sa_w, sb_w in full_segs:
                sdx, sdy = sb_w[0] - sa_w[0], sb_w[1] - sa_w[1]
                slen = math.hypot(sdx, sdy)
                if slen < max(1.2, span * 0.8):
                    continue
                if abs((sdx * nx + sdy * ny) / slen) < 0.94:
                    continue
                na_w = sa_w[0] * nx + sa_w[1] * ny
                nb_w = sb_w[0] * nx + sb_w[1] * ny
                n_lo_w, n_hi_w = (na_w, nb_w) if na_w <= nb_w else (nb_w, na_w)
                if n_hi_w < near_band_lo:
                    continue
                u_w = 0.5 * ((sa_w[0] + sb_w[0]) * ux + (sa_w[1] + sb_w[1]) * uy)
                wall_segs.append((u_w, n_lo_w, n_hi_w))
            best_flange: tuple[float, float, float, float] | None = None  # (n_top, ov_len, u_mid, err)
            tol_du = max(0.10, span * 0.06)
            for ia_w in range(len(wall_segs)):
                ua_w, n0a, n1a = wall_segs[ia_w]
                for ib_w in range(ia_w + 1, len(wall_segs)):
                    ub_w, n0b, n1b = wall_segs[ib_w]
                    du_w = abs(ub_w - ua_w)
                    err_w = abs(du_w - span)
                    if err_w > tol_du:
                        continue
                    ov_w = min(n1a, n1b) - max(n0a, n0b)
                    if ov_w < max(1.0, span * 0.6):
                        continue
                    n_top_w = min(n1a, n1b)
                    if n_top_w < near_band_lo:
                        continue
                    cand_f = (n_top_w, ov_w, 0.5 * (ua_w + ub_w), -err_w)
                    if best_flange is None or cand_f > best_flange:
                        best_flange = cand_f
            if best_flange is not None:
                n_tgt_w, _, u_mid_w, _ = best_flange
                u1_new = u_mid_w - 0.5 * span
                u2_new = u_mid_w + 0.5 * span
                return (
                    (u1_new * ux + n_tgt_w * nx, u1_new * uy + n_tgt_w * ny),
                    (u2_new * ux + n_tgt_w * nx, u2_new * uy + n_tgt_w * ny),
                )

    # V5.3 Universal Section-Core Internal Wall Preservation:
    # For local non-envelope stepped-pocket dims inside a cross-section (span <= 8.0 mm),
    # if BOTH raw anchors already lie on real visible section walls (<= 0.8 mm), DO NOT slide
    # them outward onto the outer top/bottom silhouette rim — keep them grounded on the internal step!
    if has_core and (not is_envelope_role) and span <= 8.0 and core_segs:
        def _pt_near_core_wall(q: tuple[float, float]) -> bool:
            qx, qy = q
            for sa_c, sb_c in core_segs:
                sdx, sdy = sb_c[0] - sa_c[0], sb_c[1] - sa_c[1]
                l2 = sdx * sdx + sdy * sdy
                if l2 < 1e-10:
                    d_c = math.hypot(qx - sa_c[0], qy - sa_c[1])
                else:
                    t_c = max(0.0, min(1.0, ((qx - sa_c[0]) * sdx + (qy - sa_c[1]) * sdy) / l2))
                    d_c = math.hypot(qx - (sa_c[0] + t_c * sdx), qy - (sa_c[1] + t_c * sdy))
                if d_c <= 0.80:
                    return True
            return False

        if (
            (part_bbox[0] - 0.15 <= p1[0] <= part_bbox[2] + 0.15)
            and (part_bbox[1] - 0.15 <= p1[1] <= part_bbox[3] + 0.15)
            and (part_bbox[0] - 0.15 <= p2[0] <= part_bbox[2] + 0.15)
            and (part_bbox[1] - 0.15 <= p2[1] <= part_bbox[3] + 0.15)
            and _pt_near_core_wall(p1)
            and _pt_near_core_wall(p2)
        ):
            return p1, p2

    def _search_best_dn(
        pt: tuple[float, float],
        pts_g: Any,
        segs_g: Any,
        circs_g: Any,
        dn_lo: float | None = None,
        dn_hi: float | None = None,
    ) -> float | None:
        best_n_proj: float | None = None

        def _consider(dn: float) -> None:
            nonlocal best_n_proj
            if dn_lo is not None and dn < dn_lo:
                return
            if dn_hi is not None and dn > dn_hi:
                return
            if best_n_proj is None or dn > best_n_proj:
                best_n_proj = dn

        # 1. Exact analytical intersection with every continuous visible segment
        for pa, pb in segs_g:
            ua = (pa[0] - pt[0]) * ux + (pa[1] - pt[1]) * uy
            ub = (pb[0] - pt[0]) * ux + (pb[1] - pt[1]) * uy
            if min(ua, ub) - u_tol <= 0.0 <= max(ua, ub) + u_tol:
                if abs(ub - ua) < 1e-7:
                    na = (pa[0] - pt[0]) * nx + (pa[1] - pt[1]) * ny
                    nb = (pb[0] - pt[0]) * nx + (pb[1] - pt[1]) * ny
                    _consider(na)
                    _consider(nb)
                else:
                    t = max(0.0, min(1.0, -ua / (ub - ua)))
                    qx = pa[0] + t * (pb[0] - pa[0])
                    qy = pa[1] + t * (pb[1] - pa[1])
                    _consider((qx - pt[0]) * nx + (qy - pt[1]) * ny)
        # 2. Exact analytical intersection with every visible circle
        for cx, cy, r in circs_g:
            du = (cx - pt[0]) * ux + (cy - pt[1]) * uy
            if abs(du) <= r + u_tol:
                nc = (cx - pt[0]) * nx + (cy - pt[1]) * ny
                chord_half = math.sqrt(max(0.0, r * r - min(abs(du), r) ** 2))
                _consider(nc + chord_half)
                _consider(nc - chord_half)
        # 3. Fallback discrete silhouette points
        for sx, sy in pts_g:
            du = (sx - pt[0]) * ux + (sy - pt[1]) * uy
            if abs(du) > u_tol:
                continue
            _consider((sx - pt[0]) * nx + (sy - pt[1]) * ny)
        return best_n_proj

    def _snap_one(pt: tuple[float, float], raw_span: Any) -> tuple[float, float]:
        # C4-1 Universal Feature-Grounded Extension Lines:
        # 1. If pt sits dead-center on a real visible circle/mounting hole (non-envelope dim),
        #    KEEP the extension line grounded directly into the hole center (never leap to far outer silhouette!).
        if not is_envelope_role:
            for cx_c, cy_c, _r_c in full_circles:
                if math.hypot(pt[0] - cx_c, pt[1] - cy_c) <= 1.25:
                    if _r_c >= 3.5:
                        return (cx_c + nx * (_r_c + 0.8), cy_c + ny * (_r_c + 0.8))
                    return (cx_c, cy_c)
            # 2. Universal Local-Step & Section-Core Grounding:
            #    (a) On SECTION views (`has_core`) for small non-envelope internal rib/step dims (<= 8.0mm),
            #        ground strictly onto cut section walls (`section_core_geom`) near the true 3D feature face
            #        (NEVER let extension lines leap 20-60mm out to the uncut exterior silhouette!).
            if has_core and span <= 8.0 and part_lat_span > 12.0:
                # Keep extension line strictly anchored on the true 3D internal cut wall inside the section
                # (micro-snap <= 1.0mm first; if cantilevered ear floor sits up to 4.5mm away, snap to real cut wall!)
                dn_c = _search_best_dn(pt, core_pts, core_segs, core_circles, dn_lo=-1.0, dn_hi=1.0)
                if dn_c is None:
                    dn_c = _search_best_dn(pt, core_pts, core_segs, core_circles, dn_lo=-4.5, dn_hi=4.5)
                if dn_c is None:
                    dn_c = _search_best_dn(pt, core_pts, core_segs, core_circles)
                if dn_c is not None:
                    return (pt[0] + nx * dn_c, pt[1] + ny * dn_c)
                return pt
            #    (b) On wide views (`part_lat_span > 20mm`) for small local snap-tabs / flange heights (<= 3.5mm),
            #        keep anchored directly on the true 3D local feature (micro-snap <= 1.2mm only) so a wide
            #        datum plane NEVER yanks a tiny tab/step (e.g. 5-1.60 or 0.40) across the part to the far rim!
            if span <= 3.5 and part_lat_span > 20.0:
                dn_t = _search_best_dn(pt, full_pts, full_segs, full_circles, dn_lo=-1.2, dn_hi=1.2)
                if dn_t is not None:
                    return (pt[0] + nx * dn_t, pt[1] + ny * dn_t)
                return pt
            #    (c) If a non-envelope feature endpoint already sits strictly inside part_bbox (> 1.5mm inset
            #        from the `side` boundary along (nx, ny)), NEVER yank it 20-90mm outward onto a far wall!
            pb_n_max = max((c[0] - pt[0]) * nx + (c[1] - pt[1]) * ny for c in pb_corners)
            if anchor_scope != "LOCAL_FEATURE" and pb_n_max > 1.5 and part_lat_span > 8.0:
                local_cap = min(max(3.5, 0.22 * part_lat_span), 16.0)
                dn_near = _search_best_dn(pt, full_pts, full_segs, full_circles, dn_lo=-2.0, dn_hi=local_cap)
                if dn_near is not None:
                    return (pt[0] + nx * dn_near, pt[1] + ny * dn_near)
                _near_any_vis = any(
                    _pt_seg_dist_2d(pt[0], pt[1], sa[0], sa[1], sb[0], sb[1]) <= 1.25
                    for sa, sb in full_segs
                ) or any(
                    abs(math.hypot(pt[0] - cx_f, pt[1] - cy_f) - r_f) <= 1.25
                    or math.hypot(pt[0] - cx_f, pt[1] - cy_f) <= 1.25
                    for cx_f, cy_f, r_f in full_circles
                )
                if _near_any_vis:
                    return pt
        if anchor_scope == "LOCAL_FEATURE":
            span_ok = isinstance(raw_span, (list, tuple)) and len(raw_span) == 4
            if span_ok:
                su0 = float(raw_span[0]) + ox
                sv0 = float(raw_span[1]) + oy
                su1 = float(raw_span[2]) + ox
                sv1 = float(raw_span[3]) + oy
                scorners = [(su0, sv0), (su1, sv0), (su1, sv1), (su0, sv1)]
                n_vals = [(c[0] - pt[0]) * nx + (c[1] - pt[1]) * ny for c in scorners]
                feat_min_n = min(n_vals)
                feat_max_n = max(n_vals)
                feat_lat_span = max(feat_max_n - feat_min_n, 0.5)
                cap_margin = max(2.5, 0.15 * feat_lat_span)
                lo_n = feat_min_n - cap_margin
                hi_n = feat_max_n + cap_margin
                if has_core:
                    dn_core = _search_best_dn(pt, core_pts, core_segs, core_circles, dn_lo=lo_n, dn_hi=hi_n)
                    if dn_core is not None:
                        return (pt[0] + nx * dn_core, pt[1] + ny * dn_core)
                # Only consult full silhouette within the tight local feature window (NEVER leap onto outer blade tip!)
                dn_loc = _search_best_dn(pt, full_pts, full_segs, full_circles, dn_lo=lo_n, dn_hi=hi_n)
                if dn_loc is not None:
                    return (pt[0] + nx * dn_loc, pt[1] + ny * dn_loc)
                # Direct fallback onto the projected 3D face edge of p1_span_2d / p2_span_2d on cur_side,
                # strictly clamped inside part_bbox so DETAIL B / clipped views NEVER shoot spikes outside the ROI!
                pb_n_vals = [(c[0] - pt[0]) * nx + (c[1] - pt[1]) * ny for c in pb_corners]
                pb_n_lo, pb_n_hi = min(pb_n_vals), max(pb_n_vals)
                if feat_max_n > pb_n_hi + 0.25 or feat_max_n < pb_n_lo - 0.25:
                    dn_any = _search_best_dn(pt, full_pts, full_segs, full_circles, dn_lo=pb_n_lo - 0.2, dn_hi=pb_n_hi + 0.2)
                    if dn_any is not None:
                        return (pt[0] + nx * dn_any, pt[1] + ny * dn_any)
                    return pt
                clamped_n = max(pb_n_lo, min(pb_n_hi, feat_max_n))
                return (pt[0] + nx * clamped_n, pt[1] + ny * clamped_n)
            # LOCAL_FEATURE without explicit span bbox: snap strictly to section_core_geom or tight local cap
            if has_core:
                dn_core = _search_best_dn(pt, core_pts, core_segs, core_circles)
                if dn_core is not None:
                    return (pt[0] + nx * dn_core, pt[1] + ny * dn_core)
            tight_cap = min(max(2.5, 0.18 * part_lat_span), 16.0)
            dn_tight = _search_best_dn(pt, full_pts, full_segs, full_circles, dn_lo=-tight_cap, dn_hi=tight_cap)
            if dn_tight is not None:
                return (pt[0] + nx * dn_tight, pt[1] + ny * dn_tight)
            return pt

        dn_full = _search_best_dn(pt, full_pts, full_segs, full_circles)
        if dn_full is not None:
            return (pt[0] + nx * dn_full, pt[1] + ny * dn_full)
        return pt

    def _clamp_in_pb(orig: tuple[float, float], snapped: tuple[float, float]) -> tuple[float, float]:
        if (
            snapped[0] < part_bbox[0] - 0.5
            or snapped[0] > part_bbox[2] + 0.5
            or snapped[1] < part_bbox[1] - 0.5
            or snapped[1] > part_bbox[3] + 0.5
        ):
            return orig
        return snapped

    sp1_out = _clamp_in_pb(p1, _snap_one(p1, raw_p1_span))
    sp2_out = _clamp_in_pb(p2, _snap_one(p2, raw_p2_span))

    # V5.5 Universal Same-Side Planar Pair Alignment (Zero Cross-Body Slashing!):
    # When one endpoint belongs to a narrow local lug/ear (e.g. left end) and the other belongs
    # to a full-width datum cover, snapping independently can leave one on LEFT and the other on
    # RIGHT (creating a 60–80 mm interior-slashing extension line!). Align the wide face's endpoint
    # to the narrow face's lateral coordinate whenever the wide face spans across it!
    if (not is_envelope_role) and part_lat_span > 16.0:
        n1_out = sp1_out[0] * nx + sp1_out[1] * ny
        n2_out = sp2_out[0] * nx + sp2_out[1] * ny
        if abs(n1_out - n2_out) > max(12.0, 0.35 * part_lat_span):
            def _span_n_range(raw_sp: Any) -> tuple[float, float] | None:
                if not (isinstance(raw_sp, (list, tuple)) and len(raw_sp) == 4):
                    return None
                sc_r = [
                    (float(raw_sp[0]) + ox, float(raw_sp[1]) + oy),
                    (float(raw_sp[2]) + ox, float(raw_sp[1]) + oy),
                    (float(raw_sp[2]) + ox, float(raw_sp[3]) + oy),
                    (float(raw_sp[0]) + ox, float(raw_sp[3]) + oy),
                ]
                nv_r = [c[0] * nx + c[1] * ny for c in sc_r]
                return (min(nv_r), max(nv_r))

            r1_n = _span_n_range(raw_p1_span)
            r2_n = _span_n_range(raw_p2_span)
            if r1_n is not None and r2_n is not None:
                w1_n = r1_n[1] - r1_n[0]
                w2_n = r2_n[1] - r2_n[0]
                if w2_n > w1_n * 1.6 and (r2_n[0] - 1.5 <= n1_out <= r2_n[1] + 1.5):
                    dn_align = n1_out - n2_out
                    cand_sp2 = (sp2_out[0] + nx * dn_align, sp2_out[1] + ny * dn_align)
                    sp2_out = _clamp_in_pb(sp2_out, cand_sp2)
                elif w1_n > w2_n * 1.6 and (r1_n[0] - 1.5 <= n2_out <= r1_n[1] + 1.5):
                    dn_align = n2_out - n1_out
                    cand_sp1 = (sp1_out[0] + nx * dn_align, sp1_out[1] + ny * dn_align)
                    sp1_out = _clamp_in_pb(sp1_out, cand_sp1)

    return sp1_out, sp2_out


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
    prefer_dir: tuple[float, float] | None = None,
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
    if prefer_dir is not None:
        pdx, pdy = float(prefer_dir[0]), float(prefer_dir[1])
        pl = math.hypot(pdx, pdy)
        if pl > 1e-6:
            pdx, pdy = pdx / pl, pdy / pl
            return max(
                candidates,
                key=lambda pt: (
                    (pt[0] - pcx) * pdx + (pt[1] - pcy) * pdy
                    + 0.15 * math.hypot(pt[0] - pcx, pt[1] - pcy),
                ),
            )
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
    for sk in ("p1_span_2d", "p2_span_2d"):
        sp = out.get(sk)
        if isinstance(sp, (list, tuple)) and len(sp) == 4:
            u0, v0, u1, v1 = float(sp[0]), float(sp[1]), float(sp[2]), float(sp[3])
            out[sk] = [-v1, u0, -v0, u1]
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
    for sk in ("p1_span_2d", "p2_span_2d"):
        sp = out.get(sk)
        if isinstance(sp, (list, tuple)) and len(sp) == 4:
            u0, v0, u1, v1 = float(sp[0]), float(sp[1]), float(sp[2]), float(sp[3])
            out[sk] = [u0, -v1, u1, -v0]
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
    visible_edges: Sequence[Mapping[str, Any]] | None = None,
    skip_side_axes: bool = False,
) -> int:
    """Draw engineering dash-dot centerlines & crosshairs driven strictly by AAG cylinders.

    When ``visible_edges`` is supplied, circular crosshairs are gated against actual projected
    visible geometry in that view so occluded/empty-void holes never emit orphaned crosses!
    """
    basis = _view_basis_6(view_name, canonical_frame)
    normal = tuple(float(v) for v in basis["normal"])
    overhang = max(2.2 / max(paper_scale, 0.1), 0.8)
    count = 0

    # Pre-index visible circle/arc centers & edges when provided (V5 Gate 14 anti-orphan guard)
    vis_circ_centers: list[tuple[float, float, float]] = []
    vis_sample_pts: list[tuple[float, float]] = []
    if visible_edges:
        for ed in visible_edges:
            et = ed.get("type")
            if et in ("circle", "arc") and ed.get("center") and ed.get("radius"):
                ec = ed["center"]
                vis_circ_centers.append((float(ec[0]) + ox, float(ec[1]) + oy, float(ed["radius"])))
            elif et == "line" and ed.get("p1") and ed.get("p2"):
                p1_e, p2_e = ed["p1"], ed["p2"]
                vis_sample_pts.append((float(p1_e[0]) + ox, float(p1_e[1]) + oy))
                vis_sample_pts.append((float(p2_e[0]) + ox, float(p2_e[1]) + oy))
                vis_sample_pts.append((0.5 * (float(p1_e[0]) + float(p2_e[0])) + ox, 0.5 * (float(p1_e[1]) + float(p2_e[1])) + oy))
            elif ed.get("points"):
                pts_e = ed["points"]
                step_e = max(1, len(pts_e) // 6)
                for pt_e in pts_e[::step_e]:
                    vis_sample_pts.append((float(pt_e[0]) + ox, float(pt_e[1]) + oy))

    def _has_real_circle_backing(cx_c: float, cy_c: float, rad_c: float) -> bool:
        if not visible_edges:
            return True
        for vcx, vcy, vr in vis_circ_centers:
            if math.hypot(vcx - cx_c, vcy - cy_c) <= max(1.2, 0.15 * rad_c) and abs(vr - rad_c) <= max(1.2, 0.25 * rad_c):
                return True
        # Allow spline/polyline-approximated holes ONLY when rim points genuinely surround >=150° around center
        # (prevents straight overlapping pipes/bars on multi-solid assemblies from faking occluded hole backing!)
        rim_angles: list[float] = []
        r_tol = max(0.8, 0.16 * rad_c)
        for vx, vy in vis_sample_pts:
            if abs(math.hypot(vx - cx_c, vy - cy_c) - rad_c) <= r_tol:
                rim_angles.append(math.degrees(math.atan2(vy - cy_c, vx - cx_c)) % 360.0)
        if len(rim_angles) >= 5:
            rim_angles.sort()
            gaps = [rim_angles[i + 1] - rim_angles[i] for i in range(len(rim_angles) - 1)]
            gaps.append(360.0 - rim_angles[-1] + rim_angles[0])
            sweep = 360.0 - max(gaps)
            if sweep >= 145.0:
                return True
        return False

    # Group concentric circles in circular view and coaxial axes in side view
    seen_circle_centers: list[tuple[float, float, float]] = []
    seen_side_axes: list[tuple[float, float, float, float, float, float]] = []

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
            # Side view -> axial centerline spanning the actual coaxial cylinder envelope
            p0 = _project_point_6(cyl.endpoint_3d(cyl.axial_min), view_name, canonical_frame)
            p1 = _project_point_6(cyl.endpoint_3d(cyl.axial_max), view_name, canonical_frame)
            if rotate_90_ccw:
                p0 = _rot90_ccw_pt(p0)
                p1 = _rot90_ccw_pt(p1)
            if flip_y:
                p0 = _flip_y_pt(p0)
                p1 = _flip_y_pt(p1)
            p0_w = (p0[0] + ox, p0[1] + oy)
            p1_w = (p1[0] + ox, p1[1] + oy)
            dx, dy = p1_w[0] - p0_w[0], p1_w[1] - p0_w[1]
            seg_len = math.hypot(dx, dy)
            if seg_len < 0.4:
                continue
            ux, uy = dx / seg_len, dy / seg_len
            if abs(ux) > abs(uy):
                if ux < 0:
                    ux, uy = -ux, -uy
            elif uy < 0:
                ux, uy = -ux, -uy
            perp = -uy * cx + ux * cy
            t0_s = min(p0_w[0] * ux + p0_w[1] * uy, p1_w[0] * ux + p1_w[1] * uy)
            t1_s = max(p0_w[0] * ux + p0_w[1] * uy, p1_w[0] * ux + p1_w[1] * uy)
            merged_sa = False
            for idx_sa, (aux, auy, aperp, alen, at0, at1) in enumerate(seen_side_axes):
                if abs(ux * aux + uy * auy) > 0.99 and abs(perp - aperp) < 0.18:
                    seen_side_axes[idx_sa] = (aux, auy, aperp, max(alen, seg_len), min(at0, t0_s), max(at1, t1_s))
                    merged_sa = True
                    break
            if not merged_sa:
                seen_side_axes.append((ux, uy, perp, seg_len, t0_s, t1_s))

    for cx, cy, rad in seen_circle_centers[:14]:
        if not _has_real_circle_backing(cx, cy, rad):
            continue
        arm = rad + overhang
        msp.add_line((cx - arm, cy), (cx + arm, cy), dxfattribs={"layer": "CENTER"})
        msp.add_line((cx, cy - arm), (cx, cy + arm), dxfattribs={"layer": "CENTER"})
        count += 2

    if skip_side_axes:
        return count

    x0, y0, x1, y1 = part_bbox
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    # Preserve mirror-symmetric pairs cleanly up to 10 side axes (eliminates arbitrary [:4] half-sided centerlines!)
    # and bound short mounting-hole axes to their true hole depth + overhang instead of slashing empty air!
    part_span_max = max(x1 - x0, y1 - y0, 1.0)
    for ux, uy, perp, seg_len, t0_s, t1_s in seen_side_axes[:10]:
        px, py = -uy * perp, ux * perp
        ts = [(c[0] - px) * ux + (c[1] - py) * uy for c in corners]
        span_box_ax = max(ts) - min(ts)
        if len(seen_side_axes) >= 3 and (t1_s - t0_s) < 0.55 * span_box_ax:
            # Local flange/boss hole axis: bound strictly to hole extent + crisp overhang
            loc_ov = min(overhang, max(1.0, 0.35 * (t1_s - t0_s)))
            t_lo = t0_s - loc_ov
            t_hi = t1_s + loc_ov
        else:
            t_lo = min(ts) - overhang
            t_hi = max(ts) + overhang
        msp.add_line((px + t_lo * ux, py + t_lo * uy), (px + t_hi * ux, py + t_hi * uy), dxfattribs={"layer": "CENTER"})
        count += 1

    return count


def _project_views_safe(
    vp: ViewProjector,
    shape: Any,
    view_names: Sequence[str],
    *,
    include_smooth_tangents: bool = False,
) -> dict[str, dict[str, Any]]:
    """Project views via exact canonical HLR with automatic PolyHLR & direct-edge fallback."""
    frame = getattr(vp, "canonical_frame", None) or DEFAULT_CANONICAL_FRAME
    projected = vp.project_all_views(
        shape,
        view_names=list(view_names),
        include_smooth_tangents=include_smooth_tangents,
    )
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
            solids_fb = _extract_sorted_solids(shape)
            if 2 <= len(solids_fb) <= 24:
                vis_edges = _tag_orthographic_edges_by_solid(vp, solids_fb, vn, vis_edges)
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
    occupied_boxes: list[tuple[float, float, float, float]] | None = None,
    occupied_segs: list[tuple[tuple[float, float], tuple[float, float]]] | None = None,
    defer_labels: bool = False,
    view_direction: str | None = None,
) -> list[dict[str, Any]]:
    """Draw ISO/CNS cutting-plane line (A — A) with bold arrows on the parent orthographic view.

    When ``defer_labels=True``, returns arrow-tip specs so ``_place_cutting_plane_labels`` can place
    each `"A"` label right AFTER linear/diameter dimensions with guaranteed zero extension-line cuts!
    """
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
        return []
    u_dir = _dot(ld3, pvb["right"])
    v_dir = _dot(ld3, pvb["up"])
    l2 = math.hypot(u_dir, v_dir)
    if l2 < 1e-4:
        return []
    ux, uy = u_dir / l2, v_dir / l2
    # Viewing direction arrow in parent view = -cut_normal projected onto parent view;
    # honor explicit ISO 3rd-angle view_direction (+X/-X/+Y/-Y) when resolved for the section view!
    vd_u = str(view_direction or "").strip().upper()
    if vd_u in ("+X", "-X", "+Y", "-Y"):
        ax_d, ay_d = {"+X": (1.0, 0.0), "-X": (-1.0, 0.0), "+Y": (0.0, 1.0), "-Y": (0.0, -1.0)}[vd_u]
        # Ensure arrows stay strictly perpendicular to the cut line (ux, uy)
        if abs(ax_d * ux + ay_d * uy) > 0.7:
            au = _dot((-cut_normal_3d[0], -cut_normal_3d[1], -cut_normal_3d[2]), pvb["right"])
            av = _dot((-cut_normal_3d[0], -cut_normal_3d[1], -cut_normal_3d[2]), pvb["up"])
            al = math.hypot(au, av)
            ax_d, ay_d = ((-uy, ux) if al < 1e-4 else (au / al, av / al))
    else:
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
    if occupied_segs is not None:
        occupied_segs.append((p_start, p_end))

    arrow_len = 5.0 * inv_s
    head = 1.8 * inv_s
    txt_h = 3.0 * inv_s
    lbl_w = max(txt_h * 0.85, len(label) * txt_h * 0.78)
    label_specs: list[dict[str, Any]] = []
    for end_sign, ep in ((-1.0, p_start), (1.0, p_end)):
        tip = (ep[0] + ax_d * arrow_len, ep[1] + ay_d * arrow_len)
        msp.add_line(ep, tip, dxfattribs={"layer": "CUTLINE"})
        if occupied_segs is not None:
            occupied_segs.append((ep, tip))
        # Crisp arrowhead wings
        w1 = (tip[0] - ax_d * head + ay_d * head * 0.45, tip[1] - ay_d * head - ax_d * head * 0.45)
        w2 = (tip[0] - ax_d * head - ay_d * head * 0.45, tip[1] - ay_d * head + ax_d * head * 0.45)
        msp.add_line(tip, w1, dxfattribs={"layer": "CUTLINE"})
        msp.add_line(tip, w2, dxfattribs={"layer": "CUTLINE"})
        spec = {
            "ep": ep,
            "tip": tip,
            "ax_d": ax_d,
            "ay_d": ay_d,
            "out_ux": end_sign * ux,
            "out_uy": end_sign * uy,
            "txt_h": txt_h,
            "lbl_w": lbl_w,
            "label": label,
            "part_bbox": parent_bbox,
            "inv_s": inv_s,
        }
        label_specs.append(spec)
        if not defer_labels:
            half_proj = 0.5 * (abs(ax_d) * lbl_w + abs(ay_d) * txt_h)
            lcx = tip[0] + ax_d * (4.0 * inv_s + half_proj)
            lcy = tip[1] + ay_d * (4.0 * inv_s + half_proj)
            lbl_pt = (lcx - 0.5 * lbl_w, lcy - 0.5 * txt_h)
            msp.add_text(label, dxfattribs={"insert": lbl_pt, "height": txt_h, "layer": "CUTLINE"})
            if occupied_boxes is not None:
                occupied_boxes.append((lbl_pt[0], lbl_pt[1], lbl_pt[0] + lbl_w, lbl_pt[1] + txt_h))
    return label_specs


def _place_cutting_plane_labels(
    msp: Any,
    label_specs: Sequence[dict[str, Any]],
    occupied_boxes: list[tuple[float, float, float, float]],
    occupied_segs: Sequence[tuple[tuple[float, float], tuple[float, float]]],
    ent_list: list[Any],
) -> None:
    """Place deferred cutting-plane `"A"` labels at ISO-standard arrow-tip offsets with ZERO segment cuts & ZERO collisions."""
    if not label_specs:
        return
    from .quality_audit import _segments_intersect_box
    for sp in label_specs:
        tip = sp["tip"]
        ep = sp["ep"]
        ax_d, ay_d = float(sp["ax_d"]), float(sp["ay_d"])
        oux, ouy = float(sp["out_ux"]), float(sp["out_uy"])
        txt_h = float(sp["txt_h"])
        lbl_w = float(sp["lbl_w"])
        label = str(sp["label"])
        pbox = sp["part_bbox"]
        inv_s = float(sp["inv_s"])
        half_proj_a = 0.5 * (abs(ax_d) * lbl_w + abs(ay_d) * txt_h)
        half_proj_u = 0.5 * (abs(oux) * lbl_w + abs(ouy) * txt_h)
        # Candidate ISO label centers around arrow tip (strictly >=4.0mm clear of arrow head/stem!),
        # expanding systematically outward along the cutting line and perpendicular if tight slots collide.
        cands: list[tuple[float, float]] = [
            # 1. Directly ahead of arrow tip
            (tip[0] + ax_d * (4.0 * inv_s + half_proj_a), tip[1] + ay_d * (4.0 * inv_s + half_proj_a)),
            # 2. Ahead + slightly outward along cutting-plane extension
            (tip[0] + ax_d * (4.0 * inv_s + half_proj_a) + oux * (3.2 * inv_s), tip[1] + ay_d * (4.0 * inv_s + half_proj_a) + ouy * (3.2 * inv_s)),
            # 3. Beside arrow tip on outward side of cutting-plane line
            (tip[0] + oux * (3.2 * inv_s + half_proj_u), tip[1] + ouy * (3.2 * inv_s + half_proj_u)),
            # 4. Beside arrow base on outward side
            (ep[0] + oux * (3.2 * inv_s + half_proj_u) + ax_d * (1.2 * inv_s), ep[1] + ouy * (3.2 * inv_s + half_proj_u) + ay_d * (1.2 * inv_s)),
            # 5. Further ahead of arrow tip
            (tip[0] + ax_d * (7.8 * inv_s + half_proj_a), tip[1] + ay_d * (7.8 * inv_s + half_proj_a)),
            # 6. Opposite side of arrow stem (behind cutline, outside part)
            (ep[0] - ax_d * (3.6 * inv_s + half_proj_a) + oux * (1.5 * inv_s), ep[1] - ay_d * (3.6 * inv_s + half_proj_a) + ouy * (1.5 * inv_s)),
        ]
        # Expanded fallback grid outward along cutting line (+4..+20mm) x perpendicular (-12..+12mm)
        for out_mm in (4.0, 8.0, 12.0, 16.0, 20.0):
            for perp_mm in (0.0, 5.0, -5.0, 9.0, -9.0, 13.0, -13.0):
                cands.append((
                    tip[0] + oux * (out_mm * inv_s + half_proj_u) + ax_d * (perp_mm * inv_s),
                    tip[1] + ouy * (out_mm * inv_s + half_proj_u) + ay_d * (perp_mm * inv_s),
                ))
        best_c: tuple[float, tuple[float, float], tuple[float, float, float, float]] | None = None
        desc_pad = 0.38 * txt_h
        clr_pad = 0.9 * inv_s
        for idx_c, (lcx, lcy) in enumerate(cands):
            lpt = (lcx - 0.5 * lbl_w, lcy - 0.5 * txt_h)
            lbox = (lpt[0], lpt[1] - desc_pad, lpt[0] + lbl_w, lpt[1] + txt_h)
            seg_box = (lbox[0] - clr_pad, lbox[1] - clr_pad, lbox[2] + clr_pad, lbox[3] + clr_pad)
            on_body = 1 if _boxes_overlap(lbox, pbox, pad=0.6 * inv_s) else 0
            ov_b = sum(1 for ob in occupied_boxes if _boxes_overlap(lbox, ob, pad=0.8 * inv_s))
            seg_b = sum(1 for s0, s1 in occupied_segs if _segments_intersect_box(s0, s1, seg_box))
            pen = on_body * 1e7 + ov_b * 1e6 + seg_b * 1e6 + idx_c * 2.0
            if best_c is None or pen < best_c[0]:
                best_c = (pen, lpt, lbox)
            if on_body == 0 and ov_b == 0 and seg_b == 0:
                break
        if best_c is not None:
            _, lpt, lbox = best_c
            ent = msp.add_text(label, dxfattribs={"insert": lpt, "height": txt_h, "layer": "CUTLINE"})
            ent_list.append(ent)
            occupied_boxes.append(lbox)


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

        # 3. Collect individual solids sorted deterministically (matching orthographic layer assignment!)
        #    and detect ISO 128 longitudinal solid shafts (NEVER cut or hatched!)
        solids_list: list[Any] = _extract_sorted_solids(shape)
        if not solids_list:
            sexp = TopExp_Explorer(shape, TopAbs_SOLID)
            while sexp.More():
                solids_list.append(topods.Solid(sexp.Current()))
                sexp.Next()

        unhatched_shaft_solids: list[tuple[int, Any]] = []
        cut_solids: list[tuple[int, Any]] = []
        if len(solids_list) > 1:
            for orig_idx, sol in enumerate(solids_list):
                if _is_longitudinal_solid_shaft(sol, vnorm, assembly_max_dim):
                    unhatched_shaft_solids.append((orig_idx, sol))
                else:
                    cut_solids.append((orig_idx, sol))
            if not cut_solids:
                # Never leave section empty if every solid was flagged
                cut_solids = list(enumerate(solids_list))
                unhatched_shaft_solids = []
        else:
            cut_solids = list(enumerate(solids_list))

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

        def _polygon_area_2d(pts: Sequence[tuple[float, float]]) -> float:
            n_p = len(pts)
            if n_p < 3:
                return 0.0
            acc = 0.0
            for k in range(n_p):
                x_a, y_a = pts[k]
                x_b, y_b = pts[(k + 1) % n_p]
                acc += x_a * y_b - x_b * y_a
            return 0.5 * abs(acc)

        def _loops_area(loops: Sequence[Sequence[tuple[float, float]]]) -> float:
            return sum(_polygon_area_2d(lp) for lp in loops)

        def _make_cut_box_at(orig_pt: tuple[float, float, float]) -> Any:
            ox_c, oy_c, oz_c = orig_pt
            half_s = span_box
            b_orig = gp_Pnt(
                ox_c - half_s * uright_s[0] - half_s * vup_s[0],
                oy_c - half_s * uright_s[1] - half_s * vup_s[1],
                oz_c - half_s * uright_s[2] - half_s * vup_s[2],
            )
            return BRepPrimAPI_MakeBox(
                gp_Ax2(b_orig, gp_Dir(*vnorm), gp_Dir(*uright_s)),
                2.0 * half_s,
                2.0 * half_s,
                half_s,
            ).Shape()

        def _extract_section_segs_and_loops(
            src_shape: Any,
            plane_obj: Any,
            plane_origin: tuple[float, float, float],
            clip_hub_r: float | None = None,
            collect_outline_into: list[dict[str, Any]] | None = None,
            outline_layer: str = "VISIBLE",
        ) -> list[list[tuple[float, float]]]:
            sa = BRepAlgoAPI_Section(src_shape, plane_obj, False)
            sa.Approximation(True)
            sa.Build()
            if not (sa.IsDone() and not sa.Shape().IsNull()):
                return []
            ocx, ocy, ocz = plane_origin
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
                        dx, dy, dz = mid3[0] - ocx, mid3[1] - ocy, mid3[2] - ocz
                        zp = dx * ax_unit[0] + dy * ax_unit[1] + dz * ax_unit[2]
                        r_mid = math.sqrt((dx - zp * ax_unit[0]) ** 2 + (dy - zp * ax_unit[1]) ** 2 + (dz - zp * ax_unit[2]) ** 2)
                        if r_mid > clip_hub_r:
                            continue
                    pts2d = [_project_point_6(p3, sec_view, frame) for p3 in pts3d]
                    if len(pts2d) >= 2 and math.hypot(pts2d[0][0] - pts2d[-1][0], pts2d[0][1] - pts2d[-1][1]) > 1e-4:
                        segs.append(pts2d)
                        if collect_outline_into is not None:
                            if len(pts2d) == 2:
                                collect_outline_into.append({"type": "line", "p1": pts2d[0], "p2": pts2d[1], "layer": outline_layer})
                            else:
                                collect_outline_into.append({"type": "spline", "points": pts2d, "layer": outline_layer})
                except Exception:
                    continue
            return _chain_segments_to_loops(segs, tol=0.14)

        def _count_faces(sh_obj: Any) -> int:
            cnt_f = 0
            fe = TopExp_Explorer(sh_obj, TopAbs_FACE)
            while fe.More():
                cnt_f += 1
                fe.Next()
            return cnt_f

        targets_to_process: list[tuple[int, Any]] = cut_solids if cut_solids else [(0, shape)]
        use_multi_solid_layers = len(solids_list) >= 2

        # 5. Evaluate default center plane + H2-3 Max-Solid-Wall Auto-Offset Section Plane sweep
        #    When center plane slices through a hollow center hole (0 loops or fill_ratio < 0.08),
        #    sweep parallel offsets along vnorm strictly inside solid bbox and pick max solid wall area!
        b0_all, b1_all = aag.bbox_min, aag.bbox_max
        all_corners = [
            (x, y, z)
            for x in (b0_all[0], b1_all[0])
            for y in (b0_all[1], b1_all[1])
            for z in (b0_all[2], b1_all[2])
        ]
        vnorm_projs = [_dot((p[0] - cx, p[1] - cy, p[2] - cz), vnorm) for p in all_corners]
        u_projs = [_dot((p[0] - cx, p[1] - cy, p[2] - cz), uright_s) for p in all_corners]
        v_projs = [_dot((p[0] - cx, p[1] - cy, p[2] - cz), vup_s) for p in all_corners]
        v_min_off, v_max_off = min(vnorm_projs), max(vnorm_projs)
        span_along_vnorm = max(v_max_off - v_min_off, 1e-3)
        cut_span = max(max(u_projs) - min(u_projs), max(v_projs) - min(v_projs), 1.0)
        thickness_span = max(min(max(u_projs) - min(u_projs), max(v_projs) - min(v_projs)), 0.5)
        expected_wall_envelope_area = max(1.0, 0.15 * cut_span * thickness_span)

        chosen_cut_origin = cut_origin
        chosen_offset_along_vnorm = 0.0
        cut_pln = gp_Pln(gp_Pnt(cx, cy, cz), gp_Dir(*vnorm))

        # Quick probe at center plane (offset = 0)
        probe_loops_0: list[list[tuple[float, float]]] = []
        for _o_idx, sol_src in targets_to_process[:12]:
            n_sf = _count_faces(sol_src)
            is_hfb = bool(is_revolved_bladed and ax_unit is not None and n_sf > 120)
            p_lps = _extract_section_segs_and_loops(
                sol_src,
                cut_pln,
                cut_origin,
                clip_hub_r=(hub_max_r + 0.20) if is_hfb else None,
            )
            if not p_lps and is_hfb:
                p_lps = _extract_section_segs_and_loops(sol_src, cut_pln, cut_origin, clip_hub_r=None)
            probe_loops_0.extend(p_lps)

        area_0 = _loops_area(probe_loops_0)
        fill_ratio_0 = area_0 / expected_wall_envelope_area
        if (len(probe_loops_0) == 0 or fill_ratio_0 < 0.08) and (not is_revolved_bladed) and span_along_vnorm > 1.0:
            best_cand_score = area_0 * (1.12 if len(probe_loops_0) >= 2 else 1.0)
            best_cand_area = area_0
            best_cand_origin = cut_origin
            best_cand_off = 0.0
            for frac in (-0.38, -0.28, -0.18, 0.18, 0.28, 0.38):
                cand_off = frac * span_along_vnorm
                if not (v_min_off + 0.04 * span_along_vnorm <= cand_off <= v_max_off - 0.04 * span_along_vnorm):
                    continue
                cand_orig = (
                    cx + cand_off * vnorm[0],
                    cy + cand_off * vnorm[1],
                    cz + cand_off * vnorm[2],
                )
                cand_pln = gp_Pln(gp_Pnt(*cand_orig), gp_Dir(*vnorm))
                cand_loops: list[list[tuple[float, float]]] = []
                for _o_idx, sol_src in targets_to_process[:12]:
                    cand_loops.extend(_extract_section_segs_and_loops(sol_src, cand_pln, cand_orig))
                cand_area = _loops_area(cand_loops)
                if cand_area <= max(area_0 * 1.12, 0.25):
                    continue
                cand_score = cand_area * (1.12 if len(cand_loops) >= 2 else 1.0) * (1.0 - 0.10 * abs(frac))
                if cand_score > best_cand_score:
                    best_cand_score = cand_score
                    best_cand_area = cand_area
                    best_cand_origin = cand_orig
                    best_cand_off = cand_off
            if best_cand_area > max(area_0 * 1.12, 0.25):
                chosen_cut_origin = best_cand_origin
                chosen_offset_along_vnorm = best_cand_off
                cut_origin = chosen_cut_origin
                cx, cy, cz = cut_origin
                cut_pln = gp_Pln(gp_Pnt(cx, cy, cz), gp_Dir(*vnorm))

        cut_box = _make_cut_box_at(cut_origin)

        # 6. Extract TRUE solid cross-section wires & loops via BRepAlgoAPI_Section for ISO hatching
        section_cut_outline_edges: list[dict[str, Any]] = []
        hatch_loops: list[list[tuple[float, float]]] = []
        hatch_groups: list[dict[str, Any]] = []

        # Build clean cut target per solid (never cutting unhatched shafts, never leaking blade BSplines into hub!)
        cut_vis_edges: list[dict[str, Any]] = []
        alt_angles = (45.0, 135.0, 60.0, 120.0)
        alt_spacings = (1.0, 0.85, 1.18, 0.92)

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

        for s_idx, (orig_sol_idx, sol_src) in enumerate(targets_to_process[:12]):
            sol_layer = _solid_layer_name(orig_sol_idx) if use_multi_solid_layers else "VISIBLE"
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
            # ISO 128-50 universal rule: longitudinally cut rotational blades/ribs/webs are NEVER hatched
            # (clip hatch loops strictly to hub_max_r whenever is_revolved_bladed is True, regardless of face count!).
            _apply_hub_clip = bool(is_revolved_bladed and ax_unit is not None and hub_max_r > 2.0)
            s_loops = _extract_section_segs_and_loops(
                sol_src,
                cut_pln,
                cut_origin,
                clip_hub_r=(hub_max_r + 0.20) if _apply_hub_clip else None,
                collect_outline_into=(section_cut_outline_edges if is_high_face_bladed else None),
                outline_layer=sol_layer,
            )
            if not s_loops and _apply_hub_clip:
                s_loops = _extract_section_segs_and_loops(sol_src, cut_pln, cut_origin, clip_hub_r=None)
            if s_loops:
                hatch_groups.append({
                    "solid_index": orig_sol_idx,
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
                    if use_multi_solid_layers and sol_layer != "VISIBLE":
                        sv = [{**e, "layer": sol_layer} for e in sv]
                    cut_vis_edges.extend(sv)
            except Exception:
                continue

        # 7. Project ISO 128 unhatched solid shafts uncut (clean exterior silhouette + bbox exclusion from hatch!)
        unhatched_shaft_edges: list[dict[str, Any]] = []
        unhatched_shaft_bboxes: list[tuple[float, float, float, float]] = []
        for orig_sh_idx, sh_sol in unhatched_shaft_solids:
            sh_layer = _solid_layer_name(orig_sh_idx) if use_multi_solid_layers else "VISIBLE"
            try:
                sh_proj = _project_views_safe(vp, sh_sol, [sec_view])
                sh_vd = sh_proj.get(sec_view) or {}
                sh_vis = sh_vd.get("visible") or []
                if sh_vis:
                    if use_multi_solid_layers and sh_layer != "VISIBLE":
                        sh_vis = [{**e, "layer": sh_layer} for e in sh_vis]
                    unhatched_shaft_edges.extend(sh_vis)
                    sbx0, sby0, sbx1, sby1 = vp.get_edges_bbox(sh_vis)
                    if sbx1 > sbx0 + 0.1 and sby1 > sby0 + 0.1:
                        unhatched_shaft_bboxes.append((float(sbx0), float(sby0), float(sbx1), float(sby1)))
            except Exception:
                continue

        section_core_visible = list(cut_vis_edges) + list(section_cut_outline_edges) + list(unhatched_shaft_edges)
        vis_all = list(section_core_visible) + list(revolved_profile_edges)
        if not vis_all:
            return None

        # Compute optional 2D hub clip band for revolved bladed parts (ISO 128-50: never hatch radial blades!)
        # Project ax_unit AFTER rot90 & flip_y so the clip band ALWAYS clips perpendicular to the spin axis!
        hatch_clip_x_band: tuple[float, float] | None = None
        hatch_clip_y_band: tuple[float, float] | None = None
        if is_revolved_bladed and hub_max_r > 2.0 and ax_unit is not None:
            c2d = _project_point_6(cut_origin, sec_view, frame)
            c2d_ax = _project_point_6(
                (cut_origin[0] + ax_unit[0], cut_origin[1] + ax_unit[1], cut_origin[2] + ax_unit[2]),
                sec_view,
                frame,
            )
            if needs_rot90:
                c2d = _rot90_ccw_pt(c2d)
                c2d_ax = _rot90_ccw_pt(c2d_ax)
            if section_flip_vertical:
                c2d = _flip_y_pt(c2d)
                c2d_ax = _flip_y_pt(c2d_ax)
            ax_dx_2d = abs(c2d_ax[0] - c2d[0])
            ax_dy_2d = abs(c2d_ax[1] - c2d[1])
            if ax_dy_2d >= ax_dx_2d:
                hatch_clip_x_band = (c2d[0] - hub_max_r - 0.15, c2d[0] + hub_max_r + 0.15)
            else:
                hatch_clip_y_band = (c2d[1] - hub_max_r - 0.15, c2d[1] + hub_max_r + 0.15)

        if needs_rot90:
            vis_all = [_rot90_ccw_edge(e) for e in vis_all]
            section_core_visible = [_rot90_ccw_edge(e) for e in section_core_visible]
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
            section_core_visible = [_flip_y_edge(e) for e in section_core_visible]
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
            "section_core_visible": section_core_visible,
            "hidden": [],  # ISO/CNS section views suppress cluttered background hidden lines!
            "bbox": (x0, y0, x1, y1),
            "size": (max(x1 - x0, 0.01), max(y1 - y0, 0.01)),
            "sec_proj_view": sec_view,
            "parent_view": parent_view,
            "cut_origin": cut_origin,
            "chosen_cut_origin": chosen_cut_origin,
            "cut_plane_offset_along_vnorm": round(float(chosen_offset_along_vnorm), 4),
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


def _circ_dist_deg(a: float, b: float) -> float:
    d = abs(float(a) - float(b)) % 360.0
    return min(d, 360.0 - d)


def _polygon_area_and_centroid(pts: Sequence[Sequence[float]]) -> tuple[float, float, float]:
    """Compute unsigned area and centroid ``(area, cx, cy)`` of a 2D polygon via shoelace formula."""
    n = len(pts)
    if n == 0:
        return (0.0, 0.0, 0.0)
    if n < 3:
        cx = sum(float(p[0]) for p in pts) / n
        cy = sum(float(p[1]) for p in pts) / n
        return (0.0, cx, cy)
    a2 = 0.0
    cx_acc = 0.0
    cy_acc = 0.0
    for i in range(n):
        x0, y0 = float(pts[i][0]), float(pts[i][1])
        x1, y1 = float(pts[(i + 1) % n][0]), float(pts[(i + 1) % n][1])
        cross = x0 * y1 - x1 * y0
        a2 += cross
        cx_acc += (x0 + x1) * cross
        cy_acc += (y0 + y1) * cross
    if abs(a2) > 1e-8:
        area = 0.5 * abs(a2)
        cx = cx_acc / (3.0 * a2)
        cy = cy_acc / (3.0 * a2)
        return (area, cx, cy)
    cx = sum(float(p[0]) for p in pts) / n
    cy = sum(float(p[1]) for p in pts) / n
    return (0.0, cx, cy)


def _compute_section_wall_mass_yc(sec_data: Mapping[str, Any] | None) -> float | None:
    """Compute area-weighted normalized vertical centroid ``yc in [0, 1]`` of a 3D section cut's solid walls.

    Uses true shoelace polygon area of ``hatch_loops`` (immune to curved fillet vertex density)
    so closed hub domes / cup bases concentrate mass unmistakably toward their physical side
    while open cavities stay empty. Falls back to length-weighted ``section_core_visible`` edges.
    """
    if not isinstance(sec_data, Mapping) or not sec_data.get("bbox"):
        return None
    sx0, sy0, sx1, sy1 = [float(v) for v in sec_data["bbox"]]
    sh = max(sy1 - sy0, 1e-6)
    loops = sec_data.get("hatch_loops") or []
    w_sum = 0.0
    wy_sum = 0.0
    for lp in loops:
        if not lp or len(lp) < 3:
            continue
        area, _cx, cy = _polygon_area_and_centroid(lp)
        if area > 1e-4:
            w_sum += area
            wy_sum += area * cy
    if w_sum > 1e-4:
        return max(0.0, min(1.0, ((wy_sum / w_sum) - sy0) / sh))

    # Fallback: perimeter/length-weighted centroid of section_core_visible
    core_edges = sec_data.get("section_core_visible") or sec_data.get("visible") or []
    l_sum = 0.0
    ly_sum = 0.0
    for e in core_edges:
        et = e.get("type")
        if et == "line" and e.get("p1") and e.get("p2"):
            p1, p2 = e["p1"], e["p2"]
            seg_l = math.hypot(float(p2[0]) - float(p1[0]), float(p2[1]) - float(p1[1]))
            l_sum += seg_l
            ly_sum += seg_l * 0.5 * (float(p1[1]) + float(p2[1]))
        elif et == "polyline" and e.get("points"):
            pts = e["points"]
            for p1, p2 in zip(pts, pts[1:]):
                seg_l = math.hypot(float(p2[0]) - float(p1[0]), float(p2[1]) - float(p1[1]))
                l_sum += seg_l
                ly_sum += seg_l * 0.5 * (float(p1[1]) + float(p2[1]))
    if l_sum > 1e-4:
        return max(0.0, min(1.0, ((ly_sum / l_sum) - sy0) / sh))
    return None


def _smooth_polar_hist(hist: Sequence[float]) -> list[float]:
    n = len(hist)
    if n == 0:
        return []
    return [
        0.25 * float(hist[(i - 1) % n]) + 0.50 * float(hist[i]) + 0.25 * float(hist[(i + 1) % n])
        for i in range(n)
    ]


def _compute_3d_polar_histogram(
    edges: Sequence[Mapping[str, Any]],
    bbox_2d: Sequence[float],
) -> list[float]:
    """Compute a 360-bin (1° resolution) radial-feature polar histogram for rotational roll correlation."""
    bx0, by0, bx1, by1 = [float(v) for v in bbox_2d]
    cx, cy = 0.5 * (bx0 + bx1), 0.5 * (by0 + by1)
    r_out = 0.5 * max(bx1 - bx0, by1 - by0, 1e-6)
    r_min = 0.14 * r_out
    r_max = 0.99 * r_out
    hist = [0.0] * 360

    def _add_pt(px: float, py: float, w: float = 1.0) -> None:
        r = math.hypot(px - cx, py - cy)
        if r_min <= r <= r_max:
            ang = int(round(math.degrees(math.atan2(py - cy, px - cx)))) % 360
            hist[ang] += w

    for e in edges:
        et = e.get("type")
        if et == "line" and e.get("p1") and e.get("p2"):
            p1, p2 = e["p1"], e["p2"]
            dx, dy = float(p2[0]) - float(p1[0]), float(p2[1]) - float(p1[1])
            seg_l = math.hypot(dx, dy)
            if seg_l < 1e-4:
                continue
            mx, my = 0.5 * (float(p1[0]) + float(p2[0])), 0.5 * (float(p1[1]) + float(p2[1]))
            rm = math.hypot(mx - cx, my - cy)
            rad_align = abs((dx * (mx - cx) + dy * (my - cy)) / max(seg_l * rm, 1e-9)) if rm > 1e-4 else 0.0
            w = 2.0 if rad_align >= 0.85 else 1.0
            _add_pt(float(p1[0]), float(p1[1]), w)
            _add_pt(mx, my, w)
            _add_pt(float(p2[0]), float(p2[1]), w)
        elif et == "arc" and e.get("center") and e.get("radius"):
            ec = e["center"]
            er = float(e["radius"])
            a0 = float(e.get("start_angle") or 0.0)
            a1 = float(e.get("end_angle") or 360.0)
            sw = (a1 - a0) % 360.0
            if sw > 350.0:
                continue  # Axisymmetric full circles carry zero rotational roll information
            steps = max(3, min(16, int(sw / 12.0) + 1))
            for k in range(steps + 1):
                ak = math.radians(a0 + sw * k / steps)
                _add_pt(float(ec[0]) + er * math.cos(ak), float(ec[1]) + er * math.sin(ak), 0.7)
        elif et == "polyline" and e.get("points"):
            pts = e["points"]
            stride = max(1, len(pts) // 24)
            for pt in pts[::stride]:
                _add_pt(float(pt[0]), float(pt[1]), 0.8)
    return _smooth_polar_hist(hist)


def _extract_hlr_circle_visibility(
    vis_edges: Sequence[Mapping[str, Any]],
    hid_edges: Sequence[Mapping[str, Any]],
) -> tuple[list[float], list[float]]:
    """Extract distinct radii ``(visible_radii, hidden_only_radii)`` from OpenCASCADE HLR edges.

    Groups full circles and large arcs (total angular coverage >= 120° at a radius) so
    interior cavities occluded behind a closed wall appear cleanly in ``hidden_only_radii``.
    """
    def _collect_radii(edge_list: Sequence[Mapping[str, Any]]) -> list[float]:
        # Cluster radii within 0.15 mm and accumulate angular coverage
        buckets: list[list[float]] = []  # [r_sum, count, ang_sum]
        for e in edge_list:
            et = e.get("type")
            if et == "circle" and e.get("radius"):
                r = float(e["radius"])
                ang = 360.0
            elif et == "arc" and e.get("radius"):
                r = float(e["radius"])
                a0 = float(e.get("start_angle") or 0.0)
                a1 = float(e.get("end_angle") or 0.0)
                ang = (a1 - a0) % 360.0
                if ang < 1.0:
                    ang = 360.0
            else:
                continue
            if r <= 0.35:
                continue
            placed = False
            for b in buckets:
                if abs(r - (b[0] / b[1])) <= max(0.18, 0.015 * r):
                    b[0] += r
                    b[1] += 1.0
                    b[2] += ang
                    placed = True
                    break
            if not placed:
                buckets.append([r, 1.0, ang])
        return sorted(round(b[0] / b[1], 3) for b in buckets if b[2] >= 120.0)

    vis_r = _collect_radii(vis_edges)
    hid_r = _collect_radii(hid_edges)
    hid_only = [
        rh for rh in hid_r
        if not any(abs(rh - rv) <= max(0.25, 0.02 * rh) for rv in vis_r)
    ]
    return vis_r, hid_only


def _parse_dxf_dim_pattern_count(raw_text: str) -> int:
    txt = str(raw_text or "").strip()
    m = re.match(r"^[\(\（]?\s*(\d{1,2})\s*[-xX×*]", txt)
    if m:
        val = int(m.group(1))
        if 2 <= val <= 60:
            return val
    return 1


def extract_reference_dxf_alignment_hints(
    dxf_path: str | Path | None,
    ref_view_topology: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Universally extract 2D geometric alignment hints from a reference DXF drawing.

    Extracts:
      - ``front_circle_visibility``: ``visible_radii`` vs ``hidden_radii`` inside GT ``front`` view
      - ``section_hatch_yc``: area-weighted normalized ``[0, 1]`` Y centroid of HATCH material in GT ``section``
      - ``polar_histograms``: 360-bin (1°) radial-feature polar histograms for GT ``front`` / ``back``
      - ``angular_rays_by_view``: exact GT angular dimension ray pairs ``(a0, a1, span, pattern_count, text_clock_deg)``
      - ``center_circles_by_view``: radii of ``CENTER``-linetype pitch circles per GT view
    """
    if not dxf_path:
        return {}
    p_dxf = Path(dxf_path)
    if not p_dxf.is_file():
        return {}

    try:
        doc = ezdxf.readfile(str(p_dxf))
    except Exception:
        return {}

    # Collect view bboxes by canonical view name
    view_bboxes: dict[str, tuple[float, float, float, float]] = {}
    if isinstance(ref_view_topology, Mapping):
        for entry in (ref_view_topology.get("views") or []):
            if not isinstance(entry, Mapping):
                continue
            vt = "section" if entry.get("is_section") else str(entry.get("view_type") or "").strip().lower()
            bb = entry.get("bbox")
            if vt in CANONICAL_VIEWS and isinstance(bb, (list, tuple)) and len(bb) == 4:
                if vt not in view_bboxes:
                    view_bboxes[vt] = (float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3]))
        vb_map = ref_view_topology.get("view_bboxes")
        if isinstance(vb_map, Mapping):
            for vt_k, bb in vb_map.items():
                vt = str(vt_k).strip().lower()
                if vt in CANONICAL_VIEWS and vt not in view_bboxes and isinstance(bb, (list, tuple)) and len(bb) == 4:
                    view_bboxes[vt] = (float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3]))

    if not view_bboxes:
        return {}

    msp = doc.modelspace()
    layer_lt_map: dict[str, str] = {}
    for lyr in doc.layers:
        try:
            layer_lt_map[str(lyr.dxf.name).upper()] = str(lyr.dxf.get("linetype", "CONTINUOUS") or "CONTINUOUS").upper()
        except Exception:
            continue

    def _eff_layer_lt(ent: Any) -> tuple[str, str]:
        lyr = str(getattr(ent.dxf, "layer", "0") or "0").upper()
        lt = str(ent.dxf.get("linetype", "BYLAYER") or "BYLAYER").upper()
        if lt in ("BYLAYER", "BYBLOCK", ""):
            lt = layer_lt_map.get(lyr, "CONTINUOUS")
        return lyr, lt

    def _is_non_geom_layer(lyr_u: str) -> bool:
        return any(
            tok in lyr_u
            for tok in ("DIM", "TEXT", "NOTE", "TITLE", "BORDER", "FRAME", "圖框", "標註", "文字")
        )

    def _is_center_entity(lyr_u: str, lt_u: str) -> bool:
        return ("CENTER" in lt_u) or (lyr_u in ("CEN", "CENTER", "CENTER_PITCH", "CENTERLINE"))

    def _is_hidden_entity(lyr_u: str, lt_u: str) -> bool:
        return any(tok in lt_u for tok in ("HIDDEN", "DASH")) or ("HID" in lyr_u)

    def _pt_in_bb(px: float, py: float, bb: tuple[float, float, float, float], pad: float = 1.5) -> bool:
        return (bb[0] - pad <= px <= bb[2] + pad) and (bb[1] - pad <= py <= bb[3] + pad)

    # Flatten top-level entities + INSERT virtual entities once
    all_ents: list[Any] = []
    for e in msp:
        t = e.dxftype()
        if t == "INSERT":
            try:
                for ve in e.virtual_entities():
                    all_ents.append(ve)
            except Exception:
                continue
        else:
            all_ents.append(e)

    # 1. Compute accurate circle centers for circular views (front/back)
    view_centers: dict[str, tuple[float, float]] = {}
    for vt, bb in view_bboxes.items():
        view_centers[vt] = (0.5 * (bb[0] + bb[2]), 0.5 * (bb[1] + bb[3]))

    # 2. Front circle visibility (visible vs hidden) & center pitch circles per view
    front_vis_r: list[float] = []
    front_hid_r: list[float] = []
    center_circles_by_view: dict[str, list[float]] = {}
    centerline_counts_by_view: dict[str, int] = {vt: 0 for vt in view_bboxes}
    polar_raw: dict[str, list[float]] = {}
    for vt in ("front", "back"):
        if vt in view_bboxes:
            polar_raw[vt] = [0.0] * 360

    # Refine view center on front/back using largest concentric circles inside bbox
    for vt in ("front", "back"):
        bb = view_bboxes.get(vt)
        if not bb:
            continue
        r_max_bb = 0.52 * max(bb[2] - bb[0], bb[3] - bb[1], 1.0)
        best_c: tuple[float, float, float] | None = None
        for e in all_ents:
            if e.dxftype() == "CIRCLE":
                lyr_u, lt_u = _eff_layer_lt(e)
                if _is_non_geom_layer(lyr_u):
                    continue
                cx_e, cy_e, r_e = float(e.dxf.center.x), float(e.dxf.center.y), float(e.dxf.radius)
                if _pt_in_bb(cx_e, cy_e, bb, pad=1.0) and 0.15 * r_max_bb <= r_e <= r_max_bb:
                    if best_c is None or r_e > best_c[0]:
                        best_c = (r_e, cx_e, cy_e)
        if best_c is not None:
            view_centers[vt] = (best_c[1], best_c[2])

    for e in all_ents:
        t = e.dxftype()
        if t == "DIMENSION":
            continue
        lyr_u, lt_u = _eff_layer_lt(e)
        if _is_non_geom_layer(lyr_u):
            continue
        is_cen = _is_center_entity(lyr_u, lt_u)
        is_hid = _is_hidden_entity(lyr_u, lt_u)

        if t in ("CIRCLE", "ARC"):
            try:
                cx_e, cy_e, r_e = float(e.dxf.center.x), float(e.dxf.center.y), float(e.dxf.radius)
            except Exception:
                continue
            if r_e <= 0.35:
                continue
            sw_e = 360.0
            if t == "ARC":
                sw_e = (float(e.dxf.end_angle) - float(e.dxf.start_angle)) % 360.0
                if sw_e < 1.0:
                    sw_e = 360.0
            for vt in ("front", "back"):
                bb = view_bboxes.get(vt)
                if not bb or not _pt_in_bb(cx_e, cy_e, bb, pad=1.5):
                    continue
                r_max_bb = 0.55 * max(bb[2] - bb[0], bb[3] - bb[1], 1.0)
                if r_e > r_max_bb:
                    continue
                if is_cen and t == "CIRCLE":
                    cc_list = center_circles_by_view.setdefault(vt, [])
                    if not any(abs(r_e - prev_r) <= 0.15 for prev_r in cc_list):
                        cc_list.append(round(r_e, 3))
                elif vt == "front" and not is_cen and sw_e >= 120.0:
                    if is_hid:
                        if not any(abs(r_e - prev_r) <= 0.15 for prev_r in front_hid_r):
                            front_hid_r.append(round(r_e, 3))
                    else:
                        if not any(abs(r_e - prev_r) <= 0.15 for prev_r in front_vis_r):
                            front_vis_r.append(round(r_e, 3))
            if t == "ARC" and not is_cen and sw_e <= 350.0:
                for vt in ("front", "back"):
                    bb = view_bboxes.get(vt)
                    if not bb or not _pt_in_bb(cx_e, cy_e, bb, pad=1.5):
                        continue
                    vcx, vcy = view_centers[vt]
                    r_out = 0.5 * max(bb[2] - bb[0], bb[3] - bb[1], 1e-6)
                    a0 = float(e.dxf.start_angle)
                    steps = max(3, min(16, int(sw_e / 12.0) + 1))
                    for k in range(steps + 1):
                        ak = math.radians(a0 + sw_e * k / steps)
                        px = cx_e + r_e * math.cos(ak)
                        py = cy_e + r_e * math.sin(ak)
                        rr = math.hypot(px - vcx, py - vcy)
                        if 0.14 * r_out <= rr <= 0.99 * r_out:
                            ang = int(round(math.degrees(math.atan2(py - vcy, px - vcx)))) % 360
                            polar_raw[vt][ang] += 0.7
        elif t == "LINE" and is_cen:
            try:
                p1_c, p2_c = e.dxf.start, e.dxf.end
                if math.hypot(float(p2_c.x) - float(p1_c.x), float(p2_c.y) - float(p1_c.y)) >= 1.5:
                    mx_c = 0.5 * (float(p1_c.x) + float(p2_c.x))
                    my_c = 0.5 * (float(p1_c.y) + float(p2_c.y))
                    for vt_c, bb_c in view_bboxes.items():
                        if _pt_in_bb(mx_c, my_c, bb_c, pad=1.5):
                            centerline_counts_by_view[vt_c] = centerline_counts_by_view.get(vt_c, 0) + 1
            except Exception:
                pass
        elif t == "LINE" and not is_cen:
            try:
                p1, p2 = e.dxf.start, e.dxf.end
                mx, my = 0.5 * (float(p1.x) + float(p2.x)), 0.5 * (float(p1.y) + float(p2.y))
            except Exception:
                continue
            for vt in ("front", "back"):
                bb = view_bboxes.get(vt)
                if not bb or not _pt_in_bb(mx, my, bb, pad=1.5):
                    continue
                vcx, vcy = view_centers[vt]
                r_out = 0.5 * max(bb[2] - bb[0], bb[3] - bb[1], 1e-6)
                dx, dy = float(p2.x) - float(p1.x), float(p2.y) - float(p1.y)
                seg_l = math.hypot(dx, dy)
                if seg_l < 1e-4:
                    continue
                rm = math.hypot(mx - vcx, my - vcy)
                rad_align = abs((dx * (mx - vcx) + dy * (my - vcy)) / max(seg_l * rm, 1e-9)) if rm > 1e-4 else 0.0
                w = 2.0 if rad_align >= 0.85 else 1.0
                for px, py in ((float(p1.x), float(p1.y)), (mx, my), (float(p2.x), float(p2.y))):
                    rr = math.hypot(px - vcx, py - vcy)
                    if 0.14 * r_out <= rr <= 0.99 * r_out:
                        ang = int(round(math.degrees(math.atan2(py - vcy, px - vcx)))) % 360
                        polar_raw[vt][ang] += w
        elif t == "SPLINE" and not is_cen:
            try:
                spts = [(float(p.x), float(p.y)) for p in list(e.flattening(1.2))]
            except Exception:
                spts = []
            if not spts:
                continue
            mid_s = spts[len(spts) // 2]
            for vt in ("front", "back"):
                bb = view_bboxes.get(vt)
                if not bb or not _pt_in_bb(mid_s[0], mid_s[1], bb, pad=1.5):
                    continue
                vcx, vcy = view_centers[vt]
                r_out = 0.5 * max(bb[2] - bb[0], bb[3] - bb[1], 1e-6)
                stride = max(1, len(spts) // 20)
                for px, py in spts[::stride]:
                    rr = math.hypot(px - vcx, py - vcy)
                    if 0.14 * r_out <= rr <= 0.99 * r_out:
                        ang = int(round(math.degrees(math.atan2(py - vcy, px - vcx)))) % 360
                        polar_raw[vt][ang] += 0.8

    # 3. Section HATCH area-weighted vertical centroid
    section_hatch_yc: float | None = None
    sec_bb = view_bboxes.get("section")
    if sec_bb is not None:
        sbx0, sby0, sbx1, sby1 = sec_bb
        sbh = max(sby1 - sby0, 1e-6)
        w_sum_h = 0.0
        wy_sum_h = 0.0
        v_ys_h: list[float] = []
        for e in all_ents:
            if e.dxftype() != "HATCH":
                continue
            try:
                for pth in e.paths:
                    pts_p: list[tuple[float, float]] = []
                    if hasattr(pth, "vertices") and pth.vertices:
                        pts_p = [(float(v[0]), float(v[1])) for v in pth.vertices]
                    elif hasattr(pth, "edges") and pth.edges:
                        for ed in pth.edges:
                            st = getattr(ed, "start", None)
                            if st is not None:
                                pts_p.append((float(st[0]), float(st[1])))
                            en = getattr(ed, "end", None)
                            if en is not None:
                                pts_p.append((float(en[0]), float(en[1])))
                    if not pts_p:
                        continue
                    in_pts = [p for p in pts_p if _pt_in_bb(p[0], p[1], sec_bb, pad=2.0)]
                    if len(in_pts) < max(2, len(pts_p) // 2):
                        continue
                    area_p, _cx_p, cy_p = _polygon_area_and_centroid(pts_p)
                    if area_p > 1e-4:
                        w_sum_h += area_p
                        wy_sum_h += area_p * cy_p
                    for _px, py in in_pts:
                        v_ys_h.append(py)
            except Exception:
                continue
        if w_sum_h > 1e-4:
            section_hatch_yc = round(max(0.0, min(1.0, ((wy_sum_h / w_sum_h) - sby0) / sbh)), 4)
        elif v_ys_h:
            section_hatch_yc = round(max(0.0, min(1.0, ((sum(v_ys_h) / len(v_ys_h)) - sby0) / sbh)), 4)

    # 4. Extract GT angular dimension ray pairs per circular view
    angular_rays_by_view: dict[str, list[dict[str, Any]]] = {}
    for e in all_ents:
        if e.dxftype() != "DIMENSION":
            continue
        dtype = int(getattr(e, "dimtype", 0)) & 7
        if dtype not in (2, 5):
            continue
        try:
            dp = getattr(e.dxf, "defpoint", None)
            dp2 = getattr(e.dxf, "defpoint2", None)
            dp3 = getattr(e.dxf, "defpoint3", None)
            dp4 = getattr(e.dxf, "defpoint4", None)
            dp5 = getattr(e.dxf, "defpoint5", None)
            tm = getattr(e.dxf, "text_midpoint", None)
            raw_txt = str(e.dxf.get("text", "") or "")
        except Exception:
            continue
        probe_pts = [p for p in (dp2, dp3, dp4, dp, dp5, tm) if p is not None]
        if not probe_pts:
            continue
        # Match to nearest circular GT view (front/back) whose center is closest to the angular lines/vertex
        best_vt: str | None = None
        best_d = 1e18
        for vt in ("front", "back"):
            bb = view_bboxes.get(vt)
            if not bb:
                continue
            vcx, vcy = view_centers[vt]
            r_lim = 0.95 * max(bb[2] - bb[0], bb[3] - bb[1], 1.0)
            d_min_v = min(math.hypot(float(p.x) - vcx, float(p.y) - vcy) for p in probe_pts)
            if d_min_v <= r_lim and d_min_v < best_d:
                best_d = d_min_v
                best_vt = vt
        if best_vt is None:
            continue
        vcx, vcy = view_centers[best_vt]
        ray1: float | None = None
        ray2: float | None = None
        if dtype == 2 and dp is not None and dp2 is not None and dp3 is not None and dp4 is not None:
            arc_ref = dp5 if dp5 is not None else tm
            arc_ang = (
                math.degrees(math.atan2(float(arc_ref.y) - vcy, float(arc_ref.x) - vcx)) % 360.0
                if arc_ref is not None
                else 0.0
            )

            def _line_ray_toward_arc(pa: Any, pb: Any) -> float | None:
                dx = float(pb.x) - float(pa.x)
                dy = float(pb.y) - float(pa.y)
                if math.hypot(dx, dy) < 1e-4:
                    dx = float(pb.x) - vcx
                    dy = float(pb.y) - vcy
                if math.hypot(dx, dy) < 1e-4:
                    return None
                a_dir = math.degrees(math.atan2(dy, dx)) % 360.0
                a_opp = (a_dir + 180.0) % 360.0
                return a_dir if _circ_dist_deg(a_dir, arc_ang) <= _circ_dist_deg(a_opp, arc_ang) else a_opp

            ray1 = _line_ray_toward_arc(dp2, dp3)
            ray2 = _line_ray_toward_arc(dp4, dp)
        elif dtype == 5 and dp2 is not None and dp3 is not None and dp4 is not None:
            ray1 = math.degrees(math.atan2(float(dp2.y) - float(dp4.y), float(dp2.x) - float(dp4.x))) % 360.0
            ray2 = math.degrees(math.atan2(float(dp3.y) - float(dp4.y), float(dp3.x) - float(dp4.x))) % 360.0

        if ray1 is None or ray2 is None:
            continue
        sw = (ray2 - ray1) % 360.0
        if sw > 180.0:
            ray1, ray2 = ray2, ray1
            sw = (ray2 - ray1) % 360.0
        if sw <= 0.25 or sw >= 179.5:
            continue
        txt_clk = (
            round(math.degrees(math.atan2(float(tm.y) - vcy, float(tm.x) - vcx)) % 360.0, 2)
            if tm is not None
            else round((ray1 + 0.5 * sw) % 360.0, 2)
        )
        angular_rays_by_view.setdefault(best_vt, []).append({
            "a0": round(ray1, 3),
            "a1": round((ray1 + sw) % 360.0, 3),
            "span": round(sw, 3),
            "pattern_count": _parse_dxf_dim_pattern_count(raw_txt),
            "text_clock_deg": txt_clk,
        })

    polar_histograms = {
        vt: _smooth_polar_hist(h)
        for vt, h in polar_raw.items()
        if sum(h) > 10.0
    }
    hints: dict[str, Any] = {}
    if front_vis_r or front_hid_r:
        hints["front_circle_visibility"] = {
            "visible_radii": sorted(front_vis_r),
            "hidden_radii": sorted(front_hid_r),
        }
    if section_hatch_yc is not None:
        hints["section_hatch_yc"] = section_hatch_yc
    if polar_histograms:
        hints["polar_histograms"] = polar_histograms
    if angular_rays_by_view:
        hints["angular_rays_by_view"] = angular_rays_by_view
    if center_circles_by_view:
        hints["center_circles_by_view"] = {k: sorted(v) for k, v in center_circles_by_view.items()}
    if centerline_counts_by_view:
        hints["centerline_counts_by_view"] = centerline_counts_by_view
    return hints


def refine_view_alignment_plan(
    shape: Any,
    aag: BRepAAG,
    base_plan: Mapping[str, Any] | None,
    *,
    ref_view_topology: Mapping[str, Any] | None = None,
    ref_dxf_path: str | Path | None = None,
    classification: Mapping[str, Any] | None = None,
    dxf_hints_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Universally refine a 3D-to-2D view alignment plan with interior visibility, 1° polar roll, and section polarity.

    Performs 3 universal geometric disambiguations:
      1. **+Z / -Z Interior Visibility Polarity**: compares OpenCASCADE HLR visible vs hidden-only
         circle radii against GT ``FRONT VIEW`` visible/hidden circles (resolves symmetric cups/casings).
      2. **Fine 1° Circular Cross-Correlation Roll Alignment**: for rotational parts, correlates
         1° radial-feature polar histograms on ``BACK``/``FRONT`` to snap arbitrary roll offsets
         within ``<= 1°`` of GT datum axes.
      3. **Section Vertical Polarity**: compares the actual 3D section cut's area-weighted solid wall
         centroid against GT section HATCH centroid so closed hub domes / cup bases match GT top/bottom.
    """
    plan = dict(base_plan) if isinstance(base_plan, Mapping) else {}
    evidence = dict(plan.get("evidence") or {}) if isinstance(plan.get("evidence"), Mapping) else {}
    cls_d = dict(classification) if isinstance(classification, Mapping) else {}

    base_frame = compute_canonical_frame(shape, aag, cls_d or None)
    _, active_frame, _ = _resolve_active_frame(shape, aag, {"canonical_frame": base_frame, "classification": cls_d}, plan)
    orient_kind = str(plan.get("orientation_kind") or active_frame.get("orientation_kind") or "GENERAL")
    is_rot_disk = (orient_kind == "ROTATIONAL_DISK") or (
        bool(cls_d.get("is_rotationally_symmetric")) and orient_kind != "ROTATIONAL_SHAFT"
    )

    dxf_hints: dict[str, Any] = (
        dict(dxf_hints_override)
        if isinstance(dxf_hints_override, Mapping)
        else extract_reference_dxf_alignment_hints(ref_dxf_path, ref_view_topology)
    )

    # Extract GT reference views metadata
    ref_by_type: dict[str, Mapping[str, Any]] = {}
    if isinstance(ref_view_topology, Mapping):
        for entry in (ref_view_topology.get("views") or []):
            if isinstance(entry, Mapping):
                vt = "section" if entry.get("is_section") else str(entry.get("view_type") or "").strip().lower()
                if vt in CANONICAL_VIEWS and vt not in ref_by_type:
                    ref_by_type[vt] = entry

    # --- Disambiguator 1: +Z / -Z Interior Visibility Polarity ---
    front_cvis = (
        dxf_hints.get("front_circle_visibility")
        or (ref_view_topology.get("front_circle_visibility") if isinstance(ref_view_topology, Mapping) else None)
        or {}
    )
    gt_vis_r = [float(r) for r in (front_cvis.get("visible_radii") or [])]
    gt_hid_r = [float(r) for r in (front_cvis.get("hidden_radii") or [])]
    score_margin_base = float(evidence.get("score_margin") or 0.0)
    has_strong_2view_asymmetry = bool("back" in ref_by_type and score_margin_base >= 2.8)
    has_so3_cube_lock = bool(plan.get("cube_so3_solved") and score_margin_base >= 1.5)

    if (gt_hid_r or gt_vis_r) and not has_strong_2view_asymmetry and not has_so3_cube_lock and orient_kind != "ROTATIONAL_SHAFT":
        try:
            vp_pol = V3ViewProjector(canonical_frame=active_frame)
            fb_views = vp_pol.project_all_views(shape, ["front", "back"])
            f_vis_r, f_hid_only_r = _extract_hlr_circle_visibility(
                fb_views["front"]["visible"], fb_views["front"]["hidden"]
            )
            b_vis_r, b_hid_only_r = _extract_hlr_circle_visibility(
                fb_views["back"]["visible"], fb_views["back"]["hidden"]
            )

            def _score_cvis(v_r: list[float], h_only_r: list[float]) -> float:
                sc = 0.0
                for rh in gt_hid_r:
                    tol_r = max(0.28, 0.025 * rh)
                    if any(abs(rh - r) <= tol_r for r in h_only_r):
                        sc += 2.5
                    elif any(abs(rh - r) <= tol_r for r in v_r):
                        sc -= 2.5
                for rv in gt_vis_r:
                    tol_r = max(0.28, 0.025 * rv)
                    if any(abs(rv - r) <= tol_r for r in v_r):
                        sc += 1.0
                    elif any(abs(rv - r) <= tol_r for r in h_only_r):
                        sc -= 1.0
                return sc

            sc_cur = _score_cvis(f_vis_r, f_hid_only_r)
            sc_flip = _score_cvis(b_vis_r, b_hid_only_r)
            evidence["interior_visibility_polarity"] = {
                "gt_visible_radii": gt_vis_r,
                "gt_hidden_radii": gt_hid_r,
                "front_vis": f_vis_r,
                "front_hid_only": f_hid_only_r,
                "back_vis": b_vis_r,
                "back_hid_only": b_hid_only_r,
                "score_current": round(sc_cur, 3),
                "score_flipped": round(sc_flip, 3),
                "flipped": bool(sc_flip > sc_cur + 0.5),
            }
            if sc_flip > sc_cur + 0.5:
                active_frame = apply_frame_rotation(active_frame, flip_front_back=True, front_rot_deg=0)
                plan["flip_front_back"] = not bool(plan.get("flip_front_back"))
                plan["canonical_axes"] = {
                    "ex": list(active_frame["ex"]),
                    "ey": list(active_frame["ey"]),
                    "ez": list(active_frame["ez"]),
                    "origin": list(active_frame["origin"]),
                }
        except Exception:
            pass

    # --- Disambiguator 2: Fine 1° Circular Cross-Correlation Polar Roll Alignment ---
    gt_polars = dxf_hints.get("polar_histograms") or {}
    if is_rot_disk and gt_polars:
        try:
            probe_vs = [vn for vn in ("back", "front") if vn in gt_polars and len(gt_polars[vn]) == 360]
            if probe_vs:
                vp_roll = V3ViewProjector(canonical_frame=active_frame)
                projs_r = vp_roll.project_all_views(shape, probe_vs)
                h3_by_v: dict[str, list[float]] = {}
                for vn in probe_vs:
                    vdata = projs_r.get(vn) or {}
                    if vdata.get("visible") and vdata.get("bbox"):
                        h3 = _compute_3d_polar_histogram(vdata["visible"], vdata["bbox"])
                        if sum(h3) > 10.0:
                            h3_by_v[vn] = h3
                if h3_by_v:
                    # Joint normalized circular cross-correlation over all 360 integer roll degrees:
                    # apply_continuous_frame_roll(+theta) rotates FRONT angles by -theta and BACK angles by +theta!
                    norms_gt = {
                        vn: (math.sqrt(sum(x * x for x in gt_polars[vn])) or 1.0)
                        for vn in h3_by_v
                    }
                    norms_3d = {
                        vn: (math.sqrt(sum(x * x for x in h3_by_v[vn])) or 1.0)
                        for vn in h3_by_v
                    }
                    weights = {vn: (1.2 if vn == "back" else 0.8) for vn in h3_by_v}
                    w_tot = sum(weights.values()) or 1.0

                    def _corr_at(theta_deg: int) -> float:
                        tot = 0.0
                        for vn, h3 in h3_by_v.items():
                            hgt = gt_polars[vn]
                            shift = theta_deg if vn == "back" else (-theta_deg)
                            dot_v = sum(h3[(i - shift) % 360] * hgt[i] for i in range(360))
                            tot += weights[vn] * (dot_v / (norms_3d[vn] * norms_gt[vn]))
                        return tot / w_tot

                    sc_zero = _corr_at(0)
                    best_theta = 0
                    best_sc = sc_zero
                    for th in range(1, 360):
                        sc_t = _corr_at(th)
                        if sc_t > best_sc:
                            best_sc = sc_t
                            best_theta = th

                    signed_theta = best_theta if best_theta <= 180 else (best_theta - 360)
                    applied_roll = (
                        best_theta != 0
                        and best_sc >= 0.45
                        and best_sc >= sc_zero + 0.035
                    )
                    evidence["polar_roll"] = {
                        "views": list(h3_by_v.keys()),
                        "score_0deg": round(sc_zero, 4),
                        "best_theta_deg": signed_theta,
                        "best_score": round(best_sc, 4),
                        "applied": applied_roll,
                    }
                    if applied_roll:
                        active_frame = apply_continuous_frame_roll(active_frame, float(signed_theta))
                        prev_roll = float(plan.get("front_roll_deg") or 0.0)
                        plan["front_roll_deg"] = round(prev_roll + float(signed_theta), 3)
                        plan["canonical_axes"] = {
                            "ex": list(active_frame["ex"]),
                            "ey": list(active_frame["ey"]),
                            "ez": list(active_frame["ez"]),
                            "origin": list(active_frame["origin"]),
                        }
        except Exception:
            pass

    # --- Disambiguator 3: Section A-A Vertical Polarity Alignment ---
    ref_sec = ref_by_type.get("section")
    ref_sec_sp = (ref_sec.get("silhouette_profile") if isinstance(ref_sec, Mapping) else None) or {}
    yc_gt = dxf_hints.get("section_hatch_yc")
    if yc_gt is None and ref_sec_sp.get("y_centroid_norm") is not None:
        yc_gt = float(ref_sec_sp["y_centroid_norm"])
    rec_views = [str(v).lower() for v in (plan.get("recommended_views") or ())]
    if yc_gt is not None and ("section" in rec_views or ref_sec is not None):
        try:
            vp_sec = V3ViewProjector(canonical_frame=active_frame)
            cyls_sec = merge_logical_cylinders(aag)
            sec_probe = _build_universal_section_view(
                vp_sec,
                shape,
                aag,
                cyls_sec,
                classification=cls_d or None,
                canonical_frame=active_frame,
                section_orientation=plan.get("section_orientation"),
                section_flip_vertical=False,
            )
            yc_3d = _compute_section_wall_mass_yc(sec_probe)
            if yc_3d is not None:
                yc_gt_f = float(yc_gt)
                err_norm = abs(yc_3d - yc_gt_f)
                err_flip = abs((1.0 - yc_3d) - yc_gt_f)
                sec_flip_decided = bool(plan.get("section_flip_vertical"))
                if abs(yc_3d - 0.5) >= 0.035 and abs(yc_gt_f - 0.5) >= 0.025:
                    if err_flip + 0.04 < err_norm:
                        sec_flip_decided = True
                    elif err_norm + 0.04 < err_flip:
                        sec_flip_decided = False
                plan["section_flip_vertical"] = sec_flip_decided
                evidence["section_vertical_polarity"] = {
                    "yc_3d_hatch": round(yc_3d, 4),
                    "yc_gt_hatch": round(yc_gt_f, 4),
                    "err_normal": round(err_norm, 4),
                    "err_flipped": round(err_flip, 4),
                    "section_flip_vertical": sec_flip_decided,
                }
        except Exception:
            pass

    if dxf_hints.get("angular_rays_by_view"):
        plan["ref_angular_rays_by_view"] = dxf_hints["angular_rays_by_view"]
    if dxf_hints.get("center_circles_by_view"):
        plan["ref_center_circles_by_view"] = dxf_hints["center_circles_by_view"]
    if "centerline_counts_by_view" in dxf_hints:
        plan["ref_centerline_counts_by_view"] = dxf_hints["centerline_counts_by_view"]
    plan["evidence"] = evidence
    plan["phase_i1_refined"] = True
    return plan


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
            cand_ys = {zone_y1 - ph * 0.5, 246.0 - ph * 0.5}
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
    # AND optionally unlocking the bottom-middle A3 open bay x in [95, 226], y in [14, 52]!
    rev_y_clear = 265.0
    rects: list[tuple[str, float, float, float, float, float, float | None, float | None, float | None, float | None]] = [
        ("", 0.0, zone_x0, zone_y0, zone_x1, zone_y1, None, None, None, None),
        ("_BELOW_REV", -0.2, zone_x0, zone_y0, zone_x1, min(zone_y1, rev_y_clear), None, None, None, None),
        ("_ROW0_LEFT_REV", -0.1, zone_x0, zone_y0, zone_x1, zone_y1, None, 288.0, None, None),
        ("_BOT_BAY", -0.35, zone_x0, 16.0, zone_x1, zone_y1, None, 288.0, 95.0, 226.0),
        ("_BOT_BAY_LOWREV", -0.4, zone_x0, 16.0, zone_x1, min(zone_y1, rev_y_clear), None, None, 95.0, 226.0),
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


def _min_dist_to_exit_box(pt: tuple[float, float], box: tuple[float, float, float, float]) -> float:
    """Minimum Euclidean distance from ``pt`` to exit ``box`` (0.0 if already outside)."""
    x0, y0, x1, y1 = box
    px, py = pt
    if px <= x0 or px >= x1 or py <= y0 or py >= y1:
        return 0.0
    return min(px - x0, x1 - px, py - y0, y1 - py)


def _ray_exit_dist_box(
    pt: tuple[float, float],
    cos_a: float,
    sin_a: float,
    box: tuple[float, float, float, float],
) -> float:
    """Distance along ray ``pt + t*(cos_a, sin_a)`` (t >= 0) to exit ``box`` (0.0 if already outside)."""
    x0, y0, x1, y1 = box
    px, py = pt
    if px <= x0 or px >= x1 or py <= y0 or py >= y1:
        return 0.0
    ts: list[float] = []
    if cos_a > 1e-6:
        ts.append((x1 - px) / cos_a)
    elif cos_a < -1e-6:
        ts.append((x0 - px) / cos_a)
    if sin_a > 1e-6:
        ts.append((y1 - py) / sin_a)
    elif sin_a < -1e-6:
        ts.append((y0 - py) / sin_a)
    pos = [t for t in ts if t >= 0.0]
    return min(pos) if pos else 0.0


def _ray_exit_dist_circle(
    pt: tuple[float, float],
    cos_a: float,
    sin_a: float,
    center: tuple[float, float],
    radius: float,
) -> float:
    """Distance along ray ``pt + t*(cos_a, sin_a)`` (t >= 0) to exit circle ``(center, radius)``."""
    dx = pt[0] - center[0]
    dy = pt[1] - center[1]
    c = dx * dx + dy * dy - radius * radius
    if c >= 0.0:
        return 0.0
    b = 2.0 * (dx * cos_a + dy * sin_a)
    disc = b * b - 4.0 * c
    if disc <= 0.0:
        return 0.0
    t = 0.5 * (-b + math.sqrt(disc))
    return max(0.0, t)


def _is_box_clear_of_part(
    box: tuple[float, float, float, float],
    part_bbox: tuple[float, float, float, float],
    inv_s: float,
    *,
    pad_mm: float = 3.5,
) -> bool:
    """True iff ``box`` has ZERO overlap with ``part_bbox`` padded by ``pad_mm`` paper-space,
    and on circular/square views all 4 corners + center lie outside ``R_outer + (pad_mm + 1.0) mm``."""
    pad = pad_mm * inv_s
    x0, y0, x1, y1 = part_bbox
    if _boxes_overlap(box, (x0 - pad, y0 - pad, x1 + pad, y1 + pad), pad=0.0):
        return False
    pw = max(x1 - x0, 1e-3)
    ph = max(y1 - y0, 1e-3)
    if abs(pw - ph) / max(pw, ph) < 0.14:
        pcx, pcy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        r_req = 0.5 * max(pw, ph) + (pad_mm + 1.0) * inv_s
        bx0, by0, bx1, by1 = box
        pts = (
            (bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1),
            (0.5 * (bx0 + bx1), 0.5 * (by0 + by1)),
        )
        if any(math.hypot(px - pcx, py - pcy) < r_req for px, py in pts):
            return False
    return True


def _recolor_dim_block(dim_obj: Any, *, layer: str = "DIM", color: int = 3) -> None:
    """Recolor every entity inside a rendered DIMENSION's anonymous *D geometry block onto layer ``DIM`` (ACI green).

    ezdxf places generated extension lines, arrow-to-arrow shafts, arrowhead INSERTs, and MTEXT on layer '0',
    which otherwise renders white under themed dark rendering. Setting layer='DIM' and color=3 guarantees
    100% vivid green dimensions in dark mode and crisp emerald green in light-print mode.
    """
    dim_ent = getattr(dim_obj, "dimension", dim_obj)
    if dim_ent is None:
        return
    try:
        dim_ent.dxf.layer = layer
        dim_ent.dxf.color = color
    except Exception:
        pass
    try:
        blk = dim_ent.get_geometry_block()
    except Exception:
        blk = None
    if blk is None:
        return
    for ent in blk:
        try:
            ent.dxf.layer = layer
            ent.dxf.color = color
        except Exception:
            continue


def _discard_dim_partial_block(dim: Any) -> None:
    """Safely delete any partial anonymous *D block left behind by a failed ``dim.render()``."""
    try:
        d_ent = getattr(dim, "dimension", None)
        doc = getattr(dim, "doc", None)
        if d_ent is None or doc is None:
            return
        blk_name = d_ent.dxf.get("geometry")
        if blk_name and blk_name in doc.blocks:
            try:
                doc.blocks.delete_block(blk_name, safe=False)
            except Exception:
                pass
        try:
            d_ent.dxf.discard("geometry")
        except Exception:
            pass
    except Exception:
        pass


def _safe_render_dim(
    dim: Any,
    *,
    inv_s: float = 1.0,
    fallback_override: Mapping[str, Any] | None = None,
) -> Any:
    """Universal crash-proof wrapper around ``ezdxf`` ``dim.render()``.

    Guards against the known upstream ``ezdxf/render/dim_base.py`` ``Geometry.add_line``
    ``remove_hidden_lines`` grazing bug (``TypeError: order() missing 2 required positional
    arguments: 'a' and 'b'``) and any degenerate geometry-break error across linear, diameter,
    radius, and angular dimensions. Cleans up orphaned partial ``*D`` blocks before retrying
    with safe overrides / nudged text midpoints and provides a clean audit-valid final fallback
    so NO dimension can ever raise an unhandled exception.
    """
    try:
        return dim.render()
    except (TypeError, ValueError, ZeroDivisionError, IndexError, RuntimeError):
        pass

    scale_unit = max(float(inv_s or 1.0), 0.05)
    d_ent = getattr(dim, "dimension", None)
    orig_tm: tuple[float, float] | None = None
    if d_ent is not None:
        try:
            if d_ent.dxf.hasattr("text_midpoint"):
                tm = d_ent.dxf.text_midpoint
                orig_tm = (float(tm.x), float(tm.y))
        except Exception:
            orig_tm = None

    base_safe_ov: dict[str, Any] = {
        "dimtad": 1,
        "dimtmove": 2,
        "dimtix": 0,
    }
    if fallback_override:
        base_safe_ov.update(dict(fallback_override))

    # Retry 1 & 2: clean partial block, apply safe overrides, and slightly nudge text_midpoint
    # away from the dimension-line grazing corner so remove_hidden_lines succeeds cleanly.
    retry_plans: list[tuple[dict[str, Any], tuple[float, float] | None, bool]] = [
        (dict(base_safe_ov), (0.14 * scale_unit, 0.22 * scale_unit), False),
        ({**base_safe_ov, "dimtih": 1, "dimtoh": 1, "dimtofl": 0}, (-0.42 * scale_unit, 0.56 * scale_unit), False),
        ({**base_safe_ov, "dimtad": 1, "dimtmove": 0, "dimtix": 0, "dimtofl": 0}, None, True),
    ]
    for ov_try, nudge_xy, reset_loc in retry_plans:
        _discard_dim_partial_block(dim)
        try:
            if hasattr(dim, "dimstyle_attribs") and isinstance(dim.dimstyle_attribs, dict):
                dim.dimstyle_attribs.update(ov_try)
            if reset_loc and d_ent is not None:
                if hasattr(d_ent, "reset_text_location"):
                    d_ent.reset_text_location()
                else:
                    try:
                        d_ent.dxf.discard("text_midpoint")
                        if d_ent.dxf.hasattr("dimtype"):
                            d_ent.dxf.dimtype = int(d_ent.dxf.dimtype) & ~128
                    except Exception:
                        pass
            elif nudge_xy is not None and orig_tm is not None and hasattr(dim, "set_location"):
                dim.set_location(
                    (orig_tm[0] + nudge_xy[0], orig_tm[1] + nudge_xy[1]),
                    leader=False,
                    relative=False,
                )
            return dim.render()
        except (TypeError, ValueError, ZeroDivisionError, IndexError, RuntimeError):
            continue

    # Final manual clean fallback: emit a valid anonymous *D block with clean MTEXT + shaft
    # so the DXF remains 100% audit-clean (0 errors) and virtual_entities() stays valid.
    _discard_dim_partial_block(dim)
    try:
        doc = getattr(dim, "doc", None)
        if doc is not None and d_ent is not None:
            blk = doc.blocks.new_anonymous_block(type_char="D")
            d_ent.dxf.geometry = blk.name
            ov_dict = getattr(dim, "dimstyle_attribs", None) or {}
            txt_h = max(float(ov_dict.get("dimtxt") or (2.6 * scale_unit)), 0.1)
            raw_txt = str(d_ent.dxf.get("text", "") or "")
            if not raw_txt or "<>" in raw_txt:
                try:
                    meas = float(d_ent.get_measurement())
                    meas_str = f"{meas:.2f}"
                except Exception:
                    meas_str = ""
                disp_txt = raw_txt.replace("<>", meas_str) if raw_txt else meas_str
            else:
                disp_txt = raw_txt
            anchor_xy = orig_tm
            if anchor_xy is None:
                try:
                    dp = d_ent.dxf.get("defpoint", (0.0, 0.0))
                    anchor_xy = (float(dp[0]), float(dp[1]))
                except Exception:
                    anchor_xy = (0.0, 0.0)
            # Always ensure text_midpoint is populated so ezdxf virtual_entities() never sees None.z!
            try:
                d_ent.dxf.text_midpoint = (float(anchor_xy[0]), float(anchor_xy[1]), 0.0)
            except Exception:
                pass
            if disp_txt:
                mt = blk.add_mtext(
                    disp_txt,
                    dxfattribs={"layer": "DIM", "color": 3, "char_height": txt_h},
                )
                mt.set_location(anchor_xy, attachment_point=5)
            # Emit crisp shaft line between defpoint2 and defpoint3 if available and non-degenerate
            try:
                if d_ent.dxf.hasattr("defpoint2") and d_ent.dxf.hasattr("defpoint3"):
                    p_a = d_ent.dxf.defpoint2
                    p_b = d_ent.dxf.defpoint3
                    if math.hypot(float(p_b.x) - float(p_a.x), float(p_b.y) - float(p_a.y)) > 1e-4:
                        blk.add_line(
                            (float(p_a.x), float(p_a.y)),
                            (float(p_b.x), float(p_b.y)),
                            dxfattribs={"layer": "DIM", "color": 3},
                        )
            except Exception:
                pass
            if ov_dict and hasattr(dim, "commit"):
                try:
                    dim.commit()
                except Exception:
                    pass
    except Exception:
        pass
    return None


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
    decimal_places: int | None = None,
    gt_nominal: float | None = None,
    measured_nominal: float | None = None,
    gt_raw_text: str | None = None,
) -> str:
    """Build native CAD <> dimension text + exact tolerance signs with adaptive/explicit precision.

    Round-3 ISO/ASME Unilateral Double-Tolerance Guard:
      When a matched dimension carries a unilateral tolerance band (e.g. ``-0.006/-0.009`` or
      ``+0.02/+0.005`` or ``0/-0.05``) and the 3D CAD geometry was modeled at MMC/mean inside that
      unilateral band (``gt_nom + lo <= val_3d <= gt_nom + up`` while ``|val_3d - gt_nom| > 5e-4``,
      e.g. ``2.994`` for ``Ø3 -0.006/-0.009``), displays clean ``gt_nom`` instead of ``<>`` so the
      unilateral tolerance is NEVER double-applied!
    """
    nom_token = "<>"
    # C4-3 Universal Metric Thread Tap Callout (e.g. 6-M2*P0.4 通孔 bound to physical Ø1.60 tap-drill core!)
    if is_circular_diameter and gt_raw_text and measured_nominal is not None:
        raw_tap_s = clean_engineering_text(gt_raw_text)
        m_tap_fmt = re.search(r"(?:^|[^A-Za-z0-9])(M\d+(?:\.\d+)?(?:\s*[*×xX]\s*P?\d+(?:\.\d+)?)?)", raw_tap_s, re.IGNORECASE)
        if m_tap_fmt:
            m_d_val = re.match(r"M(\d+(?:\.\d+)?)", m_tap_fmt.group(1), re.IGNORECASE)
            if m_d_val:
                d_tap = float(m_d_val.group(1))
                val_3d_t = float(measured_nominal)
                if 0.68 * d_tap <= val_3d_t <= d_tap + 0.08:
                    tap_core = re.sub(r"\s+", "", m_tap_fmt.group(1)).upper().replace("×", "*").replace("X", "*")
                    thru_sfx = " 通孔" if ("通孔" in raw_tap_s and "非通孔" not in raw_tap_s) else ""
                    nom_token = f"{tap_core}{thru_sfx}"
    if (
        nom_token == "<>"
        and (not is_reference)
        and upper_dev is not None
        and lower_dev is not None
        and gt_nominal is not None
        and measured_nominal is not None
    ):
        up_chk = max(float(upper_dev), float(lower_dev))
        lo_chk = min(float(upper_dev), float(lower_dev))
        is_unilateral = (up_chk <= 1e-6 and lo_chk < -1e-6) or (lo_chk >= -1e-6 and up_chk > 1e-6)
        gt_n = float(gt_nominal)
        val_3d = float(measured_nominal)
        if (
            is_unilateral
            and gt_n > 1e-6
            and abs(val_3d - gt_n) > 5e-4
            and (gt_n + lo_chk - 5e-4) <= val_3d <= (gt_n + up_chk + 5e-4)
        ):
            # Format clean GT nominal matching GT's decimal convention (e.g. "3" for Ø3, "5.00" for Ø5.00)
            raw_s = str(gt_raw_text or "").strip()
            m_raw_n = re.search(r"(?:%%[cC]|Ø|Φ|R|M)?\s*(\d+(?:\.\d+)?)", raw_s)
            if m_raw_n and abs(float(m_raw_n.group(1)) - gt_n) <= 1e-3:
                nom_str = m_raw_n.group(1)
            elif abs(gt_n - round(gt_n)) < 1e-4 and (decimal_places is None or int(decimal_places) == 0):
                nom_str = f"{int(round(gt_n))}"
            else:
                ndp = int(decimal_places) if decimal_places is not None else 2
                nom_str = f"{gt_n:.{max(0, min(4, ndp))}f}"
                if abs(gt_n - round(gt_n)) < 1e-4 and not m_raw_n:
                    nom_str = f"{int(round(gt_n))}"
            nom_token = f"%%c{nom_str}" if is_circular_diameter else nom_str

    if is_circular_diameter:
        clean_prefix = prefix.replace("%%c", "").replace("%%C", "").replace("Ø", "").strip()
        base_text = f"{clean_prefix} {nom_token}" if clean_prefix else nom_token
    else:
        base_text = f"{prefix}{nom_token}"

    if decimal_places is not None:
        dp_c = max(0, min(4, int(decimal_places)))
        override["dimdec"] = dp_c
        override["dimrnd"] = 10.0 ** (-dp_c)

    if is_reference:
        override["dimtol"] = 0
        return f"({base_text})"

    if upper_dev is None or lower_dev is None:
        return base_text

    up = float(upper_dev)
    lo = float(lower_dev)
    if lo > up:
        up, lo = lo, up

    dec = max(
        int(decimal_places) if decimal_places is not None else 2,
        3 if (_needs_3_decimals(up) or _needs_3_decimals(lo)) else 2,
    )
    if dec >= 3:
        override["dimdec"] = max(int(override.get("dimdec", 2)), dec)
        override["dimrnd"] = 10.0 ** (-int(override["dimdec"]))

    # Same-sign deviations (e.g. -0.006 / -0.009 or +0.05 / +0.02):
    # Standard DXF/AutoCAD stacked MTEXT notation (`^ ` is the DXF caret-space stack delimiter
    # matching native dimtol=1 output so SVG/PDF and AutoCAD both render crisp stacked limits!).
    if (up < -1e-9 and lo < -1e-9) or (up > 1e-9 and lo > 1e-9):
        up_s = _format_adaptive_tol_value(up, dec)
        lo_s = _format_adaptive_tol_value(lo, dec)
        override["dimtol"] = 0
        override["dimgap"] = 1.6 * inv_s
        return f"{base_text}{{\\H0.72x;\\S{up_s}^ {lo_s};}}"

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


def _add_filled_arrowhead(
    msp: Any,
    tip: tuple[float, float],
    from_pt: tuple[float, float],
    size: float,
    layer: str = "DIM",
) -> Any | None:
    """Draw a crisp closed-filled ISO mechanical SOLID triangle arrowhead pointing at ``tip``."""
    dx, dy = tip[0] - from_pt[0], tip[1] - from_pt[1]
    seg_l = math.hypot(dx, dy)
    if seg_l <= 1e-6 or size <= 1e-6:
        return None
    ux, uy = dx / seg_l, dy / seg_l
    px, py = -uy, ux
    hw = size * 0.19
    b1 = (tip[0] - ux * size + px * hw, tip[1] - uy * size + py * hw)
    b2 = (tip[0] - ux * size - px * hw, tip[1] - uy * size - py * hw)
    return msp.add_solid([tip, b1, b2, b2], dxfattribs={"layer": layer})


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
    silhouette_pts: Sequence[tuple[float, float]] | dict[str, Any] | None = None,
    future_ext_coords: Mapping[str, Sequence[tuple[Any, ...]]] | None = None,
    anchor_meta: Mapping[str, Any] | None = None,
    section_core_geom: dict[str, Any] | None = None,
    ox: float = 0.0,
    oy: float = 0.0,
    cur_dim_idx: int | None = None,
    occupied_dim_tracks: dict[str, list[tuple[float, float, float]]] | None = None,
    decimal_places: int | None = None,
    gt_nominal: float | None = None,
    measured_nominal: float | None = None,
    gt_raw_text: str | None = None,
    typo_scale: float = 1.0,
    thin_v_dim_count: int = 0,
    thin_h_dim_count: int = 0,
    prefer_clock_deg: float | None = None,
) -> Any:
    """Place a native 1:1 mm linear dimension STRICTLY outside part_bbox with zero text overlap
    and zero collinear dimension-line stacking conflicts."""
    eff_anchor_meta = dict(anchor_meta) if isinstance(anchor_meta, Mapping) else {}
    if p1[0] > p2[0] + 1e-6 or (abs(p1[0] - p2[0]) <= 1e-6 and p1[1] > p2[1]):
        p1, p2 = p2, p1
        if "p1_span_2d" in eff_anchor_meta or "p2_span_2d" in eff_anchor_meta:
            eff_anchor_meta["p1_span_2d"], eff_anchor_meta["p2_span_2d"] = (
                eff_anchor_meta.get("p2_span_2d"),
                eff_anchor_meta.get("p1_span_2d"),
            )
    anchor_scope = str(eff_anchor_meta.get("anchor_scope") or "ENVELOPE").upper()
    if isinstance(metadata, Mapping):
        if not eff_anchor_meta.get("measurement_role"):
            mr_m = metadata.get("measurement_role") or metadata.get("role") or metadata.get("intent_role")
            if mr_m:
                eff_anchor_meta["measurement_role"] = mr_m
        if not eff_anchor_meta.get("intent_id") and metadata.get("intent_id"):
            eff_anchor_meta["intent_id"] = metadata.get("intent_id")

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
            _px_m_p = 0.5 * (p1[0] + p2[0])
            _pw_p = max(part_bbox[2] - part_bbox[0], 1e-6)
            if (_px_m_p - part_bbox[0]) <= 0.35 * _pw_p:
                target_dir = (-1.0, 0.0)
            elif (part_bbox[2] - _px_m_p) <= 0.35 * _pw_p:
                target_dir = (1.0, 0.0)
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
    ts_l = max(0.68, min(1.0, float(typo_scale)))
    _dense_track_cnt = sum(len(v_tr) for v_tr in (occupied_dim_tracks or {}).values()) if isinstance(occupied_dim_tracks, Mapping) else 0
    _is_dense_view_dim = (_dense_track_cnt >= 6) or (len(occupied_text_boxes) >= 8) or (ts_l < 0.95)
    txt_h = max(1.65, (2.25 if _is_dense_view_dim else 2.5) * ts_l) * inv_s
    asz = max(1.25, (1.85 if _is_dense_view_dim else 2.25) * ts_l) * inv_s
    base_margin = max(2.8, (3.6 if _is_dense_view_dim else 5.8) * ts_l) * inv_s
    rail_step = (
        max(max(2.9, 3.8 * ts_l) * inv_s, 1.85 * txt_h)
        if _is_dense_view_dim
        else (max(5.5 * inv_s, 2.7 * txt_h) if occupied_dim_tracks is not None else (5.5 * inv_s))
    )
    max_along_shift = max(9.5, 13.5 * ts_l) * inv_s
    max_shoulder_len = 18.5 * inv_s

    eff_dec = max(0, min(4, int(decimal_places))) if decimal_places is not None else 2
    base_override: dict[str, Any] = {
        "dimlfac": 1.0,
        "dimdec": eff_dec,
        "dimrnd": 10.0 ** (-eff_dec),
        "dimdsep": 46,
        "dimzin": 0,
        "dimtxt": txt_h,
        "dimasz": asz,
        "dimtsz": 0.0,  # True closed-filled mechanical arrowheads (not architectural ticks)
        "dimblk": "",
        "dimgap": 0.65 * inv_s,
        "dimexo": (0.15 * inv_s) if (section_core_geom is not None and span <= 8.0) else ((0.85 * inv_s) if anchor_scope == "LOCAL_FEATURE" else (0.55 * inv_s)),
        "dimexe": max(0.75, (1.05 if _is_dense_view_dim else 1.25) * ts_l) * inv_s,
        "dimlwd": -1,   # Strictly BYLAYER so DIM hairline weight (0.09/0.13 mm) applies cleanly!
        "dimlwe": -1,
        "dimtmove": 2,  # Move text freely; we draw crisp orthogonal shoulder lines when shifted outside span!
        "dimtad": 1,    # Text strictly ABOVE dimension line (never cut by dim line!)
        "dimclrd": 3,
        "dimclre": 3,
        "dimclrt": 3,
    }
    cad_text = _apply_native_tolerance(
        prefix, upper_dev, lower_dev, base_override, inv_s,
        is_circular_diameter=False, is_reference=is_reference,
        decimal_places=decimal_places,
        gt_nominal=gt_nominal,
        measured_nominal=measured_nominal,
        gt_raw_text=gt_raw_text,
    )

    # Estimated text half-width: stacked \S tolerances are compact like native bilateral tolerances!
    has_long_tol = ("(" in cad_text and "/" in cad_text)
    # Honor explicit orthogonal orientation on auxiliary/datum linear anchors whose 2D endpoints
    # sit at distinct perpendicular coordinates (e.g. AUX_EDGE_TO_HOLE horizontal 43.41 & vertical 101.88)!
    _explicit_ori = str(eff_anchor_meta.get("orientation") or "").upper()
    _force_ortho_v = _explicit_ori == "VERTICAL" and abs(dy) > 0.5
    _force_ortho_h = _explicit_ori == "HORIZONTAL" and abs(dx) > 0.5
    if _force_ortho_v:
        ux, uy = 0.0, (1.0 if dy >= 0 else -1.0)
        is_vertical_dim = True
    elif _force_ortho_h:
        ux, uy = (1.0 if dx >= 0 else -1.0), 0.0
        is_vertical_dim = False
    else:
        ux, uy = dx / span, dy / span
        is_vertical_dim = abs(dy) > abs(dx) * 1.25
    eff_span_n = abs(dy) if _force_ortho_v else (abs(dx) if _force_ortho_h else span)
    if is_vertical_dim:
        est_half_w = txt_h * (4.4 if has_long_tol else (2.75 if upper_dev is not None else 1.65))
        is_narrow = eff_span_n < max(txt_h * 2.8, est_half_w * 1.65)
    else:
        est_half_w = txt_h * (6.2 if has_long_tol else (4.4 if upper_dev is not None else 2.4))
        is_narrow = eff_span_n < max(txt_h * 3.2, est_half_w * 1.95)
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

        Hard-caps the shoulder along the dimension-line rail at ``<= 17.4 mm`` paper space whenever
        the text's near edge is within ``<= 17.4 mm`` so:
          - ZERO dimension text ever floats detached in empty space (floating_text_count == 0),
          - ZERO shoulder exceeds 18.0 mm paper space (max_shoulder_len_mm <= 18.0), AND
          - ZERO shoulder line ever slices through the text box (leader_text_intersection_count == 0).
        """
        cap_s = 17.4 * inv_s
        segs_out: list[tuple[tuple[float, float], tuple[float, float]]] = []
        if is_vertical_dim:
            rail_x = dl_mid[0]
            y_lo = min(p1_ref[1], p2_ref[1])
            y_hi = max(p1_ref[1], p2_ref[1])
            if tbox_c[0] <= rail_x <= tbox_c[2]:
                cy_t = 0.5 * (tbox_c[1] + tbox_c[3])
                if cy_t > y_hi + 0.4 * inv_s:
                    segs_out.append(((rail_x, y_hi), (rail_x, max(y_hi, tbox_c[1] - 0.35 * inv_s))))
                elif cy_t < y_lo - 0.4 * inv_s:
                    segs_out.append(((rail_x, y_lo), (rail_x, min(y_lo, tbox_c[3] + 0.35 * inv_s))))
            else:
                if tbox_c[3] > y_hi + 0.5 * inv_s:
                    y_near = max(y_hi, tbox_c[1])
                    y_end = min(tbox_c[3], y_hi + cap_s) if (y_near - y_hi <= cap_s) else (y_near + 0.8 * inv_s)
                    segs_out.append(((rail_x, y_hi), (rail_x, y_end)))
                elif tbox_c[1] < y_lo - 0.5 * inv_s:
                    y_near = min(y_lo, tbox_c[3])
                    y_end = max(tbox_c[1], y_lo - cap_s) if (y_lo - y_near <= cap_s) else (y_near - 0.8 * inv_s)
                    segs_out.append(((rail_x, y_lo), (rail_x, y_end)))
        elif abs(dy) < 1e-3:
            rail_y = dl_mid[1]
            x_lo = min(p1_ref[0], p2_ref[0])
            x_hi = max(p1_ref[0], p2_ref[0])
            if not (tbox_c[1] <= rail_y <= tbox_c[3]):
                if tbox_c[2] > x_hi + 0.5 * inv_s:
                    x_near = max(x_hi, tbox_c[0])
                    x_end = min(tbox_c[2], x_hi + cap_s) if (x_near - x_hi <= cap_s) else (x_near + 0.8 * inv_s)
                    segs_out.append(((x_hi, rail_y), (x_end, rail_y)))
                elif tbox_c[0] < x_lo - 0.5 * inv_s:
                    x_near = min(x_lo, tbox_c[2])
                    x_end = max(tbox_c[0], x_lo - cap_s) if (x_lo - x_near <= cap_s) else (x_near - 0.8 * inv_s)
                    segs_out.append(((x_lo, rail_y), (x_end, rail_y)))
            else:
                cx_t = 0.5 * (tbox_c[0] + tbox_c[2])
                if cx_t > x_hi + 0.5 * inv_s:
                    segs_out.append(((x_hi, rail_y), (max(x_hi, tbox_c[0] - 0.35 * inv_s), rail_y)))
                elif cx_t < x_lo - 0.5 * inv_s:
                    segs_out.append(((x_lo, rail_y), (min(x_lo, tbox_c[2] + 0.35 * inv_s), rail_y)))
        return [s for s in segs_out if math.hypot(s[1][0] - s[0][0], s[1][1] - s[0][1]) > 0.35 * inv_s]

    if side_u in ("TOP", "BOTTOM") and (x1 - x0) > 8.0:
        # Shift narrow dim text outward toward whichever left/right half of part_bbox it sits in
        # (e.g. 14.73 sits in right half -> shifts RIGHT away from Datum A, leaving left half free for 35.94!)
        prefer_shift = 1.0 if (0.5 * (p1[0] + p2[0]) >= 0.5 * (x0 + x1) - 1.0) else -1.0
    else:
        prefer_shift = 1.0 if side_u in ("RIGHT", "TOP") else -1.0

    opp_side_map = {"TOP": "BOTTOM", "BOTTOM": "TOP", "LEFT": "RIGHT", "RIGHT": "LEFT"}
    if parallel:
        primary_perp = ("TOP" if side_u == "RIGHT" else "BOTTOM") if abs(dx) >= abs(dy) else ("RIGHT" if side_u == "TOP" else "LEFT")
        side_candidates = [primary_perp, opp_side_map[primary_perp]]
    else:
        side_candidates = [side_u, opp_side_map.get(side_u, "BOTTOM")]
    is_axis_aligned = (abs(dy) < 1e-3) or (abs(dx) < 1e-3) or _force_ortho_v or _force_ortho_h
    is_near_axis_aligned = (abs(dy) <= 0.03 * span) or (abs(dx) <= 0.03 * span) or _force_ortho_v or _force_ortho_h
    # C4-1 Universal Nearest-Side Auto-Selection (Zero Body-Slashing!):
    # If a horizontal/vertical (or near-axis-aligned) local/feature dimension's 3D endpoints clearly live on
    # the OPPOSITE side of part_bbox (requested side slashes >= 56% of part span while opposite side is <= 36% away),
    # prefer the nearer side first so extension lines stay short, crisp, and grounded on their feature —
    # UNLESS GT explicitly specified a sheet-metal wall thickness flange side (e.g. T=1.50 on upper flange)!
    _has_ref_pside_m = bool((metadata or {}).get("has_ref_pside"))
    mr_ns = str(eff_anchor_meta.get("measurement_role") or "").upper()
    is_overall_ns = mr_ns.startswith("OVERALL_") or mr_ns.startswith("ENVELOPE_") or mr_ns == "SHAFT_OVERALL_LENGTH"
    if is_near_axis_aligned and len(side_candidates) == 2 and (not _has_ref_pside_m):
        if not is_overall_ns:
            mid_x_ns = 0.5 * (p1[0] + p2[0])
            mid_y_ns = 0.5 * (p1[1] + p2[1])
            s0_ns, s1_ns = side_candidates[0], side_candidates[1]
            if s0_ns in ("TOP", "BOTTOM") and (y1 - y0) > 8.0:
                sp_ns = y1 - y0
                d_s0 = (y1 - mid_y_ns) if s0_ns == "TOP" else (mid_y_ns - y0)
                d_s1 = (mid_y_ns - y0) if s0_ns == "TOP" else (y1 - mid_y_ns)
                if (d_s0 / sp_ns) >= 0.56 and (d_s1 / sp_ns) <= 0.36:
                    side_candidates = [s1_ns, s0_ns]
            elif s0_ns in ("LEFT", "RIGHT") and (x1 - x0) > 8.0:
                sp_ns = x1 - x0
                d_s0 = (mid_x_ns - x0) if s0_ns == "LEFT" else (x1 - mid_x_ns)
                d_s1 = (x1 - mid_x_ns) if s0_ns == "LEFT" else (mid_x_ns - x0)
                if (d_s0 / sp_ns) >= 0.56 and (d_s1 / sp_ns) <= 0.36:
                    side_candidates = [s1_ns, s0_ns]
    # V5 Round-2 + Round-3: For oblique/aligned linear dims (e.g. HEATPIPE 28.02 / 4.91 / 0.60),
    # orient the offset normal AWAY from overall part centroid / vertical leg body with MINIMUM
    # silhouette body crossings AND compute LOCAL band clearance (never shooting 100mm across an L-shape!).
    sil_segs_oblique: list[tuple[tuple[float, float], tuple[float, float]]] = []
    if (not is_axis_aligned) and isinstance(silhouette_pts, Mapping) and silhouette_pts.get("segments"):
        _raw_os = list(silhouette_pts.get("segments") or ())
        if len(_raw_os) > 900:
            _step_os = max(1, len(_raw_os) // 900)
            sil_segs_oblique = _raw_os[::_step_os]
        else:
            sil_segs_oblique = _raw_os

    def _local_oblique_proj(cnx: float, cny: float) -> float:
        if not sil_segs_oblique:
            return max((c[0] - p1[0]) * cnx + (c[1] - p1[1]) * cny for c in corners)
        local_max = 0.0
        band_pad = max(6.0, 0.25 * span)
        for sa, sb in sil_segs_oblique:
            for pt_s in (sa, sb):
                rx_s, ry_s = pt_s[0] - p1[0], pt_s[1] - p1[1]
                u_s = rx_s * ux + ry_s * uy
                if -band_pad <= u_s <= span + band_pad:
                    n_s = rx_s * cnx + ry_s * cny
                    if n_s > local_max:
                        local_max = n_s
        return local_max

    if not is_axis_aligned:
        from .quality_audit import _segment_intersection_2d

        pcx_bb = 0.5 * (x0 + x1)
        pcy_bb = 0.5 * (y0 + y1)
        mid_seg_x = 0.5 * (p1[0] + p2[0])
        mid_seg_y = 0.5 * (p1[1] + p2[1])

        def _side_body_cross_cost(cand_side: str) -> tuple[int, int, float]:
            cnx, cny = -dy / span, dx / span
            cv = {"TOP": (0.0, 1.0), "BOTTOM": (0.0, -1.0), "LEFT": (-1.0, 0.0), "RIGHT": (1.0, 0.0)}.get(cand_side, (0.0, 1.0))
            if cnx * cv[0] + cny * cv[1] < 0.0:
                cnx, cny = -cnx, -cny
            proj_c = _local_oblique_proj(cnx, cny)
            d_ext = max(proj_c, 0.0) + 5.5 * inv_s
            q1_e = (p1[0] + cnx * d_ext, p1[1] + cny * d_ext)
            q2_e = (p2[0] + cnx * d_ext, p2[1] + cny * d_ext)
            hits = 0
            for sa, sb in sil_segs_oblique:
                for ep_a, ep_b in ((p1, q1_e), (p2, q2_e)):
                    inter = _segment_intersection_2d(ep_a, ep_b, sa, sb)
                    if inter is not None and 0.06 < inter[2] < 0.98:
                        hits += 1
            # Prefer normal pointing AWAY from overall part centroid AND drastically shorter local exit distance
            # (guarantees oblique fin-stack height 100.00 shoots cleanly LEFT instead of 180mm RIGHT across whole module!)
            away_pen = 0 if ((mid_seg_x - pcx_bb) * cnx + (mid_seg_y - pcy_bb) * cny) >= -1.0 else 1
            bbox_proj = max((c[0] - mid_seg_x) * cnx + (c[1] - mid_seg_y) * cny for c in corners)
            far_side_pen = 1 if bbox_proj > 0.55 * max(x1 - x0, y1 - y0) else 0
            return (far_side_pen, away_pen, hits, d_ext)

        side_candidates = sorted(side_candidates, key=_side_body_cross_cost)

    dim_angle = 90.0 if (abs(dx) < 1e-3 or _force_ortho_v) else 0.0
    dim_entity = None
    final_p1_use = p1
    final_p2_use = p2
    final_side_used = side_candidates[0]
    final_track_coord = 0.0
    u_lo_track = min(p1[1], p2[1]) if is_vertical_dim else min(p1[0], p2[0])
    u_hi_track = max(p1[1], p2[1]) if is_vertical_dim else max(p1[0], p2[0])
    best_fallback: tuple[float, str, float, float, float, float, dict[str, Any], tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]] | None = None

    has_stacked_tol = (upper_dev is not None and lower_dev is not None and abs(upper_dev + lower_dev) > 1e-6)

    # V5.3 Universal Thin-Strip Local Vertical Comb Placer:
    # On elongated horizontal thin views / cross-sections (pw/ph >= 5.5), small vertical step/thickness dims
    # located inside the strip (or when >= 3 vertical dims crowd the strip) MUST NOT be flung 60–80 mm past
    # the far left/right silhouette ends (which creates overlapping horizontal extension bundles and 3x width
    # bloat!). Instead, anchor locally at the feature's own X with short horizontal extension lines and
    # comb rotated 90° vertical dimension text cleanly outside the top/bottom edge of the thin strip!
    _strip_pw = max(x1 - x0, 1e-3)
    _strip_ph = max(y1 - y0, 1e-3)
    _anchor_xm = 0.5 * (p1[0] + p2[0])
    _anchor_ym = 0.5 * (p1[1] + p2[1])
    _dist_to_h_end = min(abs(_anchor_xm - x0), abs(x1 - _anchor_xm))
    _use_thin_v_comb = (
        is_axis_aligned
        and is_vertical_dim
        and (not is_overall_ns)
        and (_strip_pw >= 5.5 * _strip_ph)
        and (
            (_strip_pw >= 10.0 * _strip_ph and thin_v_dim_count >= 6 and span <= 1.20 * _strip_ph)
            or (thin_v_dim_count >= 3 and span <= 0.62 * _strip_ph and _dist_to_h_end >= max(1.35 * _strip_ph, 8.0, 0.18 * _strip_pw))
        )
    )
    if _use_thin_v_comb:
        # V5.4.1 Grounded Face-Overlap Stationing:
        # Compute real planar face overlap [ov_x0, ov_x1] FIRST, find a grounded station (<= 1.2 mm
        # from real visible HLR geometry) nearest to prefer_clock_deg (or raw _anchor_xm), and ONLY
        # disable _use_thin_v_comb if NO grounded point exists along the real face overlap!
        _ov_x0_c, _ov_x1_c = None, None
        _sp1_c = eff_anchor_meta.get("p1_span_2d")
        _sp2_c = eff_anchor_meta.get("p2_span_2d")
        if (
            isinstance(_sp1_c, (list, tuple)) and len(_sp1_c) >= 4
            and isinstance(_sp2_c, (list, tuple)) and len(_sp2_c) >= 4
        ):
            _ox0_t = max(float(_sp1_c[0]), float(_sp2_c[0])) + ox
            _ox1_t = min(float(_sp1_c[2]), float(_sp2_c[2])) + ox
            if _ox1_t - _ox0_t >= 6.0:
                _ov_x0_c, _ov_x1_c = _ox0_t, _ox1_t
        _comb_vis_segs_v = list(((section_core_geom or {}).get("segments") if isinstance(section_core_geom, Mapping) else ()) or ())
        if isinstance(silhouette_pts, Mapping) and silhouette_pts.get("segments"):
            _comb_vis_segs_v.extend(silhouette_pts.get("segments") or ())

        def _is_v_pt_grounded(q_pt: tuple[float, float]) -> bool:
            if not _comb_vis_segs_v:
                return True
            qx_g, qy_g = q_pt
            for sa_g, sb_g in _comb_vis_segs_v:
                dx_g, dy_g = sb_g[0] - sa_g[0], sb_g[1] - sa_g[1]
                l2_g = dx_g * dx_g + dy_g * dy_g
                if l2_g < 1e-10:
                    dg = math.hypot(qx_g - sa_g[0], qy_g - sa_g[1])
                else:
                    tg = max(0.0, min(1.0, ((qx_g - sa_g[0]) * dx_g + (qy_g - sa_g[1]) * dy_g) / l2_g))
                    dg = math.hypot(qx_g - (sa_g[0] + tg * dx_g), qy_g - (sa_g[1] + tg * dy_g))
                if dg <= 1.20:
                    return True
            return False

        _comb_anchor_x = _anchor_xm
        _comb_p1, _comb_p2 = p1, p2
        _found_grounded_c = False
        if _ov_x0_c is not None and _ov_x1_c is not None:
            _pref_x_c = (
                0.5 * (x0 + x1) + 0.36 * _strip_pw * math.cos(math.radians(prefer_clock_deg))
                if prefer_clock_deg is not None
                else _anchor_xm
            )
            _pref_x_c = max(_ov_x0_c + 1.0, min(_ov_x1_c - 1.0, _pref_x_c))
            # Probe _pref_x_c first, then scan outward along the SAME real planar face for nearest grounded station
            _cands_gx = [_pref_x_c]
            for _step_gx in (3.0, 6.0, 10.0, 15.0, 22.0, 30.0):
                if _pref_x_c + _step_gx <= _ov_x1_c - 0.8:
                    _cands_gx.append(_pref_x_c + _step_gx)
                if _pref_x_c - _step_gx >= _ov_x0_c + 0.8:
                    _cands_gx.append(_pref_x_c - _step_gx)
            for _gx in _cands_gx:
                if _is_v_pt_grounded((_gx, p1[1])) and _is_v_pt_grounded((_gx, p2[1])):
                    _comb_anchor_x = _gx
                    _comb_p1 = (_gx, p1[1])
                    _comb_p2 = (_gx, p2[1])
                    _found_grounded_c = True
                    break
        if not _found_grounded_c:
            if _is_v_pt_grounded(p1) and _is_v_pt_grounded(p2):
                _found_grounded_c = True
            else:
                _use_thin_v_comb = False

    if _use_thin_v_comb:
        from .quality_audit import _segments_intersect_box
        if prefer_clock_deg is not None:
            _sin_clk = math.sin(math.radians(prefer_clock_deg))
            _comb_pref_y = "TOP" if _sin_clk >= 0.05 else "BOTTOM"
        elif section_core_geom is not None and side_u not in ("TOP", "BOTTOM"):
            # On thin cross-sections without explicit TOP clock angle, align cleanly in a single BOTTOM row!
            _comb_pref_y = "BOTTOM"
        else:
            _comb_pref_y = side_u if side_u in ("TOP", "BOTTOM") else ("BOTTOM" if (_anchor_ym - y0) <= (y1 - _anchor_ym) else "TOP")
        _comb_y_order = [_comb_pref_y, "TOP" if _comb_pref_y == "BOTTOM" else "BOTTOM"]
        _comb_x_step = max(3.2 * inv_s, 2.05 * txt_h)
        _comb_y_gap = max(2.4 * inv_s, 1.35 * txt_h)
        _comb_ov = dict(base_override)
        _comb_ov["dimtih"] = 0
        _comb_ov["dimtoh"] = 0
        _comb_ov["dimexo"] = 0.15 * inv_s
        if span <= 6.0:
            _comb_ov["dimasz"] = max(1.05, 1.45 * ts_l) * inv_s
        _x_offsets = [0.0]
        for _k_cx in range(1, 16):
            _x_offsets.append(_k_cx * _comb_x_step)
            _x_offsets.append(-_k_cx * _comb_x_step)
        _comb_placed = False
        _comb_best: tuple[float, float, float, float, str, tuple[float, float], tuple[float, float, float, float]] | None = None
        for _cy_idx, _cy_side in enumerate(_comb_y_order):
            _cy_sign = 1.0 if _cy_side == "TOP" else -1.0
            for _cx_idx, _dx_c in enumerate(_x_offsets):
                _xc = _comb_anchor_x + _dx_c
                if _xc < x0 - 16.0 * inv_s or _xc > x1 + 16.0 * inv_s:
                    continue
                if abs(_xc - _comb_anchor_x) > max(26.0 * inv_s, 0.36 * _strip_pw):
                    continue
                # Avoid collinear vertical dim lines sharing the same X column (shared across TOP & BOTTOM!)
                _comb_track_key = "COMB_V"
                if occupied_dim_tracks is not None and has_collinear_track_conflict(
                    _comb_track_key, _xc, y0, y1, occupied_dim_tracks, txt_h, min_track_mult=2.15, interval_pad_mult=0.5
                ):
                    continue
                # Keep extension lines ultra-short (<= 1.5 mm) when _xc sits directly inside the same real planar face overlap!
                _use_p1_c, _use_p2_c = _comb_p1, _comb_p2
                if (
                    _ov_x0_c is not None and _ov_x1_c is not None
                    and (_ov_x0_c + 0.5) <= _xc <= (_ov_x1_c - 0.5)
                    and abs(_xc - _comb_p1[0]) > 1.2
                ):
                    _loc_x1 = max(_ov_x0_c + 0.4, min(_ov_x1_c - 0.4, _xc - (1.2 if _xc > _comb_anchor_x else -1.2)))
                    if _is_v_pt_grounded((_loc_x1, p1[1])) and _is_v_pt_grounded((_loc_x1, p2[1])):
                        _use_p1_c = (_loc_x1, p1[1])
                        _use_p2_c = (_loc_x1, p2[1])
                _d_mid = (_xc, _anchor_ym)
                _tx_c = _xc - txt_h * (1.25 if has_stacked_tol else 0.88)
                _ty_c = (y1 + _comb_y_gap + est_half_w) if _cy_sign > 0 else (y0 - _comb_y_gap - est_half_w)
                _dim_c = msp.add_linear_dim(
                    base=_d_mid,
                    p1=_use_p1_c,
                    p2=_use_p2_c,
                    angle=90.0,
                    text=cad_text,
                    dimstyle="EZDXF",
                    override=dict(_comb_ov),
                    dxfattribs={"layer": "DIM"},
                )
                _dim_c.set_location((_tx_c, _ty_c), leader=False, relative=False)
                _safe_render_dim(_dim_c, inv_s=inv_s)
                _virt_c = list(_dim_c.dimension.virtual_entities())
                _t_ents_c = [e for e in _virt_c if e.dxftype() in ("TEXT", "MTEXT")]
                _ext_c = bbox.extents(_t_ents_c)
                if not _ext_c.has_data:
                    msp.delete_entity(_dim_c.dimension)
                    continue
                _tb_c = (float(_ext_c.extmin.x), float(_ext_c.extmin.y), float(_ext_c.extmax.x), float(_ext_c.extmax.y))
                # V5.5 Shared Unified Baseline: snap every comb text's near edge cleanly onto the EXACT
                # same horizontal baseline outside y1/y0 (eliminates ragged sawtooth vertical alignment!)
                _target_base_y = (y1 + 2.4 * inv_s) if _cy_sign > 0 else (y0 - 2.4 * inv_s)
                _cur_edge_y = _tb_c[1] if _cy_sign > 0 else _tb_c[3]
                if abs(_target_base_y - _cur_edge_y) > 0.25 * inv_s:
                    _ty_c += (_target_base_y - _cur_edge_y)
                    _dim_c.set_location((_tx_c, _ty_c), leader=False, relative=False)
                    _safe_render_dim(_dim_c, inv_s=inv_s)
                    _virt_c = list(_dim_c.dimension.virtual_entities())
                    _t_ents_c = [e for e in _virt_c if e.dxftype() in ("TEXT", "MTEXT")]
                    _ext_c = bbox.extents(_t_ents_c)
                    if _ext_c.has_data:
                        _tb_c = (float(_ext_c.extmin.x), float(_ext_c.extmin.y), float(_ext_c.extmax.x), float(_ext_c.extmax.y))
                # Keep text strictly clear of vertical stem at _xc (shift left if right edge >= _xc - 0.35mm)
                if _tb_c[2] > _xc - 0.35 * inv_s:
                    _shift_x = (_tb_c[2] - (_xc - 0.45 * inv_s))
                    _tx_c -= _shift_x
                    _dim_c.set_location((_tx_c, _ty_c), leader=False, relative=False)
                    _safe_render_dim(_dim_c, inv_s=inv_s)
                    _virt_c = list(_dim_c.dimension.virtual_entities())
                    _t_ents_c = [e for e in _virt_c if e.dxftype() in ("TEXT", "MTEXT")]
                    _ext_c = bbox.extents(_t_ents_c)
                    if _ext_c.has_data:
                        _tb_c = (float(_ext_c.extmin.x), float(_ext_c.extmin.y), float(_ext_c.extmax.x), float(_ext_c.extmax.y))

                _outside_c = _is_box_clear_of_part(_tb_c, part_bbox, inv_s, pad_mm=1.6)
                _ov_c = sum(1 for ob in occupied_text_boxes if _boxes_overlap(_tb_c, ob, pad=0.75 * inv_s))
                _stem_y0 = max(p1[1], p2[1]) if _cy_sign > 0 else min(p1[1], p2[1])
                _stem_y1 = _tb_c[3] if _cy_sign > 0 else _tb_c[1]
                _stem_seg = ((_xc, _stem_y0), (_xc, _stem_y1))
                _seg_hit_c = sum(1 for ob in occupied_text_boxes if _segments_intersect_box(_stem_seg[0], _stem_seg[1], (ob[0] - 0.65 * inv_s, ob[1] - 0.65 * inv_s, ob[2] + 0.65 * inv_s, ob[3] + 0.65 * inv_s)))
                _tb_pad_c = (_tb_c[0] - 0.65 * inv_s, _tb_c[1] - 0.65 * inv_s, _tb_c[2] + 0.65 * inv_s, _tb_c[3] + 0.65 * inv_s)
                _tb_hit_s = sum(1 for s0, s1 in (occupied_dim_segments or ()) if _segments_intersect_box(s0, s1, _tb_pad_c))
                _self_hit_c = 1 if _segments_intersect_box(_stem_seg[0], _stem_seg[1], _tb_c) else 0
                if _outside_c and _ov_c == 0 and _seg_hit_c == 0 and _tb_hit_s == 0 and _self_hit_c == 0:
                    dim_entity = _dim_c.dimension
                    occupied_text_boxes.append(_tb_c)
                    _sdx_v, _sdy_v = _stem_seg[1][0] - _stem_seg[0][0], _stem_seg[1][1] - _stem_seg[0][1]
                    _sl_v = math.hypot(_sdx_v, _sdy_v)
                    if _sl_v > 19.5 * inv_s:
                        _sr_v = (19.5 * inv_s) / _sl_v
                        _stem_seg = (_stem_seg[0], (_stem_seg[0][0] + _sdx_v * _sr_v, _stem_seg[0][1] + _sdy_v * _sr_v))
                    _st_ent = msp.add_line(_stem_seg[0], _stem_seg[1], dxfattribs={"layer": "DIM"})
                    try:
                        _st_ent.set_xdata(APPID, [(1000, json.dumps({"entity_role": "DIM_SHOULDER", "owner_handle": dim_entity.dxf.handle}, ensure_ascii=False))])
                    except Exception:
                        pass
                    if occupied_dim_segments is not None:
                        occupied_dim_segments.append(_stem_seg)
                    final_p1_use, final_p2_use = _use_p1_c, _use_p2_c
                    final_side_used = _comb_track_key
                    final_track_coord = _xc
                    u_lo_track, u_hi_track = y0, y1
                    _comb_placed = True
                    break
                _c_pen = (0.0 if _outside_c else 1e7) + (_ov_c + _seg_hit_c + _tb_hit_s + _self_hit_c) * 1e6 + _cy_idx * 40.0 + _cx_idx * 4.0
                if _comb_best is None or _c_pen < _comb_best[0]:
                    _comb_best = (_c_pen, _xc, _tx_c, _ty_c, _cy_side, _d_mid, _tb_c)
                msp.delete_entity(_dim_c.dimension)
            if _comb_placed:
                break

    # V5.4 90°-Dual Vertical Thin-Strip Horizontal Comb Placer (_use_thin_h_comb):
    # Exact 90° dual of _use_thin_v_comb for elongated vertical side views (ph >= 4.0 * pw, e.g. LEFT/RIGHT):
    # anchors horizontal Z-step / thickness dims locally at their feature's OWN Y station and pokes text
    # cleanly LEFT or RIGHT with short vertical extension lines (eliminating full-height vertical green bars
    # slicing through the entire vertical part!).
    _use_thin_h_comb = (
        dim_entity is None
        and is_axis_aligned
        and (not is_vertical_dim)
        and (not is_overall_ns)
        and (_strip_ph >= 4.0 * _strip_pw)
        and (thin_h_dim_count >= 3 and span <= 1.25 * _strip_pw)
    )
    if _use_thin_h_comb:
        _comb_vis_segs_h = list(((section_core_geom or {}).get("segments") if isinstance(section_core_geom, Mapping) else ()) or ())
        if not _comb_vis_segs_h and isinstance(silhouette_pts, Mapping):
            _comb_vis_segs_h = list(silhouette_pts.get("segments") or ())

        def _is_h_pt_grounded(q_pt: tuple[float, float]) -> bool:
            if not _comb_vis_segs_h:
                return True
            qx_g, qy_g = q_pt
            for sa_g, sb_g in _comb_vis_segs_h:
                dx_g, dy_g = sb_g[0] - sa_g[0], sb_g[1] - sa_g[1]
                l2_g = dx_g * dx_g + dy_g * dy_g
                if l2_g < 1e-10:
                    dg = math.hypot(qx_g - sa_g[0], qy_g - sa_g[1])
                else:
                    tg = max(0.0, min(1.0, ((qx_g - sa_g[0]) * dx_g + (qy_g - sa_g[1]) * dy_g) / l2_g))
                    dg = math.hypot(qx_g - (sa_g[0] + tg * dx_g), qy_g - (sa_g[1] + tg * dy_g))
                if dg <= 1.20:
                    return True
            return False

        if not (_is_h_pt_grounded(p1) and _is_h_pt_grounded(p2)):
            _use_thin_h_comb = False

    if _use_thin_h_comb:
        from .quality_audit import _segments_intersect_box
        _ov_y0_h, _ov_y1_h = None, None
        _sp1_h = eff_anchor_meta.get("p1_span_2d")
        _sp2_h = eff_anchor_meta.get("p2_span_2d")
        if (
            isinstance(_sp1_h, (list, tuple)) and len(_sp1_h) >= 4
            and isinstance(_sp2_h, (list, tuple)) and len(_sp2_h) >= 4
        ):
            _oy0_t = max(float(_sp1_h[1]), float(_sp2_h[1])) + oy
            _oy1_t = min(float(_sp1_h[3]), float(_sp2_h[3])) + oy
            if _oy1_t - _oy0_t >= 6.0:
                _ov_y0_h, _ov_y1_h = _oy0_t, _oy1_t
        _hcomb_anchor_y = _anchor_ym
        _hcomb_p1, _hcomb_p2 = p1, p2
        if _ov_y0_h is not None and _ov_y1_h is not None and prefer_clock_deg is not None:
            _tgt_y_h = 0.5 * (y0 + y1) + 0.44 * _strip_ph * math.sin(math.radians(prefer_clock_deg))
            _tgt_y_h = max(_ov_y0_h + 1.0, min(_ov_y1_h - 1.0, _tgt_y_h))
            if _is_h_pt_grounded((p1[0], _tgt_y_h)) and _is_h_pt_grounded((p2[0], _tgt_y_h)):
                _hcomb_anchor_y = _tgt_y_h
                _hcomb_p1 = (p1[0], _tgt_y_h)
                _hcomb_p2 = (p2[0], _tgt_y_h)
        if prefer_clock_deg is not None:
            _hcomb_pref_x = "LEFT" if math.cos(math.radians(prefer_clock_deg)) <= 0.10 else "RIGHT"
        else:
            _hcomb_pref_x = side_u if side_u in ("LEFT", "RIGHT") else ("LEFT" if (_anchor_xm - x0) <= (x1 - _anchor_xm) else "RIGHT")
        _hcomb_x_order = [_hcomb_pref_x, "RIGHT" if _hcomb_pref_x == "LEFT" else "LEFT"]
        _hcomb_y_step = max(3.2 * inv_s, 1.95 * txt_h)
        _hcomb_x_gap = max(1.8 * inv_s, 1.05 * txt_h)
        _hcomb_ov = dict(base_override)
        _hcomb_ov["dimtih"] = 1
        _hcomb_ov["dimtoh"] = 1
        _hcomb_ov["dimexo"] = 0.15 * inv_s
        _y_offsets = [0.0]
        for _k_hy in range(1, 16):
            _y_offsets.append(_k_hy * _hcomb_y_step)
            _y_offsets.append(-_k_hy * _hcomb_y_step)
        _hcomb_placed = False
        for _hx_side in _hcomb_x_order:
            _hx_sign = 1.0 if _hx_side == "RIGHT" else -1.0
            for _dy_h in _y_offsets:
                _yc = _hcomb_anchor_y + _dy_h
                if _yc < y0 - 12.0 * inv_s or _yc > y1 + 12.0 * inv_s:
                    continue
                if abs(_yc - _hcomb_anchor_y) > max(26.0 * inv_s, 0.36 * _strip_ph):
                    continue
                _hcomb_track_key = "COMB_H"
                if occupied_dim_tracks is not None and has_collinear_track_conflict(
                    _hcomb_track_key, _yc, x0, x1, occupied_dim_tracks, txt_h, min_track_mult=1.80, interval_pad_mult=0.5
                ):
                    continue
                _use_p1_h, _use_p2_h = _hcomb_p1, _hcomb_p2
                if (
                    _ov_y0_h is not None and _ov_y1_h is not None
                    and (_ov_y0_h + 0.5) <= _yc <= (_ov_y1_h - 0.5)
                    and abs(_yc - _hcomb_p1[1]) > 1.2
                ):
                    _loc_y1 = max(_ov_y0_h + 0.4, min(_ov_y1_h - 0.4, _yc - (1.2 if _yc > _hcomb_anchor_y else -1.2)))
                    if _is_h_pt_grounded((p1[0], _loc_y1)) and _is_h_pt_grounded((p2[0], _loc_y1)):
                        _use_p1_h = (p1[0], _loc_y1)
                        _use_p2_h = (p2[0], _loc_y1)
                _d_mid_h = (_anchor_xm, _yc)
                _tx_h = (x1 + _hcomb_x_gap + est_half_w) if _hx_sign > 0 else (x0 - _hcomb_x_gap - est_half_w)
                _ty_h = _yc + txt_h * (0.95 if has_stacked_tol else 0.65)
                _dim_h = msp.add_linear_dim(
                    base=_d_mid_h,
                    p1=_use_p1_h,
                    p2=_use_p2_h,
                    angle=0.0,
                    text=cad_text,
                    dimstyle="EZDXF",
                    override=dict(_hcomb_ov),
                    dxfattribs={"layer": "DIM"},
                )
                _dim_h.set_location((_tx_h, _ty_h), leader=False, relative=False)
                _safe_render_dim(_dim_h, inv_s=inv_s)
                _virt_h = list(_dim_h.dimension.virtual_entities())
                _t_ents_h = [e for e in _virt_h if e.dxftype() in ("TEXT", "MTEXT")]
                _ext_h = bbox.extents(_t_ents_h)
                if not _ext_h.has_data:
                    msp.delete_entity(_dim_h.dimension)
                    continue
                _tb_h = (float(_ext_h.extmin.x), float(_ext_h.extmin.y), float(_ext_h.extmax.x), float(_ext_h.extmax.y))
                if _hx_sign > 0 and _tb_h[0] < x1 + 1.8 * inv_s:
                    _tx_h += (x1 + 2.2 * inv_s) - _tb_h[0]
                    _dim_h.set_location((_tx_h, _ty_h), leader=False, relative=False)
                    _safe_render_dim(_dim_h, inv_s=inv_s)
                    _ext_h = bbox.extents([e for e in _dim_h.dimension.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")])
                    if _ext_h.has_data:
                        _tb_h = (float(_ext_h.extmin.x), float(_ext_h.extmin.y), float(_ext_h.extmax.x), float(_ext_h.extmax.y))
                elif _hx_sign < 0 and _tb_h[2] > x0 - 1.8 * inv_s:
                    _tx_h -= _tb_h[2] - (x0 - 2.2 * inv_s)
                    _dim_h.set_location((_tx_h, _ty_h), leader=False, relative=False)
                    _safe_render_dim(_dim_h, inv_s=inv_s)
                    _ext_h = bbox.extents([e for e in _dim_h.dimension.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")])
                    if _ext_h.has_data:
                        _tb_h = (float(_ext_h.extmin.x), float(_ext_h.extmin.y), float(_ext_h.extmax.x), float(_ext_h.extmax.y))
                if _tb_h[1] < _yc + 0.30 * inv_s:
                    _ty_h += (_yc + 0.42 * inv_s) - _tb_h[1]
                    _dim_h.set_location((_tx_h, _ty_h), leader=False, relative=False)
                    _safe_render_dim(_dim_h, inv_s=inv_s)
                    _ext_h = bbox.extents([e for e in _dim_h.dimension.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")])
                    if _ext_h.has_data:
                        _tb_h = (float(_ext_h.extmin.x), float(_ext_h.extmin.y), float(_ext_h.extmax.x), float(_ext_h.extmax.y))
                _outside_h = _is_box_clear_of_part(_tb_h, part_bbox, inv_s, pad_mm=1.6)
                _ov_h = sum(1 for ob in occupied_text_boxes if _boxes_overlap(_tb_h, ob, pad=0.75 * inv_s))
                _stem_x0 = max(_use_p1_h[0], _use_p2_h[0]) if _hx_sign > 0 else min(_use_p1_h[0], _use_p2_h[0])
                _stem_x1 = _tb_h[2] if _hx_sign > 0 else _tb_h[0]
                _stem_seg_h = ((_stem_x0, _yc), (_stem_x1, _yc))
                _seg_hit_h = sum(1 for ob in occupied_text_boxes if _segments_intersect_box(_stem_seg_h[0], _stem_seg_h[1], (ob[0] - 0.3 * inv_s, ob[1] - 0.3 * inv_s, ob[2] + 0.3 * inv_s, ob[3] + 0.3 * inv_s)))
                _tb_hit_h = sum(1 for s0, s1 in (occupied_dim_segments or ()) if _segments_intersect_box(s0, s1, _tb_h))
                _self_hit_h = 1 if _segments_intersect_box(_stem_seg_h[0], _stem_seg_h[1], _tb_h) else 0
                if _outside_h and _ov_h == 0 and _seg_hit_h == 0 and _tb_hit_h == 0 and _self_hit_h == 0:
                    dim_entity = _dim_h.dimension
                    occupied_text_boxes.append(_tb_h)
                    _sdx_h, _sdy_h = _stem_seg_h[1][0] - _stem_seg_h[0][0], _stem_seg_h[1][1] - _stem_seg_h[0][1]
                    _sl_h = math.hypot(_sdx_h, _sdy_h)
                    if _sl_h > 19.5 * inv_s:
                        _sr_h = (19.5 * inv_s) / _sl_h
                        _stem_seg_h = (_stem_seg_h[0], (_stem_seg_h[0][0] + _sdx_h * _sr_h, _stem_seg_h[0][1] + _sdy_h * _sr_h))
                    _sth_ent = msp.add_line(_stem_seg_h[0], _stem_seg_h[1], dxfattribs={"layer": "DIM"})
                    try:
                        _sth_ent.set_xdata(APPID, [(1000, json.dumps({"entity_role": "DIM_SHOULDER", "owner_handle": dim_entity.dxf.handle}, ensure_ascii=False))])
                    except Exception:
                        pass
                    if occupied_dim_segments is not None:
                        occupied_dim_segments.append(_stem_seg_h)
                    final_p1_use, final_p2_use = _use_p1_h, _use_p2_h
                    final_side_used = _hcomb_track_key
                    final_track_coord = _yc
                    u_lo_track, u_hi_track = x0, x1
                    _hcomb_placed = True
                    break
                msp.delete_entity(_dim_h.dimension)
            if _hcomb_placed:
                break

    for s_idx, cur_side in enumerate(() if dim_entity is not None else side_candidates):
        if _force_ortho_v:
            cur_nx, cur_ny = (1.0 if cur_side == "RIGHT" else -1.0), 0.0
        elif _force_ortho_h:
            cur_nx, cur_ny = 0.0, (1.0 if cur_side == "TOP" else -1.0)
        else:
            cur_nx, cur_ny = -dy / span, dx / span
            c_vec = {"TOP": (0.0, 1.0), "BOTTOM": (0.0, -1.0), "LEFT": (-1.0, 0.0), "RIGHT": (1.0, 0.0)}.get(cur_side, (0.0, 1.0))
            c_dot = cur_nx * c_vec[0] + cur_ny * c_vec[1]
            if c_dot < 0:
                cur_nx, cur_ny = -cur_nx, -cur_ny
        def _local_axis_band_proj(cnx: float, cny: float) -> float | None:
            if not (isinstance(silhouette_pts, Mapping) and silhouette_pts.get("segments")):
                return None
            u_lo_b = min(p1[0] * ux + p1[1] * uy, p2[0] * ux + p2[1] * uy) - 0.35
            u_hi_b = max(p1[0] * ux + p1[1] * uy, p2[0] * ux + p2[1] * uy) + 0.35
            loc_m = 0.0
            for sa_b, sb_b in (silhouette_pts.get("segments") or ()):
                ua_b = sa_b[0] * ux + sa_b[1] * uy
                ub_b = sb_b[0] * ux + sb_b[1] * uy
                if max(ua_b, ub_b) < u_lo_b or min(ua_b, ub_b) > u_hi_b:
                    continue
                for pt_b in (sa_b, sb_b):
                    n_b = (pt_b[0] - p1[0]) * cnx + (pt_b[1] - p1[1]) * cny
                    if n_b > loc_m:
                        loc_m = n_b
            return loc_m

        full_corner_proj = max((c[0] - p1[0]) * cur_nx + (c[1] - p1[1]) * cur_ny for c in corners)
        if not is_axis_aligned:
            cur_max_proj = _local_oblique_proj(cur_nx, cur_ny)
        elif (not is_overall_ns) and span <= 3.5 and full_corner_proj > 12.0:
            loc_bp = _local_axis_band_proj(cur_nx, cur_ny)
            cur_max_proj = loc_bp if (loc_bp is not None and loc_bp < full_corner_proj - 8.0) else full_corner_proj
        else:
            cur_max_proj = full_corner_proj
        cur_rail_base = rail_index if s_idx == 0 else 0
        if (silhouette_pts or section_core_geom) and is_axis_aligned and (not (_force_ortho_v or _force_ortho_h)):
            p1_use, p2_use = _snap_linear_pair_to_silhouette(
                p1,
                p2,
                cur_side,
                silhouette_pts or {},
                part_bbox,
                anchor_meta=eff_anchor_meta,
                section_core_geom=section_core_geom,
                ox=ox,
                oy=oy,
            )
        else:
            p1_use, p2_use = p1, p2

        # If _snap_linear_pair_to_silhouette relocated a uniform wall thickness to a parallel near-side flange,
        # keep dim_line_mid / u_track / text placement centered on the relocated flange (p1_use, p2_use)!
        p1_loc, p2_loc = p1, p2
        cur_max_proj_loc = cur_max_proj
        u_lo_loc, u_hi_loc = u_lo_track, u_hi_track
        if abs((p1_use[0] - p1[0]) * ux + (p1_use[1] - p1[1]) * uy) > 0.25:
            p1_loc, p2_loc = p1_use, p2_use
            cur_max_proj_loc = max((c[0] - p1_loc[0]) * cur_nx + (c[1] - p1_loc[1]) * cur_ny for c in corners)
            u_lo_loc = min(p1_loc[1], p2_loc[1]) if is_vertical_dim else min(p1_loc[0], p2_loc[0])
            u_hi_loc = max(p1_loc[1], p2_loc[1]) if is_vertical_dim else max(p1_loc[0], p2_loc[0])

        # Hard-capped along-rail slots (<= 13.5 mm paper space) paired with 10 outward rail tiers!
        out1 = min(est_half_w * (0.92 if is_vertical_dim else 1.0) + 1.5 * inv_s, 11.2 * inv_s)
        out2 = min(out1 + 3.2 * inv_s, max_along_shift)
        lat1 = min(est_half_w * 0.65 + 1.5 * inv_s, 7.2 * inv_s)
        lat2 = min(est_half_w * 1.10 + 2.2 * inv_s, max_along_shift)
        # V5 Round-2 Inside-Line Rule (B3 97.80/126.80): whenever span >= 4.0 * text_width, ALWAYS
        # place text centered INSIDE the extension lines first even if requested side was parallel!
        force_inside_wide = span >= 1.65 * (2.0 * est_half_w)
        # Compute clear-of-part-band exterior shifts (up to 16.0 mm paper, strictly < 18.5 mm shoulder cap!)
        # so text clears outer future extension lines (e.g. 0.40 clearing y1=10.2 for 4.70, and 18.78 clearing y0=0 for 80.00!)
        if is_vertical_dim:
            _p_hi_u = max(p1[1], p2[1])
            _p_lo_u = min(p1[1], p2[1])
            out_clr_hi = min(max(y1 - _p_hi_u, 0.0) + est_half_w + 2.4 * inv_s, 16.0 * inv_s)
            out_clr_lo = min(max(_p_lo_u - y0, 0.0) + est_half_w + 2.4 * inv_s, 16.0 * inv_s)
        else:
            _p_hi_u = max(p1[0], p2[0])
            _p_lo_u = min(p1[0], p2[0])
            out_clr_hi = min(max(x1 - _p_hi_u, 0.0) + est_half_w + 2.4 * inv_s, 16.0 * inv_s)
            out_clr_lo = min(max(_p_lo_u - x0, 0.0) + est_half_w + 2.4 * inv_s, 16.0 * inv_s)
        if is_narrow or (parallel and not force_inside_wide):
            slot_specs: list[tuple[str, float]] = (
                [("END", out1), ("START", -out1), ("END", out2), ("START", -out2), ("END", out_clr_hi), ("START", -out_clr_lo)]
                if prefer_shift >= 0
                else [("START", -out1), ("END", out1), ("START", -out2), ("END", out2), ("START", -out_clr_lo), ("END", out_clr_hi)]
            )
            if (is_vertical_dim and eff_span_n >= 2.8 * txt_h) or ((not is_vertical_dim) and eff_span_n >= 4.0 * txt_h):
                slot_specs = [("MID", 0.0)] + slot_specs
        else:
            slot_specs = [
                ("MID", 0.0),
                ("MID", prefer_shift * lat1),
                ("MID", -prefer_shift * lat1),
                ("END", out1),
                ("START", -out1),
                ("END", out_clr_hi),
                ("START", -out_clr_lo),
                ("MID", prefer_shift * lat2),
                ("MID", -prefer_shift * lat2),
            ]

        for tier in range(16):
            if tier >= 10 and best_fallback is not None and best_fallback[0] < 1e5:
                break
            if not is_axis_aligned:
                dist = max(cur_max_proj_loc, 0.0) + (4.8 + tier * 4.2) * inv_s
            else:
                dist = max(cur_max_proj_loc, 0.0) + base_margin + (cur_rail_base + tier) * rail_step
            raw_nx, raw_ny = -dy / span, dx / span
            sign = 1.0 if (raw_nx * cur_nx + raw_ny * cur_ny) >= 0 else -1.0
            ov_use = dict(base_override)
            if is_vertical_dim:
                ov_use["dimtih"] = 0
                ov_use["dimtoh"] = 0
            dim_line_mid = (0.5 * (p1_loc[0] + p2_loc[0]) + cur_nx * dist, 0.5 * (p1_loc[1] + p2_loc[1]) + cur_ny * dist)
            cur_track_coord = dim_line_mid[0] if is_vertical_dim else dim_line_mid[1]
            collinear_conflict = (
                is_axis_aligned
                and (
                    has_collinear_track_conflict(
                        cur_side,
                        cur_track_coord,
                        u_lo_loc,
                        u_hi_loc,
                        occupied_dim_tracks,
                        txt_h,
                        min_track_mult=(1.75 if _is_dense_view_dim else 2.6),
                        interval_pad_mult=(1.4 if _is_dense_view_dim else 2.0),
                    )
                    or violates_monotonic_nesting(
                        cur_side,
                        cur_track_coord,
                        u_lo_loc,
                        u_hi_loc,
                        occupied_dim_tracks,
                        txt_h,
                        min_track_mult=0.5,
                    )
                )
            )
            if collinear_conflict:
                # Strictly reject collinear overlapping tracks before trying slots at this tier!
                continue
            if upper_dev is not None:
                above_shift = txt_h * (1.55 if cur_ny < -0.25 else 1.38)
            else:
                above_shift = txt_h * (1.12 if cur_ny < -0.25 else 1.00)

            for slot_idx, (slot_anchor, slot_shift) in enumerate(slot_specs):
                if ((silhouette_pts or section_core_geom) and is_axis_aligned) or _force_ortho_v or _force_ortho_h:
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

                if is_vertical_dim:
                    v_off_mult = 1.42 if has_stacked_tol else 0.98
                    tx = dim_line_mid[0] + cur_nx * (txt_h * v_off_mult)
                    _v_clamp = max(max_along_shift, 16.0 * inv_s)
                    _y_lo_p = min(p1[1], p2[1])
                    _y_hi_p = max(p1[1], p2[1])
                    if slot_anchor == "MID":
                        ty = dim_line_mid[1] + slot_shift
                    elif slot_anchor == "END":
                        ty = _y_hi_p + min(abs(slot_shift), _v_clamp)
                    else:
                        ty = _y_lo_p - min(abs(slot_shift), _v_clamp)
                    ty = max(_y_lo_p - _v_clamp, min(_y_hi_p + _v_clamp, ty))
                else:
                    if slot_anchor == "MID":
                        base_pt = dim_line_mid
                        eff_s = slot_shift
                    elif slot_anchor == "END":
                        base_pt = (p2_loc[0] + cur_nx * dist, p2_loc[1] + cur_ny * dist)
                        eff_s = min(abs(slot_shift), max_along_shift)
                    else:
                        base_pt = (p1_loc[0] + cur_nx * dist, p1_loc[1] + cur_ny * dist)
                        eff_s = -min(abs(slot_shift), max_along_shift)
                    # Clamp along u relative to [p1_loc, p2_loc] endpoints by <= max_along_shift (13.5 mm paper)!
                    t_raw = (base_pt[0] - p1_loc[0]) * ux + (base_pt[1] - p1_loc[1]) * uy + eff_s
                    t_clamped = max(-max_along_shift, min(span + max_along_shift, t_raw))
                    tx = p1_loc[0] + cur_nx * (dist + above_shift) + ux * t_clamped
                    ty = p1_loc[1] + cur_ny * (dist + above_shift) + uy * t_clamped

                dim.set_location((tx, ty), leader=False, relative=False)
                _safe_render_dim(dim, inv_s=inv_s)
                virt = list(dim.dimension.virtual_entities())
                t_ents = [e for e in virt if e.dxftype() in ("TEXT", "MTEXT")]
                ext = bbox.extents(t_ents)
                if not ext.has_data:
                    dim_entity = dim.dimension
                    final_p1_use, final_p2_use = p1_use, p2_use
                    final_side_used = cur_side
                    final_track_coord = cur_track_coord
                    break
                tbox = (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
                shoulder_segs = _compute_connecting_shoulder(tbox, dim_line_mid, cur_nx, cur_ny, p1, p2)
                max_sh_len = max((math.hypot(s[1][0] - s[0][0], s[1][1] - s[0][1]) for s in shoulder_segs), default=0.0)
                shoulder_over = max_sh_len > max_shoulder_len
                pad = 0.85 * inv_s
                col_cnt = sum(1 for ob in occupied_text_boxes if _boxes_overlap(tbox, ob, pad=pad))
                inside_part = _boxes_overlap(tbox, part_bbox, pad=0.35 * inv_s)
                virt_lines = [
                    ((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)))
                    for e in virt
                    if e.dxftype() == "LINE"
                ] + shoulder_segs
                # Explicitly construct the two extension lines (p1_use->dim_p1, p2_use->dim_p2) & dim shaft (dim_p1->dim_p2)
                # so NO candidate whose ext-lines or shaft slice an already-placed annotation box can sneak through!
                dim_p1_c = (p1[0] + cur_nx * dist, p1[1] + cur_ny * dist)
                dim_p2_c = (p2[0] + cur_nx * dist, p2[1] + cur_ny * dist)
                explicit_dim_segs = [(p1_use, dim_p1_c), (p2_use, dim_p2_c), (dim_p1_c, dim_p2_c)]
                all_cand_lines = virt_lines + explicit_dim_segs
                self_pad = 0.45 * inv_s
                tbox_self = (tbox[0] - self_pad, tbox[1] - self_pad, tbox[2] + self_pad, tbox[3] + self_pad)
                self_cut_cnt = sum(1 for s, en in virt_lines if _segments_intersect_box(s, en, tbox_self))
                ob_pad_cc = 0.60 * inv_s
                cross_cut_cnt = sum(
                    1 for ob in occupied_text_boxes
                    if any(
                        _segments_intersect_box(s, en, (ob[0] - ob_pad_cc, ob[1] - ob_pad_cc, ob[2] + ob_pad_cc, ob[3] + ob_pad_cc))
                        for s, en in all_cand_lines
                    )
                )
                old_cut_cnt = sum(
                    1 for s, en in (occupied_dim_segments or ()) if _segments_intersect_box(s, en, tbox_self)
                )
                # Check if ANY pending later dimension on the same side will shoot an extension line through tbox!
                # Use m_pad = 0.85 * inv_s (> ob_pad_cc = 0.60 * inv_s) so any cleared earlier dim is GUARANTEED
                # not to trigger cross_cut_cnt on later dims on the same side!
                future_cut_cnt = 0
                if future_ext_coords and cur_side in future_ext_coords:
                    m_pad = 0.85 * inv_s
                    if not is_vertical_dim and abs(dy) < 1e-3:
                        for f_item in future_ext_coords[cur_side]:
                            f_coord, f_span = float(f_item[0]), float(f_item[1])
                            f_later = (int(f_item[2]) > cur_dim_idx) if (cur_dim_idx is not None and len(f_item) >= 3) else (f_span >= span - 0.15)
                            if (
                                f_later
                                and abs(f_coord - p1[0]) > 0.15
                                and abs(f_coord - p2[0]) > 0.15
                                and (tbox[0] - m_pad <= f_coord <= tbox[2] + m_pad)
                            ):
                                future_cut_cnt += 1
                    elif is_vertical_dim:
                        for f_item in future_ext_coords[cur_side]:
                            f_coord, f_span = float(f_item[0]), float(f_item[1])
                            f_later = (int(f_item[2]) > cur_dim_idx) if (cur_dim_idx is not None and len(f_item) >= 3) else (f_span >= span - 0.15)
                            if (
                                f_later
                                and abs(f_coord - p1[1]) > 0.15
                                and abs(f_coord - p2[1]) > 0.15
                                and (tbox[1] - m_pad <= f_coord <= tbox[3] + m_pad)
                            ):
                                future_cut_cnt += 1
                if (
                    col_cnt == 0
                    and not inside_part
                    and self_cut_cnt == 0
                    and cross_cut_cnt == 0
                    and old_cut_cnt == 0
                    and future_cut_cnt == 0
                    and not shoulder_over
                ):
                    occupied_text_boxes.append(tbox)
                    for sh_p1, sh_p2 in shoulder_segs:
                        _sh_dx, _sh_dy = sh_p2[0] - sh_p1[0], sh_p2[1] - sh_p1[1]
                        _sh_l = math.hypot(_sh_dx, _sh_dy)
                        if _sh_l > 19.5 * inv_s:
                            _sh_r = (19.5 * inv_s) / _sh_l
                            sh_p2 = (sh_p1[0] + _sh_dx * _sh_r, sh_p1[1] + _sh_dy * _sh_r)
                        sh_e = msp.add_line(sh_p1, sh_p2, dxfattribs={"layer": "DIM"})
                        try:
                            sh_e.set_xdata(APPID, [(1000, json.dumps({"entity_role": "DIM_SHOULDER", "owner_handle": dim.dimension.dxf.handle}, ensure_ascii=False))])
                        except Exception:
                            pass
                    dim_entity = dim.dimension
                    final_p1_use, final_p2_use = p1_use, p2_use
                    final_side_used = cur_side
                    final_track_coord = cur_track_coord
                    break
                # Strict collision-free fallback ranking: NEVER accept text collision or ext-line cut while free slots exist!
                sh_pen = (2e5 + ((max_sh_len - max_shoulder_len) / inv_s) * 1e4) if shoulder_over else 0.0
                pen = (
                    (1e7 if inside_part else 0.0)
                    + col_cnt * 1e6
                    + cross_cut_cnt * 1e6
                    + self_cut_cnt * 6e5
                    + old_cut_cnt * 5e5
                    + sh_pen
                    + future_cut_cnt * 2e4
                    + s_idx * (4.5e5 if _has_ref_pside_m else 45.0)
                    + tier * 8.0
                    + slot_idx * 1.5
                )
                if best_fallback is None or pen < best_fallback[0]:
                    best_fallback = (pen, cur_side, sign * dist, tx, ty, 0.0, ov_use, dim_line_mid, p1_use, p2_use, (cur_nx, cur_ny))
                msp.delete_entity(dim.dimension)
            if dim_entity is not None:
                break
        if dim_entity is not None:
            break
        # Strict GT side lock: if s_idx == 0 (explicit GT side!) has a text-collision-free candidate
        # outside the body, DO NOT jump to the opposite side and inflate viewport height!
        if s_idx == 0 and _has_ref_pside_m and best_fallback is not None and best_fallback[0] < 4.5e5:
            break

    if dim_entity is None:
        fb_mid = (0.5 * (p1[0] + p2[0]) + nx * (max(max_part_proj, 0.0) + base_margin), 0.5 * (p1[1] + p2[1]) + ny * (max(max_part_proj, 0.0) + base_margin))
        fb_n = (nx, ny)
        if best_fallback is not None:
            _, _fs, f_signed_dist, f_tx, f_ty, _, f_ov, f_mid, f_p1, f_p2, fb_n = best_fallback
            fb_mid = f_mid
            final_p1_use, final_p2_use = f_p1, f_p2
            final_side_used = _fs
            final_track_coord = f_mid[0] if is_vertical_dim else f_mid[1]
            if ((silhouette_pts or section_core_geom) and is_axis_aligned) or _force_ortho_v or _force_ortho_h:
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
            dist = max(max_part_proj, 0.0) + base_margin + min(rail_index + 3, 7) * rail_step
            raw_nx, raw_ny = -dy / span, dx / span
            sign = 1.0 if (raw_nx * nx + raw_ny * ny) >= 0 else -1.0
            dim = msp.add_aligned_dim(
                p1=p1, p2=p2, distance=sign * dist, text=cad_text,
                dimstyle="EZDXF", override=dict(base_override), dxfattribs={"layer": "DIM"},
            )
            above_shift = txt_h * (1.20 if upper_dev is not None else 0.90)
            fb_mid = (0.5 * (p1[0] + p2[0]) + nx * dist, 0.5 * (p1[1] + p2[1]) + ny * dist)
            dim.set_location((fb_mid[0] + nx * above_shift, fb_mid[1] + ny * above_shift), leader=False, relative=False)
        _safe_render_dim(dim, inv_s=inv_s)
        t_ents = [e for e in dim.dimension.virtual_entities() if e.dxftype() in ("TEXT", "MTEXT")]
        ext = bbox.extents(t_ents)
        if ext.has_data:
            ftbox = (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))
            occupied_text_boxes.append(ftbox)
            for sh_p1, sh_p2 in _compute_connecting_shoulder(ftbox, fb_mid, fb_n[0], fb_n[1], p1, p2):
                _sh_dx, _sh_dy = sh_p2[0] - sh_p1[0], sh_p2[1] - sh_p1[1]
                _sh_l = math.hypot(_sh_dx, _sh_dy)
                if _sh_l > 19.5 * inv_s:
                    _sh_r = (19.5 * inv_s) / _sh_l
                    sh_p2 = (sh_p1[0] + _sh_dx * _sh_r, sh_p1[1] + _sh_dy * _sh_r)
                if not _segments_intersect_box(sh_p1, sh_p2, ftbox):
                    sh_e = msp.add_line(sh_p1, sh_p2, dxfattribs={"layer": "DIM"})
                    try:
                        sh_e.set_xdata(APPID, [(1000, json.dumps({"entity_role": "DIM_SHOULDER", "owner_handle": dim.dimension.dxf.handle}, ensure_ascii=False))])
                    except Exception:
                        pass
        dim_entity = dim.dimension

    if is_axis_aligned:
        record_dim_track(final_side_used, final_track_coord, u_lo_track, u_hi_track, occupied_dim_tracks)
    _recolor_dim_block(dim_entity)
    if occupied_dim_segments is not None:
        for _ve in dim_entity.virtual_entities():
            if _ve.dxftype() == "LINE":
                _vp1 = (float(_ve.dxf.start.x), float(_ve.dxf.start.y))
                _vp2 = (float(_ve.dxf.end.x), float(_ve.dxf.end.y))
                if math.hypot(_vp2[0] - _vp1[0], _vp2[1] - _vp1[1]) > 1e-3:
                    occupied_dim_segments.append((_vp1, _vp2))
    meta_out = dict(metadata)
    meta_out["anchor_scope"] = anchor_scope
    meta_out["snapped_p1"] = [round(float(final_p1_use[0]), 3), round(float(final_p1_use[1]), 3)]
    meta_out["snapped_p2"] = [round(float(final_p2_use[0]), 3), round(float(final_p2_use[1]), 3)]
    dim_entity.set_xdata(APPID, [(1000, json.dumps(meta_out, ensure_ascii=False))])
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
    part_bbox: tuple[float, float, float, float] | None = None,
    future_ext_coords: Mapping[str, Sequence[tuple[float, float]]] | None = None,
    typo_scale: float = 1.0,
) -> list[Any]:
    """Draw a crisp vector CPK hexagon (<A>/<01>) or FAI circle ((B)/(02)) adjacent to a dimension text,
    strictly avoiding part_bbox, ALL occupied annotation boxes, ALL segments, and pending extension lines."""
    parsed = _parse_cpk_symbol(cpk_symbol, is_critical_cpk=is_critical_cpk)
    if parsed is None or text_box is None:
        return []
    kind, inner = parsed
    inv_s = 1.0 / max(paper_scale, 0.05)
    ts_b = max(0.72, min(1.0, float(typo_scale)))
    r = (1.80 if len(inner) <= 1 else 2.10) * ts_b * inv_s
    x0, y0, x1, y1 = text_box[0] - 0.85 * inv_s, text_box[1] - 0.25 * inv_s, text_box[2] + 0.85 * inv_s, text_box[3] + 0.25 * inv_s
    cx_t = 0.5 * (x0 + x1)
    cy_t = 0.5 * (y0 + y1)

    from .quality_audit import _segments_intersect_box

    # V5.5 Strict Inline CPK Attachment: align CPK hexagons (<01>..) & FAI circles ((01)..)
    # inline along the owning text axis (top/bottom FIRST for vertical rotated text, left/right FIRST
    # for horizontal text) with compact 0.9–3.8 mm gap so balloons stay tidy and never widen side rails!
    _is_vert_tb = (y1 - y0) > (x1 - x0) * 1.15
    candidates: list[tuple[float, float, float]] = []
    for gap_mm in (0.9, 1.5, 2.2, 3.0, 3.8):
        g = gap_mm * inv_s
        if _is_vert_tb:
            candidates.extend([
                (cx_t, y1 + r + g, gap_mm),
                (cx_t, y0 - r - g, gap_mm),
                (x1 + r + g, cy_t, gap_mm + 0.35),
                (x0 - r - g, cy_t, gap_mm + 0.35),
                (x1 + r + g, y1 + r * 0.55 + g * 0.30, gap_mm + 0.6),
                (x0 - r - g, y1 + r * 0.55 + g * 0.30, gap_mm + 0.6),
                (x1 + r + g, y0 - r * 0.55 - g * 0.30, gap_mm + 0.6),
                (x0 - r - g, y0 - r * 0.55 - g * 0.30, gap_mm + 0.6),
            ])
        else:
            candidates.extend([
                (x1 + r + g, cy_t, gap_mm),
                (x0 - r - g, cy_t, gap_mm),
                (cx_t, y1 + r + g, gap_mm + 0.35),
                (cx_t, y0 - r - g, gap_mm + 0.35),
                (x1 + r + g, y1 + r * 0.55 + g * 0.30, gap_mm + 0.6),
                (x0 - r - g, y1 + r * 0.55 + g * 0.30, gap_mm + 0.6),
                (x1 + r + g, y0 - r * 0.55 - g * 0.30, gap_mm + 0.6),
                (x0 - r - g, y0 - r * 0.55 - g * 0.30, gap_mm + 0.6),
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

    chosen_center = (candidates[0][0], candidates[0][1])
    chosen_box = (chosen_center[0] - r, chosen_center[1] - r, chosen_center[0] + r, chosen_center[1] + r)
    best_pen = 1e18
    seg_pad = 0.85 * inv_s
    for idx_c, (bcx, bcy, gap_est_mm) in enumerate(candidates):
        bbox_c = (bcx - r, bcy - r, bcx + r, bcy + r)
        seg_box = (bcx - r - seg_pad, bcy - r - seg_pad, bcx + r + seg_pad, bcy + r + seg_pad)
        on_body = 0 if (part_bbox is None or _is_box_clear_of_part(bbox_c, part_bbox, inv_s, pad_mm=2.0)) else 1
        ov_cnt = sum(1 for ob in occupied_text_boxes if _boxes_overlap(bbox_c, ob, pad=0.8 * inv_s))
        seg_cnt = sum(1 for s0, s1 in occupied_dim_segments if _segments_intersect_box(s0, s1, seg_box))
        fut_cnt = 0
        if part_bbox is not None:
            if bcy > part_bbox[3] or bcy < part_bbox[1]:
                fut_cnt += sum(1 for fx in fut_x_coords if bbox_c[0] - 0.55 * inv_s <= fx <= bbox_c[2] + 0.55 * inv_s)
            if bcx > part_bbox[2] or bcx < part_bbox[0]:
                fut_cnt += sum(1 for fy in fut_y_coords if bbox_c[1] - 0.55 * inv_s <= fy <= bbox_c[3] + 0.55 * inv_s)
        far_pen = 6e4 if gap_est_mm > 3.2 else 0.0
        pen = on_body * 1e7 + ov_cnt * 1e6 + seg_cnt * 8e5 + far_pen + fut_cnt * 4e4 + gap_est_mm * 120.0 + idx_c * 2.0
        if pen < best_pen:
            best_pen = pen
            chosen_center = (bcx, bcy)
            chosen_box = bbox_c
        if on_body == 0 and ov_cnt == 0 and seg_cnt == 0 and fut_cnt == 0 and gap_est_mm <= 2.5:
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

    th = (1.60 if len(inner) <= 1 else 1.38) * inv_s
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
    max_callouts: int = 10,
    view_silhouette_geom: Mapping[str, dict[str, Any]] | None = None,
    cylinders: Sequence[LogicalCylinder] | None = None,
    canonical_frame: Mapping[str, Any] | None = None,
    view_offsets: Mapping[str, tuple[float, float]] | None = None,
    aag: BRepAAG | None = None,
    typo_scale: float = 1.0,
) -> int:
    """Render approved local process callouts STRICTLY outside part_bbox with physical grounding,
    datum-axis hole-center binding, standalone directional arrows (重力方向/開口方向/毛邊方向),
    accurate CJK widths, filled arrowheads, and strict zero-collision placement."""
    if not callouts or not view_order:
        return 0
    inv_s = 1.0 / max(paper_scale, 0.05)
    from .quality_audit import _segments_intersect_box

    _DIR_CALLOUT_KEYS = ("重力方向", "開口方向", "毛邊方向", "出風方向", "進風方向", "GRAVITY", "AIRFLOW", "FLOW DIRECTION", "BURR DIRECTION")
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
    seen_texts: set[tuple[str, str]] = set()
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
                            "rel_pos": [1.22, 0.45],
                            "rel_tip": [0.50, 0.50],
                            "_auto_blind_tips": bl_pts,
                        })
                        break

    for raw_c in eff_callouts:
        if drawn >= max_callouts + 1:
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
        txt = clean_engineering_text(raw_txt)
        if is_non_callout_view_title(txt):
            continue
        if any(k in txt.upper() for k in ("條碼", "BARCODE")):
            txt = re.sub(r"(條碼|BARCODE)\s*[-_:：]?\s*[A-Z0-9]{6,}", r"\1-[待確認料號]", txt, flags=re.IGNORECASE)
        txt = _truncate_cjk_line(txt, max_cols=40.0)
        target_v = v_req if v_req in view_part_bboxes else view_order[0]
        seen_key = (target_v, txt)
        if not txt or seen_key in seen_texts:
            continue
        seen_texts.add(seen_key)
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
        is_off_c = out_r_c > 0.18 * min(pw_b, ph_b)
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
        ring_extras_mm = (
            (0.0, 3.8, 7.8, 12.2, 17.0, 22.5, 29.0)
            if ts_c < 0.95
            else (0.0, 5.0, 10.5, 16.5, 23.0, 30.0, 38.0, 48.0, 58.0)
        )

        best_choice: tuple[float, tuple[float, float], tuple[float, float], tuple[float, float], float, tuple[float, float, float, float]] | None = None

        # Ring-outer / angle-inner search: always prefer a compact nearby angle over shooting 45mm into orbit!
        for r_idx, extra_mm in enumerate(ring_extras_mm):
            for a_idx, ang_deg in enumerate(cand_angles):
                ra = math.radians(ang_deg)
                cos_a, sin_a = math.cos(ra), math.sin(ra)
                wrong_hemi_c = 3e5 if (is_off_c and (cos_a * out_ux_c + sin_a * out_uy_c) < -0.05) else 0.0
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
                        cut_pad = 1.70 * inv_s
                        cut_l = sum(
                            1 for ob in occ_boxes
                            if _segments_intersect_box(base_hit, ep, (ob[0] - cut_pad, ob[1] - cut_pad, ob[2] + cut_pad, ob[3] + cut_pad))
                            or _segments_intersect_box(ep, lp, (ob[0] - cut_pad, ob[1] - cut_pad, ob[2] + cut_pad, ob[3] + cut_pad))
                        )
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
        before = len(msp)
        _add_filled_arrowhead(msp, p_hit, ep, 2.6 * inv_s, layer="CALLOUT")
        msp.add_line(p_hit, ep, dxfattribs={"layer": "CALLOUT"})
        # Draw collision-safe multi-branch secondary leader arrows from shared elbow ep!
        for br_tip in extra_branch_tips:
            if math.hypot(br_tip[0] - p_hit[0], br_tip[1] - p_hit[1]) < 1.5:
                continue
            br_cuts = any(
                _segments_intersect_box(br_tip, ep, (ob[0] - 0.65 * inv_s, ob[1] - 0.65 * inv_s, ob[2] + 0.65 * inv_s, ob[3] + 0.65 * inv_s))
                for ob in occ_boxes
            )
            if not br_cuts:
                _add_filled_arrowhead(msp, br_tip, ep, 2.3 * inv_s, layer="CALLOUT")
                msp.add_line(br_tip, ep, dxfattribs={"layer": "CALLOUT"})
                occ_segs.append((br_tip, ep))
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
        if not (lyr in ("VISIBLE", "SECTION_HATCH", "CENTER", "CENTER_PITCH") or lyr.startswith("VISIBLE_SOLID_")):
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
    stepped_section_spec: Any = None,
    auxiliary_views: Sequence[Any] | None = None,
    gt_has_detail: bool | None = None,
    spec_tables: Sequence[dict[str, Any]] | None = None,
    use_iso_cross_layout: bool = True,
    png_dpi: int = 300,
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
    # Resolve exact 3D tube spine bends for TUBE_BEND_ANGLE ray projection (153.1° / 63.1° / 177.1°)
    tube_bends_3d: list[dict[str, Any]] = []
    if isinstance(analysis.get("tube_spine"), Mapping) and analysis["tube_spine"].get("bends"):
        tube_bends_3d = list(analysis["tube_spine"]["bends"])
    elif part_family.upper() == "HEATPIPE_TUBE" or any(
        str(it.get("measurement_role") or "").upper() == "TUBE_BEND_ANGLE"
        for it in (analysis.get("intents") or ())
        if isinstance(it, Mapping)
    ):
        try:
            from .tube_spine_extractor import extract_tube_spine

            tube_bends_3d = list(extract_tube_spine(aag).get("bends") or ())
        except Exception:
            tube_bends_3d = []

    intents_by_id: dict[str, dict[str, Any]] = {}
    for raw_it in (analysis.get("intents") or []):
        if isinstance(raw_it, dict) and raw_it.get("intent_id"):
            intents_by_id[str(raw_it["intent_id"])] = _reproject_intent_for_frame(
                raw_it, base_frame, active_frame, tube_spine_bends=tube_bends_3d
            )

    def _get_aligned_intent(sel_obj: dict[str, Any]) -> dict[str, Any] | None:
        iid_k = sel_obj.get("intent_id")
        if iid_k and str(iid_k) in intents_by_id:
            return intents_by_id[str(iid_k)]
        inline_it = sel_obj.get("intent")
        if isinstance(inline_it, dict):
            reproj = _reproject_intent_for_frame(
                inline_it, base_frame, active_frame, tube_spine_bends=tube_bends_3d
            )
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
    want_iso = ("iso" in enabled_list)
    want_auxiliary = ("auxiliary" in enabled_list) or ("auxiliary" in explicit_sel_views)
    if has_explicit_enabled:
        want_section = ("section" in enabled_list) or bool(include_section) or ("section" in multi_view_requested)
        active_views = [v for v in enabled_list if v not in ("section", "iso", "auxiliary")]
        for mv in multi_view_requested:
            if mv not in ("section", "iso", "auxiliary") and mv not in active_views:
                active_views.append(mv)
        if not active_views and not want_section:
            active_views = ["front"]
        protected_views: set[str] = set(active_views) | (multi_view_requested - {"section", "iso", "auxiliary"})
    else:
        want_section = bool(include_section) or ("section" in explicit_sel_views)
        if simplified_views and is_rot_sym:
            active_views = ["front", "top"]
        else:
            active_views = ["front", "top", "right"]
        for sv in explicit_sel_views:
            if sv not in ("section", "iso", "auxiliary") and sv not in active_views:
                active_views.append(sv)
        # Protect explicitly requested non-default views (back/left/bottom) and multi-view targets
        protected_views = {v for v in explicit_sel_views if v in ("back", "left", "bottom")} | (multi_view_requested - {"section", "iso", "auxiliary"})

    back_explicitly_requested = ("back" in protected_views) or ("back" in explicit_sel_views) or ("back" in enabled_list)

    # H2-3: Unlabeled Multi-Blade Rotor Side/Bottom Cross-Section auto-promotion (U01/U02).
    # Trigger ONLY when "section" is NOT already requested and either:
    #   (a) view_alignment_plan carries section_inference == "unlabeled_rotor_internal_dims", OR
    #   (b) high-blade-count IMPELLER_BLADE has internal bore/hub-step dims assigned to a thin side/bottom view.
    promoted_side_views: set[str] = set()
    if not want_section:
        sec_inf_plan = str((eff_alignment_plan or {}).get("section_inference") or "").strip().lower()
        p_ax_raw_h2 = classification.get("primary_axis")
        p_ax_u_h2 = _unit(p_ax_raw_h2) if (p_ax_raw_h2 and len(p_ax_raw_h2) == 3) else None
        side_cands_in_active: list[str] = []
        for av_c in active_views:
            if av_c not in ("top", "bottom", "left", "right"):
                continue
            if p_ax_u_h2 is not None:
                v_n_c = tuple(float(x) for x in _view_basis_6(av_c, active_frame)["normal"])
                if abs(_dot(p_ax_u_h2, v_n_c)) <= 0.20:
                    side_cands_in_active.append(av_c)
            else:
                side_cands_in_active.append(av_c)

        has_internal_side_dims = False
        if side_cands_in_active:
            for sel_c in selections:
                it_c = _get_aligned_intent(sel_c)
                if not it_c:
                    continue
                svs_c = _sel_explicit_views(sel_c)
                pref_c = str(it_c.get("preferred_view") or "front").lower()
                assigned_c = svs_c if svs_c else [pref_c]
                if not any(v_c in side_cands_in_active for v_c in assigned_c):
                    continue
                dt_c = str(it_c.get("dim_type") or "").upper()
                mr_c = str(it_c.get("measurement_role") or "").upper()
                if (
                    dt_c == "DIAMETER"
                    or bool(it_c.get("is_internal_feature"))
                    or mr_c in ("ANNULAR_HEIGHT", "ANNULAR_AXIAL_HEIGHT", "ANNULAR_OVERALL_HEIGHT", "DATUM_STEP_SPAN", "PLANAR_WALL_THICKNESS", "PLANAR_SPAN_DISTANCE", "COAXIAL_FINE_STEP")
                ):
                    has_internal_side_dims = True
                    break

        is_high_blade_rotor = bool(
            part_family.upper() == "IMPELLER_BLADE"
            and len(getattr(aag, "faces", {})) >= 48
            and has_internal_side_dims
        )
        if sec_inf_plan == "unlabeled_rotor_internal_dims" or is_high_blade_rotor:
            want_section = True
            for sc_v in side_cands_in_active:
                if sc_v not in multi_view_requested:
                    promoted_side_views.add(sc_v)
                    if sc_v in active_views and len(active_views) > 1:
                        active_views.remove(sc_v)
                    protected_views.discard(sc_v)

    vp = V3ViewProjector(canonical_frame=active_frame)
    cylinders = merge_logical_cylinders(aag)

    # V5.2 Sprint C3: Universal cold-start blind asymmetric view detection (adds BACK when -ez has
    # distinct pockets/steps and ISO on non-rotational blind parts without DB reference views)
    if (not has_explicit_enabled) and (not simplified_views):
        cold_extras = detect_cold_start_extra_views(
            aag, cylinders, active_frame, part_family=part_family, is_rot_sym=is_rot_sym
        )
        if "back" in cold_extras:
            if "back" not in active_views:
                f_idx_c = active_views.index("front") + 1 if "front" in active_views else len(active_views)
                active_views.insert(f_idx_c, "back")
            protected_views.add("back")
            back_explicitly_requested = True
        if "iso" in cold_extras:
            want_iso = True

    # V5.2 Sprint C3: Smooth G1 tangent edges (Rg1LineVCompound) for non-rotational, non-molded-housing parts
    use_smooth_tangents = (not is_rot_sym) and (part_family.upper() != "HOUSING_BLOWER")

    # V5-M5: Resolve optional multi-segment stepped/offset section spec from caller, analysis, or alignment plan
    raw_stepped_spec = (
        stepped_section_spec
        if stepped_section_spec is not None
        else (
            analysis.get("stepped_section_spec")
            or eff_alignment_plan.get("stepped_section_spec")
            or (analysis.get("view_topology") or {}).get("stepped_section_spec")
        )
    )
    normalized_stepped_spec = normalize_stepped_section_spec(raw_stepped_spec) if raw_stepped_spec else None

    section_view_data = None
    sec_proj_view = ""
    if want_section:
        # V5.2 Group-1 Universal ISO 128-50 Guard:
        # Bladed rotational impellers (IMPELLER_BLADE) and non-stepped rotational parts MUST use
        # _build_universal_section_view so radial blades stay UNHATCHED (hatch_clip_x_band/y_band)!
        _skip_stepped_for_rot = (
            part_family.upper() == "IMPELLER_BLADE"
            or (is_rot_sym and not bool((normalized_stepped_spec or {}).get("is_stepped")))
        )
        if normalized_stepped_spec is not None and not _skip_stepped_for_rot:
            section_view_data = build_stepped_section_geometry(
                vp,
                shape,
                aag,
                normalized_stepped_spec,
                canonical_frame=active_frame,
                extract_solids_fn=_extract_sorted_solids,
                is_solid_shaft_fn=_is_longitudinal_solid_shaft,
                chain_loops_fn=_chain_segments_to_loops,
                solid_layer_fn=_solid_layer_name,
            )
        if section_view_data is None:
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

    # V5.2 Sprint C3: Secondary horizontal full cross-section for axisymmetric rotational impellers
    # carrying BOTH vertical SECTION A-A and BOTTOM view (computed in 1ms via exact 90° rotation
    # after ortho projection — zero slow redundant OCCT boolean cut!)
    bottom_section_data: dict[str, Any] | None = None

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

    projected = _project_views_safe(
        vp,
        shape,
        view_names=list(active_views),
        include_smooth_tangents=use_smooth_tangents,
    )

    if (
        section_view_data is not None
        and "bottom" in projected
        and part_family.upper() in ("IMPELLER_BLADE", "CASING_RING")
        and float(section_view_data["size"][1]) > float(section_view_data["size"][0]) * 1.25
        and float(projected["bottom"]["size"][0]) > float(projected["bottom"]["size"][1]) * 1.25
    ):
        try:
            bottom_section_data = rotate_section_view_90(section_view_data, projected["bottom"]["bbox"])
        except Exception:
            bottom_section_data = None

    # V5.2 Sprint C3: Build true-length oblique AUXILIARY VIEW when oblique sub-bodies exist in active_frame
    aux_view_data: dict[str, Any] | None = None
    oblique_sbs_render = list(analysis.get("oblique_subbodies") or [])
    if want_auxiliary and not oblique_sbs_render:
        try:
            oblique_sbs_render = detect_oblique_subbodies_for_frame(aag, active_frame)
        except Exception:
            oblique_sbs_render = []
    if want_auxiliary and oblique_sbs_render:
        try:
            aux_built = build_oblique_auxiliary_view(
                vp,
                shape,
                aag,
                active_frame,
                oblique_sbs_render,
                cylinders=cylinders,
                include_smooth_tangents=use_smooth_tangents,
                extract_solids_fn=_extract_sorted_solids,
                solid_layer_fn=_solid_layer_name,
            )
            if aux_built is not None:
                aux_view_data, aux_intents_local = aux_built
                projected["auxiliary"] = aux_view_data
                for ait in aux_intents_local:
                    aid_k = str(ait["intent_id"])
                    if aid_k not in intents_by_id:
                        intents_by_id[aid_k] = ait
        except Exception:
            aux_view_data = None

    # V5.2 Sprint C3: Build upright 3D ISO VIEW when requested by reference or cold-start blind detector
    iso_view_data: dict[str, Any] | None = None
    if want_iso:
        try:
            cand_iso = project_isometric_view(
                vp,
                shape,
                active_frame,
                include_smooth_tangents=use_smooth_tangents,
                extract_solids_fn=_extract_sorted_solids,
                solid_layer_fn=_solid_layer_name,
            )
            if cand_iso.get("visible"):
                iso_view_data = cand_iso
        except Exception:
            iso_view_data = None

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

    # Assemble final view order (1..8 views including optional section & oblique auxiliary)
    view_order = (
        list(effective_views)
        + (["section"] if section_view_data is not None else [])
        + (["auxiliary"] if aux_view_data is not None else [])
    )
    if not view_order:
        view_order = ["front"]

    def _intent_supports_view(intent_obj: dict[str, Any], vname: str) -> bool:
        ancs = intent_obj.get("anchors_by_view") or {}
        dt_i = str(intent_obj.get("dim_type") or "").upper()
        has_3d_rad = dt_i in ("RADIUS", "CHAMFER") and (intent_obj.get("p1_3d") is not None or intent_obj.get("center_3d") is not None)
        if vname == "section":
            return (
                "section" in ancs
                or (bool(sec_proj_view) and sec_proj_view in ancs)
                or str(intent_obj.get("measurement_role") or "").upper() == "REVOLVED_ENVELOPE_OD"
                or has_3d_rad
            )
        return (vname in ancs) or has_3d_rad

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
            if rv in promoted_side_views and "section" in view_order and _intent_supports_view(intent_obj, "section"):
                return ["section"]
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
    total_vis_edge_est = 0
    for v in view_order:
        vd = (
            section_view_data
            if v == "section"
            else (bottom_section_data if (v == "bottom" and bottom_section_data is not None) else projected[v])
        )
        total_vis_edge_est += len(vd.get("visible") or ())
        bx0, by0, bx1, by1 = vd["bbox"]
        w = max(bx1 - bx0, 1.0)
        h = max(by1 - by0, 1.0)
        pad_factor = 1.32 if dims_per_view.get(v, 0) >= 4 else (1.22 if dims_per_view.get(v, 0) > 0 else 1.08)
        est_boxes.append((w * pad_factor, h * pad_factor))

    total_dims_sheet = sum(dims_per_view.values())
    sheet_typo_scale = (
        0.72
        if (len(view_order) >= 6 and total_dims_sheet >= 40)
        else (0.78 if ((len(view_order) >= 5 and total_dims_sheet >= 22) or total_dims_sheet >= 32) else 1.0)
    )
    paper_scale = _pick_standard_scale(est_boxes, usable_w=394.0, usable_h=228.0, gap_mm=7.0, view_names=view_order)
    scale_idx = min(STANDARD_SCALES.index(paper_scale) + 3, len(STANDARD_SCALES) - 1)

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

    # V5-M5: Full multi-column Notes + UNMODELED_IN_3D disclosure + optional Spec Tables
    unmodeled_views_list: list[str] = []
    for uv_src in (
        auxiliary_views,
        analysis.get("auxiliary_views"),
        eff_alignment_plan.get("unmodeled_in_3d_views"),
        eff_alignment_plan.get("unmodeled_views"),
        (analysis.get("view_topology") or {}).get("unmodeled_in_3d_views"),
    ):
        if isinstance(uv_src, (list, tuple)):
            for uv_item in uv_src:
                if isinstance(uv_item, Mapping):
                    lbl_u = str(uv_item.get("label") or uv_item.get("title") or uv_item.get("name") or "").strip()
                    if lbl_u and lbl_u not in unmodeled_views_list:
                        unmodeled_views_list.append(lbl_u)
                elif uv_item:
                    s_u = str(uv_item).strip()
                    if s_u and s_u not in unmodeled_views_list:
                        unmodeled_views_list.append(s_u)

    if aux_view_data is not None:
        unmodeled_views_list = [
            u for u in unmodeled_views_list
            if "auxiliary" not in u.lower() and "輔助視圖" not in u and "補助視圖" not in u
        ]

    eff_spec_tables = (
        list(spec_tables)
        if spec_tables is not None
        else list(
            analysis.get("spec_tables")
            or eff_alignment_plan.get("spec_tables")
            or (analysis.get("view_topology") or {}).get("spec_tables")
            or ()
        )
    )
    eff_gt_has_detail = (
        gt_has_detail
        if gt_has_detail is not None
        else (
            bool(analysis["gt_has_detail"])
            if "gt_has_detail" in analysis and analysis["gt_has_detail"] is not None
            else None
        )
    )
    clean_notes_for_layout = prepare_full_notes_v5(
        drawing_notes,
        unmodeled_views=unmodeled_views_list,
        max_notes=30,
    )
    notes_layout_plan = layout_full_notes_v5(
        clean_notes_for_layout,
        tx0=10.0,
        sheet_h=297.0,
        margin=10.0,
        tol_table_top=48.0,
    )
    notes_avoid_box = notes_layout_plan.get("avoid_box")
    fixed_avoid_boxes: list[tuple[float, float, float, float]] = [
        (290.5, 266.5, 411.5, 288.5),  # Top-right REVISIONS table [292..410, 269..287] + tight 1.5mm pad
        (8.5, 8.5, 88.5, 46.5),        # Bottom-left GENERAL TOLERANCE table [10..86, 10..44] + tight pad
        (228.0, 8.5, 411.5, 50.0),     # Bottom-right CORPORATE TITLE BLOCK [230..410, 10..48] + tight pad
    ]
    spec_tables_avoid_box = plan_and_draw_spec_tables_v5(
        None,
        eff_spec_tables,
        width=420.0,
        height=297.0,
        margin=10.0,
        revisions_bottom_y=269.0,
    )
    if spec_tables_avoid_box is not None:
        fixed_avoid_boxes.append(spec_tables_avoid_box)

    def _build_fine_auto_scales(s_lo: float, s_hi: float) -> list[float]:
        """Generate up to 4 descending clean 0.05-step engineering ratios strictly inside (s_lo, s_hi)."""
        cands_05: list[float] = []
        if s_hi <= 1.0 + 1e-6:
            inv_lo = int(round((1.0 / s_hi) * 20)) + 1
            inv_hi = int(round((1.0 / s_lo) * 20)) - 1
            for k in range(inv_lo, inv_hi + 1):
                sv = 20.0 / float(k)
                if s_lo + 1e-4 < sv < s_hi - 1e-4:
                    cands_05.append(sv)
        else:
            k_hi = int(round(s_hi * 20)) - 1
            k_lo = int(round(s_lo * 20)) + 1
            for k in range(k_hi, k_lo - 1, -1):
                sv = float(k) / 20.0
                if s_lo + 1e-4 < sv < s_hi - 1e-4:
                    cands_05.append(sv)
        cands_05.sort(reverse=True)
        if len(cands_05) <= 4:
            return cands_05
        # Prefer clean 0.1-step ratios when available, always covering the upper/mid/lower band!
        idxs = [0, len(cands_05) // 3, (2 * len(cands_05)) // 3, len(cands_05) - 1]
        return [cands_05[i] for i in dict.fromkeys(idxs)]

    attempt_idx = scale_idx
    allow_detail_b = True
    rendered_iso_vp = False
    failed_hi_scale: float | None = None
    active_fine_scale: float | None = None
    fine_scale_queue: list[float] = []
    fine_refine_done = False

    def _step_down_scale() -> None:
        nonlocal attempt_idx, allow_detail_b, failed_hi_scale, active_fine_scale
        if active_fine_scale is not None:
            if fine_scale_queue:
                active_fine_scale = fine_scale_queue.pop(0)
            else:
                active_fine_scale = None
            allow_detail_b = True
        else:
            failed_hi_scale = STANDARD_SCALES[attempt_idx]
            attempt_idx -= 1
            allow_detail_b = True

    while attempt_idx >= 0:
        paper_scale = active_fine_scale if active_fine_scale is not None else STANDARD_SCALES[attempt_idx]
        use_fine_lw = (total_vis_edge_est >= 140) or (paper_scale <= 0.85 and len(view_order) >= 4)
        doc = _setup_v3_document(paper_scale, fine_lineweight=use_fine_lw)
        msp = doc.modelspace()

        # Place each view on its own spacious 1:1 mm Model Space island (far apart so viewports never bleed)
        island_stride = max(aag.diagonal * 4.5, 420.0 / max(paper_scale, 0.05))
        view_offsets: dict[str, tuple[float, float]] = {}
        view_part_bboxes: dict[str, tuple[float, float, float, float]] = {}
        view_entity_lists: dict[str, list[Any]] = {}
        view_silhouette_geom: dict[str, dict[str, Any]] = {}
        view_section_core_geom: dict[str, dict[str, Any]] = {}
        view_occupied_boxes: dict[str, list[tuple[float, float, float, float]]] = {v: [] for v in view_order}
        view_occupied_segs: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]] = {v: [] for v in view_order}
        pending_cutline_labels: dict[str, list[dict[str, Any]]] = {}
        total_circle_arcs = 0

        for idx, v in enumerate(view_order):
            active_sec_vd = (
                section_view_data
                if v == "section"
                else (bottom_section_data if (v == "bottom" and bottom_section_data is not None) else None)
            )
            vd = active_sec_vd if active_sec_vd is not None else projected[v]
            bx0, by0, bx1, by1 = vd["bbox"]
            ox = idx * island_stride - bx0
            oy = -by0
            view_offsets[v] = (ox, oy)
            pbox = (bx0 + ox, by0 + oy, bx1 + ox, by1 + oy)
            view_part_bboxes[v] = pbox

            before_cnt = len(msp)
            tan_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
            part_max_dim_v = max(pbox[2] - pbox[0], pbox[3] - pbox[1], 1.0)
            if active_sec_vd is not None:
                part_min_dim_v = max(min(pbox[2] - pbox[0], pbox[3] - pbox[1]), 1.0)
                h_spacing = max(0.70, min(2.2, part_max_dim_v / 36.0, part_min_dim_v * 0.14))
                h_groups = active_sec_vd.get("hatch_groups") or []
                sec_excl_boxes = active_sec_vd.get("unhatched_shaft_bboxes") or ()
                if len(h_groups) > 1:
                    for grp in h_groups:
                        _draw_polygon_hatch(
                            msp,
                            grp.get("loops") or [],
                            ox,
                            oy,
                            spacing=h_spacing * float(grp.get("spacing_mult") or 1.0),
                            angle_deg=float(grp.get("angle_deg") or 45.0),
                            clip_x_band=active_sec_vd.get("hatch_clip_x_band"),
                            clip_y_band=active_sec_vd.get("hatch_clip_y_band"),
                            exclude_boxes=sec_excl_boxes,
                        )
                else:
                    h_loops = active_sec_vd.get("hatch_loops") or []
                    if h_loops:
                        _draw_polygon_hatch_45(
                            msp,
                            h_loops,
                            ox,
                            oy,
                            spacing=h_spacing,
                            clip_x_band=active_sec_vd.get("hatch_clip_x_band"),
                            clip_y_band=active_sec_vd.get("hatch_clip_y_band"),
                            exclude_boxes=sec_excl_boxes,
                        )
                _, c_vis = _draw_hlr_edges(
                    msp, vd.get("visible") or [], ox, oy, "VISIBLE", part_max_dim=part_max_dim_v
                )
                total_circle_arcs += c_vis
                if active_sec_vd.get("is_secondary_section"):
                    # Single clean vertical revolution axis centerline (no extra small hub-hole lines cluttering rotor section!)
                    sc_cx = 0.5 * (pbox[0] + pbox[2])
                    sc_ov = max(2.2 / max(paper_scale, 0.1), 1.0)
                    msp.add_line((sc_cx, pbox[1] - sc_ov), (sc_cx, pbox[3] + sc_ov), dxfattribs={"layer": "CENTER"})
                else:
                    sec_cl_view = (
                        (sec_proj_view or "top")
                        if v == "section"
                        else str(active_sec_vd.get("sec_proj_view") or "top")
                    )
                    _ref_cl_sec = eff_alignment_plan.get("ref_centerline_counts_by_view")
                    _ac_sec = float(eff_alignment_plan.get("alignment_confidence") or eff_alignment_plan.get("confidence") or 0.0)
                    _skip_sec_cl = (
                        _ac_sec >= 0.75
                        and isinstance(_ref_cl_sec, Mapping)
                        and (v in _ref_cl_sec)
                        and int(_ref_cl_sec.get(v, 1)) == 0
                    )
                    _draw_aag_centerlines(
                        msp,
                        cylinders,
                        sec_cl_view,
                        pbox,
                        ox,
                        oy,
                        paper_scale,
                        rotate_90_ccw=bool(active_sec_vd.get("rotate_90_ccw")),
                        flip_y=bool(active_sec_vd.get("flip_vertical")),
                        canonical_frame=active_frame,
                        visible_edges=vd.get("visible") or (),
                        skip_side_axes=_skip_sec_cl,
                    )
                sec_core_vis = active_sec_vd.get("section_core_visible") or []
                if sec_core_vis:
                    view_section_core_geom[v] = _collect_view_silhouette_geom(sec_core_vis, ox, oy)
            elif v == "auxiliary":
                _, c_vis = _draw_hlr_edges(
                    msp, vd.get("visible") or [], ox, oy, "VISIBLE", part_max_dim=part_max_dim_v
                )
                total_circle_arcs += c_vis
                # Draw ISO centerlines on facing mounting holes in AUXILIARY VIEW (anchors hole dimensions!)
                aux_ov = max(2.0 / max(paper_scale, 0.1), 1.0)
                for h_u, h_v, h_r in (vd.get("aux_holes_2d") or ()):
                    cx_a, cy_a = float(h_u) + ox, float(h_v) + oy
                    arm_a = float(h_r) + aux_ov
                    msp.add_line((cx_a - arm_a, cy_a), (cx_a + arm_a, cy_a), dxfattribs={"layer": "CENTER"})
                    msp.add_line((cx_a, cy_a - arm_a), (cx_a, cy_a + arm_a), dxfattribs={"layer": "CENTER"})
            else:
                _pb_w_h = max(pbox[2] - pbox[0], 1e-6)
                _pb_h_h = max(pbox[3] - pbox[1], 1e-6)
                _hid_list_v = vd.get("hidden") or []
                _is_dense_thin_hid = ((min(_pb_w_h, _pb_h_h) / max(_pb_w_h, _pb_h_h)) < 0.25) and len(_hid_list_v) > 28
                if (not (use_double_sided_back and v in ("front", "back"))) and (not _is_dense_thin_hid):
                    _, c_hid = _draw_hlr_edges(
                        msp, _hid_list_v, ox, oy, "HIDDEN", part_max_dim=part_max_dim_v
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
                    msp,
                    cylinders,
                    v,
                    pbox,
                    ox,
                    oy,
                    paper_scale,
                    canonical_frame=active_frame,
                    visible_edges=vd.get("visible") or (),
                    skip_side_axes=(
                        (
                            part_family.upper() == "HEATPIPE_TUBE"
                            and isinstance(analysis.get("tube_spine"), Mapping)
                            and bool((analysis.get("tube_spine") or {}).get("spine_polyline_3d"))
                        )
                        or (
                            float(eff_alignment_plan.get("alignment_confidence") or eff_alignment_plan.get("confidence") or 0.0) >= 0.75
                            and isinstance(eff_alignment_plan.get("ref_centerline_counts_by_view"), Mapping)
                            and (v in (eff_alignment_plan.get("ref_centerline_counts_by_view") or {}))
                            and int((eff_alignment_plan.get("ref_centerline_counts_by_view") or {}).get(v, 1)) == 0
                        )
                    ),
                )
                if section_view_data is not None and v == section_view_data.get("parent_view"):
                    if section_view_data.get("is_stepped_section"):
                        pending_cutline_labels[v] = draw_stepped_cutting_plane_indicator(
                            msp,
                            section_view_data,
                            pbox,
                            ox,
                            oy,
                            paper_scale,
                            occupied_boxes=view_occupied_boxes[v],
                            occupied_segs=view_occupied_segs[v],
                            defer_labels=True,
                        )
                    else:
                        pending_cutline_labels[v] = _draw_cutting_plane_indicator(
                            msp,
                            v,
                            section_view_data["cut_origin"],
                            section_view_data["cut_normal"],
                            pbox,
                            ox,
                            oy,
                            paper_scale,
                            label=str(section_view_data.get("section_letter") or "A"),
                            canonical_frame=active_frame,
                            occupied_boxes=view_occupied_boxes[v],
                            occupied_segs=view_occupied_segs[v],
                            defer_labels=True,
                            view_direction=str(section_view_data.get("view_direction") or ""),
                        )
            view_silhouette_geom[v] = _collect_view_silhouette_geom(vd.get("visible") or [], ox, oy, tan_segs)
            view_entity_lists[v] = list(msp)[before_cnt:]

        # Place selected dimensions per view (supports multi-view per feature + DETAIL B micro-dim routing!)
        grouped_sels: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {v: [] for v in view_order}
        for sel in selections:
            intent = _get_aligned_intent(sel)
            if not intent:
                continue
            for tv in _resolve_selection_target_views(sel, intent):
                if tv in grouped_sels:
                    grouped_sels[tv].append((sel, intent))

        # H2-5 + V5-M5: Unauthorized DETAIL B Guard + Pre-detect DETAIL B micro-feature cluster
        eff_allow_detail_b = allow_detail_b and should_allow_detail_b(
            gt_has_detail=eff_gt_has_detail,
            view_alignment_plan=eff_alignment_plan,
            grouped_sels=grouped_sels,
            paper_scale=paper_scale,
        )
        detail_plan = (
            _plan_detail_b_micro_cluster(
                view_order,
                grouped_sels,
                view_offsets,
                view_part_bboxes,
                paper_scale=paper_scale,
                sec_proj_view=sec_proj_view,
                sec_rot90=bool(section_view_data and section_view_data.get("rotate_90_ccw")),
                sec_flip_y=bool(section_view_data and section_view_data.get("flip_vertical")),
                view_silhouette_geom=view_silhouette_geom,
                view_section_core_geom=view_section_core_geom,
            )
            if eff_allow_detail_b
            else None
        )
        routed_detail_pv = str(detail_plan["parent_view"]) if detail_plan else ""
        routed_detail_ids: set[int] = set(detail_plan["routed_sel_ids"]) if detail_plan else set()
        # R2-5: Reserve parent DETAIL B circle bbox BEFORE main-view dims so the ROI circle never cuts Ø58/Ø12!
        detail_circle_reserved_box: tuple[float, float, float, float] | None = None
        if detail_plan and routed_detail_pv in view_occupied_boxes:
            rcx_d = float(detail_plan["roi_center"][0])
            rcy_d = float(detail_plan["roi_center"][1])
            rr_d = float(detail_plan["r_roi"]) * 1.05
            detail_circle_reserved_box = (rcx_d - rr_d, rcy_d - rr_d, rcx_d + rr_d, rcy_d + rr_d)
            view_occupied_boxes[routed_detail_pv].append(detail_circle_reserved_box)

        def _render_view_dimensions(
            v_key: str,
            items_in: list[tuple[dict[str, Any], dict[str, Any]]],
            ox_v: float,
            oy_v: float,
            pbox_v: tuple[float, float, float, float],
            eff_scale_v: float,
            sil_geom_v: dict[str, Any] | None,
            core_geom_v: dict[str, Any] | None,
            occupied_boxes: list[tuple[float, float, float, float]],
            occupied_dim_segs: list[tuple[tuple[float, float], tuple[float, float]]],
            ent_list_v: list[Any],
            *,
            anchor_v_override: str | None = None,
            rot90_v: bool = False,
            flip_y_v: bool = False,
            is_section_like: bool = False,
        ) -> None:
            if not items_in:
                return
            items = list(items_in)
            angular_wedges: list[tuple[tuple[float, float], float, float]] = []
            drawn_pitch_circles: list[tuple[tuple[float, float], float]] = []
            used_ref_ang_indices: set[int] = set()
            ref_ang_hints_v: list[dict[str, Any]] = list(
                ((eff_alignment_plan.get("ref_angular_rays_by_view") or {}).get(v_key)) or []
            )
            ref_cen_circles_v: list[float] = [
                float(r)
                for r in (((eff_alignment_plan.get("ref_center_circles_by_view") or {}).get(v_key)) or [])
            ]
            vd_cur_for_circles = (section_view_data if v_key == "section" else projected.get(v_key)) or {}
            hlr_all_edges_v = list(vd_cur_for_circles.get("visible") or []) + list(vd_cur_for_circles.get("hidden") or [])

            def _view_has_hlr_circle_at(
                c_target: tuple[float, float],
                r_target: float,
            ) -> bool:
                """True iff projected HLR visible/hidden geometry already has a circle or >=180° arc at (c_target, r_target)."""
                r_tol = max(0.25, 0.025 * r_target)
                c_tol = max(0.55, 0.045 * r_target)
                ang_cov = 0.0
                for ed in hlr_all_edges_v:
                    et = ed.get("type")
                    if et not in ("circle", "arc"):
                        continue
                    ec = ed.get("center")
                    er = ed.get("radius")
                    if not ec or not er:
                        continue
                    if abs(float(er) - r_target) > r_tol:
                        continue
                    ecx, ecy = float(ec[0]) + ox_v, float(ec[1]) + oy_v
                    if math.hypot(ecx - c_target[0], ecy - c_target[1]) > c_tol:
                        continue
                    if et == "circle":
                        return True
                    sw_e = (float(ed.get("end_angle") or 0.0) - float(ed.get("start_angle") or 0.0)) % 360.0
                    ang_cov += sw_e if sw_e > 1.0 else 360.0
                    if ang_cov >= 180.0:
                        return True
                return False

            rail_counts: dict[str, int] = {}
            occupied_dim_tracks: dict[str, list[tuple[float, float, float]]] = {}
            circ_angle_idx = 0
            anchor_lookup_v = anchor_v_override or ((sec_proj_view or "top") if is_section_like else v_key)

            def _get_view_anchor(intent_obj: dict[str, Any]) -> tuple[dict[str, Any] | None, bool, bool]:
                ancs_m = intent_obj.get("anchors_by_view") or {}
                if is_section_like:
                    if anchor_lookup_v in ancs_m:
                        return ancs_m[anchor_lookup_v], rot90_v, flip_y_v
                    sec_anc = ancs_m.get("section")
                    if isinstance(sec_anc, dict):
                        already_r = bool(sec_anc.get("rotate_90_ccw"))
                        return sec_anc, (rot90_v and not already_r), flip_y_v
                elif anchor_lookup_v in ancs_m:
                    return ancs_m[anchor_lookup_v], False, False

                # Round-3 P0 #4: Synthesize exact 2D anchor for single-anchor matched RADIUS/CHAMFER
                # (e.g. R0.7 fillet in SECTION A-A) whenever 3D anchor exists!
                dt_fb = str(intent_obj.get("dim_type") or "").upper()
                p1_fb3 = intent_obj.get("p1_3d") or intent_obj.get("center_3d")
                if dt_fb in ("RADIUS", "CHAMFER") and p1_fb3 is not None and len(p1_fb3) >= 3:
                    p2_fb3 = intent_obj.get("p2_3d") or intent_obj.get("center_3d") or p1_fb3
                    q1_f = _project_point_6(tuple(float(x) for x in p1_fb3[:3]), anchor_lookup_v, active_frame)
                    q2_f = _project_point_6(tuple(float(x) for x in p2_fb3[:3]), anchor_lookup_v, active_frame)
                    syn_anc: dict[str, Any] = {
                        "mode": dt_fb,
                        "p1": [q1_f[0], q1_f[1]],
                        "p2": [q2_f[0], q2_f[1]],
                        "projected_length": math.hypot(q2_f[0] - q1_f[0], q2_f[1] - q1_f[1]),
                    }
                    c3_fb = intent_obj.get("center_3d")
                    if c3_fb is not None and len(c3_fb) >= 3:
                        qc_f = _project_point_6(tuple(float(x) for x in c3_fb[:3]), anchor_lookup_v, active_frame)
                        syn_anc["center"] = [qc_f[0], qc_f[1]]
                    return syn_anc, (rot90_v if is_section_like else False), (flip_y_v if is_section_like else False)
                return None, False, False

            # V5.5 Fix: count vertical & horizontal linear dims AFTER resolving section anchor_lookup_v & rot90_v!
            v_linear_count_v = 0
            h_linear_count_v = 0
            for _sc_v, _ic_v in items_in:
                _ac_v, _r90_cnt, _fy_cnt = _get_view_anchor(_ic_v)
                if not isinstance(_ac_v, dict):
                    continue
                if _r90_cnt and not _ac_v.get("rotate_90_ccw"):
                    _ac_v = _rot90_ccw_anchor(_ac_v)
                if _fy_cnt:
                    _ac_v = _flip_y_anchor(_ac_v)
                if _ac_v.get("p1") and _ac_v.get("p2"):
                    _adx_v = abs(float(_ac_v["p2"][0]) - float(_ac_v["p1"][0]))
                    _ady_v = abs(float(_ac_v["p2"][1]) - float(_ac_v["p1"][1]))
                    if _ady_v > 1.25 * _adx_v:
                        v_linear_count_v += 1
                    elif _adx_v > 1.25 * _ady_v:
                        h_linear_count_v += 1

            v_span_max_ord = max(pbox_v[2] - pbox_v[0], pbox_v[3] - pbox_v[1], 1.0)
            narrow_diam_thresh = 18.0 / max(eff_scale_v, 0.05)

            def _render_order_key(pair: tuple[dict[str, Any], dict[str, Any]]) -> tuple[int, int, float]:
                anc, _, _ = _get_view_anchor(pair[1])
                anc = anc or {}
                m_str = str(anc.get("mode") or "TRUE_LINEAR")
                nom = float(pair[1].get("nominal_value") or 0.0)
                if m_str == "ANGULAR_RAYS":
                    return (0, 0, -nom)
                if m_str == "SIDE_LINEAR_DIAMETER":
                    # Medium concentric diameters (text fits inside span) render FIRST on inner tiers,
                    # narrow inner diameters (text spills outside span) render AFTER them on outer tiers so
                    # they NEVER block medium bores' extension lines, and outer envelope diameters render LAST!
                    if nom >= 0.75 * v_span_max_ord:
                        return (1, 3, nom)
                    if nom < narrow_diam_thresh:
                        return (1, 2, nom)
                    return (1, 0, nom)
                if m_str == "TRUE_LINEAR":
                    return (1, 1, nom)
                return (2, 0, nom)

            items.sort(key=_render_order_key)
            thin_side_overrides: dict[int, str] = {}
            _vw_cur = max(pbox_v[2] - pbox_v[0], 1e-6)
            _vh_cur = max(pbox_v[3] - pbox_v[1], 1e-6)
            is_thin_edge_view = (min(_vw_cur, _vh_cur) / max(_vw_cur, _vh_cur)) < 0.25
            if is_thin_edge_view and v_key != "detail_b":
                items, thin_side_overrides = _cap_and_balance_thin_view_linears(
                    items, anchor_lookup_v, pbox_v, max_per_side=6, rotate_90_ccw=rot90_v
                )
            sec_vert_idx = 0
            sec_vert_total = 0
            if is_section_like:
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
            drawn_linear_sigs: list[tuple[str, float, float, float, str, str, str, str]] = []
            thin_side_placed: dict[str, int] = {}
            v_span_max = max(pbox_v[2] - pbox_v[0], pbox_v[3] - pbox_v[1], 1.0)

            future_ext_coords_v: dict[str, list[tuple[float, float, int]]] = {
                "TOP": [], "BOTTOM": [], "LEFT": [], "RIGHT": [],
            }
            for _fidx, (_fs, _fi) in enumerate(items):
                _fa, _fnr, _fnfy = _get_view_anchor(_fi)
                if not _fa:
                    continue
                if _fnr:
                    _fa = _rot90_ccw_anchor(_fa)
                if _fnfy:
                    _fa = _flip_y_anchor(_fa)
                _fm = str(_fa.get("mode") or "TRUE_LINEAR")
                if _fm in ("TRUE_LINEAR", "SIDE_LINEAR_DIAMETER") and _fa.get("p1") and _fa.get("p2"):
                    _fp1 = (float(_fa["p1"][0]) + ox_v, float(_fa["p1"][1]) + oy_v)
                    _fp2 = (float(_fa["p2"][0]) + ox_v, float(_fa["p2"][1]) + oy_v)
                    _fspan = math.hypot(_fp2[0] - _fp1[0], _fp2[1] - _fp1[1])
                    _fdx, _fdy = abs(_fp2[0] - _fp1[0]), abs(_fp2[1] - _fp1[1])
                    if _fdx >= _fdy * 1.25:
                        for _sk in ("TOP", "BOTTOM"):
                            future_ext_coords_v[_sk].append((_fp1[0], _fspan, _fidx))
                            future_ext_coords_v[_sk].append((_fp2[0], _fspan, _fidx))
                    elif _fdy >= _fdx * 1.25:
                        for _sk in ("LEFT", "RIGHT"):
                            future_ext_coords_v[_sk].append((_fp1[1], _fspan, _fidx))
                            future_ext_coords_v[_sk].append((_fp2[1], _fspan, _fidx))

            for item_idx, (sel, intent) in enumerate(items):
                anchor, need_rot, need_fy = _get_view_anchor(intent)
                if is_section_like and str(intent.get("measurement_role") or "").upper() == "REVOLVED_ENVELOPE_OD":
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
                        need_rot = rot90_v
                        need_fy = flip_y_v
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
                    _cur_cid = str(sel.get("source_case_id") or "").strip()
                    _cur_side = str(sel.get("placement_side") or sel.get("side") or intent.get("default_side") or "TOP").upper()
                    # Round-3 P0 #4: Dedupe ONLY coincident features (distinct source_case_id or distinct anchor bucket
                    # > max(2.5mm, 0.14*span) NEVER dropped — preserves 09_FIX 4.00x2 and 01b 0.10 (E)!)
                    _is_dup_lin = any(
                        so == _orient and st_s == _tol_sig and abs(sn - nom_val_r) <= max(0.05, nom_val_r * 0.008)
                        and (not (_cur_cid and scid and _cur_cid != scid))
                        and (siid != _cur_iid or sside == _cur_side)
                        and (math.hypot(_mx - smx, _my - smy) <= max(2.5, 0.14 * v_span_max) or nom_val_r >= 0.88 * v_span_max)
                        for so, sn, smx, smy, st_s, siid, sside, scid in drawn_linear_sigs
                    )
                    if _is_dup_lin:
                        continue
                    drawn_linear_sigs.append((_orient, nom_val_r, _mx, _my, _tol_sig, _cur_iid, _cur_side, _cur_cid))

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
                    sec_rot90 = rot90_v
                    side = thin_side_overrides.get(id(sel)) or str(sel.get("side") or intent.get("default_side") or "TOP").upper()
                    if sec_rot90 and id(sel) not in thin_side_overrides:
                        side = {"RIGHT": "TOP", "LEFT": "BOTTOM", "TOP": "LEFT", "BOTTOM": "RIGHT"}.get(side, side)
                    if is_section_like and str(intent.get("measurement_role") or "").upper() == "REVOLVED_ENVELOPE_OD":
                        side = "BOTTOM" if intent.get("revolved_tag") == "bot_tip" else "TOP"
                    elif is_section_like and mode == "SIDE_LINEAR_DIAMETER" and anchor.get("p1") and anchor.get("p2"):
                        my_sec = 0.5 * (float(anchor["p1"][1]) + float(anchor["p2"][1])) + oy_v
                        pcy_sec = 0.5 * (pbox_v[1] + pbox_v[3])
                        side = "TOP" if my_sec >= pcy_sec else "BOTTOM"
                    elif is_section_like and mode == "TRUE_LINEAR" and sec_vert_total >= 4 and (not is_thin_edge_view) and anchor.get("p1") and anchor.get("p2"):
                        if abs(float(anchor["p2"][1]) - float(anchor["p1"][1])) > abs(float(anchor["p2"][0]) - float(anchor["p1"][0])) * 1.25:
                            side = "LEFT" if sec_vert_idx < (sec_vert_total // 2) else "RIGHT"
                            sec_vert_idx += 1
                if is_thin_edge_view and v_key != "detail_b" and mode == "TRUE_LINEAR":
                    _is_cpk_keep = bool(sel.get("is_critical_cpk") or sel.get("cpk_symbol"))
                    if thin_side_placed.get(side, 0) >= 6 and not _is_cpk_keep:
                        continue
                    thin_side_placed[side] = thin_side_placed.get(side, 0) + 1

                label = str(sel.get("label") or intent.get("label") or "")
                tol_cfg_sel = sel.get("tolerance_config") or {}
                is_ref_dim = bool(sel.get("is_reference") or str(tol_cfg_sel.get("mode") or "").upper() == "REFERENCE")
                pat_cnt = int(sel.get("pattern_count") or intent.get("pattern_count") or 1)
                cpk_sym = str(sel.get("cpk_symbol") or "").strip() or None
                is_crit_cpk = bool(sel.get("is_critical_cpk") or bool(cpk_sym))
                prefix_parsed, up_dev, lo_dev = _parse_tolerance_label(label, tol_cfg_sel)
                prefix = prefix_parsed or str(sel.get("prefix") or "") or str(intent.get("default_prefix") or "")
                # Round-3 P0 #2: Extract GT nominal + 3D measured nominal for unilateral double-tolerance guard
                raw_gt_nom_v = sel.get("source_nominal") if sel.get("source_nominal") is not None else sel.get("gt_nominal")
                sel_gt_nom: float | None = None
                if raw_gt_nom_v is not None:
                    try:
                        sel_gt_nom = float(raw_gt_nom_v)
                    except Exception:
                        sel_gt_nom = None
                sel_gt_raw_txt = str(sel.get("raw_text") or sel.get("label") or "")
                meas_nom_val = float(intent.get("nominal_value") or 0.0)
                # Preserve explicit sheet-metal thickness 'T=' prefix from GT raw_text (e.g. T=1.50±0.05 / T=3.00±0.05)
                if mode == "TRUE_LINEAR" and re.match(r"^\s*T\s*=", sel_gt_raw_txt, re.IGNORECASE) and not prefix.upper().startswith("T="):
                    prefix = "T=" + prefix
                if pat_cnt >= 2 and not re.match(r"^\d+\s*[xX×-]", prefix):
                    if mode in ("CIRCULAR_DIAMETER", "SIDE_LINEAR_DIAMETER"):
                        prefix = f"{pat_cnt}x " + (prefix or "%%c")
                    elif mode == "TRUE_LINEAR":
                        prefix = f"{pat_cnt}-" + prefix
                meta = {
                    "intent_id": intent["intent_id"],
                    "view": v_key,
                    "side": side,
                    "has_ref_pside": has_ref_pside,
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
                    c_xy_d = (c[0] + ox_v, c[1] + oy_v)
                    # R3-2: Multi-instance hole pattern — pick the instance center facing the preferred direction
                    # so leaders NEVER shoot 100mm+ across the entire housing to the opposite corner!
                    if ref_clock_deg is not None:
                        ang = ref_clock_deg
                    else:
                        ang = 35.0 + circ_angle_idx * 42.0
                    circ_angle_idx += 1
                    mr_d = str(intent.get("measurement_role") or "").upper()
                    is_pcd_d = ("PCD" in mr_d or "PCD" in prefix.upper())
                    if not is_pcd_d:
                        cand_centers_2d: list[tuple[float, float]] = [c_xy_d]
                        for raw_c2 in (anchor.get("centers_2d") or ()):
                            if isinstance(raw_c2, (list, tuple)) and len(raw_c2) >= 2:
                                cand_centers_2d.append((float(raw_c2[0]) + ox_v, float(raw_c2[1]) + oy_v))
                        for fid_c in (intent.get("face_ids") or ()):
                            fn_c = aag.faces.get(fid_c)
                            if fn_c is not None and fn_c.surface_type == "CYLINDER" and fn_c.axis_origin is not None and fn_c.radius is not None:
                                if abs(float(fn_c.radius) - rad) <= max(0.35, 0.08 * rad):
                                    p2_c = _project_point_6(fn_c.axis_origin, anchor_lookup_v, active_frame)
                                    if rot90_v and is_section_like:
                                        p2_c = _rot90_ccw_pt(p2_c)
                                    if flip_y_v and is_section_like:
                                        p2_c = _flip_y_pt(p2_c)
                                    c_cand = (p2_c[0] + ox_v, p2_c[1] + oy_v)
                                    if all(math.hypot(c_cand[0] - ex[0], c_cand[1] - ex[1]) > 0.5 for ex in cand_centers_2d):
                                        cand_centers_2d.append(c_cand)
                        if len(cand_centers_2d) >= 2:
                            pcx_d = 0.5 * (pbox_v[0] + pbox_v[2])
                            pcy_d = 0.5 * (pbox_v[1] + pbox_v[3])
                            dir_ang_d = ref_clock_deg if ref_clock_deg is not None else (
                                {"RIGHT": 25.0, "LEFT": 155.0, "TOP": 75.0, "BOTTOM": -75.0}.get(raw_ref_pside, ang)
                                if has_ref_pside else ang
                            )
                            dx_d, dy_d = math.cos(math.radians(dir_ang_d)), math.sin(math.radians(dir_ang_d))
                            c_xy_d = max(
                                cand_centers_2d,
                                key=lambda pt_c: (pt_c[0] - pcx_d) * dx_d + (pt_c[1] - pcy_d) * dy_d,
                            )
                    # H2-2 + Phase I1 Fix 4: Draw crisp CENTER_PITCH circle for PCD / circular-pattern / GT CENTER pitch circles
                    # whenever no full visible/hidden HLR circle already exists at (c_xy_d, rad).
                    matches_ref_cen = any(
                        abs(rad - rr) <= max(0.25, 0.03 * rad) for rr in ref_cen_circles_v
                    )
                    is_pattern_pitch_role = any(
                        tok in mr_d for tok in ("PCD", "PITCH", "HOLE_PATTERN", "SHALLOW_CIRCULAR", "BOLT_CIRCLE", "ECCENTRIC")
                    )
                    needs_pitch_circle = rad > 0.5 and (
                        is_pcd_d
                        or (
                            (matches_ref_cen or is_pattern_pitch_role)
                            and not _view_has_hlr_circle_at(c_xy_d, rad)
                        )
                    )
                    if needs_pitch_circle:
                        already_drawn_pc = any(
                            math.hypot(c_xy_d[0] - pc[0], c_xy_d[1] - pc[1]) <= 0.45
                            and abs(rad - pr) <= 0.25
                            for pc, pr in drawn_pitch_circles
                        )
                        if not already_drawn_pc:
                            msp.add_circle(c_xy_d, rad, dxfattribs={"layer": "CENTER_PITCH"})
                            drawn_pitch_circles.append((c_xy_d, rad))
                    dim_dec_c = resolve_dim_decimal_places(sel, intent, upper_dev=up_dev, lower_dev=lo_dev, is_angular=False)
                    _draw_circular_diameter(
                        msp, c_xy_d, rad,
                        part_bbox=pbox_v,
                        angle_deg=ang, prefix=prefix, upper_dev=up_dev, lower_dev=lo_dev,
                        paper_scale=eff_scale_v, occupied_text_boxes=occupied_boxes, metadata=meta,
                        is_reference=is_ref_dim, occupied_dim_segments=occupied_dim_segs,
                        angular_wedges=angular_wedges,
                        decimal_places=dim_dec_c,
                        gt_nominal=sel_gt_nom,
                        measured_nominal=(2.0 * rad if rad > 1e-5 else meas_nom_val),
                        gt_raw_text=sel_gt_raw_txt,
                        typo_scale=sheet_typo_scale,
                    )
                elif mode in ("TRUE_LINEAR", "SIDE_LINEAR_DIAMETER"):
                    p1 = (float(anchor["p1"][0]) + ox_v, float(anchor["p1"][1]) + oy_v)
                    p2 = (float(anchor["p2"][0]) + ox_v, float(anchor["p2"][1]) + oy_v)
                    if mode == "SIDE_LINEAR_DIAMETER" and "%%c" not in prefix.lower():
                        prefix = "%%c" + prefix
                    r_key = f"{v_key}:{side}"
                    r_idx = rail_counts.get(r_key, 0)
                    rail_counts[r_key] = r_idx + 1
                    is_revolved_od_sec = (
                        mode == "SIDE_LINEAR_DIAMETER"
                        and str(intent.get("measurement_role") or "").upper() == "REVOLVED_ENVELOPE_OD"
                    )
                    dim_dec_l = resolve_dim_decimal_places(sel, intent, upper_dev=up_dev, lower_dev=lo_dev, is_angular=False)
                    _draw_linear_dimension_outside(
                        msp, p1, p2, part_bbox=pbox_v, side=side,
                        prefix=prefix, upper_dev=up_dev, lower_dev=lo_dev,
                        paper_scale=eff_scale_v, occupied_text_boxes=occupied_boxes,
                        rail_index=r_idx, metadata=meta,
                        is_reference=is_ref_dim,
                        occupied_dim_segments=occupied_dim_segs,
                        silhouette_pts=(sil_geom_v if (mode == "TRUE_LINEAR" or is_revolved_od_sec) else None),
                        future_ext_coords=future_ext_coords_v,
                        anchor_meta=(anchor if mode == "TRUE_LINEAR" else None),
                        section_core_geom=(core_geom_v if mode == "TRUE_LINEAR" else None),
                        ox=ox_v,
                        oy=oy_v,
                        cur_dim_idx=item_idx,
                        occupied_dim_tracks=occupied_dim_tracks,
                        decimal_places=dim_dec_l,
                        gt_nominal=sel_gt_nom,
                        measured_nominal=math.hypot(p2[0] - p1[0], p2[1] - p1[1]),
                        gt_raw_text=sel_gt_raw_txt,
                        typo_scale=sheet_typo_scale,
                        thin_v_dim_count=v_linear_count_v,
                        thin_h_dim_count=h_linear_count_v,
                        prefer_clock_deg=ref_clock_deg,
                    )
                elif mode == "ANGULAR_RAYS":
                    c = anchor.get("center") or [0.0, 0.0]
                    a0 = float(anchor.get("angle_start_deg") or 0.0)
                    a1 = float(anchor.get("angle_end_deg") or 30.0)
                    span_a = (a1 - a0) % 360.0
                    if span_a <= 1e-3 or span_a > 180.0:
                        span_a = float(intent.get("nominal_value") or 30.0)
                    # Phase I1 Fix 3: Grounded Angular Ray-Pair Matching & Datum Chaining
                    # Collect ALL real 3D candidate ray pairs from the anchor; NEVER fabricate ungrounded
                    # ray angles from a narrow text label's clock_angle_deg!
                    cand_pairs_3d: list[tuple[float, float]] = []
                    for raw_rp in (anchor.get("candidate_ray_pairs") or ()):
                        if isinstance(raw_rp, (list, tuple)) and len(raw_rp) >= 2:
                            pa = float(raw_rp[0]) % 360.0
                            pb = float(raw_rp[1]) % 360.0
                            sw_rp = (pb - pa) % 360.0
                            if sw_rp > 180.0:
                                pa, pb = pb, pa
                                sw_rp = (pb - pa) % 360.0
                            if abs(sw_rp - span_a) <= max(1.8, 0.08 * span_a):
                                cand_pairs_3d.append((pa, (pa + sw_rp) % 360.0))
                    if not cand_pairs_3d:
                        cand_pairs_3d.append((a0 % 360.0, (a0 + span_a) % 360.0))
                        # Only expand uniform integer-divisor lattice copies when explicit 3D pairs were absent
                        if str(intent.get("source_layer") or "").upper() == "LAYER_2B_RADIAL":
                            step_deg: float | None = None
                            if pat_cnt >= 3 and abs(pat_cnt * span_a - 360.0) <= 8.0:
                                step_deg = 360.0 / pat_cnt
                            elif span_a >= 15.0 and abs((360.0 / span_a) - round(360.0 / span_a)) <= 0.12:
                                step_deg = span_a
                            if step_deg is not None and step_deg > 1.0:
                                n_steps = max(1, int(round(360.0 / step_deg)))
                                for k_s in range(1, n_steps):
                                    pa_k = (a0 + k_s * step_deg) % 360.0
                                    cand_pairs_3d.append((pa_k, (pa_k + span_a) % 360.0))

                    prefer_ang_txt_clk: float | None = ref_clock_deg
                    matched_gt_ang: dict[str, Any] | None = None
                    if ref_ang_hints_v and str(intent.get("source_layer") or "").upper() == "LAYER_2B_RADIAL":
                        best_gt_idx = -1
                        best_gt_score = 1e18
                        for h_idx, h_obj in enumerate(ref_ang_hints_v):
                            if h_idx in used_ref_ang_indices:
                                continue
                            h_span = float(h_obj.get("span") or 0.0)
                            if abs(h_span - span_a) > max(1.8, 0.08 * span_a):
                                continue
                            h_cnt = int(h_obj.get("pattern_count") or 1)
                            cnt_pen = 0.0 if h_cnt == pat_cnt else (40.0 if (h_cnt > 1) == (pat_cnt > 1) else 120.0)
                            h_clk = float(h_obj.get("text_clock_deg") or 0.0)
                            clk_pen = _circ_dist_deg(h_clk, ref_clock_deg) if ref_clock_deg is not None else 0.0
                            # Also check how closely any real 3D candidate ray pair matches this GT hint's rays
                            ha0 = float(h_obj.get("a0") or 0.0)
                            ha1 = float(h_obj.get("a1") or 0.0)
                            min_ray_d = min(
                                min(
                                    _circ_dist_deg(pa, ha0) + _circ_dist_deg(pb, ha1),
                                    _circ_dist_deg(pa, ha1) + _circ_dist_deg(pb, ha0),
                                )
                                for pa, pb in cand_pairs_3d
                            )
                            sc_gt = cnt_pen + 0.6 * clk_pen + 1.4 * min_ray_d + abs(h_span - span_a) * 5.0
                            if sc_gt < best_gt_score:
                                best_gt_score = sc_gt
                                best_gt_idx = h_idx
                        if best_gt_idx >= 0:
                            matched_gt_ang = ref_ang_hints_v[best_gt_idx]
                            used_ref_ang_indices.add(best_gt_idx)
                            if matched_gt_ang.get("text_clock_deg") is not None:
                                prefer_ang_txt_clk = float(matched_gt_ang["text_clock_deg"])

                    if matched_gt_ang is not None:
                        ha0 = float(matched_gt_ang["a0"])
                        ha1 = float(matched_gt_ang["a1"])
                        best_pair = min(
                            cand_pairs_3d,
                            key=lambda pr: min(
                                _circ_dist_deg(pr[0], ha0) + _circ_dist_deg(pr[1], ha1),
                                _circ_dist_deg(pr[0], ha1) + _circ_dist_deg(pr[1], ha0),
                            ),
                        )
                        a0 = best_pair[0]
                        sw_b = (best_pair[1] - best_pair[0]) % 360.0
                        a1 = a0 + (sw_b if 0.1 < sw_b <= 180.0 else span_a)
                    elif str(intent.get("source_layer") or "").upper() == "LAYER_2B_RADIAL":
                        # Grounded selection when no GT ray hint: match ref_clock_deg ONLY over real 3D pairs,
                        # or in cold-start prefer datum chaining onto already-placed rays + cardinal axes (90°/0°)!
                        placed_rays = [
                            ang_r % 360.0
                            for _, wa0, wa1 in angular_wedges
                            for ang_r in (wa0, wa1)
                        ]

                        def _score_real_pair(pr: tuple[float, float]) -> float:
                            pa, pb = pr
                            sw_p = (pb - pa) % 360.0
                            mid_p = (pa + 0.5 * sw_p) % 360.0
                            if ref_clock_deg is not None:
                                # Distance to ref_clock_deg (still strictly grounded on real 3D candidate pairs!)
                                d_clk = _circ_dist_deg(mid_p, ref_clock_deg)
                                # Small bonus for datum chaining onto existing rays
                                chained = any(
                                    _circ_dist_deg(pa, r_ex) <= 1.2 or _circ_dist_deg(pb, r_ex) <= 1.2
                                    for r_ex in placed_rays
                                )
                                return d_clk - (6.0 if chained else 0.0)
                            # Cold-start: prefer datum chaining, cardinal axes (90°/0°), and non-overlapping wedges
                            card_d = min(
                                min(_circ_dist_deg(pa, c_ax), _circ_dist_deg(pb, c_ax))
                                for c_ax in (90.0, 0.0, 270.0, 180.0)
                            )
                            chained = any(
                                _circ_dist_deg(pa, r_ex) <= 1.2 or _circ_dist_deg(pb, r_ex) <= 1.2
                                for r_ex in placed_rays
                            )
                            ov_w = 0.0
                            for _, wa0, wa1 in angular_wedges:
                                w_sw = (wa1 - wa0) % 360.0
                                w_mid = (wa0 + 0.5 * w_sw) % 360.0
                                if _circ_dist_deg(mid_p, w_mid) < 0.5 * (sw_p + w_sw) - 1.5:
                                    ov_w += 35.0
                            return card_d + ov_w - (12.0 if chained else 0.0)

                        best_pair = min(cand_pairs_3d, key=_score_real_pair)
                        a0 = best_pair[0]
                        sw_b = (best_pair[1] - best_pair[0]) % 360.0
                        a1 = a0 + (sw_b if 0.1 < sw_b <= 180.0 else span_a)

                    rad = float(anchor.get("radius") or (0.5 * (pbox_v[2] - pbox_v[0])))
                    r_anc = float(anchor["r_anchor"]) if anchor.get("r_anchor") is not None else None
                    c_xy = (c[0] + ox_v, c[1] + oy_v)
                    # R2-5: Cap angular arc radius on square/plate housings so corner angles stay inside outer length dims!
                    _pf_u = str(part_family or "").upper()
                    _ok_u = str((analysis.get("orientation_plan") or {}).get("kind") or "").upper()
                    _is_sq_housing = (
                        _pf_u in ("PLATE_HOUSING", "PLATE_HOUSING_BRACKET", "BRACKET_L", "FLAT_SHEET_OR_HOUSING")
                        or _ok_u == "FLAT_SHEET_OR_HOUSING"
                    )
                    max_r_arc_use: float | None = None
                    if _is_sq_housing:
                        min_v_dim = min(max(pbox_v[2] - pbox_v[0], 1.0), max(pbox_v[3] - pbox_v[1], 1.0))
                        cap_r = 0.56 * min_v_dim
                        rad = min(rad, cap_r)
                        if r_anc is not None:
                            r_anc = min(r_anc, 0.50 * min_v_dim)
                        max_r_arc_use = cap_r
                    is_tube_bend_ang = str(intent.get("measurement_role") or "").upper() == "TUBE_BEND_ANGLE"
                    if is_tube_bend_ang and (r_anc is None or r_anc < 2.0):
                        # Anchor both angular extension lines directly onto the real 2D straight tube spine legs!
                        r_anc = min(16.0, max(8.0, 0.14 * max(pbox_v[2] - pbox_v[0], pbox_v[3] - pbox_v[1], 1.0)))
                    dim_dec_a = resolve_dim_decimal_places(sel, intent, upper_dev=up_dev, lower_dev=lo_dev, is_angular=True)
                    _draw_angular_dimension(
                        msp, c_xy, a0, a1, rad,
                        paper_scale=eff_scale_v, occupied_text_boxes=occupied_boxes, metadata=meta,
                        is_reference=is_ref_dim, pattern_count=pat_cnt,
                        part_bbox=pbox_v, occupied_dim_segments=occupied_dim_segs,
                        r_anchor=r_anc,
                        max_r_arc=max_r_arc_use,
                        prefer_text_clock_deg=prefer_ang_txt_clk,
                        decimal_places=dim_dec_a,
                        upper_dev=up_dev,
                        lower_dev=lo_dev,
                        preserve_interior_side=is_tube_bend_ang,
                        silhouette_segs=(view_silhouette_geom.get(v) or {}).get("segments"),
                    )
                    angular_wedges.append((c_xy, a0, a1))
                elif mode in ("RADIUS", "CHAMFER"):
                    # R2-3 + R3-2 + V5 Round-2/Round-3: Exact OUTER CONVEX bend-arc anchoring for TUBE_BEND_RADIUS
                    # (R18.05 / R16.08 -> R_outer = R_cl + tube_r, pointing strictly outward away from center of curvature!)
                    inv_s = 1.0 / max(eff_scale_v, 0.05)
                    raw_hit = (float(anchor["p1"][0]) + ox_v, float(anchor["p1"][1]) + oy_v)
                    mr_rad = str(intent.get("measurement_role") or "").upper()
                    arc_ctr_2d: tuple[float, float] | None = None
                    if anchor.get("center"):
                        arc_ctr_2d = (float(anchor["center"][0]) + ox_v, float(anchor["center"][1]) + oy_v)
                    elif anchor.get("p2"):
                        arc_ctr_2d = (float(anchor["p2"][0]) + ox_v, float(anchor["p2"][1]) + oy_v)

                    bend_u_out: tuple[float, float] | None = None
                    if mr_rad == "TUBE_BEND_RADIUS":
                        if arc_ctr_2d is not None:
                            dvx_b = raw_hit[0] - arc_ctr_2d[0]
                            dvy_b = raw_hit[1] - arc_ctr_2d[1]
                            r_cl_2d = math.hypot(dvx_b, dvy_b)
                            if r_cl_2d > 0.5:
                                bend_u_out = (dvx_b / r_cl_2d, dvy_b / r_cl_2d)
                                r_nom_bend = float(intent.get("nominal_value") or r_cl_2d)
                                # Collect BOTH straight-segment points AND curved HLR arc/bspline points so outer
                                # convex bend arcs (e.g. R18.05 = R_cl + tube_r) anchor DEAD-ON the curved outer wall!
                                cand_arc_pts: list[tuple[float, float]] = []
                                for sa_b, sb_b in (sil_geom_v or {}).get("segments") or ():
                                    cand_arc_pts.append(sa_b)
                                    cand_arc_pts.append(sb_b)
                                    cand_arc_pts.append((0.5 * (sa_b[0] + sb_b[0]), 0.5 * (sa_b[1] + sb_b[1])))
                                for pt_g in (sil_geom_v or {}).get("points") or ():
                                    cand_arc_pts.append((float(pt_g[0]), float(pt_g[1])))
                                for ed_b in hlr_all_edges_v:
                                    et_b = ed_b.get("type")
                                    if et_b == "arc" and ed_b.get("center") and ed_b.get("radius"):
                                        ecx_b = float(ed_b["center"][0]) + ox_v
                                        ecy_b = float(ed_b["center"][1]) + oy_v
                                        er_b = float(ed_b["radius"])
                                        a0_b = float(ed_b.get("start_angle") or 0.0)
                                        a1_b = float(ed_b.get("end_angle") or 0.0)
                                        sw_b = (a1_b - a0_b) % 360.0 or 360.0
                                        for f_b in (0.25, 0.5, 0.75):
                                            ra_b = math.radians(a0_b + f_b * sw_b)
                                            cand_arc_pts.append((ecx_b + er_b * math.cos(ra_b), ecy_b + er_b * math.sin(ra_b)))
                                    elif et_b in ("bspline", "polyline") and ed_b.get("points"):
                                        pts_bs = ed_b["points"]
                                        if pts_bs:
                                            for idx_bs in (0, len(pts_bs) // 3, len(pts_bs) // 2, (2 * len(pts_bs)) // 3, len(pts_bs) - 1):
                                                cand_arc_pts.append((float(pts_bs[idx_bs][0]) + ox_v, float(pts_bs[idx_bs][1]) + oy_v))
                                best_outer_pt: tuple[float, float] | None = None
                                best_outer_score = -1e9
                                r_lo_b = min(r_cl_2d, r_nom_bend) - 1.5
                                r_hi_b = max(r_cl_2d + 8.5, r_nom_bend + 2.5)
                                for pt_b in cand_arc_pts:
                                    qvx, qvy = pt_b[0] - arc_ctr_2d[0], pt_b[1] - arc_ctr_2d[1]
                                    qr = math.hypot(qvx, qvy)
                                    if r_lo_b <= qr <= r_hi_b:
                                        cos_b = (qvx * bend_u_out[0] + qvy * bend_u_out[1]) / max(qr, 1e-6)
                                        if cos_b >= 0.80:
                                            sc_b = qr - 1.6 * abs(qr - r_nom_bend) + 3.0 * cos_b
                                            if sc_b > best_outer_score:
                                                best_outer_score = sc_b
                                                best_outer_pt = (float(pt_b[0]), float(pt_b[1]))
                                if best_outer_pt is not None:
                                    p_hit = best_outer_pt
                                else:
                                    p_hit = (arc_ctr_2d[0] + r_nom_bend * bend_u_out[0], arc_ctr_2d[1] + r_nom_bend * bend_u_out[1])
                            else:
                                p_hit = raw_hit
                        else:
                            snapped_bend = ground_process_callout_v5(
                                raw_hit, sil_geom_v, (), max_snap_radius_mm=3.5, max_grounded_dist_mm=2.0, min_tip_sep_mm=0.0
                            )
                            p_hit = snapped_bend if snapped_bend is not None else raw_hit
                    else:
                        pref_dir_hit: tuple[float, float] | None = None
                        if ref_clock_deg is not None:
                            pref_dir_hit = (math.cos(math.radians(ref_clock_deg)), math.sin(math.radians(ref_clock_deg)))
                        elif has_ref_pside:
                            _sa = {"RIGHT": 30.0, "LEFT": 150.0, "TOP": 70.0, "BOTTOM": -70.0}.get(raw_ref_pside, 45.0)
                            pref_dir_hit = (math.cos(math.radians(_sa)), math.sin(math.radians(_sa)))
                        p_hit = _find_surface_silhouette_hit(
                            aag,
                            intent.get("face_ids") or (),
                            anchor_lookup_v,
                            ox_v,
                            oy_v,
                            pbox_v,
                            raw_hit,
                            canonical_frame=active_frame,
                            rotate_90_ccw=(rot90_v and is_section_like),
                            flip_y=(flip_y_v and is_section_like),
                            prefer_dir=pref_dir_hit,
                        )
                    pcx = 0.5 * (pbox_v[0] + pbox_v[2])
                    pcy = 0.5 * (pbox_v[1] + pbox_v[3])
                    pw_r = max(pbox_v[2] - pbox_v[0], 1e-3)
                    ph_r = max(pbox_v[3] - pbox_v[1], 1e-3)
                    is_circ_r = abs(pw_r - ph_r) / max(pw_r, ph_r) < 0.14
                    r_outer_r = 0.5 * max(pw_r, ph_r)
                    dx_o, dy_o = p_hit[0] - pcx, p_hit[1] - pcy
                    out_dist_r = math.hypot(dx_o, dy_o)
                    is_off_center_r = out_dist_r > 0.18 * min(pw_r, ph_r)
                    out_ux_r = (dx_o / out_dist_r) if out_dist_r > 1e-6 else 0.0
                    out_uy_r = (dy_o / out_dist_r) if out_dist_r > 1e-6 else 0.0
                    if mr_rad == "TUBE_BEND_RADIUS" and bend_u_out is not None:
                        # Strictly shoot outward away from bend center of curvature (NEVER across tube wall!)
                        pref_ang_r = math.degrees(math.atan2(bend_u_out[1], bend_u_out[0]))
                        out_ux_r, out_uy_r = bend_u_out
                        is_off_center_r = True
                    elif mr_rad == "TUBE_BEND_RADIUS" and arc_ctr_2d is not None and math.hypot(p_hit[0] - arc_ctr_2d[0], p_hit[1] - arc_ctr_2d[1]) > 0.5:
                        pref_ang_r = math.degrees(math.atan2(p_hit[1] - arc_ctr_2d[1], p_hit[0] - arc_ctr_2d[0]))
                    elif ref_clock_deg is not None:
                        pref_ang_r = ref_clock_deg
                    elif has_ref_pside:
                        pref_ang_r = {"RIGHT": 30.0, "LEFT": 150.0, "TOP": 70.0, "BOTTOM": -70.0}.get(raw_ref_pside, 45.0)
                    else:
                        pref_ang_r = math.degrees(math.atan2(dy_o, dx_o)) if out_dist_r > 1e-3 else 45.0
                    # If preferred angle points BACK across the entire part from an off-center corner, flip to outward hemisphere!
                    if bend_u_out is None and is_off_center_r and (math.cos(math.radians(pref_ang_r)) * out_ux_r + math.sin(math.radians(pref_ang_r)) * out_uy_r) < -0.10:
                        pref_ang_r = math.degrees(math.atan2(out_uy_r, out_ux_r))

                    txt_str = label or intent.get("label", "")
                    if pat_cnt >= 2 and not re.match(r"^\d+\s*[xX×-]", txt_str):
                        txt_str = f"{pat_cnt}-{txt_str}"
                    if is_ref_dim and not (txt_str.startswith("(") and txt_str.endswith(")")):
                        txt_str = f"({txt_str})"
                    txt_h = 2.35 * inv_s
                    txt_w = max(8.0, _display_cols_estimate(txt_str) * 1.85) * inv_s
                    from .quality_audit import _segments_intersect_box

                    padded_pbox_r = (
                        pbox_v[0] - 3.5 * inv_s,
                        pbox_v[1] - 3.5 * inv_s,
                        pbox_v[2] + 3.5 * inv_s,
                        pbox_v[3] + 3.5 * inv_s,
                    )
                    min_exit_r = _min_dist_to_exit_box(p_hit, padded_pbox_r)
                    cand_ang_r = [pref_ang_r + d for d in (0.0, 30.0, -30.0, 60.0, -60.0, 90.0, -90.0, 120.0, -120.0, 150.0, -150.0, 180.0, 15.0, -15.0, 45.0, -45.0, 75.0, -75.0, 105.0, -105.0, 135.0, -135.0, 165.0, -165.0)]
                    extra_steps_mm = (0.0, 4.0, 8.5, 13.5, 19.0, 25.0, 31.0)
                    chosen_ex, chosen_ey, chosen_tx, chosen_land_dx = p_hit[0] + 7.0 * inv_s, p_hit[1] + 7.0 * inv_s, p_hit[0] + 7.8 * inv_s, txt_w + 1.6 * inv_s
                    chosen_cbox: tuple[float, float, float, float] | None = None
                    best_penalty = 1e18

                    sil_segs_r = (view_silhouette_geom.get(v) or {}).get("segments") or ()
                    is_local_tube_rad = (mr_rad == "TUBE_BEND_RADIUS" and bool(sil_segs_r))
                    for a_i, ang_r in enumerate(cand_ang_r):
                        ra_r = math.radians(ang_r)
                        cos_r, sin_r = math.cos(ra_r), math.sin(ra_r)
                        wrong_hemi_r = 3e5 if (is_off_center_r and (cos_r * out_ux_r + sin_r * out_uy_r) < -0.05) else 0.0
                        if is_local_tube_rad:
                            # L-shaped bent tube has huge open bbox void — keep bend-radius leaders crisp & local (10-22mm)!
                            base_r_step = 8.5 * inv_s
                            dir_cap_r = 22.0 * inv_s
                        else:
                            exit_d_r = _ray_exit_dist_box(p_hit, cos_r, sin_r, padded_pbox_r)
                            if is_circ_r:
                                exit_d_r = max(exit_d_r, _ray_exit_dist_circle(p_hit, cos_r, sin_r, (pcx, pcy), r_outer_r + 4.5 * inv_s))
                            bot_extra_r = ((txt_h + 1.4 * inv_s) / max(abs(sin_r), 0.35)) if sin_r < -0.25 else 0.0
                            base_r_step = max(5.0 * inv_s, exit_d_r + 1.5 * inv_s + bot_extra_r)
                            dir_cap_r = max(32.0 * inv_s, min_exit_r + 11.0 * inv_s, exit_d_r + 11.0 * inv_s)
                        s_dirs_r = (1.0, -1.0) if abs(cos_r) < 0.65 else ((1.0,) if cos_r >= 0.0 else (-1.0,))
                        for s_dir in s_dirs_r:
                            c_land = s_dir * (txt_w + 1.6 * inv_s)
                            for s_i, ex_mm in enumerate(extra_steps_mm):
                                step_m = base_r_step + ex_mm * inv_s
                                if s_i > 0 and step_m > dir_cap_r + 8.0 * inv_s:
                                    continue
                                ex = p_hit[0] + step_m * cos_r
                                ey = p_hit[1] + step_m * sin_r
                                tx = (ex + 0.8 * inv_s) if s_dir > 0 else (ex + c_land + 0.8 * inv_s)
                                cbox = (tx, ey + 0.45 * inv_s, tx + txt_w, ey + 0.85 * inv_s + txt_h)
                                ep = (ex, ey)
                                lp = (ex + c_land, ey)
                                if is_local_tube_rad:
                                    cb_pad = (cbox[0] - 1.5 * inv_s, cbox[1] - 1.5 * inv_s, cbox[2] + 1.5 * inv_s, cbox[3] + 1.5 * inv_s)
                                    outside_r = not any(_segments_intersect_box(sa, sb, cb_pad) for sa, sb in sil_segs_r)
                                    # Also penalize leader ray cutting across another tube wall segment away from p_hit
                                    p_chk = (p_hit[0] + 2.0 * cos_r, p_hit[1] + 2.0 * sin_r)
                                    if outside_r and any(
                                        _segments_intersect_box(p_chk, ep, (min(sa[0], sb[0]) - 0.5, min(sa[1], sb[1]) - 0.5, max(sa[0], sb[0]) + 0.5, max(sa[1], sb[1]) + 0.5))
                                        and math.hypot(0.5 * (sa[0] + sb[0]) - p_hit[0], 0.5 * (sa[1] + sb[1]) - p_hit[1]) > 5.0
                                        for sa, sb in sil_segs_r
                                    ):
                                        outside_r = False
                                else:
                                    outside_r = _is_box_clear_of_part(cbox, pbox_v, inv_s, pad_mm=3.5)
                                box_ov = sum(1 for ob in occupied_boxes if _boxes_overlap(cbox, ob, pad=1.1 * inv_s))
                                lp_pad = 2.25 * inv_s
                                ldr_cut = sum(
                                    1 for ob in occupied_boxes
                                    for _px_l, _py_l in ((lp_pad + 0.14 * (ob[2] - ob[0]), lp_pad + 0.14 * (ob[3] - ob[1])),)
                                    if _segments_intersect_box(p_hit, ep, (ob[0] - _px_l, ob[1] - _py_l, ob[2] + _px_l, ob[3] + _py_l))
                                    or _segments_intersect_box(ep, lp, (ob[0] - _px_l, ob[1] - _py_l, ob[2] + _px_l, ob[3] + _py_l))
                                )
                                txt_hit = sum(1 for s0, s1 in occupied_dim_segs if _segments_intersect_box(s0, s1, cbox))
                                over_r = 5e4 if step_m > dir_cap_r + 1e-3 else 0.0
                                pen = (
                                    (0.0 if outside_r else 1e7)
                                    + box_ov * 2e6
                                    + txt_hit * 2e6
                                    + ldr_cut * 2e6
                                    + wrong_hemi_r
                                    + over_r
                                    + (step_m / inv_s) * 0.6
                                    + a_i * 3.5
                                    + s_i * 1.8
                                )
                                if pen < best_penalty:
                                    best_penalty = pen
                                    chosen_ex, chosen_ey, chosen_tx, chosen_land_dx = ex, ey, tx, c_land
                                    chosen_cbox = cbox
                                if outside_r and wrong_hemi_r == 0.0 and box_ov == 0 and ldr_cut == 0 and txt_hit == 0 and step_m <= dir_cap_r + 1e-3:
                                    break
                        if best_penalty < 70.0:
                            break
                    if chosen_cbox is not None:
                        occupied_boxes.append(chosen_cbox)
                    ep_f = (chosen_ex, chosen_ey)
                    lp_f = (chosen_ex + chosen_land_dx, chosen_ey)
                    _add_filled_arrowhead(msp, p_hit, ep_f, 2.6 * inv_s, layer="DIM")
                    msp.add_line(p_hit, ep_f, dxfattribs={"layer": "DIM"})
                    msp.add_line(ep_f, lp_f, dxfattribs={"layer": "DIM"})
                    msp.add_text(
                        txt_str,
                        dxfattribs={"insert": (chosen_tx, chosen_ey + 0.75 * inv_s), "height": txt_h, "layer": "DIM"},
                    )

                new_ents = list(msp)[before_dim:]
                ent_list_v.extend(new_ents)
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

                # GAP-11 + H2-6 + R2-5: Draw CPK hexagon (<A>/<01>) or FAI circle ((B)/(02)) avoiding body, boxes, segs & future ext!
                if cpk_sym:
                    dim_tbox = occupied_boxes[-1] if len(occupied_boxes) > prev_occ_len else None
                    for ne in new_ents:
                        if ne.dxftype() == "DIMENSION":
                            try:
                                t_e = [ve for ve in ne.virtual_entities() if ve.dxftype() in ("TEXT", "MTEXT")]
                                te_ext = bbox.extents(t_e)
                                if te_ext.has_data:
                                    vb = (
                                        float(te_ext.extmin.x), float(te_ext.extmin.y),
                                        float(te_ext.extmax.x), float(te_ext.extmax.y),
                                    )
                                    dim_tbox = vb if dim_tbox is None else (
                                        min(dim_tbox[0], vb[0]), min(dim_tbox[1], vb[1]),
                                        max(dim_tbox[2], vb[2]), max(dim_tbox[3], vb[3]),
                                    )
                                    break
                            except Exception:
                                pass
                    badge_ents = _draw_cpk_symbol_badge(
                        msp,
                        dim_tbox,
                        cpk_sym,
                        is_critical_cpk=is_crit_cpk,
                        paper_scale=eff_scale_v,
                        occupied_text_boxes=occupied_boxes,
                        occupied_dim_segments=occupied_dim_segs,
                        part_bbox=pbox_v,
                        future_ext_coords=future_ext_coords_v,
                        typo_scale=sheet_typo_scale,
                    )
                    if badge_ents:
                        ent_list_v.extend(badge_ents)

        for v, items in grouped_sels.items():
            if not items:
                continue
            # Defer routed micro-features off the parent view so DETAIL B carries them cleanly!
            main_items_v = (
                [pr for pr in items if id(pr[0]) not in routed_detail_ids]
                if (v == routed_detail_pv and routed_detail_ids)
                else list(items)
            )
            ox_v, oy_v = view_offsets[v]
            _render_view_dimensions(
                v,
                main_items_v,
                ox_v,
                oy_v,
                view_part_bboxes[v],
                paper_scale,
                view_silhouette_geom.get(v),
                view_section_core_geom.get(v),
                view_occupied_boxes[v],
                view_occupied_segs[v],
                view_entity_lists[v],
                rot90_v=bool(v == "section" and section_view_data is not None and section_view_data.get("rotate_90_ccw")),
                flip_y_v=bool(v == "section" and section_view_data is not None and section_view_data.get("flip_vertical")),
                is_section_like=(v == "section"),
            )

        # R2-5: Place cutting-plane "A" labels right AFTER linear/diameter dims & BEFORE callouts
        # so NO dimension extension line EVER slices "A" AND NO callout overlaps "A"!
        for v_cl, cl_specs in pending_cutline_labels.items():
            _place_cutting_plane_labels(
                msp,
                cl_specs,
                view_occupied_boxes[v_cl],
                view_occupied_segs[v_cl],
                view_entity_lists[v_cl],
            )

        # V5.2 Sprint C3: Render bent heatpipe 3D red centerline spine & thermal test-zone overlays
        # BEFORE process callouts so callouts (e.g. 缺口方向) strictly clear overlay dimensions like 12.00MAX!
        if part_family.upper() == "HEATPIPE_TUBE" and isinstance(analysis.get("tube_spine"), Mapping):
            hp_cjk_style = ensure_cjk_note_style(doc)
            hp_zones_data = analysis.get("heatpipe_thermal_zones")
            for v_hp in view_order:
                if v_hp not in CANONICAL_ORTHO_VIEWS:
                    continue
                ox_hp, oy_hp = view_offsets[v_hp]
                before_hp = len(msp)
                render_heatpipe_overlays_v5(
                    msp,
                    analysis.get("tube_spine"),
                    hp_zones_data,
                    v_hp,
                    active_frame,
                    ox_hp,
                    oy_hp,
                    view_part_bboxes[v_hp],
                    paper_scale,
                    view_occupied_boxes[v_hp],
                    view_occupied_segs[v_hp],
                    cjk_style=hp_cjk_style,
                )
                view_entity_lists[v_hp].extend(list(msp)[before_hp:])

        # GAP-11 + Phase G3 Task 6 + R2-3 + V5 Round-2: Draw approved local process callouts AFTER linear/diameter/overlay dims!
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
                max_callouts=10,
                view_silhouette_geom=view_silhouette_geom,
                cylinders=cylinders,
                canonical_frame=active_frame,
                view_offsets=view_offsets,
                aag=aag,
                typo_scale=sheet_typo_scale,
            )

        # R2-2: Compute TRUE Model Space extents per view = union(part_bbox, entity_extents, occupied_boxes, occupied_segs) + 4.0mm paper margin!
        sec_title_lbl = (
            str(section_view_data.get("section_label") or "SECTION A-A")
            if section_view_data is not None
            else "SECTION A-A"
        )
        aux_title_lbl = (
            str(aux_view_data.get("label") or "AUXILIARY VIEW")
            if aux_view_data is not None
            else "AUXILIARY VIEW"
        )
        label_map = {
            "front": "FRONT VIEW",
            "back": "BACK VIEW",
            "top": "TOP VIEW",
            "bottom": "BOTTOM VIEW",
            "left": "LEFT VIEW",
            "right": "RIGHT VIEW",
            "section": sec_title_lbl,
            "auxiliary": aux_title_lbl,
            "iso": "ISO VIEW",
        }

        def _build_true_vp_specs() -> list[dict[str, Any]]:
            specs_out: list[dict[str, Any]] = []
            pad_model = (2.2 if len(view_order) >= 5 else 4.0) / max(paper_scale, 0.05)
            for v_k in view_order:
                pb_k = view_part_bboxes.get(v_k)
                ext = bbox.extents(view_entity_lists[v_k])
                if pb_k is None and not ext.has_data:
                    continue
                if ext.has_data:
                    ex0, ey0, ex1, ey1 = float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y)
                    if pb_k is not None:
                        ex0 = min(ex0, pb_k[0])
                        ey0 = min(ey0, pb_k[1])
                        ex1 = max(ex1, pb_k[2])
                        ey1 = max(ey1, pb_k[3])
                else:
                    ex0, ey0, ex1, ey1 = pb_k  # type: ignore[misc]
                for ob in view_occupied_boxes.get(v_k) or ():
                    ex0 = min(ex0, ob[0])
                    ey0 = min(ey0, ob[1])
                    ex1 = max(ex1, ob[2])
                    ey1 = max(ey1, ob[3])
                for s0, s1 in view_occupied_segs.get(v_k) or ():
                    ex0 = min(ex0, s0[0], s1[0])
                    ey0 = min(ey0, s0[1], s1[1])
                    ex1 = max(ex1, s0[0], s1[0])
                    ey1 = max(ey1, s0[1], s1[1])
                mw = (ex1 - ex0) + 2.0 * pad_model
                mh = (ey1 - ey0) + 2.0 * pad_model
                mcx_k = 0.5 * (ex0 + ex1)
                mcy_k = 0.5 * (ey0 + ey1)
                pb_loc_k = (
                    (pb_k[0] - mcx_k) * paper_scale - 1.0,
                    (pb_k[1] - mcy_k) * paper_scale - 1.0,
                    (pb_k[2] - mcx_k) * paper_scale + 1.0,
                    (pb_k[3] - mcy_k) * paper_scale + 1.0,
                ) if pb_k is not None else (-0.5 * mw * paper_scale, -0.5 * mh * paper_scale, 0.5 * mw * paper_scale, 0.5 * mh * paper_scale)
                sub_loc_k: list[tuple[float, float, float, float]] = [pb_loc_k]
                for ob in view_occupied_boxes.get(v_k) or ():
                    sub_loc_k.append((
                        (ob[0] - mcx_k) * paper_scale - 0.6,
                        (ob[1] - mcy_k) * paper_scale - 0.6,
                        (ob[2] - mcx_k) * paper_scale + 0.6,
                        (ob[3] - mcy_k) * paper_scale + 0.6,
                    ))
                for s0, s1 in view_occupied_segs.get(v_k) or ():
                    sx0, sy0 = (s0[0] - mcx_k) * paper_scale, (s0[1] - mcy_k) * paper_scale
                    sx1, sy1 = (s1[0] - mcx_k) * paper_scale, (s1[1] - mcy_k) * paper_scale
                    seg_len_p = math.hypot(sx1 - sx0, sy1 - sy0)
                    if seg_len_p > 12.0 and abs(sx1 - sx0) > 4.0 and abs(sy1 - sy0) > 4.0:
                        # Subdivide long diagonal leader into 3 compact boxes so empty diagonal corners stay free!
                        for k_seg in range(3):
                            t0, t1 = k_seg / 3.0, (k_seg + 1) / 3.0
                            ax0, ay0 = sx0 + t0 * (sx1 - sx0), sy0 + t0 * (sy1 - sy0)
                            ax1, ay1 = sx0 + t1 * (sx1 - sx0), sy0 + t1 * (sy1 - sy0)
                            sub_loc_k.append((min(ax0, ax1) - 0.5, min(ay0, ay1) - 0.5, max(ax0, ax1) + 0.5, max(ay0, ay1) + 0.5))
                    else:
                        sub_loc_k.append((min(sx0, sx1) - 0.5, min(sy0, sy1) - 0.5, max(sx0, sx1) + 0.5, max(sy0, sy1) + 0.5))
                specs_out.append({
                    "view": v_k,
                    "label": label_map.get(v_k, v_k.upper()),
                    "model_center": (mcx_k, mcy_k),
                    "paper_size": (mw * paper_scale, mh * paper_scale),
                    "part_box_local": pb_loc_k,
                    "sub_boxes_local": sub_loc_k,
                })
            return specs_out

        def _all_vps_valid(
            specs_chk: Sequence[dict[str, Any]],
            *,
            include_notes: bool = True,
            allow_interlock: bool = False,
        ) -> bool:
            avoid_chk = list(fixed_avoid_boxes)
            if include_notes and notes_avoid_box is not None:
                avoid_chk.append(notes_avoid_box)
            if allow_interlock and all(sp.get("sub_boxes_local") for sp in specs_chk):
                placed_subs_v: list[list[tuple[float, float, float, float]]] = []
                for sp_c in specs_chk:
                    pc = sp_c.get("paper_center")
                    if pc is None:
                        return False
                    cx_c, cy_c = float(pc[0]), float(pc[1])
                    subs_w = [(b[0] + cx_c, b[1] + cy_c, b[2] + cx_c, b[3] + cy_c) for b in sp_c["sub_boxes_local"]]
                    for sb in subs_w:
                        if sb[0] < 10.5 or sb[2] > 409.5 or sb[1] < 10.5 or sb[3] > 286.5:
                            return False
                        for ax0, ay0, ax1, ay1 in avoid_chk:
                            if min(sb[2], ax1) > max(sb[0], ax0) + 1e-3 and min(sb[3], ay1) > max(sb[1], ay0) + 1e-3:
                                return False
                    for prev_subs in placed_subs_v:
                        for sb_a in subs_w:
                            for sb_b in prev_subs:
                                if min(sb_a[2], sb_b[2]) > max(sb_a[0], sb_b[0]) + 1e-3 and min(sb_a[3], sb_b[3]) > max(sb_a[1], sb_b[1]) + 1e-3:
                                    return False
                    placed_subs_v.append(subs_w)
                return True
            rects_chk: list[tuple[float, float, float, float]] = []
            for sp_c in specs_chk:
                pc = sp_c.get("paper_center")
                if pc is None:
                    return False
                cx_c, cy_c = float(pc[0]), float(pc[1])
                pw_c, ph_c = float(sp_c["paper_size"][0]), float(sp_c["paper_size"][1])
                vx0, vy0, vx1, vy1 = cx_c - 0.5 * pw_c, cy_c - 0.5 * ph_c - 4.5, cx_c + 0.5 * pw_c, cy_c + 0.5 * ph_c
                if vx0 < 10.5 or vx1 > 409.5 or vy0 < 10.5 or vy1 > 286.5:
                    return False
                for ax0, ay0, ax1, ay1 in avoid_chk:
                    if min(vx1, ax1) > max(vx0, ax0) + 1e-3 and min(vy1, ay1) > max(vy0, ay0) + 1e-3:
                        return False
                for rx0, ry0, rx1, ry1 in rects_chk:
                    if min(vx1, rx1) > max(vx0, rx0) + 1e-3 and min(vy1, ry1) > max(vy0, ry0) + 1e-3:
                        return False
                rects_chk.append((vx0, vy0, vx1, vy1))
            return True

        def _pack_specs(specs_in: list[dict[str, Any]], *, allow_fallback_scale: bool = False) -> tuple[str, list[tuple[float, float]]] | None:
            nonlocal paper_scale
            vnames_in = [s["view"] for s in specs_in]
            sec_ori_lay = str(
                (section_view_data or {}).get("orientation")
                or eff_alignment_plan.get("section_orientation")
                or "HORIZONTAL"
            )
            sec_vdir_lay = str((section_view_data or {}).get("view_direction") or "+Y")

            # V5-M5 + Round-2: Enforce strict ISO 3rd-Angle Cross Grid with TRUE 2D part-body center
            # alignment whenever >= 3 views include FRONT (eliminates HEATPIPE 20mm BOTTOM drift & 1FP3D 1:20 collapse!)
            if use_iso_cross_layout and len(specs_in) >= 3 and "front" in vnames_in:
                part_offsets_p: list[tuple[float, float]] = []
                for sp_i in specs_in:
                    vk_i = sp_i["view"]
                    pb_i = view_part_bboxes.get(vk_i)
                    mc_i = sp_i["model_center"]
                    if pb_i is not None:
                        pcx_i = 0.5 * (pb_i[0] + pb_i[2])
                        pcy_i = 0.5 * (pb_i[1] + pb_i[3])
                        part_offsets_p.append(((pcx_i - mc_i[0]) * paper_scale, (pcy_i - mc_i[1]) * paper_scale))
                    else:
                        part_offsets_p.append((0.0, 0.0))
                res_iso = layout_viewports_iso_cross_v5(
                    [spec["paper_size"] for spec in specs_in],
                    vnames_in,
                    zone_x0=12.0,
                    zone_y0=16.0,
                    zone_x1=408.0,
                    zone_y1=285.0,
                    gap_x=7.0,
                    gap_y=9.5,
                    title_band_h=6.2,
                    notes_box=notes_avoid_box,
                    avoid_boxes=fixed_avoid_boxes,
                    section_orientation=sec_ori_lay,
                    section_view_direction=sec_vdir_lay,
                    part_center_offsets=part_offsets_p,
                    sub_boxes_local=[spec.get("sub_boxes_local") or () for spec in specs_in],
                    part_boxes_local=[spec.get("part_box_local") for spec in specs_in] if all(spec.get("part_box_local") is not None for spec in specs_in) else None,
                )
                if res_iso is not None:
                    return res_iso
                # Round-3 P0 #1b: Anti-scale-collapse guard! NEVER let strict ISO cross step paper_scale
                # down into collapse (< min_iso_scale, e.g. 1:10 / 1:20 on 1FP3D6000H)! If the next scale
                # step would drop below min_iso_scale, fall cleanly through to _layout_viewports_smart at
                # the CURRENT readable scale (1:2 / 1:2.5)!
                max_part_dim_iso = max((float(s) for s in (aag.size or (100.0,))), default=100.0)
                if len(vnames_in) >= 6 and max_part_dim_iso >= 135.0:
                    # Dense 6-8 view assemblies/housings: allow 1:3 to keep strict ISO 3rd-angle cross alignment!
                    min_iso_scale = 1.0 / 3.0
                else:
                    min_iso_scale = 0.40 if max_part_dim_iso < 250.0 else (0.20 if max_part_dim_iso < 450.0 else 0.05)
                next_scale_cand = (
                    STANDARD_SCALES[attempt_idx]
                    if active_fine_scale is not None
                    else (STANDARD_SCALES[attempt_idx - 1] if attempt_idx > 0 else 0.0)
                )
                if (not allow_fallback_scale) and next_scale_cand >= min_iso_scale - 1e-4:
                    # Step down cleanly while staying strictly above readable scale floor!
                    return None

            res_p = _layout_viewports_smart(
                [spec["paper_size"] for spec in specs_in],
                zone_x0=12.0,
                zone_y0=16.0,
                zone_x1=408.0,
                zone_y1=285.0,
                gap_x=6.5,
                gap_y=8.5,
                notes_box=notes_avoid_box,
                avoid_boxes=fixed_avoid_boxes,
                view_names=vnames_in,
            )
            if res_p is None and allow_fallback_scale:
                res_p = _layout_viewports_smart(
                    [spec["paper_size"] for spec in specs_in],
                    zone_x0=12.0,
                    zone_y0=52.0,
                    zone_x1=408.0,
                    zone_y1=246.0,
                    gap_x=5.5,
                    gap_y=7.5,
                    notes_box=None,
                    avoid_boxes=fixed_avoid_boxes,
                    view_names=[s["view"] for s in specs_in],
                )
                if res_p is None:
                    tot_w = sum(s["paper_size"][0] for s in specs_in) + 6.0 * max(0, len(specs_in) - 1)
                    max_h = max((s["paper_size"][1] for s in specs_in), default=1.0)
                    k = min(388.0 / max(tot_w, 1.0), 186.0 / max(max_h, 1.0), 1.0)
                    paper_scale = paper_scale * k
                    for s in specs_in:
                        s["paper_size"] = (s["paper_size"][0] * k, s["paper_size"][1] * k)
                    res_p = _layout_viewports_smart(
                        [s["paper_size"] for s in specs_in],
                        zone_x0=12.0, zone_y0=52.0, zone_x1=408.0, zone_y1=246.0,
                        gap_x=5.5, gap_y=7.5, notes_box=None, avoid_boxes=fixed_avoid_boxes,
                        view_names=[s["view"] for s in specs_in],
                    )
            return res_p

        vp_specs = _build_true_vp_specs()
        packed = _pack_specs(vp_specs, allow_fallback_scale=(attempt_idx == 0 and active_fine_scale is None))
        if packed is None:
            _step_down_scale()
            continue

        layout_name, paper_centers = packed
        final_layout_strategy = layout_name
        for spec, p_center in zip(vp_specs, paper_centers):
            spec["paper_center"] = p_center

        # Phase G3 Task 5 + H2-5 + R2-2 + V5 Round-2: Build magnified DETAIL B inset ONLY when
        # eff_allow_detail_b is True AND detail_plan has real routed micro-dimensions (ZERO empty DETAIL B!)
        detail_vp = (
            _maybe_build_detail_b_inset(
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
                detail_plan=detail_plan,
                view_occupied_segs=view_occupied_segs,
                detail_circle_reserved_box=detail_circle_reserved_box,
            )
            if (eff_allow_detail_b and detail_plan and detail_plan.get("routed_items"))
            else None
        )
        if detail_vp is not None:
            if detail_plan and detail_plan.get("routed_items"):
                det_pv = str(detail_vp["parent_view"])
                det_scale = float(detail_vp["scale"])
                det_cx, det_cy = detail_vp["model_center"]
                det_clip_r = float(detail_vp["clip_r"])
                det_ox = view_offsets[det_pv][0] + float(detail_vp["dx_shift"])
                det_oy = view_offsets[det_pv][1] + float(detail_vp["dy_shift"])
                det_pbox = (det_cx - det_clip_r, det_cy - det_clip_r, det_cx + det_clip_r, det_cy + det_clip_r)
                det_occ_boxes: list[tuple[float, float, float, float]] = []
                det_occ_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
                det_ents: list[Any] = list(detail_vp.get("det_entities") or [])
                det_vis_edges_local: list[dict[str, Any]] = []
                for de in det_ents:
                    dlyr = str(getattr(de.dxf, "layer", "") or "").upper()
                    if not (dlyr == "VISIBLE" or dlyr.startswith("VISIBLE_SOLID_")):
                        continue
                    det_t = de.dxftype()
                    if det_t == "LINE":
                        det_vis_edges_local.append({
                            "type": "line",
                            "p1": (float(de.dxf.start.x), float(de.dxf.start.y)),
                            "p2": (float(de.dxf.end.x), float(de.dxf.end.y)),
                        })
                    elif det_t == "LWPOLYLINE":
                        det_vis_edges_local.append({
                            "type": "spline",
                            "points": [(float(pt[0]), float(pt[1])) for pt in de.get_points("xy")],
                        })
                    elif det_t == "CIRCLE":
                        det_vis_edges_local.append({
                            "type": "circle",
                            "center": (float(de.dxf.center.x), float(de.dxf.center.y)),
                            "radius": float(de.dxf.radius),
                        })
                det_sil_geom = _collect_view_silhouette_geom(det_vis_edges_local, 0.0, 0.0)
                det_segs_chk = det_sil_geom.get("segments") or ()
                det_circs_chk = det_sil_geom.get("circles") or ()
                det_pts_chk = det_sil_geom.get("points") or ()

                def _det_pt_near_clipped_wall(pt_d: tuple[float, float]) -> bool:
                    if math.hypot(pt_d[0] - det_cx, pt_d[1] - det_cy) > 1.02 * det_clip_r:
                        return False
                    px_d, py_d = pt_d
                    for s_a, s_b in det_segs_chk:
                        if _pt_seg_dist_2d(px_d, py_d, s_a[0], s_a[1], s_b[0], s_b[1]) <= 1.2:
                            return True
                    for ccx, ccy, ccr in det_circs_chk:
                        if abs(math.hypot(px_d - ccx, py_d - ccy) - ccr) <= 1.2:
                            return True
                    for qx, qy in det_pts_chk:
                        if math.hypot(px_d - qx, py_d - qy) <= 1.2:
                            return True
                    return False

                det_lookup_v = (sec_proj_view or "top") if det_pv == "section" else det_pv
                det_rot90 = bool(det_pv == "section" and section_view_data is not None and section_view_data.get("rotate_90_ccw"))
                det_flip_y = bool(det_pv == "section" and section_view_data is not None and section_view_data.get("flip_vertical"))
                all_routed_anchored = True
                for _rs, _ri in detail_plan["routed_items"]:
                    _rancs = _ri.get("anchors_by_view") or {}
                    _ranc = _rancs.get(det_lookup_v) or _rancs.get(det_pv)
                    if not _ranc:
                        all_routed_anchored = False
                        break
                    if det_pv == "section":
                        if det_rot90 and not _ranc.get("rotate_90_ccw"):
                            _ranc = _rot90_ccw_anchor(_ranc)
                        if det_flip_y:
                            _ranc = _flip_y_anchor(_ranc)
                    if _ranc.get("p1") and _ranc.get("p2"):
                        rp1 = (float(_ranc["p1"][0]) + det_ox, float(_ranc["p1"][1]) + det_oy)
                        rp2 = (float(_ranc["p2"][0]) + det_ox, float(_ranc["p2"][1]) + det_oy)
                        if not (_det_pt_near_clipped_wall(rp1) and _det_pt_near_clipped_wall(rp2)):
                            # Also check snapped anchors onto clipped DETAIL B walls (handles hollow-bore axial steps
                            # whose raw anchor sits on the bore centerline while walls lie cleanly inside clip_r!)
                            _rdx, _rdy = abs(rp2[0] - rp1[0]), abs(rp2[1] - rp1[1])
                            _try_sides = ("RIGHT", "LEFT") if _rdy > _rdx * 1.25 else ("TOP", "BOTTOM")
                            snapped_ok = False
                            for _ts in _try_sides:
                                _sp1, _sp2 = _snap_linear_pair_to_silhouette(
                                    rp1, rp2, _ts, det_sil_geom, det_pbox,
                                    anchor_meta=_ranc, section_core_geom=det_sil_geom,
                                    ox=det_ox, oy=det_oy,
                                )
                                if _det_pt_near_clipped_wall(_sp1) and _det_pt_near_clipped_wall(_sp2):
                                    snapped_ok = True
                                    break
                            if not snapped_ok:
                                all_routed_anchored = False
                                break
                if not all_routed_anchored:
                    # One or more routed micro-dims lack clipped visible walls inside DETAIL B: abort cleanly & keep on parent!
                    allow_detail_b = False
                    continue

                det_before_cnt = len(det_ents)
                _render_view_dimensions(
                    "detail_b",
                    list(detail_plan["routed_items"]),
                    det_ox,
                    det_oy,
                    det_pbox,
                    det_scale,
                    det_sil_geom,
                    det_sil_geom,
                    det_occ_boxes,
                    det_occ_segs,
                    det_ents,
                    anchor_v_override=det_lookup_v,
                    rot90_v=det_rot90,
                    flip_y_v=det_flip_y,
                    is_section_like=(det_pv == "section"),
                )
                # V5 Round-2: Never emit an empty DETAIL B viewport with 0 rendered dimensions!
                if len(det_ents) <= det_before_cnt:
                    allow_detail_b = False
                    continue
                # Re-center DETAIL B viewport over clipped geometry + ALL micro-dimensions + ALL segs + 4mm pad!
                det_ext = bbox.extents(det_ents)
                if det_ext.has_data:
                    dx0, dy0 = float(det_ext.extmin.x), float(det_ext.extmin.y)
                    dx1, dy1 = float(det_ext.extmax.x), float(det_ext.extmax.y)
                    for ob in det_occ_boxes:
                        dx0 = min(dx0, ob[0])
                        dy0 = min(dy0, ob[1])
                        dx1 = max(dx1, ob[2])
                        dy1 = max(dy1, ob[3])
                    for ds0, ds1 in det_occ_segs:
                        dx0 = min(dx0, ds0[0], ds1[0])
                        dy0 = min(dy0, ds0[1], ds1[1])
                        dx1 = max(dx1, ds0[0], ds1[0])
                        dy1 = max(dy1, ds0[1], ds1[1])
                    bay_w, bay_h = detail_vp.get("bay_size", detail_vp["paper_size"])
                    pad_d = 4.0 / max(det_scale, 0.1)
                    tot_mw = max((dx1 - dx0) + 2.0 * pad_d, 1.0)
                    tot_mh = max((dy1 - dy0) + 2.0 * pad_d, 1.0)
                    eff_det_s = det_scale
                    if tot_mw * eff_det_s > bay_w or tot_mh * eff_det_s > bay_h:
                        max_s_fit = min(bay_w / tot_mw, bay_h / tot_mh)
                        cand_s = [s for s in STANDARD_SCALES if s <= max_s_fit + 1e-4]
                        eff_det_s = cand_s[-1] if cand_s else max(paper_scale, max_s_fit)
                    if eff_det_s <= paper_scale * 1.25 + 1e-4:
                        # DETAIL B shrank to <= 1.25x main scale (no meaningful magnification): abort & keep on parent!
                        allow_detail_b = False
                        continue
                    detail_vp["scale"] = eff_det_s
                    detail_vp["label"] = f"DETAIL B ({format_standard_scale(eff_det_s)})"
                    detail_vp["model_center"] = (0.5 * (dx0 + dx1), 0.5 * (dy0 + dy1))
                    detail_vp["paper_size"] = (min(bay_w, tot_mw * eff_det_s), min(bay_h, tot_mh * eff_det_s))
            if not _all_vps_valid(vp_specs + [detail_vp], include_notes=(attempt_idx > 0 or active_fine_scale is not None)):
                # Expanding parent VP for DETAIL B callout bumped REVISIONS/TITLE_BLOCK/neighbor: step down scale!
                if attempt_idx > 0 or active_fine_scale is not None:
                    _step_down_scale()
                    continue
            vp_specs.append(detail_vp)
        elif detail_plan and detail_plan.get("routed_items") and routed_detail_pv in view_offsets:
            # No free A3 bay existed for DETAIL B: cleanly re-render at this exact scale with allow_detail_b=False
            # so ALL micro-dims render in natural sorted order BEFORE wide envelope dims & BEFORE callouts!
            allow_detail_b = False
            continue

        _is_il_strat = str(final_layout_strategy or "").endswith("_INTERLOCK")
        if not _all_vps_valid(vp_specs, include_notes=(attempt_idx > 0 or active_fine_scale is not None), allow_interlock=_is_il_strat) and (attempt_idx > 0 or active_fine_scale is not None):
            _step_down_scale()
            continue

        # V5.5 Continuous Auto-Scale Maximizer:
        # When a complex/multi-view part stepped down from failed_hi_scale to a passing lower standard scale,
        # probe up to 4 descending clean 0.05-step intermediate ratios in (paper_scale, failed_hi_scale)
        # to maximize usable A3 area with zero collisions!
        if (
            active_fine_scale is None
            and (not fine_refine_done)
            and failed_hi_scale is not None
            and (len(view_order) >= 4 or total_vis_edge_est >= 120)
            and (0.25 <= paper_scale <= 1.75)
        ):
            fine_refine_done = True
            fine_scale_queue = _build_fine_auto_scales(paper_scale, failed_hi_scale)
            if fine_scale_queue:
                active_fine_scale = fine_scale_queue.pop(0)
                allow_detail_b = True
                continue

        # V5.2 Sprint C3: Place un-dimensioned 3D ISO VIEW into the largest collision-free A3 corner bay
        # at independent scale <= paper_scale so it NEVER shrinks or crowds the orthographic cross!
        rendered_iso_vp = False
        if iso_view_data is not None and iso_view_data.get("visible"):
            ibx0, iby0, ibx1, iby1 = iso_view_data["bbox"]
            iso_mw = max(ibx1 - ibx0, 1.0)
            iso_mh = max(iby1 - iby0, 1.0)
            iso_pad_m = 2.0 / max(paper_scale, 0.05)
            iso_bay = find_free_iso_bay(
                (iso_mw + 2.0 * iso_pad_m, iso_mh + 2.0 * iso_pad_m),
                vp_specs,
                main_scale=paper_scale,
                avoid_boxes=fixed_avoid_boxes,
                notes_box=(notes_avoid_box if attempt_idx > 0 else None),
            )
            if iso_bay is not None:
                (iso_pcx, iso_pcy), (iso_pw, iso_ph), iso_scale = iso_bay
                iso_ox = (len(view_order) + 2) * island_stride - ibx0
                iso_oy = -iby0
                _draw_hlr_edges(
                    msp,
                    iso_view_data["visible"],
                    iso_ox,
                    iso_oy,
                    "VISIBLE",
                    part_max_dim=max(iso_mw, iso_mh),
                )
                iso_mcx = 0.5 * (ibx0 + ibx1) + iso_ox
                iso_mcy = 0.5 * (iby0 + iby1) + iso_oy
                vp_specs.append({
                    "view": "iso",
                    "label": "ISO VIEW",
                    "scale": iso_scale,
                    "model_center": (iso_mcx, iso_mcy),
                    "paper_center": (iso_pcx, iso_pcy),
                    "paper_size": (iso_pw, iso_ph),
                })
                view_part_bboxes["iso"] = (ibx0 + iso_ox, iby0 + iso_oy, ibx1 + iso_ox, iby1 + iso_oy)
                rendered_iso_vp = True

        sheet = _draw_industrial_sheet_and_title_block(
            doc,
            part_name=part_name,
            part_family=part_family,
            material_note=material_note,
            scale=paper_scale,
            viewports=vp_specs,
            drawing_notes=drawing_notes,
            general_tolerance_table=general_tolerance_table,
            spec_tables=eff_spec_tables,
            unmodeled_views=unmodeled_views_list,
            notes_layout_override=notes_layout_plan,
        )
        normalize_dxf_doc_for_cjk_render(doc)
        doc.saveas(str(final_dxf))

        # Dual Dark + Light Theme Export (default render_theme="dark"!)
        _export_themed_artifacts(doc, sheet, dark_svg, dark_pdf, dark_png, theme="dark", dpi=png_dpi, paper_scale=paper_scale)
        _export_themed_artifacts(doc, sheet, light_svg, light_pdf, light_png, theme="light", dpi=png_dpi, paper_scale=paper_scale)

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

    rendered_views = list(view_order) + (["iso"] if rendered_iso_vp and "iso" not in view_order else [])
    files_dict: dict[str, str] = {
        "dxf": str(final_dxf.resolve()),
        "svg": str(final_svg.resolve()),
        "svg_dark": str(dark_svg.resolve()),
        "svg_light": str(light_svg.resolve()),
        "pdf": str(final_pdf.resolve()),
        "png": str(final_png.resolve()),
        "png_dark": str(dark_png.resolve()),
        "png_light": str(light_png.resolve()),
    }
    stepped_summary: dict[str, Any] | None = None
    if section_view_data is not None and section_view_data.get("is_stepped_section"):
        stepped_summary = {
            "section_label": section_view_data.get("section_label"),
            "section_letter": section_view_data.get("section_letter"),
            "orientation": section_view_data.get("orientation"),
            "view_direction": section_view_data.get("view_direction"),
            "arrow_dir_2d": list(section_view_data.get("arrow_dir_2d") or ()),
            "step_count": len(section_view_data.get("model_segments") or ()),
        }
    return {
        "success": bool(final_audit.get("passed")),
        "engine_version": "v3_aag_renderer",
        "renderer_v5_enabled": True,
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
        "active_frame": active_frame,
        "stepped_section": stepped_summary,
        "notes_rendered_count": int(notes_layout_plan.get("rendered_note_count") or 0),
        "notes_column_count": int(notes_layout_plan.get("column_count") or 0),
        "heatpipe_thermal_zones": analysis.get("heatpipe_thermal_zones"),
    }
