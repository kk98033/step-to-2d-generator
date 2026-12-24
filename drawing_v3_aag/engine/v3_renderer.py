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
import logging
import math
import re
import shutil
from pathlib import Path
from typing import Any, Mapping, Sequence

logger = logging.getLogger(__name__)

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
    if str(intent.get("source_layer") or "").upper() == "USER_2D_PICK":
        if not out.get("anchors_by_view") and isinstance(out.get("anchors"), Mapping):
            out["anchors_by_view"] = dict(out["anchors"])
        return out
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

    # Build fast 2D segment/circle index for each secondary solid (solids[1:16]); unmatched edges default to solid_0 ("VISIBLE").
    sec_indices: list[tuple[int, dict[tuple[int, int], list[tuple[float, float, float, float]]], list[tuple[float, float, float]]]] = []
    for s_idx in range(1, min(len(solids), 16)):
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
        if s_edges:
            try:
                _vd_s, _ur_s, _vu_s = canonical_view_basis(frame, view_name)
                _, _, _, _org_s = _frame_axes(frame)
                s_edges = _filter_hlr_edges_by_3d_bbox(s_edges, sol, _ur_s, _vu_s, _org_s)
            except Exception:
                pass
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
        e_copy = dict(e)
        e_copy["solid_index"] = matched_idx
        if matched_idx > 0:
            e_copy["layer"] = _solid_layer_name(matched_idx)
        tagged.append(e_copy)
    return tagged


def _compute_robust_shape_bbox_3d(
    shape: Any,
) -> tuple[float, float, float, float, float, float] | None:
    """Compute a 3D ``(xmin, ymin, zmin, xmax, ymax, zmax)`` B-Rep envelope with stray-fragment immunity.

    Uses the fast ``brepbndlib.AddOptimal`` path for single-solid shapes and clean assemblies.
    For multi-solid shapes (>= 2 solids), detects tiny stray floating fragments whose volume is
    ``< 0.05%`` of total solid volume AND whose center lies ``> 3.0x`` the primary-cluster diagonal
    away from the primary solid cluster, excluding only those detached outliers so a stray
    construction fragment can never poison the 3D bounding box (while preserving every legitimate
    small fastener/pin inside normal assembly proximity).
    """
    if shape is None:
        return None
    try:
        from OCC.Core.Bnd import Bnd_Box
        from OCC.Core.BRepBndLib import brepbndlib
        from OCC.Core.BRepGProp import brepgprop
        from OCC.Core.GProp import GProp_GProps
        from OCC.Core.TopAbs import TopAbs_SOLID
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopoDS import topods

        def _solid_bbox(shp: Any, *, optimal: bool = True) -> tuple[float, float, float, float, float, float] | None:
            bb = Bnd_Box()
            if optimal:
                try:
                    brepbndlib.AddOptimal(shp, bb, False, False)
                except Exception:
                    brepbndlib.Add(shp, bb)
            else:
                brepbndlib.Add(shp, bb)
            if bb.IsVoid():
                return None
            vals = bb.Get()
            if not all(math.isfinite(float(v)) for v in vals):
                return None
            return (float(vals[0]), float(vals[1]), float(vals[2]), float(vals[3]), float(vals[4]), float(vals[5]))

        solids: list[Any] = []
        sexp = TopExp_Explorer(shape, TopAbs_SOLID)
        while sexp.More():
            solids.append(topods.Solid(sexp.Current()))
            sexp.Next()

        if len(solids) >= 2:
            use_opt_scan = len(solids) <= 32
            recs: list[tuple[Any, float, tuple[float, float, float, float, float, float]]] = []
            total_vol = 0.0
            for sol in solids:
                sbb = _solid_bbox(sol, optimal=use_opt_scan)
                if sbb is None:
                    continue
                vol = 0.0
                try:
                    props = GProp_GProps()
                    brepgprop.VolumeProperties(sol, props)
                    v_raw = abs(float(props.Mass()))
                    if math.isfinite(v_raw):
                        vol = v_raw
                except Exception:
                    vol = 0.0
                recs.append((sol, vol, sbb))
                total_vol += vol

            if len(recs) >= 2 and total_vol > 0.0:
                vol_thresh = 0.0005 * total_vol
                substantial = [r for r in recs if r[1] >= vol_thresh]
                tiny = [r for r in recs if r[1] < vol_thresh]
                if substantial and tiny:
                    px0 = min(r[2][0] for r in substantial)
                    py0 = min(r[2][1] for r in substantial)
                    pz0 = min(r[2][2] for r in substantial)
                    px1 = max(r[2][3] for r in substantial)
                    py1 = max(r[2][4] for r in substantial)
                    pz1 = max(r[2][5] for r in substantial)
                    p_diag = math.sqrt((px1 - px0) ** 2 + (py1 - py0) ** 2 + (pz1 - pz0) ** 2)
                    dist_thresh = 3.0 * max(p_diag, 1.0)

                    kept_recs = list(substantial)
                    dropped_stray = 0
                    for r in tiny:
                        sx0, sy0, sz0, sx1, sy1, sz1 = r[2]
                        cx, cy, cz = 0.5 * (sx0 + sx1), 0.5 * (sy0 + sy1), 0.5 * (sz0 + sz1)
                        dx = max(px0 - cx, 0.0, cx - px1)
                        dy = max(py0 - cy, 0.0, cy - py1)
                        dz = max(pz0 - cz, 0.0, cz - pz1)
                        dist_cluster = math.sqrt(dx * dx + dy * dy + dz * dz)
                        if dist_cluster > dist_thresh:
                            dropped_stray += 1
                        else:
                            kept_recs.append(r)

                    if dropped_stray > 0 and kept_recs:
                        logger.warning(
                            "3D-BBox stray fragment guard excluded %d tiny detached solid(s) "
                            "(primary_diag=%.2f mm, dist_thresh=%.2f mm).",
                            dropped_stray,
                            p_diag,
                            dist_thresh,
                        )
                        if not use_opt_scan:
                            tight_boxes = [_solid_bbox(r[0], optimal=True) or r[2] for r in kept_recs]
                        else:
                            tight_boxes = [r[2] for r in kept_recs]
                        return (
                            min(b[0] for b in tight_boxes),
                            min(b[1] for b in tight_boxes),
                            min(b[2] for b in tight_boxes),
                            max(b[3] for b in tight_boxes),
                            max(b[4] for b in tight_boxes),
                            max(b[5] for b in tight_boxes),
                        )

        return _solid_bbox(shape, optimal=True)
    except Exception:
        return None


def _project_shape_bbox_2d(
    shape: Any,
    uright: Sequence[float],
    vup: Sequence[float],
    origin: Sequence[float],
) -> tuple[float, float, float, float] | None:
    """Project the 8 corners of a robust 3D B-Rep ``Bnd_Box`` onto a 2D view basis ``(uright, vup)``."""
    try:
        bb3 = _compute_robust_shape_bbox_3d(shape)
        if bb3 is None:
            return None
        xmin, ymin, zmin, xmax, ymax, zmax = bb3
        ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
        ux, uy, uz = float(uright[0]), float(uright[1]), float(uright[2])
        vx, vy, vz = float(vup[0]), float(vup[1]), float(vup[2])
        if not all(math.isfinite(val) for val in (ox, oy, oz, ux, uy, uz, vx, vy, vz)):
            return None
        us: list[float] = []
        vs: list[float] = []
        for cx in (xmin, xmax):
            for cy in (ymin, ymax):
                for cz in (zmin, zmax):
                    dx, dy, dz = cx - ox, cy - oy, cz - oz
                    us.append(dx * ux + dy * uy + dz * uz)
                    vs.append(dx * vx + dy * vy + dz * vz)
        return (min(us), min(vs), max(us), max(vs))
    except Exception:
        return None


def _filter_hlr_edges_by_3d_bbox(
    edges: Sequence[dict[str, Any]],
    shape: Any,
    uright: Sequence[float],
    vup: Sequence[float],
    origin: Sequence[float],
    *,
    bbox_2d: tuple[float, float, float, float] | None = None,
    return_dropped: bool = False,
) -> Any:
    """Universal 3D-BBox HLR outlier guard.

    OpenCASCADE's ``HLRBRep_Algo`` can occasionally emit numerically exploding B-Spline
    curves (e.g. 14,000+ mm spikes on edge-on thin bent surfaces) that blow up a view's
    bounding box and collapse the entire A3 sheet scale to 1:89. Because no genuine
    orthographic projection of a 3D solid can geometrically lie outside its own projected
    3D ``Bnd_Box``, discard any HLR edge whose sampled points fall outside the projected
    envelope (plus generous safety padding) or contain non-finite coordinates.
    """
    if not edges:
        return ([], 0) if return_dropped else []

    def _pt_finite(pt: Any) -> tuple[float, float] | None:
        try:
            x, y = float(pt[0]), float(pt[1])
            if math.isfinite(x) and math.isfinite(y):
                return (x, y)
        except Exception:
            pass
        return None

    env = bbox_2d if bbox_2d is not None else _project_shape_bbox_2d(shape, uright, vup, origin)
    has_env = env is not None and len(env) == 4 and all(math.isfinite(float(v)) for v in env)
    if has_env:
        u0, v0, u1, v1 = float(env[0]), float(env[1]), float(env[2]), float(env[3])
        span = max(u1 - u0, v1 - v0, 1.0)
        pad = max(8.0, 0.08 * span)
        u_lo, u_hi = u0 - pad, u1 + pad
        v_lo, v_hi = v0 - pad, v1 + pad
    else:
        span = 0.0
        pad = 0.0
        u_lo = v_lo = -float("inf")
        u_hi = v_hi = float("inf")

    def _pt_ok(pt: Any) -> bool:
        xy = _pt_finite(pt)
        if xy is None:
            return False
        if not has_env:
            return True
        return (u_lo <= xy[0] <= u_hi) and (v_lo <= xy[1] <= v_hi)

    def _radius_finite(e_dict: Mapping[str, Any]) -> tuple[bool, float]:
        if "radius" not in e_dict or e_dict.get("radius") is None:
            return (True, 0.0)
        try:
            r_val = float(e_dict["radius"])
            return (math.isfinite(r_val) and r_val >= 0.0, r_val)
        except Exception:
            return (False, 0.0)

    kept: list[dict[str, Any]] = []
    for e in edges:
        if not isinstance(e, Mapping):
            continue
        et = e.get("type")
        if et == "line":
            p1, p2 = e.get("p1"), e.get("p2")
            if p1 is not None and p2 is not None and _pt_ok(p1) and _pt_ok(p2):
                kept.append(e)
            continue
        pts = e.get("points")
        if et in ("circle", "arc"):
            r_ok, r_val = _radius_finite(e)
            if not r_ok:
                continue
            center = e.get("center")
            if center is not None and _pt_finite(center) is None:
                continue
            if pts and len(pts) >= 2:
                # For arcs, center of curvature may lie far outside the part; check actual arc points!
                if all(_pt_ok(p) for p in pts):
                    kept.append(e)
                continue
            if center is not None and _pt_ok(center) and (not has_env or r_val <= (span * 0.65 + pad)):
                kept.append(e)
            continue
        if pts and len(pts) >= 2:
            if not all(_pt_ok(p) for p in pts):
                continue
            # Also verify any auxiliary coordinate fields on polyline/spline dicts are finite
            extra_ok = True
            for k_pt in ("p1", "p2", "center"):
                if e.get(k_pt) is not None and _pt_finite(e[k_pt]) is None:
                    extra_ok = False
                    break
            if extra_ok:
                kept.append(e)
            continue

        # Strict fallback for any unrecognized edge dict: validate every coordinate field
        # (reject non-finite or out-of-envelope coordinates instead of blindly keeping!)
        r_ok, _ = _radius_finite(e)
        if not r_ok:
            continue
        unrec_ok = True
        for k_pt in ("p1", "p2", "center"):
            if e.get(k_pt) is not None and not _pt_ok(e[k_pt]):
                unrec_ok = False
                break
        if unrec_ok and pts is not None:
            try:
                if not all(_pt_ok(p) for p in pts):
                    unrec_ok = False
            except Exception:
                unrec_ok = False
        if unrec_ok:
            kept.append(e)

    dropped = len(edges) - len(kept)
    if return_dropped:
        return kept, dropped
    return kept


def _compute_edges_bbox_finite(
    edges: Sequence[dict[str, Any]],
) -> tuple[float, float, float, float] | None:
    """Compute a strictly finite 2D bounding box across lines, polylines/splines, and circles/arcs."""
    xs: list[float] = []
    ys: list[float] = []

    def _add_pt(pt: Any) -> None:
        try:
            x, y = float(pt[0]), float(pt[1])
            if math.isfinite(x) and math.isfinite(y):
                xs.append(x)
                ys.append(y)
        except Exception:
            pass

    for e in edges:
        if not isinstance(e, Mapping):
            continue
        et = e.get("type")
        if et == "line":
            if e.get("p1") is not None:
                _add_pt(e["p1"])
            if e.get("p2") is not None:
                _add_pt(e["p2"])
        elif e.get("points"):
            for p in e["points"]:
                _add_pt(p)
        elif et in ("circle", "arc") and e.get("center") is not None:
            try:
                cx, cy = float(e["center"][0]), float(e["center"][1])
                r = max(0.0, float(e.get("radius") or 0.0))
                if math.isfinite(cx) and math.isfinite(cy) and math.isfinite(r):
                    xs.extend((cx - r, cx + r))
                    ys.extend((cy - r, cy + r))
            except Exception:
                pass
    if not xs or not ys:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _enforce_projected_views_3d_envelope(
    projected: dict[str, dict[str, Any]],
    shape: Any,
    frame: Mapping[str, Any],
) -> int:
    """Layer-2 pre-layout & pre-surface-zone view BBox sanity guard.

    Inspects every projected orthographic view (and any custom-basis view carrying its
    own ``basis``) against its true 3D projected B-Rep envelope. Whenever a view's bbox is
    non-finite or exceeds ``1.45 * max(true_w, true_h, 1.0) + 25.0``, re-filters both
    ``visible`` and ``hidden`` edges through ``_filter_hlr_edges_by_3d_bbox``, recomputes
    ``bbox`` and ``size``, logs a warning, and increments ``hlr_outliers_dropped``.
    """
    from .view_alignment import CANONICAL_ORTHO_VIEWS

    total_newly_dropped = 0
    _, _, _, default_origin = _frame_axes(frame)

    for vn, vd in list((projected or {}).items()):
        if not isinstance(vd, dict):
            continue
        vn_l = str(vn).strip().lower()
        uright: Sequence[float] | None = None
        vup: Sequence[float] | None = None
        origin: Sequence[float] = default_origin
        if vn_l in CANONICAL_ORTHO_VIEWS:
            _vd_v, uright, vup = canonical_view_basis(frame, vn_l)
        elif isinstance(vd.get("basis"), Mapping):
            b_map = vd["basis"]
            if b_map.get("uright") is not None and b_map.get("vup") is not None:
                uright = b_map["uright"]
                vup = b_map["vup"]
                if b_map.get("origin") is not None:
                    origin = b_map["origin"]

        bb = vd.get("bbox")
        bb_finite = (
            isinstance(bb, (tuple, list))
            and len(bb) == 4
            and all(math.isfinite(float(x)) for x in bb)
        )
        cur_w = (float(bb[2]) - float(bb[0])) if bb_finite else float("inf")
        cur_h = (float(bb[3]) - float(bb[1])) if bb_finite else float("inf")

        if uright is None or vup is None:
            if not bb_finite:
                re_bb = _compute_edges_bbox_finite(list(vd.get("visible") or ()) + list(vd.get("hidden") or ()))
                new_bb = re_bb if re_bb is not None else (0.0, 0.0, 0.01, 0.01)
                vd["bbox"] = new_bb
                vd["size"] = (max(new_bb[2] - new_bb[0], 0.01), max(new_bb[3] - new_bb[1], 0.01))
                logger.warning("Layer-2 view envelope guard repaired non-finite bbox on view '%s'.", vn)
            continue

        env = _project_shape_bbox_2d(shape, uright, vup, origin)
        if env is None:
            if not bb_finite:
                re_bb = _compute_edges_bbox_finite(list(vd.get("visible") or ()) + list(vd.get("hidden") or ()))
                new_bb = re_bb if re_bb is not None else (0.0, 0.0, 0.01, 0.01)
                vd["bbox"] = new_bb
                vd["size"] = (max(new_bb[2] - new_bb[0], 0.01), max(new_bb[3] - new_bb[1], 0.01))
                logger.warning("Layer-2 view envelope guard repaired non-finite bbox on view '%s' (no 3D env).", vn)
            continue

        true_w = max(float(env[2]) - float(env[0]), 0.0)
        true_h = max(float(env[3]) - float(env[1]), 0.0)
        limit = 1.45 * max(true_w, true_h, 1.0) + 25.0

        needs_guard = (
            (not bb_finite)
            or cur_w < 0.0
            or cur_h < 0.0
            or cur_w > limit
            or cur_h > limit
        )
        if not needs_guard:
            continue

        vis_raw = list(vd.get("visible") or ())
        hid_raw = list(vd.get("hidden") or ())
        vis_clean, d_vis = _filter_hlr_edges_by_3d_bbox(
            vis_raw, shape, uright, vup, origin, bbox_2d=env, return_dropped=True
        )
        hid_clean, d_hid = _filter_hlr_edges_by_3d_bbox(
            hid_raw, shape, uright, vup, origin, bbox_2d=env, return_dropped=True
        )
        newly_dropped = int(d_vis) + int(d_hid)
        vd["visible"] = vis_clean
        vd["hidden"] = hid_clean
        vd["hlr_outliers_dropped"] = int(vd.get("hlr_outliers_dropped") or 0) + newly_dropped
        total_newly_dropped += newly_dropped

        all_clean = vis_clean + hid_clean
        re_bb = _compute_edges_bbox_finite(all_clean)
        if re_bb is not None:
            rw = re_bb[2] - re_bb[0]
            rh = re_bb[3] - re_bb[1]
            if rw <= limit and rh <= limit:
                new_bb = re_bb
            else:
                new_bb = (
                    max(re_bb[0], env[0]),
                    max(re_bb[1], env[1]),
                    min(re_bb[2], env[2]),
                    min(re_bb[3], env[3]),
                )
                if new_bb[2] <= new_bb[0] or new_bb[3] <= new_bb[1]:
                    new_bb = env
        else:
            new_bb = env

        vd["bbox"] = new_bb
        vd["size"] = (max(new_bb[2] - new_bb[0], 0.01), max(new_bb[3] - new_bb[1], 0.01))
        logger.warning(
            "Layer-2 view envelope guard clamped view '%s' from (%.2f x %.2f) to (%.2f x %.2f) "
            "[3D env %.2f x %.2f, limit %.2f, dropped %d outlier edge(s)].",
            vn,
            cur_w if math.isfinite(cur_w) else -1.0,
            cur_h if math.isfinite(cur_h) else -1.0,
            vd["size"][0],
            vd["size"][1],
            true_w,
            true_h,
            limit,
            newly_dropped,
        )

    return total_newly_dropped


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
                # Universal 3D-BBox HLR outlier guard (prevents 14,000mm HLR B-Spline spikes from collapsing sheet scale)
                _vd_g, _ur_g, _vu_g = canonical_view_basis(self.canonical_frame, vn)
                _, _, _, _org_g = _frame_axes(self.canonical_frame)
                _env_g = _project_shape_bbox_2d(shape, _ur_g, _vu_g, _org_g)
                vis_edges, _drop_vis = _filter_hlr_edges_by_3d_bbox(
                    vis_edges, shape, _ur_g, _vu_g, _org_g, bbox_2d=_env_g, return_dropped=True
                )
                hid_edges, _drop_hid = _filter_hlr_edges_by_3d_bbox(
                    hid_edges, shape, _ur_g, _vu_g, _org_g, bbox_2d=_env_g, return_dropped=True
                )
                _dropped_total = int(_drop_vis) + int(_drop_hid)
                if 2 <= len(solids) <= 24 and vis_edges:
                    vis_edges = _tag_orthographic_edges_by_solid(self, solids, vn, vis_edges)
                all_edges = vis_edges + hid_edges
                x0, y0, x1, y1 = self.get_edges_bbox(all_edges) if all_edges else (0.0, 0.0, 0.01, 0.01)
                results[vn] = {
                    "visible": vis_edges,
                    "hidden": hid_edges,
                    "bbox": (x0, y0, x1, y1),
                    "size": (max(x1 - x0, 0.01), max(y1 - y0, 0.01)),
                    "hlr_outliers_dropped": _dropped_total,
                }
            except Exception:
                results[vn] = {
                    "visible": [],
                    "hidden": [],
                    "bbox": (0.0, 0.0, 0.01, 0.01),
                    "size": (0.01, 0.01),
                    "hlr_outliers_dropped": 0,
                }
        return results


# Keep module-level aliases pointing to 6-face canonical implementations
view_basis = _view_basis_6
project_point = _project_point_6


_DARK_THEME_PALETTE: dict[str, str] = {
    "VISIBLE": "#ffffff",
    "VISIBLE_BLIND_HOLE": "#38bdf8",
    "VISIBLE_SOLID_1": "#ffffff",
    "VISIBLE_SOLID_2": "#f1f5f9",
    "VISIBLE_SOLID_3": "#e2e8f0",
    "SECTION_SOLID_SHAFT": "#ef4444",
    "SECTION_SOLID_INSERT": "#38bdf8",
    "SECTION_HATCH_INSERT": "#38bdf8",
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
    "FAI_BALLOON": "#f87171",
    "BOM_BALLOON": "#38bdf8",
    "CALLOUT": "#00f040",
    "CALLOUT_THROUGH": "#facc15",
    "CALLOUT_BLIND": "#38bdf8",
    "REF_OVERLAY": "#00f040",
    "DATUM_SYMBOL": "#facc15",
    "THERMAL_HEAT": "#ff3b30",
    "THERMAL_COOL": "#38bdf8",
    "SURFACE_ZONE_PAINT": "#22c55e",
    "SURFACE_ZONE_THERMAL": "#ff3b30",
    "SURFACE_ZONE_COAT_ASM": "#22d3ee",
    "SURFACE_ZONE_LABEL": "#ef4444",
    "SURFACE_ZONE_KEEPOUT": "#a3a3a3",
    "0": "#e2e8f0",
}

_LIGHT_THEME_PALETTE: dict[str, str] = {
    "VISIBLE": "#111827",
    "VISIBLE_BLIND_HOLE": "#0369a1",
    "VISIBLE_SOLID_1": "#111827",
    "VISIBLE_SOLID_2": "#1f2937",
    "VISIBLE_SOLID_3": "#334155",
    "SECTION_SOLID_SHAFT": "#dc2626",
    "SECTION_SOLID_INSERT": "#0284c7",
    "SECTION_HATCH_INSERT": "#0284c7",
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
    "FAI_BALLOON": "#dc2626",
    "BOM_BALLOON": "#0284c7",
    "CALLOUT": "#047857",
    "CALLOUT_THROUGH": "#b45309",
    "CALLOUT_BLIND": "#0284c7",
    "REF_OVERLAY": "#047857",
    "DATUM_SYMBOL": "#b45309",
    "THERMAL_HEAT": "#dc2626",
    "THERMAL_COOL": "#0284c7",
    "SURFACE_ZONE_PAINT": "#15803d",
    "SURFACE_ZONE_THERMAL": "#dc2626",
    "SURFACE_ZONE_COAT_ASM": "#0284c7",
    "SURFACE_ZONE_LABEL": "#dc2626",
    "SURFACE_ZONE_KEEPOUT": "#64748b",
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
        ("VISIBLE_BLIND_HOLE", 4, "CONTINUOUS", vis_lw),
        ("VISIBLE_SOLID_1", 7, "CONTINUOUS", vis_lw),
        ("VISIBLE_SOLID_2", 7, "CONTINUOUS", vis_lw),
        ("VISIBLE_SOLID_3", 7, "CONTINUOUS", vis_lw),
        ("SECTION_SOLID_SHAFT", 1, "CONTINUOUS", vis_lw),
        ("SECTION_SOLID_INSERT", 4, "CONTINUOUS", vis_lw),
        ("SECTION_HATCH_INSERT", 4, "CONTINUOUS", dim_lw),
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
        ("FAI_BALLOON", 1, "CONTINUOUS", 25),
        ("BOM_BALLOON", 4, "CONTINUOUS", 18),
        ("CALLOUT", 3, "CONTINUOUS", dim_lw),
        ("CALLOUT_THROUGH", 2, "CONTINUOUS", dim_lw),
        ("CALLOUT_BLIND", 4, "CONTINUOUS", dim_lw),
        ("REF_OVERLAY", 3, "V3_DASHED", dim_lw),
        ("DATUM_SYMBOL", 2, "CONTINUOUS", dim_lw),
        ("THERMAL_HEAT", 1, "V3_DASHED", thm_lw),
        ("THERMAL_COOL", 5, "V3_DASHED", thm_lw),
        ("SURFACE_ZONE_PAINT", 3, "CONTINUOUS", hair_lw),
        ("SURFACE_ZONE_THERMAL", 1, "CONTINUOUS", hair_lw),
        ("SURFACE_ZONE_COAT_ASM", 4, "CONTINUOUS", hair_lw),
        ("SURFACE_ZONE_LABEL", 1, "CONTINUOUS", hair_lw),
        ("SURFACE_ZONE_KEEPOUT", 8, "V3_DASHED", hair_lw),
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
        dropped_fb = int(vd.get("hlr_outliers_dropped") or 0)
        vdir, uright, vup = canonical_view_basis(frame, vn)
        _, _, _, origin = _frame_axes(frame)
        env_fb = _project_shape_bbox_2d(shape, uright, vup, origin)
        try:
            from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
            from OCC.Core.HLRAlgo import HLRAlgo_Projector
            from OCC.Core.HLRBRep import HLRBRep_PolyAlgo, HLRBRep_PolyHLRToShape
            from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt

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
            # OpenCASCADE HLRBRep_PolyAlgo projects relative to world (0,0,0), ignoring gp_Ax2 translation `origin`.
            # Shift PolyHLR coordinates by (-dot(origin, uright), -dot(origin, vup)) for 0.000 mm identity.
            dx_o = -_dot(origin, uright)
            dy_o = -_dot(origin, vup)
            if (abs(dx_o) > 1e-6 or abs(dy_o) > 1e-6) and (vis_edges or hid_edges):
                def _shift_poly_edges(elist: list[dict[str, Any]]) -> list[dict[str, Any]]:
                    shifted: list[dict[str, Any]] = []
                    for e_item in elist:
                        ec = dict(e_item)
                        if ec.get("p1") and ec.get("p2"):
                            ec["p1"] = (float(ec["p1"][0]) + dx_o, float(ec["p1"][1]) + dy_o)
                            ec["p2"] = (float(ec["p2"][0]) + dx_o, float(ec["p2"][1]) + dy_o)
                        if ec.get("center"):
                            ec["center"] = (float(ec["center"][0]) + dx_o, float(ec["center"][1]) + dy_o)
                        if ec.get("points"):
                            ec["points"] = [(float(p[0]) + dx_o, float(p[1]) + dy_o) for p in ec["points"]]
                        shifted.append(ec)
                    return shifted
                vis_edges = _shift_poly_edges(vis_edges)
                hid_edges = _shift_poly_edges(hid_edges)
            if vis_edges or hid_edges:
                vis_edges, _d_pv = _filter_hlr_edges_by_3d_bbox(
                    vis_edges, shape, uright, vup, origin, bbox_2d=env_fb, return_dropped=True
                )
                hid_edges, _d_ph = _filter_hlr_edges_by_3d_bbox(
                    hid_edges, shape, uright, vup, origin, bbox_2d=env_fb, return_dropped=True
                )
                dropped_fb += int(_d_pv) + int(_d_ph)
        except Exception:
            vis_edges = []
            hid_edges = []

        # Fallback 2: direct 2D B-Rep edge orthographic projection if even PolyHLR returned nothing
        if len(vis_edges) < 2:
            fb2_edges: list[dict[str, Any]] = []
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
                            fb2_edges.append({"type": "spline", "points": pts2d})
                    except Exception:
                        continue
            except Exception:
                pass
            if fb2_edges:
                fb2_edges, _d_fb2 = _filter_hlr_edges_by_3d_bbox(
                    fb2_edges, shape, uright, vup, origin, bbox_2d=env_fb, return_dropped=True
                )
                dropped_fb += int(_d_fb2)
                vis_edges = fb2_edges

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
                "hlr_outliers_dropped": int(dropped_fb),
            }
        elif vn in projected and isinstance(projected[vn], dict):
            projected[vn]["hlr_outliers_dropped"] = int(dropped_fb)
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
    hatch_layer: str = "SECTION_HATCH",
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
                    msp.add_line(sp1, sp2, dxfattribs={"layer": hatch_layer})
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
            sol_layer = ("SECTION_SOLID_INSERT" if orig_sol_idx >= 1 else "VISIBLE") if use_multi_solid_layers else "VISIBLE"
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
                    "hatch_layer": ("SECTION_HATCH_INSERT" if (use_multi_solid_layers and orig_sol_idx >= 1) else "SECTION_HATCH"),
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
            sh_layer = "SECTION_SOLID_SHAFT" if use_multi_solid_layers else "VISIBLE"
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
    from drawing_v3_aag.engine.ref_dxf_resolver import resolve_reference_dxf_path
    p_dxf = resolve_reference_dxf_path(dxf_path)
    if p_dxf is None:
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

    # 2. Front & Back circle visibility (visible vs hidden), inner-core density & center pitch circles per view
    front_vis_r: list[float] = []
    front_hid_r: list[float] = []
    back_vis_r: list[float] = []
    back_hid_r: list[float] = []
    inner_core_vis_counts: dict[str, int] = {"front": 0, "back": 0}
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
                elif not is_cen:
                    vcx_i, vcy_i = view_centers[vt]
                    r_out_i = 0.5 * max(bb[2] - bb[0], bb[3] - bb[1], 1e-6)
                    if not is_hid and math.hypot(cx_e - vcx_i, cy_e - vcy_i) + r_e <= 0.62 * r_out_i:
                        inner_core_vis_counts[vt] = inner_core_vis_counts.get(vt, 0) + 1
                    if sw_e >= 120.0:
                        target_hid = front_hid_r if vt == "front" else back_hid_r
                        target_vis = front_vis_r if vt == "front" else back_vis_r
                        if is_hid:
                            if not any(abs(r_e - prev_r) <= 0.15 for prev_r in target_hid):
                                target_hid.append(round(r_e, 3))
                        else:
                            if not any(abs(r_e - prev_r) <= 0.15 for prev_r in target_vis):
                                target_vis.append(round(r_e, 3))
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
                if not is_hid and rm <= 0.58 * r_out:
                    inner_core_vis_counts[vt] = inner_core_vis_counts.get(vt, 0) + 1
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
    if back_vis_r or back_hid_r:
        hints["back_circle_visibility"] = {
            "visible_radii": sorted(back_vis_r),
            "hidden_radii": sorted(back_hid_r),
        }
    if inner_core_vis_counts.get("front", 0) > 0 or inner_core_vis_counts.get("back", 0) > 0:
        hints["inner_core_visible_counts"] = dict(inner_core_vis_counts)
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

    # --- Disambiguator 1: +Z / -Z Dual-Side Interior Visibility & Core Density Polarity ---
    front_cvis = (
        dxf_hints.get("front_circle_visibility")
        or (ref_view_topology.get("front_circle_visibility") if isinstance(ref_view_topology, Mapping) else None)
        or {}
    )
    back_cvis = (
        dxf_hints.get("back_circle_visibility")
        or (ref_view_topology.get("back_circle_visibility") if isinstance(ref_view_topology, Mapping) else None)
        or {}
    )
    gt_vis_r = [float(r) for r in (front_cvis.get("visible_radii") or [])]
    gt_hid_r = [float(r) for r in (front_cvis.get("hidden_radii") or [])]
    gt_b_vis_r = [float(r) for r in (back_cvis.get("visible_radii") or [])]
    gt_b_hid_r = [float(r) for r in (back_cvis.get("hidden_radii") or [])]
    gt_core_counts = dxf_hints.get("inner_core_visible_counts") or {}
    score_margin_base = float(evidence.get("score_margin") or 0.0)
    has_strong_2view_asymmetry = bool("back" in ref_by_type and score_margin_base >= 2.8)
    has_so3_cube_lock = bool(plan.get("cube_so3_solved") and score_margin_base >= 1.5)

    if (gt_hid_r or gt_vis_r or gt_b_vis_r) and not has_strong_2view_asymmetry and not has_so3_cube_lock and orient_kind != "ROTATIONAL_SHAFT":
        try:
            vp_pol = V3ViewProjector(canonical_frame=active_frame)
            fb_views = vp_pol.project_all_views(shape, ["front", "back"])
            f_vis_r, f_hid_only_r = _extract_hlr_circle_visibility(
                fb_views["front"]["visible"], fb_views["front"]["hidden"]
            )
            b_vis_r, b_hid_only_r = _extract_hlr_circle_visibility(
                fb_views["back"]["visible"], fb_views["back"]["hidden"]
            )

            def _score_cvis_side(
                v_r: list[float],
                h_only_r: list[float],
                ref_v: list[float],
                ref_h: list[float],
            ) -> float:
                sc = 0.0
                for rh in ref_h:
                    tol_r = max(0.28, 0.025 * rh)
                    if any(abs(rh - r) <= tol_r for r in h_only_r):
                        sc += 2.5
                    elif any(abs(rh - r) <= tol_r for r in v_r):
                        sc -= 2.5
                for rv in ref_v:
                    tol_r = max(0.28, 0.025 * rv)
                    if any(abs(rv - r) <= tol_r for r in v_r):
                        sc += 1.0
                    elif any(abs(rv - r) <= tol_r for r in h_only_r):
                        sc -= 1.0
                return sc

            sc_cur = _score_cvis_side(f_vis_r, f_hid_only_r, gt_vis_r, gt_hid_r)
            sc_flip = _score_cvis_side(b_vis_r, b_hid_only_r, gt_vis_r, gt_hid_r)
            if "back" in ref_by_type and (gt_b_vis_r or gt_b_hid_r):
                sc_cur += _score_cvis_side(b_vis_r, b_hid_only_r, gt_b_vis_r, gt_b_hid_r)
                sc_flip += _score_cvis_side(f_vis_r, f_hid_only_r, gt_b_vis_r, gt_b_hid_r)

            # Universal rotational cup/impeller open-cavity vs closed-cap polarity signal:
            # compare inner-core visible entity density (closed cap is sparse; open ribbed hub cavity is dense)
            # AND visible concentric ring counts across FRONT vs BACK symmetrically!
            core_bonus = 0.0
            if is_rot_disk and "back" in ref_by_type:
                gt_f_core = int(gt_core_counts.get("front") or 0)
                gt_b_core = int(gt_core_counts.get("back") or 0)
                sil_f = evidence.get("base_front_sil") or {}
                sil_b = evidence.get("base_back_sil") or {}
                d3_f = float(sil_f.get("inner_core_density_ratio") or 0.0)
                d3_b = float(sil_b.get("inner_core_density_ratio") or 0.0)
                if bool(plan.get("flip_front_back")):
                    d3_f, d3_b = d3_b, d3_f
                # Count visible interior circles on 3D front vs back
                vis_diff_3d = len(b_vis_r) - len(f_vis_r)  # >0 => back is open cavity
                gt_back_denser = (
                    (gt_b_core >= max(gt_f_core + 8, int(gt_f_core * 1.25)))
                    or (len(gt_b_vis_r) >= len(gt_vis_r) + 2 and gt_b_core >= gt_f_core)
                )
                gt_front_denser = (
                    (gt_f_core >= max(gt_b_core + 8, int(gt_b_core * 1.25)))
                    or (len(gt_vis_r) >= len(gt_b_vis_r) + 2 and gt_f_core >= gt_b_core)
                )
                d3_back_denser = (d3_b >= d3_f + 0.08) or (vis_diff_3d >= 3 and d3_b >= d3_f - 0.02)
                d3_front_denser = (d3_f >= d3_b + 0.08) or (vis_diff_3d <= -3 and d3_f >= d3_b - 0.02)
                if (gt_back_denser and d3_back_denser) or (gt_front_denser and d3_front_denser):
                    core_bonus = 5.0
                    sc_cur += core_bonus
                elif (gt_back_denser and d3_front_denser) or (gt_front_denser and d3_back_denser):
                    core_bonus = -5.0
                    sc_flip += 5.0

            sec_ev = evidence.get("section") if isinstance(evidence.get("section"), Mapping) else {}
            sec_norm = float(sec_ev.get("section_score_normal") or 0.0)
            sec_flip_s = float(sec_ev.get("section_score_flipped") or 0.0)
            flip_margin_req = 3.0 if (sec_norm - sec_flip_s >= 0.12) else 0.5
            do_flip = bool(sc_flip > sc_cur + flip_margin_req)
            evidence["interior_visibility_polarity"] = {
                "gt_visible_radii": gt_vis_r,
                "gt_hidden_radii": gt_hid_r,
                "gt_back_visible_radii": gt_b_vis_r,
                "gt_back_hidden_radii": gt_b_hid_r,
                "gt_inner_core_counts": dict(gt_core_counts),
                "core_density_bonus": core_bonus,
                "front_vis": f_vis_r,
                "front_hid_only": f_hid_only_r,
                "back_vis": b_vis_r,
                "back_hid_only": b_hid_only_r,
                "score_current": round(sc_cur, 3),
                "score_flipped": round(sc_flip, 3),
                "flip_margin_req": flip_margin_req,
                "flipped": do_flip,
            }
            if do_flip:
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
    ref_anchor_uv: tuple[float, float] | None = None,
    ref_dimline_uv: tuple[float, float] | None = None,
    dim_companion_tag: str | None = None,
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
    if dim_companion_tag and str(dim_companion_tag).strip():
        _ctag_clean = str(dim_companion_tag).strip()
        if _ctag_clean not in cad_text:
            cad_text = f"{cad_text}\\P{_ctag_clean}"

    # Estimated text half-width: stacked \S tolerances are compact like native bilateral tolerances!
    has_long_tol = ("(" in cad_text and "/" in cad_text)
    has_comp_tag = bool(dim_companion_tag and str(dim_companion_tag).strip())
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
        est_half_w = txt_h * (4.4 if has_long_tol else (2.75 if upper_dev is not None else (2.35 if has_comp_tag else 1.65)))
        is_narrow = eff_span_n < max(txt_h * 2.8, est_half_w * 1.65)
    else:
        est_half_w = txt_h * (6.2 if has_long_tol else (4.4 if upper_dev is not None else (3.1 if has_comp_tag else 2.4)))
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
    # Honor exact reference DXF dimline stationing (dp_u, dp_v) on thin strips:
    #   - If GT routed the vertical dim OUTSIDE left/right (dp_u < -0.005 or dp_u > 1.005), NEVER force local comb
    #     (e.g. 02_BLOWER BOTTOM 0.90 -> RIGHT outside, 0.10/2.80/3.05 -> LEFT outside, 05_HOUSING BOTTOM 1.20 -> LEFT!)
    #   - If GT placed the dimline INSIDE horizontal span (0.00 <= dp_u <= 1.00), enable local comb at exact u!
    _ref_dp_v_outside = (
        ref_dimline_uv is not None
        and (float(ref_dimline_uv[0]) < -0.005 or float(ref_dimline_uv[0]) > 1.005)
    )
    _ref_dp_v_local = (
        ref_dimline_uv is not None
        and (-0.005 <= float(ref_dimline_uv[0]) <= 1.005)
        and (float(ref_anchor_uv[0]) if ref_anchor_uv is not None else 0.5) >= -0.05
    )
    if _ref_dp_v_outside and is_vertical_dim and is_axis_aligned:
        # Lock side cleanly to GT's outside margin (LEFT or RIGHT) AND reorder side_candidates + enable side lock!
        side_u = "LEFT" if float(ref_dimline_uv[0]) < 0.0 else "RIGHT"
        _has_ref_pside_m = True
        side_candidates = [side_u, ("RIGHT" if side_u == "LEFT" else "LEFT")]
        side_vec = (-1.0, 0.0) if side_u == "LEFT" else (1.0, 0.0)
        if (nx * side_vec[0] + ny * side_vec[1]) < 0:
            nx, ny = -nx, -ny
    _use_thin_v_comb = (
        is_axis_aligned
        and is_vertical_dim
        and (not is_overall_ns)
        and (not _ref_dp_v_outside)
        and (_strip_pw >= 5.5 * _strip_ph)
        and (
            (_ref_dp_v_local and span <= 1.05 * _strip_ph)
            or (_strip_pw >= 10.0 * _strip_ph and thin_v_dim_count >= 6 and span <= 1.20 * _strip_ph)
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
            if _ox1_t - _ox0_t >= 1.2:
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
            if ref_anchor_uv is not None:
                _pref_x_c = x0 + float(ref_anchor_uv[0]) * _strip_pw
            elif prefer_clock_deg is not None:
                _pref_x_c = 0.5 * (x0 + x1) + 0.36 * _strip_pw * math.cos(math.radians(prefer_clock_deg))
            else:
                _pref_x_c = _anchor_xm
            _pref_x_c = max(_ov_x0_c + 0.5, min(_ov_x1_c - 0.5, _pref_x_c))
            # Probe _pref_x_c first, then scan outward along the SAME real planar face for nearest grounded station
            _cands_gx = [_pref_x_c]
            for _step_gx in (0.8, 1.8, 3.0, 4.5, 6.5, 10.0, 15.0, 22.0, 30.0):
                if _pref_x_c + _step_gx <= _ov_x1_c - 0.2:
                    _cands_gx.append(_pref_x_c + _step_gx)
                if _pref_x_c - _step_gx >= _ov_x0_c + 0.2:
                    _cands_gx.append(_pref_x_c - _step_gx)
            for _gx in _cands_gx:
                if _is_v_pt_grounded((_gx, p1[1])) and _is_v_pt_grounded((_gx, p2[1])):
                    _comb_anchor_x = _gx
                    _comb_p1 = (_gx, p1[1])
                    _comb_p2 = (_gx, p2[1])
                    _found_grounded_c = True
                    break
            # Fallback: if p1 and p2 sit at different X corners of a recessed slot, ground each endpoint independently
            # onto the nearest real visible HLR segment at that exact Y within [_ov_x0_c, _ov_x1_c]!
            if not _found_grounded_c and _comb_vis_segs_v:
                _g1_x = next((_gx for _gx in _cands_gx if _is_v_pt_grounded((_gx, p1[1]))), None)
                _g2_x = next((_gx for _gx in _cands_gx if _is_v_pt_grounded((_gx, p2[1]))), None)
                if _g1_x is not None and _g2_x is not None:
                    _comb_anchor_x = 0.5 * (_g1_x + _g2_x)
                    _comb_p1 = (_g1_x, p1[1])
                    _comb_p2 = (_g2_x, p2[1])
                    _found_grounded_c = True
        if not _found_grounded_c:
            if _is_v_pt_grounded(p1) and _is_v_pt_grounded(p2):
                _found_grounded_c = True
            elif _ref_dp_v_local and _comb_vis_segs_v:
                # Universal Recessed-Step Grounding Fallback:
                # When GT explicitly places a vertical step dim inside the horizontal strip (dp_u in [0, 1])
                # and one planar lip is recessed behind a front lip, snap ONLY the ungrounded endpoint's X
                # (preserving exact Y so the measured step height is 100.00% exact!) to the nearest visible
                # HLR segment at that exact Y within the feature neighborhood!
                _tgt_x_fb = (
                    x0 + float(ref_anchor_uv[0]) * _strip_pw
                    if ref_anchor_uv is not None
                    else _anchor_xm
                )
                def _nearest_vis_x_at_y(y_val: float, x_hint: float) -> float | None:
                    best_x, best_dx = None, 1e9
                    for sa_g, sb_g in _comb_vis_segs_v:
                        ya_g, yb_g = sa_g[1], sb_g[1]
                        if min(ya_g, yb_g) - 0.85 <= y_val <= max(ya_g, yb_g) + 0.85:
                            if abs(yb_g - ya_g) < 1e-4:
                                xa_lo, xa_hi = min(sa_g[0], sb_g[0]), max(sa_g[0], sb_g[0])
                                x_cand = max(xa_lo, min(xa_hi, x_hint))
                            else:
                                t_y = max(0.0, min(1.0, (y_val - ya_g) / (yb_g - ya_g)))
                                x_cand = sa_g[0] + t_y * (sb_g[0] - sa_g[0])
                            if abs(x_cand - x_hint) <= 14.0 and abs(x_cand - x_hint) < best_dx:
                                best_dx = abs(x_cand - x_hint)
                                best_x = x_cand
                    return best_x

                _gx1_fb = _comb_p1[0] if _is_v_pt_grounded(_comb_p1) else _nearest_vis_x_at_y(p1[1], _tgt_x_fb)
                _gx2_fb = _comb_p2[0] if _is_v_pt_grounded(_comb_p2) else _nearest_vis_x_at_y(p2[1], _tgt_x_fb)
                if _gx1_fb is not None and _gx2_fb is not None:
                    _comb_p1 = (_gx1_fb, p1[1])
                    _comb_p2 = (_gx2_fb, p2[1])
                    _comb_anchor_x = 0.5 * (_gx1_fb + _gx2_fb)
                    _found_grounded_c = True
            if not _found_grounded_c:
                _use_thin_v_comb = False

    if _use_thin_v_comb:
        from .quality_audit import _segments_intersect_box
        if ref_dimline_uv is not None and (-0.005 <= float(ref_dimline_uv[0]) <= 1.005):
            _dp_v_r = float(ref_dimline_uv[1])
            _anc_v_r = float(ref_anchor_uv[1]) if ref_anchor_uv is not None else 0.5
            _comb_pref_y = "TOP" if (_dp_v_r >= 0.60 or (_dp_v_r >= 0.40 and _anc_v_r >= 0.52) or (prefer_clock_deg is not None and math.sin(math.radians(prefer_clock_deg)) >= 0.10)) else "BOTTOM"
        elif prefer_clock_deg is not None:
            _sin_clk = math.sin(math.radians(prefer_clock_deg))
            _comb_pref_y = "TOP" if _sin_clk >= 0.05 else "BOTTOM"
        elif section_core_geom is not None and side_u not in ("TOP", "BOTTOM"):
            # On thin cross-sections without explicit TOP clock angle, align cleanly in a single BOTTOM row!
            _comb_pref_y = "BOTTOM"
        else:
            _comb_pref_y = side_u if side_u in ("TOP", "BOTTOM") else ("BOTTOM" if (_anchor_ym - y0) <= (y1 - _anchor_ym) else "TOP")
        _comb_y_order = [_comb_pref_y, "TOP" if _comb_pref_y == "BOTTOM" else "BOTTOM"]
        _comb_x_step = max(4.0 * inv_s, 2.35 * txt_h)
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
                    _comb_track_key, _xc, y0, y1, occupied_dim_tracks, txt_h, min_track_mult=2.45, interval_pad_mult=0.5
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
    _ref_dp_h_outside = (
        ref_dimline_uv is not None
        and (float(ref_dimline_uv[1]) < -0.005 or float(ref_dimline_uv[1]) > 1.005)
    )
    _ref_dp_h_local = (
        ref_dimline_uv is not None
        and (-0.005 <= float(ref_dimline_uv[1]) <= 1.005)
    )
    _use_thin_h_comb = (
        dim_entity is None
        and is_axis_aligned
        and (not is_vertical_dim)
        and (not is_overall_ns)
        and (not _ref_dp_h_outside)
        and (_strip_ph >= 4.0 * _strip_pw)
        and (
            (_ref_dp_h_local and span <= 1.25 * _strip_pw)
            or (thin_h_dim_count >= 3 and span <= 1.25 * _strip_pw)
        )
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
        if _ov_y0_h is not None and _ov_y1_h is not None and (ref_anchor_uv is not None or prefer_clock_deg is not None):
            if ref_anchor_uv is not None:
                _tgt_y_h = y0 + float(ref_anchor_uv[1]) * _strip_ph
            else:
                _tgt_y_h = 0.5 * (y0 + y1) + 0.44 * _strip_ph * math.sin(math.radians(prefer_clock_deg))
            _tgt_y_h = max(_ov_y0_h + 0.5, min(_ov_y1_h - 0.5, _tgt_y_h))
            if _is_h_pt_grounded((p1[0], _tgt_y_h)) and _is_h_pt_grounded((p2[0], _tgt_y_h)):
                _hcomb_anchor_y = _tgt_y_h
                _hcomb_p1 = (p1[0], _tgt_y_h)
                _hcomb_p2 = (p2[0], _tgt_y_h)
        if ref_dimline_uv is not None and (-0.005 <= float(ref_dimline_uv[1]) <= 1.005):
            _hcomb_pref_x = "LEFT" if float(ref_dimline_uv[0]) <= 0.52 else "RIGHT"
        elif prefer_clock_deg is not None:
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
        force_inside_wide = span >= 1.25 * (2.0 * est_half_w)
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
            _eff_pref_sh = prefer_shift
            if is_vertical_dim and (_strip_pw >= 5.5 * _strip_ph) and section_core_geom is not None:
                # On horizontal thin cross-sections (e.g. SECTION F-F), stack narrow left/right vertical
                # dims cleanly in a single aligned bottom row (matching Forcecon CAD drafting convention)!
                _eff_pref_sh = -1.0
            slot_specs: list[tuple[str, float]] = (
                [("END", out1), ("START", -out1), ("END", out2), ("START", -out2), ("END", out_clr_hi), ("START", -out_clr_lo)]
                if _eff_pref_sh >= 0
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

        # Universal Cross-Body Opposite-Side Guard: if GT explicitly specified placement_side (LEFT/RIGHT/TOP/BOTTOM)
        # and the opposite side (s_idx > 0) would shoot extension lines > 52% across the entire part body, skip it!
        _far_ext_reach = max(
            abs((p1[0] - x0) if cur_side == "LEFT" else ((x1 - p1[0]) if cur_side == "RIGHT" else ((p1[1] - y0) if cur_side == "BOTTOM" else (y1 - p1[1])))),
            abs((p2[0] - x0) if cur_side == "LEFT" else ((x1 - p2[0]) if cur_side == "RIGHT" else ((p2[1] - y0) if cur_side == "BOTTOM" else (y1 - p2[1])))),
        )
        if s_idx > 0 and _has_ref_pside_m and max(cur_max_proj_loc, _far_ext_reach) > 0.52 * max(x1 - x0, y1 - y0):
            continue
        _max_tiers = 22 if (s_idx == 0 and _has_ref_pside_m) else 16
        for tier in range(_max_tiers):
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
                        min_track_mult=(2.55 if is_vertical_dim else (1.75 if _is_dense_view_dim else 2.6)),
                        interval_pad_mult=(1.6 if is_vertical_dim else (1.4 if _is_dense_view_dim else 2.0)),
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
                if is_vertical_dim and is_axis_aligned:
                    dim_p1_c = (dim_line_mid[0], p1[1])
                    dim_p2_c = (dim_line_mid[0], p2[1])
                elif (not is_vertical_dim) and is_axis_aligned:
                    dim_p1_c = (p1[0], dim_line_mid[1])
                    dim_p2_c = (p2[0], dim_line_mid[1])
                else:
                    dim_p1_c = (p1[0] + cur_nx * dist, p1[1] + cur_ny * dist)
                    dim_p2_c = (p2[0] + cur_nx * dist, p2[1] + cur_ny * dist)
                explicit_dim_segs = [(p1_use, dim_p1_c), (p2_use, dim_p2_c), (dim_p1_c, dim_p2_c)]
                all_cand_lines = virt_lines + explicit_dim_segs
                self_pad = (0.95 if is_vertical_dim else 0.45) * inv_s
                tbox_self = (tbox[0] - self_pad, tbox[1] - self_pad, tbox[2] + self_pad, tbox[3] + self_pad)
                self_cut_cnt = sum(1 for s, en in virt_lines if _segments_intersect_box(s, en, tbox_self))
                ob_pad_cc = (1.15 if is_vertical_dim else 0.60) * inv_s
                cross_cut_cnt = 0
                for ob in occupied_text_boxes:
                    # Enforce >= 1.15 mm paper clearance against rotated 90° vertical dim text boxes too!
                    _ob_is_vert = (ob[3] - ob[1]) > 1.15 * max(ob[2] - ob[0], 1e-6)
                    _pad_cur_ob = max(ob_pad_cc, 1.15 * inv_s) if _ob_is_vert else ob_pad_cc
                    if any(
                        _segments_intersect_box(s, en, (ob[0] - _pad_cur_ob, ob[1] - _pad_cur_ob, ob[2] + _pad_cur_ob, ob[3] + _pad_cur_ob))
                        for s, en in all_cand_lines
                    ):
                        cross_cut_cnt += 1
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
                        if occupied_dim_segments is not None and math.hypot(sh_p2[0] - sh_p1[0], sh_p2[1] - sh_p1[1]) > 1e-3:
                            occupied_dim_segments.append((sh_p1, sh_p2))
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
                # Universal Cross-Body Opposite-Side Flip Guard: NEVER flip a dim with explicit GT placement_side
                # across > 55% of the part width/height onto the opposite side (eliminates 140mm cross-cavity extlines!).
                _cross_body_flip_pen = 0.0
                if s_idx > 0 and _has_ref_pside_m and cur_max_proj_loc > 0.55 * max(x1 - x0, y1 - y0):
                    _cross_body_flip_pen = 2.5e6
                pen = (
                    (1e7 if inside_part else 0.0)
                    + _cross_body_flip_pen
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
        # outside the body, DO NOT jump to the opposite side and shoot cross-body extension lines!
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
                    if occupied_dim_segments is not None and math.hypot(sh_p2[0] - sh_p1[0], sh_p2[1] - sh_p1[1]) > 1e-3:
                        occupied_dim_segments.append((sh_p1, sh_p2))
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


# Re-export modularized overlays/callouts/detail-B helpers (keeps v3_renderer.py < 480 KB)
from .v3_renderer_overlays import (  # noqa: E402
    _angle_in_wedge,
    _parse_cpk_symbol,
    _draw_cpk_symbol_badge,
    _draw_approved_process_callouts,
    _draw_circular_diameter,
    _draw_angular_dimension,
    _is_intent_visible_in_hlr,
    _display_cols_estimate,
    _truncate_cjk_line,
    _prepare_clean_drawing_notes,
    _notes_layout_metrics,
    _estimate_notes_avoid_box,
    _resolve_general_tolerance_rows,
    _draw_third_angle_projection_symbol,
    _cap_and_balance_thin_view_linears,
    _draw_industrial_sheet_and_title_block,
    _clip_segment_to_circle,
    _plan_detail_b_micro_cluster,
    _maybe_build_detail_b_inset,
    draw_surface_zones_overlay,
    _place_view_sequential_balloons,
    _draw_assembly_bom_balloons,
    _collect_blind_holes_3d,
    _tag_blind_hole_edges_for_view,
    _build_dimension_hotspots_paper,
    _build_interactive_2d_edges_paper,
)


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
    balloon_mode: str = "all_sequential",
    balloon_color_scheme: str = "dual",
    balloon_numbering_mode: str = "dual",
    show_bom_balloons: bool = False,
    include_iso: bool | None = None,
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
    _bm_norm = str(balloon_mode or "all_sequential").strip().lower()
    eff_balloon_mode = _bm_norm if _bm_norm in ("all_sequential", "cpk_only", "off") else "all_sequential"
    _bcs_norm = str(balloon_color_scheme or "dual").strip().lower()
    eff_balloon_color_scheme = _bcs_norm if _bcs_norm in ("dual", "yellow") else "dual"
    _bnm_norm = str(balloon_numbering_mode or "dual").strip().lower()
    eff_balloon_numbering_mode = _bnm_norm if _bnm_norm in ("dual", "unified") else "dual"
    eff_show_bom_balloons = bool(show_bom_balloons)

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
    want_iso = ("iso" in enabled_list) if include_iso is None else bool(include_iso)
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
        if "iso" in cold_extras and include_iso is None:
            want_iso = True
    if include_iso is False:
        want_iso = False
    elif include_iso is True:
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
    # Layer 2: Pre-layout & pre-surface-zone view BBox sanity guard
    _enforce_projected_views_3d_envelope(projected, shape, active_frame)
    # V5.9 Phase 4: Collect verified 3D blind holes / counterbores for VISIBLE_BLIND_HOLE cyan-blue layer routing
    blind_holes_3d = _collect_blind_holes_3d(aag, cylinders, intents_by_id)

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

    # Layer 2: Re-verify all projected views (including auxiliary) right before layout / paper_scale / surface_zones
    _enforce_projected_views_3d_envelope(projected, shape, active_frame)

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
    modelspace_dxf = output_dir / "v3_multiview_modelspace.dxf"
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
    # V5.9.1 Forcecon Standard Note #2 Legend: ensure CPK/FAI balloon legend appears cleanly when balloons are active
    eff_drawing_notes_v5: list[str] = [str(n) for n in (drawing_notes or ()) if str(n or "").strip()]
    if eff_balloon_mode != "off":
        _has_cpk_fai_note = any(
            any(tok in str(n or "").upper() for tok in ("CPK", "FAI", "重點尺寸", "重點管制", "重要管制", "檢驗尺寸"))
            for n in eff_drawing_notes_v5
        )
        if not _has_cpk_fai_note:
            _forcecon_note2 = (
                "符號 <XX> 為重點管制尺寸 (CPK >= 1.33)，需做製程能力檢驗。"
                if eff_balloon_mode == "cpk_only"
                else "符號 <XX> 為重點管制尺寸 (CPK >= 1.33)；符號 (XX) 為首件檢驗尺寸 (FAI)。"
            )
            if len(eff_drawing_notes_v5) >= 1:
                eff_drawing_notes_v5.insert(1, _forcecon_note2)
            else:
                eff_drawing_notes_v5.append(_forcecon_note2)

    clean_notes_for_layout = prepare_full_notes_v5(
        eff_drawing_notes_v5,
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
    final_fai_balloon_table: list[dict[str, Any]] = []
    final_bom_balloon_table: list[dict[str, Any]] = []
    final_dimension_hotspots: list[dict[str, Any]] = []
    final_interactive_2d_edges: list[dict[str, Any]] = []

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
        # V5.9.1 Per-attempt clean reset for Forcecon dual/unified sequential balloons, BOM balloons, and hotspots
        fai_balloon_table: list[dict[str, Any]] = []
        bom_balloon_table: list[dict[str, Any]] = []
        used_balloon_nums: set[int] = set()
        seq_balloon_state: dict[str, int] = {"fai_next": 1, "cpk_next": 1, "unified_next": 1}
        pending_balloon_passes: list[dict[str, Any]] = []
        rendered_dim_hotspots_ms: list[dict[str, Any]] = []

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
                            hatch_layer=str(grp.get("hatch_layer") or "SECTION_HATCH"),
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
                vis_edges_to_draw = (
                    _tag_blind_hole_edges_for_view(vd.get("visible") or [], v, blind_holes_3d, active_frame)
                    if blind_holes_3d and v in CANONICAL_ORTHO_VIEWS
                    else (vd.get("visible") or [])
                )
                _, c_vis = _draw_hlr_edges(
                    msp, vis_edges_to_draw, ox, oy, "VISIBLE", part_max_dim=part_max_dim_v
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
            pending_dim_balloons_v: list[dict[str, Any]] = []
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
                    items, anchor_lookup_v, pbox_v, max_per_side=16, rotate_90_ccw=rot90_v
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

            drawn_diam_sigs: list[tuple[float, str, str, float | None, float | None]] = []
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
                    _dc_cid = str(sel.get("source_case_id") or "").strip()
                    _dc_x: float | None = None
                    _dc_y: float | None = None
                    if anchor.get("center"):
                        _dc_x, _dc_y = float(anchor["center"][0]), float(anchor["center"][1])
                    elif anchor.get("p1") and anchor.get("p2"):
                        _dc_x = 0.5 * (float(anchor["p1"][0]) + float(anchor["p2"][0]))
                        _dc_y = 0.5 * (float(anchor["p1"][1]) + float(anchor["p2"][1]))
                    _is_dup_diam = False
                    for dn, dt_s, prev_cid, prev_dx, prev_dy in drawn_diam_sigs:
                        if abs(nom_val_r - dn) <= 0.05 and dt_s == _tol_sig:
                            # Allow distinct spatial bores (e.g. dual Ø5.000 sleeves on SECTION!) when separated >= 6 mm
                            if (
                                _dc_x is not None and _dc_y is not None
                                and prev_dx is not None and prev_dy is not None
                                and math.hypot(_dc_x - prev_dx, _dc_y - prev_dy) >= 6.0
                                and (not _dc_cid or not prev_cid or _dc_cid != prev_cid)
                            ):
                                continue
                            _is_dup_diam = True
                            break
                    if _is_dup_diam:
                        continue
                    drawn_diam_sigs.append((nom_val_r, _tol_sig, _dc_cid, _dc_x, _dc_y))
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
                    _thin_cap_side = 16 if (has_ref_pside or sel.get("ref_anchor_uv") is not None) else 6
                    if thin_side_placed.get(side, 0) >= _thin_cap_side and not _is_cpk_keep:
                        continue
                    thin_side_placed[side] = thin_side_placed.get(side, 0) + 1

                label = str(sel.get("label") or intent.get("label") or "")
                tol_cfg_sel = sel.get("tolerance_config") or {}
                is_ref_dim = bool(sel.get("is_reference") or str(tol_cfg_sel.get("mode") or "").upper() == "REFERENCE")
                pat_cnt = int(sel.get("pattern_count") or intent.get("pattern_count") or 1)
                cpk_sym = str(sel.get("cpk_symbol") or "").strip() or None
                _parsed_cpk_sel = _parse_cpk_symbol(cpk_sym) if cpk_sym else None
                _sym_is_hex_sel = (_parsed_cpk_sel is not None and _parsed_cpk_sel[0] == "HEX")
                _sym_is_fai_sel = (_parsed_cpk_sel is not None and _parsed_cpk_sel[0] == "CIRCLE")
                is_crit_cpk = bool(_sym_is_hex_sel or (bool(sel.get("is_critical_cpk")) and not _sym_is_fai_sel))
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
                    _raw_r_anc_uv = sel.get("ref_anchor_uv")
                    _sel_ref_anc_uv = (
                        (float(_raw_r_anc_uv[0]), float(_raw_r_anc_uv[1]))
                        if isinstance(_raw_r_anc_uv, (list, tuple)) and len(_raw_r_anc_uv) >= 2
                        else None
                    )
                    _raw_r_dl_uv = sel.get("ref_dimline_uv")
                    _sel_ref_dl_uv = (
                        (float(_raw_r_dl_uv[0]), float(_raw_r_dl_uv[1]))
                        if isinstance(_raw_r_dl_uv, (list, tuple)) and len(_raw_r_dl_uv) >= 2
                        else None
                    )
                    _sel_comp_tag = str(sel.get("dim_companion_tag") or "").strip() or None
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
                        ref_anchor_uv=_sel_ref_anc_uv,
                        ref_dimline_uv=_sel_ref_dl_uv,
                        dim_companion_tag=_sel_comp_tag,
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
                        # Universal Multi-Instance Fillet/Radius 2D Anchor Snap:
                        # When a single RADIUS intent represents multiple equal-radius fillets in the 3D model
                        # (e.g. R3.40 on both upper-right & lower-right lugs), snap strictly to the real 3D
                        # B-Rep CYLINDER face of the same radius whose projected (u_norm, v_norm) matches ref_anchor_uv!
                        _rad_fids_use = list(intent.get("face_ids") or ())
                        _raw_rad_uv = sel.get("ref_anchor_uv")
                        if (
                            mode == "RADIUS"
                            and isinstance(_raw_rad_uv, (list, tuple))
                            and len(_raw_rad_uv) >= 2
                            and aag is not None
                            and float(intent.get("nominal_value") or 0.0) > 0.1
                        ):
                            _r_tgt_mm = float(intent.get("nominal_value") or 0.0)
                            _ru_t, _rv_t = float(_raw_rad_uv[0]), float(_raw_rad_uv[1])
                            _pw_rf = max(pbox_v[2] - pbox_v[0], 1e-3)
                            _ph_rf = max(pbox_v[3] - pbox_v[1], 1e-3)
                            _tgt_xy_rf = (pbox_v[0] + _ru_t * _pw_rf, pbox_v[1] + _rv_t * _ph_rf)
                            _best_rf_id: str | None = None
                            _best_rf_d = 1e9
                            for _fn_r in aag.faces.values():
                                if _fn_r.surface_type != "CYLINDER" or _fn_r.radius is None:
                                    continue
                                if abs(float(_fn_r.radius) - _r_tgt_mm) > max(0.08, 0.03 * _r_tgt_mm):
                                    continue
                                _p2_rf = _project_point_6(_fn_r.center, anchor_lookup_v, active_frame)
                                if rot90_v and is_section_like:
                                    _p2_rf = _rot90_ccw_pt(_p2_rf)
                                if flip_y_v and is_section_like:
                                    _p2_rf = _flip_y_pt(_p2_rf)
                                _d_rf = math.hypot((_p2_rf[0] + ox_v) - _tgt_xy_rf[0], (_p2_rf[1] + oy_v) - _tgt_xy_rf[1])
                                # Prefer convex outer fillet slightly on near-ties
                                _d_rf_sc = _d_rf + (0.4 if _fn_r.is_concave else 0.0)
                                if _d_rf_sc < _best_rf_d:
                                    _best_rf_d = _d_rf_sc
                                    _best_rf_id = _fn_r.face_id
                            if _best_rf_id is not None and _best_rf_d <= max(18.0, 0.25 * max(_pw_rf, _ph_rf)):
                                _rad_fids_use = [_best_rf_id]
                        p_hit = _find_surface_silhouette_hit(
                            aag,
                            _rad_fids_use,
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

                # V5.9.1: Capture exact dimension text bbox (Model Space) + analytical minimum glyph-width guard
                # so balloons NEVER touch/overlap formatted prefixes (6-, 3-Ø) or stacked asymmetric tolerances!
                if new_ents:
                    dim_tbox = occupied_boxes[-1] if len(occupied_boxes) > prev_occ_len else None
                    dim_text_h_ms: float | None = None
                    dim_text_is_vert = False
                    dim_mtext_raw = ""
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
                                    occupied_boxes.append(vb)
                                for te_item in t_e:
                                    try:
                                        if te_item.dxftype() == "MTEXT":
                                            dim_text_h_ms = float(getattr(te_item.dxf, "char_height", 0.0) or 0.0) or dim_text_h_ms
                                            rot_d = float(te_item.get_rotation())
                                            dim_mtext_raw = str(getattr(te_item, "text", "") or "")
                                        else:
                                            dim_text_h_ms = float(getattr(te_item.dxf, "height", 0.0) or 0.0) or dim_text_h_ms
                                            rot_d = float(getattr(te_item.dxf, "rotation", 0.0) or 0.0)
                                            dim_mtext_raw = str(getattr(te_item.dxf, "text", "") or "")
                                        if abs((rot_d % 180.0) - 90.0) <= 25.0:
                                            dim_text_is_vert = True
                                    except Exception:
                                        pass
                                if te_ext.has_data:
                                    break
                            except Exception:
                                pass
                        elif ne.dxftype() in ("TEXT", "MTEXT"):
                            try:
                                if ne.dxftype() == "MTEXT":
                                    dim_text_h_ms = float(getattr(ne.dxf, "char_height", 0.0) or 0.0) or dim_text_h_ms
                                    dim_mtext_raw = dim_mtext_raw or str(getattr(ne, "text", "") or "")
                                else:
                                    dim_text_h_ms = float(getattr(ne.dxf, "height", 0.0) or 0.0) or dim_text_h_ms
                                    dim_mtext_raw = dim_mtext_raw or str(getattr(ne.dxf, "text", "") or "")
                            except Exception:
                                pass
                    if dim_tbox is None:
                        try:
                            ne_ext = bbox.extents(new_ents)
                            if ne_ext.has_data:
                                dim_tbox = (
                                    float(ne_ext.extmin.x), float(ne_ext.extmin.y),
                                    float(ne_ext.extmax.x), float(ne_ext.extmax.y),
                                )
                        except Exception:
                            dim_tbox = None

                    raw_dim_tbox = dim_tbox

                    # Format readable tolerance string for FAI balloon inspection table & analytical width guard
                    tol_str_b = ""
                    if isinstance(tol_cfg_sel, Mapping) and tol_cfg_sel.get("mode") not in (None, "NONE"):
                        try:
                            from .tolerance_engine import format_tolerance_value
                            tol_str_b = str(format_tolerance_value(dict(tol_cfg_sel)) or "")
                        except Exception:
                            tol_str_b = ""
                    elif is_ref_dim:
                        tol_str_b = "(REF)"
                    elif up_dev is not None and lo_dev is not None:
                        if abs(up_dev + lo_dev) < 1e-6:
                            tol_str_b = f"±{abs(up_dev):g}"
                        else:
                            tol_str_b = f"+{up_dev:g}/{lo_dev:+g}"

                    # Analytical minimum text box expansion (guards against ezdxf MTEXT width underestimation!)
                    if dim_tbox is not None:
                        inv_s_tb = 1.0 / max(eff_scale_v, 0.05)
                        text_h_ms = dim_text_h_ms if (dim_text_h_ms is not None and dim_text_h_ms > 1e-3) else (2.35 * inv_s_tb)
                        cur_w_tb = max(dim_tbox[2] - dim_tbox[0], 0.0)
                        cur_h_tb = max(dim_tbox[3] - dim_tbox[1], 0.0)
                        if cur_h_tb > cur_w_tb * 1.15:
                            dim_text_is_vert = True

                        pref_vis = str(prefix or "").replace("%%c", "Ø").replace("%%C", "Ø").strip()
                        if mode == "CIRCULAR_DIAMETER" and "Ø" not in pref_vis:
                            pref_vis = f"{pref_vis}Ø" if pref_vis else "Ø"
                        elif mode == "RADIUS" and not pref_vis.upper().startswith("R"):
                            pref_vis = f"{pref_vis}R" if pref_vis else "R"
                        nom_vis = f"{meas_nom_val:.1f}°" if mode == "ANGULAR_RAYS" else f"{meas_nom_val:.2f}"
                        base_vis = f"{pref_vis}{nom_vis}"
                        has_stacked_tol = bool(
                            ("\\S" in dim_mtext_raw)
                            or (up_dev is not None and lo_dev is not None and abs(float(up_dev) + float(lo_dev)) > 1e-6)
                            or ("/" in tol_str_b and not is_ref_dim)
                            or (
                                isinstance(tol_cfg_sel, Mapping)
                                and str(tol_cfg_sel.get("mode") or "").upper() in ("ASYMMETRIC", "LIMITS", "UNILATERAL", "FIT", "ISO_FIT")
                            )
                        )
                        if has_stacked_tol:
                            tol_parts = [p.strip() for p in re.split(r"[/^]", tol_str_b) if p.strip()]
                            tol_vis_chars = max((len(p) for p in tol_parts), default=5) * 0.78
                            est_chars = len(base_vis) + tol_vis_chars
                        elif is_ref_dim:
                            est_chars = len(base_vis) + 2
                        else:
                            est_chars = len(base_vis) + len(tol_str_b)

                        # Also inspect actual rendered MTEXT string if longer (e.g., companion tags / thread callouts)
                        if dim_mtext_raw:
                            plain_m = re.sub(r"\\S([^;^]+)\^([^;]+);", lambda m: " " * int(round(max(len(m.group(1).strip()), len(m.group(2).strip())) * 0.78)), dim_mtext_raw)
                            plain_m = re.sub(r"\\[A-Za-z][^;]*;", "", plain_m).replace("{", "").replace("}", "").replace("%%c", "Ø").replace("%%C", "Ø")
                            max_line_m = max((len(ln.strip()) for ln in plain_m.split("\\P") if ln.strip()), default=0)
                            est_chars = max(est_chars, float(max_line_m))

                        char_w = 0.72 * text_h_ms
                        min_along = est_chars * char_w + (2.2 * inv_s_tb if has_stacked_tol else 0.0)
                        min_perp = text_h_ms * (1.70 if has_stacked_tol else 1.15)
                        cx_tb = 0.5 * (dim_tbox[0] + dim_tbox[2])
                        cy_tb = 0.5 * (dim_tbox[1] + dim_tbox[3])
                        if dim_text_is_vert:
                            new_w_tb = max(cur_w_tb, min_perp)
                            new_h_tb = max(cur_h_tb, min_along)
                        else:
                            new_w_tb = max(cur_w_tb, min_along)
                            new_h_tb = max(cur_h_tb, min_perp)
                        dim_tbox = (
                            cx_tb - 0.5 * new_w_tb,
                            cy_tb - 0.5 * new_h_tb,
                            cx_tb + 0.5 * new_w_tb,
                            cy_tb + 0.5 * new_h_tb,
                        )

                    dim_name_b = str(
                        sel.get("name")
                        or intent.get("name")
                        or intent.get("measurement_role")
                        or intent.get("intent_id")
                        or ""
                    )
                    hs_rec = {
                        "intent_id": str(intent["intent_id"]),
                        "view": v_key,
                        "name": dim_name_b,
                        "nominal_value": round(meas_nom_val, 3),
                        "balloon_symbol": None,
                        "model_bbox": dim_tbox,
                    }
                    rendered_dim_hotspots_ms.append(hs_rec)
                    pending_dim_balloons_v.append({
                        "intent_id": str(intent["intent_id"]),
                        "view": v_key,
                        "name": dim_name_b,
                        "nominal_value": round(meas_nom_val, 3),
                        "tolerance_str": tol_str_b,
                        "is_ref_dim": is_ref_dim,
                        "explicit_cpk_sym": cpk_sym,
                        "is_crit_cpk": is_crit_cpk,
                        "dim_tbox": dim_tbox,
                        "raw_dim_tbox": raw_dim_tbox,
                        "hotspot_ref": hs_rec,
                    })

            # V5.9.1 DEMO-1A: Defer main-view balloon placement until all main views have rendered their
            # dimensions & process callouts so balloons strictly follow clockwise order with zero collisions!
            if v_key != "detail_b":
                pending_balloon_passes.append({
                    "pending": pending_dim_balloons_v,
                    "paper_scale": eff_scale_v,
                    "occupied_boxes": occupied_boxes,
                    "occupied_dim_segs": occupied_dim_segs,
                    "part_bbox": pbox_v,
                    "ent_list_v": ent_list_v,
                })
            else:
                _place_view_sequential_balloons(
                    msp,
                    pending_dim_balloons_v,
                    balloon_mode=eff_balloon_mode,
                    paper_scale=eff_scale_v,
                    occupied_text_boxes=occupied_boxes,
                    occupied_dim_segments=occupied_dim_segs,
                    part_bbox=pbox_v,
                    ent_list_v=ent_list_v,
                    typo_scale=sheet_typo_scale,
                    used_balloon_nums=used_balloon_nums,
                    seq_balloon_state=seq_balloon_state,
                    fai_balloon_table=fai_balloon_table,
                    balloon_color_scheme=eff_balloon_color_scheme,
                    balloon_numbering_mode=eff_balloon_numbering_mode,
                )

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

        # V5.7 Universal Surface Zones Overlay (Paint / Coating / Barcode / Thermal Contact / User 3D Picks):
        # Drawn cleanly with thin ANSI31/ANSI37 hatches BEFORE dimensions & process callouts!
        _sz_list = analysis.get("surface_zones") or ()
        if isinstance(_sz_list, (list, tuple)) and _sz_list:
            sz_cjk_style = ensure_cjk_note_style(doc)
            for v_sz in view_order:
                if v_sz not in view_offsets or v_sz not in view_part_bboxes:
                    continue
                ox_sz, oy_sz = view_offsets[v_sz]
                before_sz = len(msp)
                draw_surface_zones_overlay(
                    msp,
                    _sz_list,
                    v_sz,
                    ox_sz,
                    oy_sz,
                    view_part_bboxes[v_sz],
                    paper_scale,
                    view_occupied_boxes[v_sz],
                    view_occupied_segs[v_sz],
                    aag=aag,
                    canonical_frame=active_frame,
                    cjk_style=sz_cjk_style,
                    existing_callouts=approved_process_callouts or (),
                )
                view_entity_lists[v_sz].extend(list(msp)[before_sz:])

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

        # Universal Reference Dashed Overlay Circles (e.g. impeller clearance circles '葉片直徑∅58內' on BACK view):
        # Snap center strictly onto the nearest concentric 3D cylinder/cavity axis when within <= 5.0 mm!
        _ref_ov_circles = analysis.get("ref_overlay_circles") or ()
        if isinstance(_ref_ov_circles, (list, tuple)) and _ref_ov_circles:
            for _ovc in _ref_ov_circles:
                if not isinstance(_ovc, Mapping):
                    continue
                _ov_vt = str(_ovc.get("view_type") or "").strip().lower()
                if _ov_vt not in view_part_bboxes:
                    continue
                _ov_r = float(_ovc.get("r_mm") or 0.0)
                if _ov_r < 4.0:
                    continue
                _pb_ov = view_part_bboxes[_ov_vt]
                _cx_ov = _pb_ov[0] + float(_ovc.get("u_c") or 0.5) * max(_pb_ov[2] - _pb_ov[0], 1e-3)
                _cy_ov = _pb_ov[1] + float(_ovc.get("v_c") or 0.5) * max(_pb_ov[3] - _pb_ov[1], 1e-3)
                # Snap to nearest coaxial 3D bore/cavity center in this view so resized variants stay concentric!
                if cylinders and _ov_vt in CANONICAL_ORTHO_VIEWS:
                    _vn_ov = tuple(float(x) for x in _view_basis_6(_ov_vt, active_frame)["normal"])
                    _ox_ov, _oy_ov = view_offsets.get(_ov_vt, (0.0, 0.0))
                    _best_snap_ov = None
                    _best_d_ov = 5.5
                    for _cy_o in cylinders:
                        if _cy_o.radius < 1.5 or abs(_dot(_unit(_cy_o.axis_dir), _vn_ov)) < 0.92:
                            continue
                        _p2_o = _project_point_6(_cy_o.center, _ov_vt, active_frame)
                        _qx_o, _qy_o = _p2_o[0] + _ox_ov, _p2_o[1] + _oy_ov
                        _do = math.hypot(_qx_o - _cx_ov, _qy_o - _cy_ov)
                        if _do < _best_d_ov:
                            _best_d_ov = _do
                            _best_snap_ov = (_qx_o, _qy_o)
                    if _best_snap_ov is not None:
                        _cx_ov, _cy_ov = _best_snap_ov
                _c_ov_ent = msp.add_circle((_cx_ov, _cy_ov), _ov_r, dxfattribs={"layer": "REF_OVERLAY"})
                view_entity_lists.setdefault(_ov_vt, []).append(_c_ov_ent)
                if _ov_vt in view_silhouette_geom and isinstance(view_silhouette_geom[_ov_vt], dict):
                    view_silhouette_geom[_ov_vt].setdefault("circles", []).append((_cx_ov, _cy_ov, _ov_r))

        # Universal ISO 5459 Reference Datum Feature Symbols (filled yellow triangle foot + stem + boxed letter [X]):
        _ref_dat_syms = analysis.get("ref_datum_symbols") or ()
        if isinstance(_ref_dat_syms, (list, tuple)) and _ref_dat_syms:
            from ezdxf.enums import TextEntityAlignment as _DatumTxtAlign
            for _ds in _ref_dat_syms:
                if not isinstance(_ds, Mapping):
                    continue
                _ds_vt = str(_ds.get("view_type") or "").strip().lower()
                _ds_lbl = str(_ds.get("label") or "").strip().upper()
                _ds_side = str(_ds.get("side") or "BOTTOM").strip().upper()
                _ds_rf = _ds.get("rel_foot")
                if (
                    not _ds_lbl
                    or _ds_vt not in view_part_bboxes
                    or not isinstance(_ds_rf, (list, tuple))
                    or len(_ds_rf) < 2
                ):
                    continue
                _dx0, _dy0, _dx1, _dy1 = view_part_bboxes[_ds_vt]
                _dpw, _dph = max(_dx1 - _dx0, 1e-3), max(_dy1 - _dy0, 1e-3)
                _ds_inv = 1.0 / max(paper_scale, 0.05)
                _tri_w = 3.2 * _ds_inv
                _tri_h = 2.6 * _ds_inv
                _stem_l = 3.8 * _ds_inv
                _box_s = 3.8 * _ds_inv
                if _ds_side == "BOTTOM":
                    _fx = _dx0 + max(0.08, min(0.92, float(_ds_rf[0]))) * _dpw
                    _fy = _dy0
                    _nx_d, _ny_d = 0.0, -1.0
                    _tx_d, _ty_d = 1.0, 0.0
                elif _ds_side == "TOP":
                    _fx = _dx0 + max(0.08, min(0.92, float(_ds_rf[0]))) * _dpw
                    _fy = _dy1
                    _nx_d, _ny_d = 0.0, 1.0
                    _tx_d, _ty_d = 1.0, 0.0
                elif _ds_side == "LEFT":
                    _fx = _dx0
                    _fy = _dy0 + max(0.08, min(0.92, float(_ds_rf[1]))) * _dph
                    _nx_d, _ny_d = -1.0, 0.0
                    _tx_d, _ty_d = 0.0, 1.0
                else:
                    _fx = _dx1
                    _fy = _dy0 + max(0.08, min(0.92, float(_ds_rf[1]))) * _dph
                    _nx_d, _ny_d = 1.0, 0.0
                    _tx_d, _ty_d = 0.0, 1.0
                _t_p0 = (_fx - 0.5 * _tri_w * _tx_d, _fy - 0.5 * _tri_w * _ty_d)
                _t_p1 = (_fx + 0.5 * _tri_w * _tx_d, _fy + 0.5 * _tri_w * _ty_d)
                _t_apex = (_fx + _tri_h * _nx_d, _fy + _tri_h * _ny_d)
                _stem_end = (_t_apex[0] + _stem_l * _nx_d, _t_apex[1] + _stem_l * _ny_d)
                _bcx = _stem_end[0] + 0.5 * _box_s * _nx_d
                _bcy = _stem_end[1] + 0.5 * _box_s * _ny_d
                _bx0, _by0 = _bcx - 0.5 * _box_s, _bcy - 0.5 * _box_s
                _bx1, _by1 = _bcx + 0.5 * _box_s, _bcy + 0.5 * _box_s
                _ds_ents = []
                # Filled ISO 5459 yellow triangle foot
                _ds_ents.append(
                    msp.add_solid([_t_p0, _t_p1, _t_apex, _t_apex], dxfattribs={"layer": "DATUM_SYMBOL"})
                )
                # Stem line + enclosing datum box
                _ds_ents.append(
                    msp.add_line(_t_apex, _stem_end, dxfattribs={"layer": "DATUM_SYMBOL"})
                )
                _ds_ents.append(
                    msp.add_lwpolyline(
                        [(_bx0, _by0), (_bx1, _by0), (_bx1, _by1), (_bx0, _by1)],
                        close=True,
                        dxfattribs={"layer": "DATUM_SYMBOL"},
                    )
                )
                _dt_ent = msp.add_text(
                    _ds_lbl,
                    dxfattribs={
                        "layer": "DATUM_SYMBOL",
                        "height": 2.2 * _ds_inv,
                        "style": "Standard",
                    },
                )
                _dt_ent.set_placement((_bcx, _bcy), align=_DatumTxtAlign.MIDDLE_CENTER)
                _ds_ents.append(_dt_ent)
                view_entity_lists.setdefault(_ds_vt, []).extend(_ds_ents)
                _ds_bbox = (
                    min(_t_p0[0], _t_p1[0], _bx0),
                    min(_t_p0[1], _t_p1[1], _by0),
                    max(_t_p0[0], _t_p1[0], _bx1),
                    max(_t_p0[1], _t_p1[1], _by1),
                )
                view_occupied_boxes.setdefault(_ds_vt, []).append(_ds_bbox)

        # GAP-11 + Phase G3 Task 6 + R2-3 + V5 Round-2: Draw approved local process callouts AFTER linear/diameter/overlay dims!
        if approved_process_callouts:
            eff_proc_callouts_draw = list(approved_process_callouts)
            # Deduplicate heatpipe thermal-zone & end-role callouts already rendered with exact 3D grounding
            _hp_tz_drawn = analysis.get("heatpipe_thermal_zones")
            if part_family.upper() == "HEATPIPE_TUBE" and isinstance(_hp_tz_drawn, Mapping):
                _tz_style_d = str(_hp_tz_drawn.get("zone_style") or "")
                _tz_end_v = str(_hp_tz_drawn.get("end_roles_view") or "front").lower()
                _filtered_pc = []
                for _pc_item in eff_proc_callouts_draw:
                    if not isinstance(_pc_item, Mapping):
                        continue
                    _ptxt = str(_pc_item.get("text") or "")
                    _pv = str(_pc_item.get("view_type") or "").strip().lower()
                    if _tz_style_d == "EN_HATCH" and _pv in ("", "front") and re.search(
                        r"Heat\s*dissip|Heating\s*Area", _ptxt, re.IGNORECASE
                    ):
                        continue
                    if _pv in ("", _tz_end_v) and (
                        (_hp_tz_drawn.get("dead_end_label") and ("無效端" in _ptxt or "无效端" in _ptxt))
                        or (_hp_tz_drawn.get("datum_end_label") and ("有效端" in _ptxt or "基準端" in _ptxt or "圓頭打扁" in _ptxt))
                    ):
                        continue
                    _filtered_pc.append(_pc_item)
                eff_proc_callouts_draw = _filtered_pc
            callout_cjk_style = ensure_cjk_note_style(doc)
            _draw_approved_process_callouts(
                msp,
                eff_proc_callouts_draw,
                view_order,
                view_part_bboxes,
                view_occupied_boxes,
                view_occupied_segs,
                view_entity_lists,
                paper_scale=paper_scale,
                cjk_style=callout_cjk_style,
                max_callouts=22,
                view_silhouette_geom=view_silhouette_geom,
                cylinders=cylinders,
                canonical_frame=active_frame,
                view_offsets=view_offsets,
                aag=aag,
                typo_scale=sheet_typo_scale,
            )

        # V5.9.1 Forcecon-Authentic Sequential Balloons: Place CPK capsules (<01>..<K>) and FAI circles
        # ((01)..(N)) in clockwise reading order AFTER dimensions, overlays, AND process callouts with
        # strictly continuous numbering (ZERO orphan reference numbers, ZERO 14-Gate regressions)!
        for _bp in pending_balloon_passes:
            _place_view_sequential_balloons(
                msp,
                _bp["pending"],
                balloon_mode=eff_balloon_mode,
                paper_scale=_bp["paper_scale"],
                occupied_text_boxes=_bp["occupied_boxes"],
                occupied_dim_segments=_bp["occupied_dim_segs"],
                part_bbox=_bp["part_bbox"],
                ent_list_v=_bp["ent_list_v"],
                typo_scale=sheet_typo_scale,
                used_balloon_nums=used_balloon_nums,
                seq_balloon_state=seq_balloon_state,
                fai_balloon_table=fai_balloon_table,
                balloon_color_scheme=eff_balloon_color_scheme,
                balloon_numbering_mode=eff_balloon_numbering_mode,
            )

        # V5.9 DEMO-1B: Assembly BOM Item Balloons on primary orthographic view (multi-solid >= 2 solids only)
        if eff_show_bom_balloons:
            primary_bom_v = (
                "front"
                if "front" in view_order and "front" in projected
                else next((vk for vk in view_order if vk in CANONICAL_ORTHO_VIEWS and vk in projected), None)
            )
            if primary_bom_v is not None and primary_bom_v in view_part_bboxes and primary_bom_v in view_offsets:
                box_ox, box_oy = view_offsets[primary_bom_v]
                bom_balloon_table = _draw_assembly_bom_balloons(
                    msp,
                    primary_bom_v,
                    projected[primary_bom_v].get("visible") or (),
                    box_ox,
                    box_oy,
                    view_part_bboxes[primary_bom_v],
                    view_occupied_boxes[primary_bom_v],
                    view_occupied_segs[primary_bom_v],
                    view_entity_lists[primary_bom_v],
                    paper_scale=paper_scale,
                    aag=aag,
                    canonical_frame=active_frame,
                    solid_names=analysis.get("solid_names"),
                    max_items=16,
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
                    if not (dlyr == "VISIBLE" or dlyr.startswith("VISIBLE_SOLID_") or dlyr.startswith("SECTION_SOLID_")):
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
            drawing_notes=eff_drawing_notes_v5,
            general_tolerance_table=general_tolerance_table,
            spec_tables=eff_spec_tables,
            unmodeled_views=unmodeled_views_list,
            notes_layout_override=notes_layout_plan,
        )
        from .autocad_dxf_exporter import (
            export_autocad_modelspace_sheet_dxf,
            polish_paperspace_dxf,
        )
        normalize_dxf_doc_for_cjk_render(doc)
        polish_paperspace_dxf(doc, sheet)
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
        _robust_bb3 = _compute_robust_shape_bbox_3d(shape)
        if _robust_bb3 is not None:
            _part_3d_extent: tuple[float, float, float] | None = (
                max(0.0, _robust_bb3[3] - _robust_bb3[0]),
                max(0.0, _robust_bb3[4] - _robust_bb3[1]),
                max(0.0, _robust_bb3[5] - _robust_bb3[2]),
            )
        elif aag.size and len(aag.size) == 3:
            _part_3d_extent = (abs(float(aag.size[0])), abs(float(aag.size[1])), abs(float(aag.size[2])))
        else:
            _part_3d_extent = None
        total_hlr_outliers_dropped = sum(
            int((vd_i or {}).get("hlr_outliers_dropped") or 0) for vd_i in projected.values()
        )
        if isinstance(iso_view_data, Mapping):
            total_hlr_outliers_dropped += int(iso_view_data.get("hlr_outliers_dropped") or 0)
        if isinstance(section_view_data, Mapping):
            total_hlr_outliers_dropped += int(section_view_data.get("hlr_outliers_dropped") or 0)
        final_audit = audit_v3_dxf(
            final_dxf,
            view_part_bboxes=view_part_bboxes,
            paper_scale=paper_scale,
            expect_centerlines=expect_center,
            expect_circles=(total_circle_arcs > 0),
            unhatched_shaft_bboxes=shifted_shaft_boxes,
            part_3d_extent=_part_3d_extent,
            hlr_outliers_dropped=total_hlr_outliers_dropped,
        )
        try:
            export_autocad_modelspace_sheet_dxf(
                final_dxf,
                modelspace_dxf,
                vp_specs=vp_specs,
                paper_scale=paper_scale,
            )
        except Exception as _ms_exc:
            logger.warning("Failed to export AutoCAD ModelSpace unified DXF: %s", _ms_exc)
        final_view_boxes = view_part_bboxes
        if eff_balloon_numbering_mode == "dual":
            final_fai_balloon_table = sorted(
                fai_balloon_table,
                key=lambda item: (
                    0 if str(item.get("category") or "") == "CPK" else 1,
                    0 if str(item.get("balloon_no") or "").isdigit() else 1,
                    int(item["balloon_no"]) if str(item.get("balloon_no") or "").isdigit() else 0,
                    str(item.get("balloon_no") or ""),
                ),
            )
        else:
            final_fai_balloon_table = sorted(
                fai_balloon_table,
                key=lambda item: (
                    0 if str(item.get("balloon_no") or "").isdigit() else 1,
                    int(item["balloon_no"]) if str(item.get("balloon_no") or "").isdigit() else 0,
                    str(item.get("balloon_no") or ""),
                ),
            )
        final_bom_balloon_table = list(bom_balloon_table)
        final_dimension_hotspots = _build_dimension_hotspots_paper(
            rendered_dim_hotspots_ms, vp_specs, paper_scale
        )
        final_interactive_2d_edges = _build_interactive_2d_edges_paper(
            projected,
            view_order,
            view_offsets,
            vp_specs,
            paper_scale,
            aag=aag,
            cylinders=cylinders,
            canonical_frame=active_frame,
            max_edges=600,
        )
        break

    rendered_views = list(view_order) + (["iso"] if rendered_iso_vp and "iso" not in view_order else [])
    files_dict: dict[str, str] = {
        "dxf": str(final_dxf.resolve()),
        "dxf_modelspace": str(modelspace_dxf.resolve()) if modelspace_dxf.is_file() else str(final_dxf.resolve()),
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
        "hlr_outliers_dropped": int(final_audit.get("hlr_outliers_dropped") or 0),
        "files": files_dict,
        "audit": final_audit,
        "view_part_bboxes": {k: list(v) for k, v in final_view_boxes.items()},
        "active_frame": active_frame,
        "stepped_section": stepped_summary,
        "notes_rendered_count": int(notes_layout_plan.get("rendered_note_count") or 0),
        "notes_column_count": int(notes_layout_plan.get("column_count") or 0),
        "heatpipe_thermal_zones": analysis.get("heatpipe_thermal_zones"),
        "balloon_mode": eff_balloon_mode,
        "balloon_color_scheme": eff_balloon_color_scheme,
        "balloon_numbering_mode": eff_balloon_numbering_mode,
        "show_bom_balloons": eff_show_bom_balloons,
        "include_iso": include_iso,
        "fai_balloon_table": final_fai_balloon_table,
        "bom_balloon_table": final_bom_balloon_table,
        "sheet_size_mm": [420.0, 297.0],
        "dimension_hotspots": final_dimension_hotspots,
        "interactive_2d_edges": final_interactive_2d_edges,
    }
