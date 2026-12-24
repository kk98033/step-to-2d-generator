"""Unified public orchestrator for V3 AAG Drawing & Personalized Tolerance Engine."""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import math
import os
import re
import threading
import time
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import Any, Sequence

from auto_2d_drawing.step_reader import load_step

from .brep_aag import BRepAAG
from .demonstration_memory import compute_face_signature, match_demonstration_rules
from .face_measurement import measure_faces
from .intent_builder import _make_verified_intent, build_v3_analysis
from .personalization_store import V3PersonalizationStore
from .primitive_extractors import LogicalCylinder, merge_logical_cylinders
from .radial_band_pattern_features import enforce_physical_pattern_count
from .tolerance_engine import (
    FIT_FUNCTIONS,
    MATERIAL_PROCESSES,
    V3ToleranceEngine,
    _HIST_MAT_TO_UI_MAT,
    _hist_row_to_tol_config,
    _nominal_size_bucket,
    _target_hist_roles,
    _tol_signature,
    format_tolerance_value,
)
from .v3_renderer import refine_view_alignment_plan, render_v3_drawing
from .view_alignment import (
    DEFAULT_CANONICAL_FRAME,
    align_3d_to_reference_views,
    canonical_view_basis_dict,
)


_AAG_TO_HIST_FAMILIES: dict[str, list[str]] = {
    "SHAFT": ["SHAFT"],
    "CASING_RING": ["CASING"],
    "IMPELLER_BLADE": ["BLADE_IMPELLER"],
    "PLATE_HOUSING_BRACKET": ["COVER", "CASING", "BRACKET", "COLDPLATE"],
    "HEATPIPE_TUBE": ["HEATPIPE", "VAPOR_CHAMBER", "HEATSINK"],
    "FIN_STACK": ["FIN_STACK", "HEATSINK"],
    "COLDPLATE_PLATE": ["COLDPLATE", "HEATSINK", "PLATE"],
    "COVER_SHELL": ["COVER", "CASING", "BRACKET"],
    "HOUSING_BLOWER": ["CASING", "COVER", "BRACKET"],
    "BRACKET": ["BRACKET", "CASING", "COVER"],
    "ASSEMBLY_MODULE": ["ASSEMBLY", "COLDPLATE"],
}

_OVERALL_ENVELOPE_AXIS_MAP: dict[str, tuple[float, float, float]] = {
    "OVERALL_WIDTH_X": (1.0, 0.0, 0.0),
    "OVERALL_HEIGHT_Y": (0.0, 1.0, 0.0),
    "OVERALL_DEPTH_Z": (0.0, 0.0, 1.0),
}

_CANONICAL_VIEWS: tuple[str, ...] = (
    "front", "back", "top", "bottom", "left", "right", "section", "auxiliary", "iso",
)


def _normalize_canonical_view(raw_view: Any) -> str | None:
    """Normalize a DB or request view_type string to one of the canonical views (incl. auxiliary & iso)."""
    v = str(raw_view or "").strip().lower()
    if not v or v in ("unknown", "none", "auto", "detail"):
        return None
    if v in ("iso", "isometric"):
        return "iso"
    if v in ("auxiliary", "aux", "auxiliary_view") or "auxiliary" in v or "輔助視圖" in v or "補助視圖" in v:
        return "auxiliary"
    if v in _CANONICAL_VIEWS:
        return v
    if "section" in v or v.startswith("sec"):
        return "section"
    for cand in ("front", "back", "top", "bottom", "left", "right"):
        if cand in v:
            return cand
    return None


def _derive_recommended_views(view_topology: dict[str, Any] | None) -> list[str]:
    """Derive an ordered canonical list of views from DB reference view_topology metadata."""
    if not isinstance(view_topology, dict) or not view_topology:
        return ["front", "top", "right"]

    found: set[str] = set()
    for entry in (view_topology.get("views") or []):
        if not isinstance(entry, dict):
            continue
        if entry.get("is_section"):
            found.add("section")
        elif entry.get("is_iso"):
            found.add("iso")
        elif entry.get("is_auxiliary"):
            found.add("auxiliary")
        else:
            vt = _normalize_canonical_view(entry.get("view_type"))
            if vt:
                found.add(vt)
    for cname in _CANONICAL_VIEWS:
        if view_topology.get(f"has_{cname}"):
            found.add(cname)

    if not found:
        return ["front", "top", "right"]
    found.add("front")

    # 4-view rotational impeller / rotor convention: front + right + back + section
    ortho_found = found - {"section", "auxiliary", "iso"}
    if ortho_found == {"front", "right", "back"}:
        ordered = ["front", "right", "back"]
    else:
        ordered = [v for v in ("front", "back", "top", "bottom", "left", "right") if v in ortho_found]
    if "section" in found:
        ordered.append("section")
    if "auxiliary" in found:
        ordered.append("auxiliary")
    if "iso" in found:
        ordered.append("iso")
    return ordered


def _intent_axis_vec(
    it: dict[str, Any],
    raw_it: dict[str, Any] | None = None,
) -> tuple[float, float, float] | None:
    """Return normalized 3D axis vector of an intent, falling back to canonical envelope axis."""
    src = raw_it if raw_it is not None else it
    ax = src.get("axis_dir") or it.get("axis_dir")
    if ax and len(ax) == 3:
        vx, vy, vz = float(ax[0]), float(ax[1]), float(ax[2])
        n = math.sqrt(vx * vx + vy * vy + vz * vz)
        if n > 1e-9:
            return (vx / n, vy / n, vz / n)
    role = str(src.get("measurement_role") or it.get("measurement_role") or "").upper()
    return _OVERALL_ENVELOPE_AXIS_MAP.get(role)


def _is_oblique_planar_span(
    it: dict[str, Any],
    raw_it: dict[str, Any] | None = None,
    *,
    ortho_cos_min: float = 0.94,
    aligned_frame: dict[str, Any] | None = None,
    allow_aligned_gt: bool = False,
) -> bool:
    """True for non-orthogonal planar/overall/datum linear dims that cause diagonal spikes or floating extlines.

    - Without ``aligned_frame``: preserves P0-1 world-axis oblique check (>~20 deg off X/Y/Z).
    - With ``aligned_frame`` (V5 Round-3 FIX 4): rejects any non-tube linear/overall/planar/datum
      feature whose axis vector deviates > 2.5 deg from the aligned orthogonal ``(ex, ey, ez)`` triad
      (unless ``allow_aligned_gt=True`` for explicit GT ALIGNED dimensions on sloped fins/tubes).
    """
    src = raw_it if raw_it is not None else it
    if str(src.get("dim_type") or it.get("dim_type") or "").upper() != "LINEAR":
        return False
    role = str(src.get("measurement_role") or it.get("measurement_role") or "").upper()
    ax = _intent_axis_vec(it, raw_it)
    if ax is None:
        return False

    if aligned_frame is not None and not allow_aligned_gt and not role.startswith("TUBE_"):
        _frame_checked_roles = {
            "OVERALL_WIDTH_X",
            "OVERALL_HEIGHT_Y",
            "OVERALL_DEPTH_Z",
            "PLANAR_WALL_THICKNESS",
            "PLANAR_SPAN_DISTANCE",
            "DATUM_STEP_SPAN",
            "DATUM_EDGE_COORD",
            "DATUM_HOLE_COORD",
            "DATUM_AXIS_SPAN",
            "DATUM_Z_STEP",
            "HOLE_PATTERN_PITCH",
            "ANNULAR_OVERALL_HEIGHT",
            "SHAFT_SEGMENT_LENGTH",
        }
        if role in _frame_checked_roles:
            ex = aligned_frame.get("ex")
            ey = aligned_frame.get("ey")
            ez = aligned_frame.get("ez")
            if ex and ey and ez and len(ex) >= 3 and len(ey) >= 3 and len(ez) >= 3:
                cos_max = max(
                    abs(ax[0] * float(ex[0]) + ax[1] * float(ex[1]) + ax[2] * float(ex[2])),
                    abs(ax[0] * float(ey[0]) + ax[1] * float(ey[1]) + ax[2] * float(ey[2])),
                    abs(ax[0] * float(ez[0]) + ax[1] * float(ez[1]) + ax[2] * float(ez[2])),
                )
                # cos(2.5 deg) ~= 0.999048: kills residual 7.48°-tilted world-axis spans cleanly!
                if cos_max < 0.9990:
                    return True

    if role not in ("PLANAR_WALL_THICKNESS", "PLANAR_SPAN_DISTANCE"):
        return False
    if aligned_frame is not None:
        return False
    return max(abs(ax[0]), abs(ax[1]), abs(ax[2])) < ortho_cos_min


def _is_rotational_redundant_rect_envelope(
    it: dict[str, Any],
    raw_it: dict[str, Any] | None,
    rot_axis: tuple[float, float, float] | None,
) -> bool:
    """True when a rectangular OVERALL_WIDTH_X/HEIGHT_Y/DEPTH_Z lies perpendicular to a circular rotational axis."""
    if rot_axis is None:
        return False
    role = str((raw_it or it).get("measurement_role") or it.get("measurement_role") or "").upper()
    if role not in _OVERALL_ENVELOPE_AXIS_MAP:
        return False
    ax = _intent_axis_vec(it, raw_it)
    if ax is None:
        return False
    dot_pa = abs(ax[0] * rot_axis[0] + ax[1] * rot_axis[1] + ax[2] * rot_axis[2])
    return dot_pa < 0.65


def _axial_overall_role_for_axis(rot_axis: tuple[float, float, float] | None) -> str:
    """Return OVERALL_WIDTH_X / OVERALL_HEIGHT_Y / OVERALL_DEPTH_Z aligned with the given primary axis."""
    if rot_axis is None:
        return "OVERALL_DEPTH_Z"
    ax = (abs(rot_axis[0]), abs(rot_axis[1]), abs(rot_axis[2]))
    if ax[0] >= ax[1] and ax[0] >= ax[2]:
        return "OVERALL_WIDTH_X"
    if ax[1] >= ax[0] and ax[1] >= ax[2]:
        return "OVERALL_HEIGHT_Y"
    return "OVERALL_DEPTH_Z"


def _detect_dominant_circular_envelope(
    intents: Sequence[dict[str, Any]],
    bbox_size: Sequence[float] | None,
) -> tuple[str | None, tuple[float, float, float] | None]:
    """Detect whether the part's outer cross-section is a full circle (e.g. flange, rotor, ring).

    Returns ``(od_intent_id, od_axis_vec)`` when an outer diameter matches both bounding-box
    extents perpendicular to its cylinder axis. Works for ANY part family and ANY X/Y/Z axis.
    """
    if not bbox_size or len(bbox_size) != 3:
        return None, None
    sx, sy, sz = float(bbox_size[0]), float(bbox_size[1]), float(bbox_size[2])
    best: tuple[float, int, str, tuple[float, float, float]] | None = None
    _OD_ROLES = {
        "REVOLVED_ENVELOPE_OD": 3,
        "ANNULAR_OUTER_DIAMETER": 2,
        "BOSS_DIAMETER": 1,
        "SHAFT_OUTER_DIAMETER": 1,
    }
    for it in intents:
        if str(it.get("dim_type") or "").upper() != "DIAMETER":
            continue
        role = str(it.get("measurement_role") or "").upper()
        if role not in _OD_ROLES:
            continue
        nom = float(it.get("nominal_value") or 0.0)
        if nom <= 0.5:
            continue
        ax = _intent_axis_vec(it)
        if ax is None:
            continue
        # Require axis-aligned dominant cylinder axis
        if abs(ax[0]) >= 0.94:
            p1, p2 = sy, sz
        elif abs(ax[1]) >= 0.94:
            p1, p2 = sx, sz
        elif abs(ax[2]) >= 0.94:
            p1, p2 = sx, sy
        else:
            continue
        tol = max(0.5, nom * 0.03)
        if abs(nom - p1) <= tol and abs(nom - p2) <= tol:
            cand = (nom, _OD_ROLES[role], str(it.get("intent_id") or ""), ax)
            if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                best = cand
    if best is None:
        return None, None
    return best[2], best[3]


def _tier_c_relative_cap(
    ref_nom: float,
    drawing_sim: float,
    is_high_fidelity_twin: bool,
) -> float:
    """Relative error cap for TIER_C_ROLE_TRANSFER across high-fidelity twins and cross-model siblings.

    Small features (<= 12.0 mm) are capped strictly at <= 5% even on cross-model siblings so
    legitimately resized small features fall through to own-feature S2 supplementation rather
    than inheriting an erroneous >5% nominal match.
    """
    if is_high_fidelity_twin:
        return 0.03
    if ref_nom <= 12.0:
        return 0.05
    if drawing_sim >= 0.80:
        return 0.06
    return 0.08


def _strip_unrequested_section_view(
    recommended_views: list[str],
    view_topology: dict[str, Any] | None,
) -> list[str]:
    """Never force 'section' when GT view_topology explicitly lists views with NO section."""
    if not isinstance(view_topology, dict) or not view_topology:
        return list(recommended_views)
    vt_views = view_topology.get("views") or []
    has_explicit_views = bool(vt_views) or any(
        view_topology.get(f"has_{vn}") for vn in ("front", "back", "top", "bottom", "left", "right")
    )
    if not has_explicit_views:
        return list(recommended_views)
    gt_has_sec = bool(
        view_topology.get("has_section")
        or any(
            isinstance(v, dict)
            and (v.get("is_section") or _normalize_canonical_view(v.get("view_type")) == "section")
            for v in vt_views
        )
    )
    if not gt_has_sec:
        cleaned = [v for v in recommended_views if v != "section"]
        return cleaned or ["front"]
    return list(recommended_views)


def _resolve_gt_orientation(case: dict[str, Any]) -> str:
    """Resolve canonical V5 orientation tag: LINEAR-H, LINEAR-V, ALIGNED, ANGULAR, DIAMETER, RADIUS."""
    raw = str(case.get("dim_orientation") or "").strip().upper()
    if raw in ("H", "HORIZ", "HORIZONTAL", "LINEAR-H", "LINEAR_H"):
        return "LINEAR-H"
    if raw in ("V", "VERT", "VERTICAL", "LINEAR-V", "LINEAR_V"):
        return "LINEAR-V"
    if raw in ("ALIGNED", "ANGULAR", "DIAMETER", "RADIUS", "ORDINATE"):
        return raw

    cat = str(case.get("dimension_category") or case.get("dim_type") or "LINEAR").strip().upper()
    if cat in ("DIAMETER", "RADIUS", "ANGULAR"):
        return cat

    g2d = case.get("geometry_2d")
    if isinstance(g2d, dict):
        is_h = bool(g2d.get("is_horizontal"))
        is_v = bool(g2d.get("is_vertical"))
        if is_h and not is_v:
            return "LINEAR-H"
        if is_v and not is_h:
            return "LINEAR-V"

    ps_fb = str(case.get("placement_side") or (g2d.get("placement_side") if isinstance(g2d, dict) else "") or "").strip().upper()
    role_fb = str(case.get("feature_role") or "").strip().lower()
    if cat == "LINEAR" and ps_fb in ("TOP", "BOTTOM") and role_fb in ("wall_thickness", "flange_thickness", "sheet_thickness"):
        return "LINEAR-H"

    return ""


def _project_intent_2d_dir(
    it: dict[str, Any],
    raw_it: dict[str, Any] | None,
    view_name: str,
    aligned_frame: dict[str, Any] | None,
    section_orientation: str = "horizontal",
) -> tuple[float, float] | None:
    """Project a 3D candidate intent's direction onto the aligned 2D (right, up) basis of ``view_name``."""
    src = raw_it if raw_it is not None else it
    d3: tuple[float, float, float] | None = None
    p1 = src.get("p1_3d") or it.get("p1_3d")
    p2 = src.get("p2_3d") or it.get("p2_3d")
    if p1 and p2 and len(p1) == 3 and len(p2) == 3:
        dx = float(p2[0]) - float(p1[0])
        dy = float(p2[1]) - float(p1[1])
        dz = float(p2[2]) - float(p1[2])
        n = math.sqrt(dx * dx + dy * dy + dz * dz)
        if n > 1e-5:
            d3 = (dx / n, dy / n, dz / n)
    if d3 is None:
        d3 = _intent_axis_vec(it, raw_it)
    if d3 is None:
        return None

    frame = aligned_frame if (isinstance(aligned_frame, dict) and aligned_frame.get("ex")) else DEFAULT_CANONICAL_FRAME
    vn = str(view_name or "").strip().lower()
    if vn == "section":
        probe = "right" if str(section_orientation or "").lower() == "vertical" else "top"
        basis = canonical_view_basis_dict(frame, probe)
    elif vn in ("front", "back", "top", "bottom", "left", "right"):
        basis = canonical_view_basis_dict(frame, vn)
    else:
        return None

    right = basis["right"]
    up = basis["up"]
    du = abs(d3[0] * right[0] + d3[1] * right[1] + d3[2] * right[2])
    dv = abs(d3[0] * up[0] + d3[1] * up[1] + d3[2] * up[2])
    return (du, dv)


def _intent_views_in_aligned_frame(
    it: dict[str, Any],
    raw_it: dict[str, Any] | None,
    aligned_frame: dict[str, Any] | None,
) -> list[str]:
    """Compute exact visible orthographic views of an intent in an SO(3)-aligned frame.

    Used whenever the 24-orientation view-cube solver rotates (ex, ey, ez) relative to the
    initial base frame so V5-M4 Gate 4 & view routing evaluate visibility in the TRUE aligned cube.
    """
    src = raw_it if isinstance(raw_it, dict) else it
    fallback = [
        str(v).lower()
        for v in (
            src.get("available_views")
            or it.get("available_views")
            or list((src.get("anchors_by_view") or it.get("anchors_by_view") or {}).keys())
        )
    ]
    if not isinstance(aligned_frame, dict) or not aligned_frame.get("ex"):
        return fallback

    i_dt = str(it.get("dim_type") or "LINEAR").upper()
    i_role = str(it.get("measurement_role") or "").upper()
    out_views: list[str] = []

    if i_dt in ("DIAMETER", "RADIUS", "ANGULAR") or i_role in ("HOLE_PCD", "PCD"):
        h_ax = _intent_axis_vec(it, raw_it)
        if h_ax is None:
            return fallback
        for vn in ("front", "back", "top", "bottom", "left", "right"):
            basis = canonical_view_basis_dict(aligned_frame, vn)
            vn_norm = basis["normal"]
            d_par = abs(h_ax[0] * vn_norm[0] + h_ax[1] * vn_norm[1] + h_ax[2] * vn_norm[2])
            if d_par >= 0.80:
                out_views.append(vn)
        return out_views or fallback

    if i_dt == "LINEAR":
        # Compute 3D measurement direction from anchor points or axis_dir
        d3: tuple[float, float, float] | None = None
        ap = src.get("anchor_points_3d") or it.get("anchor_points_3d")
        if isinstance(ap, (list, tuple)) and len(ap) >= 2:
            p1, p2 = ap[0], ap[1]
            dx = float(p2[0]) - float(p1[0])
            dy = float(p2[1]) - float(p1[1])
            dz = float(p2[2]) - float(p1[2])
            n = math.sqrt(dx * dx + dy * dy + dz * dz)
            if n > 1e-5:
                d3 = (dx / n, dy / n, dz / n)
        if d3 is None:
            d3 = _intent_axis_vec(it, raw_it)
        if d3 is None:
            return fallback
        for vn in ("front", "back", "top", "bottom", "left", "right"):
            basis = canonical_view_basis_dict(aligned_frame, vn)
            vn_norm = basis["normal"]
            d_par = abs(d3[0] * vn_norm[0] + d3[1] * vn_norm[1] + d3[2] * vn_norm[2])
            if d_par <= 0.35:
                out_views.append(vn)
        return out_views or fallback

    return fallback


def _passes_orientation_gate(
    gt_orient: str,
    src_view: str | None,
    it: dict[str, Any],
    raw_it: dict[str, Any] | None,
    aligned_frame: dict[str, Any] | None,
    *,
    section_orientation: str = "horizontal",
    alignment_confidence: float = 0.5,
) -> bool:
    """V5-M4 Gate 1: Strict Horizontal/Vertical orientation lock in target view's aligned 2D basis.

    - LINEAR-V rejects candidates whose projected 2D direction in the target view is horizontal (|du| > 2.5*|dv|).
    - LINEAR-H rejects candidates whose projected 2D direction in the target view is vertical (|dv| > 2.5*|du|).
    - Foreshortened candidates (|du|, |dv| both ~0) are rejected on high-confidence aligned views.
    """
    if gt_orient not in ("LINEAR-H", "LINEAR-V"):
        return True
    if not src_view:
        return True
    i_dt = str(it.get("dim_type") or "LINEAR").upper()
    if i_dt != "LINEAR":
        return True

    proj = _project_intent_2d_dir(
        it, raw_it, src_view, aligned_frame, section_orientation=section_orientation
    )
    if proj is None:
        return True
    du, dv = proj
    mag = math.hypot(du, dv)

    if mag < 0.30:
        # Foreshortened along target view's normal: reject when view alignment is high-confidence
        if alignment_confidence >= 0.78:
            return False
        # When alignment_confidence < 0.78, the 3D canonical frame's front/side/top assignment
        # may be permuted 90° relative to the GT drawing (e.g. FIN front=fin-stack vs side=keyholes,
        # or tilted oblique tubes). Check all supported orthographic views of the candidate: if ANY
        # supported view projects this intent with matching H/V orientation, allow it.
        cand_views: list[str] = []
        raw_supp = (raw_it or it).get("supported_views") or it.get("supported_views") or []
        for sv_c in raw_supp:
            sv_l = str(sv_c or "").strip().lower()
            if sv_l in ("front", "back", "top", "bottom", "left", "right") and sv_l != src_view and sv_l not in cand_views:
                cand_views.append(sv_l)
        pref_v = str((raw_it or it).get("preferred_view") or it.get("preferred_view") or "").strip().lower()
        if pref_v in ("front", "back", "top", "bottom", "left", "right") and pref_v != src_view and pref_v not in cand_views:
            cand_views.insert(0, pref_v)
        if not cand_views:
            return True
        any_valid_proj = False
        for cv in cand_views:
            proj_c = _project_intent_2d_dir(
                it, raw_it, cv, aligned_frame, section_orientation=section_orientation
            )
            if proj_c is None or math.hypot(proj_c[0], proj_c[1]) < 0.30:
                continue
            any_valid_proj = True
            du_c, dv_c = proj_c
            if gt_orient == "LINEAR-V" and du_c <= 2.5 * dv_c:
                return True
            if gt_orient == "LINEAR-H" and dv_c <= 2.5 * du_c:
                return True
        return not any_valid_proj

    if gt_orient == "LINEAR-V" and du > 2.5 * dv:
        return False
    if gt_orient == "LINEAR-H" and dv > 2.5 * du:
        return False
    return True


def _passes_semantic_feature_gate(
    case: dict[str, Any],
    c_dt: str,
    it: dict[str, Any],
    raw_it: dict[str, Any] | None,
    part_fam_cur: str,
    *,
    oblong_slot_face_ids: set[str] | None = None,
    aag: BRepAAG | None = None,
) -> tuple[bool, float]:
    """V5-M4 Gate 2: Strict Semantic Feature-Type Lock.

    Returns ``(allowed, score_adjustment)`` where negative score_adjustment is a priority bonus.
    """
    src = raw_it if raw_it is not None else it
    i_dt = str(it.get("dim_type") or "LINEAR").upper()
    i_role = str(it.get("measurement_role") or "").upper()
    i_fam = str(src.get("feature_family") or it.get("feature_family") or "").upper()
    i_layer = str(src.get("source_layer") or it.get("source_layer") or "").upper()

    c_role_u = str(case.get("feature_role") or "").strip().upper()
    c_pref_u = str(case.get("prefix") or "").strip().upper()
    c_raw_u = str(case.get("raw_text") or "").strip().upper()

    gt_is_chamfer = (
        c_dt == "CHAMFER"
        or "CHAMFER" in c_role_u
        or c_pref_u == "C"
        or bool(re.match(r"^(?:\d+\s*[-xX×]\s*)?C\s*\d", c_raw_u))
    )
    it_is_chamfer = (
        i_dt == "CHAMFER"
        or "CHAMFER" in i_role
        or bool(src.get("is_chamfer") or it.get("is_chamfer"))
    )

    # 1. Strict NO Linear->Chamfer leakage (0.30 +0/-0.05, 0.50, 0.16 must NEVER hit a 3D CHAMFER!)
    if (not gt_is_chamfer) and it_is_chamfer:
        return (False, 0.0)
    if c_dt == "CHAMFER" and not it_is_chamfer:
        return (False, 0.0)

    # 2. Strict Category Lock (NO Ø<->Linear, NO R<->Linear, NO °<->Linear)
    if c_dt != i_dt:
        if not (gt_is_chamfer and c_dt == "LINEAR" and i_dt == "CHAMFER"):
            return (False, 0.0)

    # 2b. V5 Round-2 FIX 7: Never match DIAMETER (e.g. Ø2.00 hole) to an OBLONG_SLOT or its 180° end arcs!
    if c_dt == "DIAMETER" and "OBLONG" not in c_role_u:
        if i_fam == "OBLONG_SLOT" or i_role in ("OBLONG_SLOT_WIDTH", "OBLONG_SLOT_LENGTH"):
            return (False, 0.0)
        it_fids = set(src.get("face_ids") or it.get("face_ids") or [])
        if oblong_slot_face_ids and it_fids and (it_fids & oblong_slot_face_ids):
            return (False, 0.0)

    # 3. Strict NO Hole-Pitch / Datum-Hole-Coord -> Fin-Stack / Periodic Planar Wall fake hits
    gt_is_hole_coord = any(
        tok in c_role_u for tok in ("HOLE_PITCH", "HOLE_COORD", "HOLE_POS", "DATUM_HOLE", "KEYHOLE", "PCD")
    )
    it_is_fin_or_wall = (
        i_role in ("FIN_PITCH", "FIN_THICKNESS", "PLANAR_WALL_THICKNESS", "PLANAR_SPAN_DISTANCE")
        or i_fam == "FIN_STACK"
    )
    if gt_is_hole_coord and it_is_fin_or_wall:
        return (False, 0.0)
    if part_fam_cur == "FIN_STACK" and gt_is_hole_coord:
        allowed_fin_hole_roles = {
            "DATUM_HOLE_COORD",
            "DATUM_AXIS_SPAN",
            "DATUM_EDGE_COORD",
            "DATUM_FEATURE_COORD",
            "HOLE_PATTERN_PITCH",
            "HOLE_PATTERN_PCD",
        }
        if i_role not in allowed_fin_hole_roles:
            return (False, 0.0)

    bonus = 0.0
    # Prefer full-circle (>= 300°) cylindrical holes over partial (< 220°) half-arc faces for DIAMETER
    if c_dt == "DIAMETER" and aag is not None:
        it_fids_d = list(src.get("face_ids") or it.get("face_ids") or [])
        cyl_spans = [
            float(aag.faces[fid].angular_span_deg or 0.0)
            for fid in it_fids_d
            if fid in aag.faces and aag.faces[fid].surface_type == "CYLINDER"
        ]
        if cyl_spans:
            tot_span = sum(cyl_spans)
            if tot_span >= 300.0:
                bonus -= 0.015
            elif tot_span < 220.0:
                bonus += 0.040

    # Prefer true datum/hole-pitch intents for hole-coordinate GT rules
    if gt_is_hole_coord and i_role in (
        "DATUM_HOLE_COORD", "DATUM_AXIS_SPAN", "DATUM_EDGE_COORD", "HOLE_PATTERN_PITCH", "HOLE_PATTERN_PCD"
    ):
        bonus -= 0.010

    # Universal 3D B-Rep Through-Tap vs Blind-Hole discrimination!
    c_raw_u = str(case.get("raw_text") or "").upper()
    if c_dt == "DIAMETER":
        gt_wants_tap = bool(re.search(r"M\d+(?:\.\d+)?\s*[*X×]|通孔|攻牙|螺紋", c_raw_u))
        gt_wants_blind = bool(re.search(r"非通孔|盲孔|下沉|深\s*\d", c_raw_u))
        it_is_blind = bool(src.get("is_blind") or it.get("is_blind"))
        it_is_through = bool(src.get("is_through", True)) and not it_is_blind
        it_tap_hint = str(src.get("metric_tap_hint") or it.get("metric_tap_hint") or "").upper()
        if gt_wants_tap:
            if it_is_blind:
                return (False, 0.0)
            if it_tap_hint and it_tap_hint.split("*")[0] in c_raw_u:
                bonus -= 0.025
            elif it_is_through:
                bonus -= 0.008
        elif gt_wants_blind:
            if it_is_blind:
                bonus -= 0.025
            elif it_is_through:
                bonus += 0.035

    # Prefer explicit CHAMFER intent for C-chamfer GT rules
    if gt_is_chamfer and it_is_chamfer:
        bonus -= 0.012

    # Prefer DATUM_Z_STEP for step/wall thickness on thin side views
    if i_role == "DATUM_Z_STEP" and c_role_u in ("STEP_HEIGHT", "WALL_THICKNESS", "PLATE_THICKNESS", "HOLE_DEPTH"):
        bonus -= 0.008

    # Prefer sub-body OBB/pad & cutout/centerline spans when matching linear dimensions
    if i_role in (
        "INTERNAL_CUTOUT_WINDOW", "EDGE_U_SLOT_WIDTH", "SLOT_WALL_DATUM_COORD",
        "SUBBODY_OBB_SPAN", "SUBBODY_PAD_SPAN", "DATUM_SUBBODY_OFFSET",
        "TUBE_CENTERLINE_SPAN", "TUBE_DEAD_END_TAPER",
    ):
        bonus -= 0.006

    # 4. Pattern count matching bonus/penalty (e.g. 3-Ø5.50, 3-Ø2.50, 3-Ø3.70, 3-Ø2.80, 4-Ø8.20)
    c_pat = int(case.get("pattern_count") or 1)
    i_pat = int(src.get("pattern_count") or it.get("pattern_count") or 1)
    if c_pat >= 2 and c_dt != "ANGULAR":
        if i_pat == c_pat:
            bonus -= 0.015
        elif i_pat == 1:
            bonus += 0.025
        else:
            bonus += 0.010 + 0.003 * abs(i_pat - c_pat)

    # 5. Tube spine priority for HEATPIPE_TUBE parts
    if part_fam_cur == "HEATPIPE_TUBE":
        if i_layer == "LAYER_2B_TUBE_SPINE" or i_role.startswith("TUBE_"):
            bonus -= 0.015

    return (True, bonus)


def _tolerance_aware_nominal_cap(
    case: dict[str, Any],
    c_dt: str,
    c_nom: float,
    i_nom: float,
    *,
    is_high_sim_or_twin: bool,
    intent_role: str = "",
) -> float | None:
    """V5-M4 Gate 3 + Round-2 FIX 5: Tolerance-aware max allowable |cand_nom - gt_nom| cap.

    Applies to high-similarity same-part drawings AND any explicit-tolerance GT case:
      - ANGULAR: <= 1.2 deg
      - Explicit tolerance with tol_band <= 0.25 mm:
          * >= 5.0 mm: min(0.12, max(0.05, 0.75 * tol_band))
          * < 5.0 mm:  min(0.08, max(0.04, 0.75 * tol_band))
      - Wide tolerance (tol_band > 0.25 mm) or general tol on high-sim twin:
          * < 5.0 mm:  <= 0.08 mm
          * >= 5.0 mm: max(0.12, min(0.35, 1.5 * tol_band))
    Returns None when unconstrained (low-similarity general-tolerance sibling transfer).
    """
    is_ref = _is_case_reference(case)
    has_tol = (
        (not is_ref)
        and bool(case.get("is_explicit_tol"))
        and str(case.get("tol_mode") or "NONE").upper() != "NONE"
    )
    if not (is_high_sim_or_twin or has_tol):
        return None

    if c_dt == "ANGULAR":
        return 1.2

    tol_band = 0.20
    if has_tol:
        u = case.get("upper_dev")
        l = case.get("lower_dev")
        if u is not None and l is not None:
            tol_band = abs(float(u) - float(l))
        elif u is not None:
            tol_band = abs(float(u))
        elif l is not None:
            tol_band = abs(float(l))
        if tol_band <= 1e-6:
            tol_band = 0.20

    ref_nom = min(c_nom, i_nom)
    _ir_u = str(intent_role or "").upper()
    _is_datum_coord_role = _ir_u in ("DATUM_HOLE_COORD", "DATUM_AXIS_SPAN", "DATUM_EDGE_COORD")
    if has_tol and tol_band <= 0.25:
        if _is_datum_coord_role and is_high_sim_or_twin:
            # Verified 3D hole-to-hole / hole-to-edge datum coords across minor STEP-vs-DXF revisions
            # may shift up to 1.0 * tol_band (<= 0.22mm on ±0.10mm dims, e.g. 23.78 vs 23.60 or 4.54 vs 4.65)
            return min(0.22, max(0.12, 1.0 * tol_band))
        if ref_nom < 5.0:
            return min(0.08, max(0.04, 0.75 * tol_band))
        return min(0.12, max(0.05, 0.75 * tol_band))

    # Round-3 FIX 6D: Tighten small/medium linear steps (<= 10mm) without explicit GT tol on high-sim twins
    # (kills 04_1FP3D 5.40 vs 5.50, 3.15 vs 3.20, 2.725 vs 2.65, and 06_HP 7.84 vs 8.00!)
    if is_high_sim_or_twin and (not has_tol) and (not is_ref) and c_dt == "LINEAR" and ref_nom <= 10.0:
        return min(0.04, max(0.02, 0.015 * ref_nom))

    if ref_nom < 5.0:
        if c_dt == "RADIUS" and (not has_tol) and ref_nom < 2.0:
            return 0.15
        return 0.08
    return max(0.12, min(0.35, 1.5 * tol_band))


def _fetch_all_drawing_notes(
    hstore: Any,
    drawing_file: str,
    d_meta: dict[str, Any] | None = None,
) -> list[str]:
    """Fetch ALL numbered engineering notes for ``drawing_file`` from drawing_notes_items (NO cap at 6!)."""
    notes: list[str] = []
    if hstore is not None and drawing_file and hasattr(hstore, "_connect"):
        conn = None
        try:
            conn = hstore._connect()
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='drawing_notes_items' LIMIT 1"
            ).fetchone()
            if has_tbl is not None:
                rows = conn.execute(
                    """
                    SELECT item_index, item_label, clean_text, raw_text
                    FROM drawing_notes_items
                    WHERE drawing_file = ? COLLATE NOCASE
                    ORDER BY item_index ASC, note_item_id ASC
                    """,
                    (drawing_file,),
                ).fetchall()
                for r in rows:
                    lbl = str(r["item_label"] or "").strip() if hasattr(r, "keys") else str(r[1] or "").strip()
                    txt = str(r["clean_text"] or r["raw_text"] or "").strip() if hasattr(r, "keys") else str(r[2] or r[3] or "").strip()
                    if not txt:
                        continue
                    if lbl and not txt.startswith(lbl):
                        line = f"{lbl} {txt}"
                    else:
                        line = txt
                    if line not in notes:
                        notes.append(line)
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    if not notes and isinstance(d_meta, dict):
        excerpt = str(d_meta.get("notes_excerpt") or "").strip()
        if excerpt:
            for ln in excerpt.splitlines():
                s = ln.strip()
                if s and s not in notes:
                    notes.append(s)
    return notes


_LOW_SIM_DISCLAIMER_NOTE = (
    "1. 本件為新型幾何（無高相似歷史圖面），材料、表面處理與檢驗規範須由工程師確認 (UNCONFIRMED)。"
)

_AUXILIARY_CALLOUT_TOKENS: tuple[str, ...] = (
    "輔助視圖",
    "辅助视图",
    "此區域外徑管控",
    "此區域外径管控",
    "此区域外径管控",
    "外徑管控",
    "外径管控",
    "扣点位置",
    "扣點位置",
    "測試DIE",
    "测试DIE",
)

_UNMODELED_VIEW_TOKENS: tuple[str, ...] = (
    "aux",
    "detail",
    "輔助",
    "辅助",
    "詳圖",
    "详图",
    "局部",
    "放大",
)

_SHORT_VIEW_CALLOUT_ECHO_TOKENS: tuple[str, ...] = (
    "拔出強度測試方向",
    "拔出强度测试方向",
    "單面黑色烤漆",
    "单面黑色烤漆",
    "輔助視圖",
    "辅助视图",
)


def _is_unmodeled_gt_view(raw_view: Any, raw_text: str = "") -> bool:
    """Round-3 FIX 3: True when a GT rule/callout belongs to an unrendered auxiliary or boxed detail view."""
    v = str(raw_view or "").strip().lower()
    if v and any(tok in v for tok in _UNMODELED_VIEW_TOKENS):
        return True
    txt = str(raw_text or "").strip()
    if txt and any(tok in txt for tok in ("測試DIE", "测试DIE")):
        return True
    return False


def _is_case_reference(case: dict[str, Any]) -> bool:
    """Round-3 FIX 6A: True when GT case is marked is_reference OR raw_text is parenthesized e.g. (135.75)."""
    if bool(case.get("is_reference")):
        return True
    raw_t = str(case.get("raw_text") or "").strip()
    if raw_t and re.match(r"^\s*[\(（][^()（）]+[\)）]\s*$", raw_t):
        return True
    return False


def _norm_stem_code(name: str) -> str:
    """Normalize a STEP or DXF filename stem to its canonical part code (strips _ASM, _3_1_1, -R01/-A02)."""
    s_code = Path(name).stem.upper()
    s_code = re.sub(r"[-_](?:ASM|PRT|PART)$", "", s_code)
    s_code = re.sub(r"(?:_\d+)+$", "", s_code)
    s_code = re.sub(r"[-_][RA]\d{1,3}$", "", s_code)
    s_code = re.sub(r"(?:_\d+)+$", "", s_code)
    segs = [seg for seg in re.split(r"[-_]+", s_code) if seg]
    if len(segs) >= 2 and any(ch.isdigit() for ch in segs[-1]) and len(segs[-1]) >= 6:
        s_code = segs[-1]
    return re.sub(r"[^A-Z0-9]", "", s_code)


def _case_dim_kind_family(c_dt: str, gt_orient: str = "") -> str:
    """Classify a dimension into canonical dedup kind family (DIAM|RAD|ANG|CHAM|LIN_H|LIN_V|LIN)."""
    dt_u = str(c_dt or "LINEAR").upper()
    if dt_u == "DIAMETER":
        return "DIAM"
    if dt_u == "RADIUS":
        return "RAD"
    if dt_u == "ANGULAR":
        return "ANG"
    if dt_u == "CHAMFER":
        return "CHAM"
    ori_u = str(gt_orient or "").upper()
    if ori_u == "LINEAR-H":
        return "LIN_H"
    if ori_u == "LINEAR-V":
        return "LIN_V"
    return "LIN"


def _parse_spec_tables(
    meta: dict[str, Any] | None,
    vt: dict[str, Any] | None = None,
    fallback_meta: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Safely extract and JSON-decode spec_tables from drawing metadata or view_topology."""
    raw: Any = None
    for src in (meta, fallback_meta, vt):
        if not isinstance(src, dict):
            continue
        for key in ("spec_tables", "spec_tables_json"):
            val = src.get(key)
            if val:
                raw = val
                break
        if raw:
            break
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except Exception:
            raw = []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _filter_process_callouts(
    raw_callouts: Any,
    *,
    has_auxiliary_view: bool = False,
) -> list[dict[str, Any]]:
    """Normalize process_callouts and drop callouts belonging to unrendered auxiliary or boxed detail views."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw_callouts, list):
        return out
    for c_obj in raw_callouts:
        if isinstance(c_obj, dict):
            txt = str(c_obj.get("text") or "").strip()
            if not txt:
                continue
            raw_vt_s = str(c_obj.get("view_type") or "").strip().lower()
            is_unmod_vt = _is_unmodeled_gt_view(raw_vt_s, txt)
            is_unmod_txt = any(tok in txt for tok in _AUXILIARY_CALLOUT_TOKENS)
            if (not has_auxiliary_view) and (is_unmod_vt or is_unmod_txt):
                continue
            out.append({
                "text": txt,
                "view_type": _normalize_canonical_view(raw_vt_s) or "front",
                "x": c_obj.get("x"),
                "y": c_obj.get("y"),
                "leader_tip": c_obj.get("leader_tip"),
                "arrow_dir_2d": c_obj.get("arrow_dir_2d"),
                "rel_pos": c_obj.get("rel_pos"),
                "rel_tip": c_obj.get("rel_tip"),
                "rel_tips": c_obj.get("rel_tips"),
                "layer": str(c_obj.get("layer") or "DIM"),
            })
        elif isinstance(c_obj, str) and c_obj.strip():
            txt = c_obj.strip()
            if (not has_auxiliary_view) and any(tok in txt for tok in _AUXILIARY_CALLOUT_TOKENS):
                continue
            out.append({
                "text": txt,
                "view_type": "front",
                "x": None,
                "y": None,
                "leader_tip": None,
                "rel_pos": None,
                "rel_tip": None,
                "layer": "DIM",
            })
    return out


def _enrich_directional_callout_arrows(
    proc_callouts: list[dict[str, Any]],
    ref_dxf_path: Any,
) -> list[dict[str, Any]]:
    """Lazily populate exact DXF LEADER arrow_dir_2d for directional callouts when absent in DB metadata."""
    if not proc_callouts or not ref_dxf_path:
        return proc_callouts
    need = [
        c for c in proc_callouts
        if isinstance(c, dict)
        and not c.get("arrow_dir_2d")
        and any(tok in str(c.get("text") or "").upper() for tok in ("方向", "BURR", "GRAVITY", "AIRFLOW"))
    ]
    if not need:
        return proc_callouts
    from drawing_v3_aag.engine.ref_dxf_resolver import resolve_reference_dxf_path
    dxf_p = resolve_reference_dxf_path(ref_dxf_path)
    if dxf_p is None:
        return proc_callouts
    try:
        import ezdxf
        doc = ezdxf.readfile(str(dxf_p))
        msp = doc.modelspace()
        dir_leaders: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for e in msp:
            et = e.dxftype()
            if et == "LEADER":
                verts = [(float(v[0]), float(v[1])) for v in e.vertices]
                if len(verts) >= 2:
                    dir_leaders.append((verts[0], verts[-1]))
            elif et == "MULTILEADER":
                ctx_data = getattr(e, "context", None)
                if ctx_data is not None and hasattr(ctx_data, "leaders"):
                    for ldr in ctx_data.leaders:
                        for ln in getattr(ldr, "lines", []) or []:
                            vts = getattr(ln, "vertices", []) or []
                            if len(vts) >= 2:
                                dir_leaders.append(((float(vts[0][0]), float(vts[0][1])), (float(vts[-1][0]), float(vts[-1][1]))))
        if not dir_leaders:
            return proc_callouts
        cos10 = math.cos(math.radians(10.0))
        for c in need:
            cx_c = c.get("x")
            cy_c = c.get("y")
            if cx_c is None or cy_c is None:
                continue
            tx, ty = float(cx_c), float(cy_c)
            best_dir: list[float] | None = None
            best_d = 48.0
            for tip, tail in dir_leaders:
                mx, my = 0.5 * (tip[0] + tail[0]), 0.5 * (tip[1] + tail[1])
                d = min(
                    math.hypot(tip[0] - tx, tip[1] - ty),
                    math.hypot(tail[0] - tx, tail[1] - ty),
                    math.hypot(mx - tx, my - ty),
                )
                if d <= best_d:
                    dx, dy = tip[0] - tail[0], tip[1] - tail[1]
                    n = math.hypot(dx, dy)
                    if n > 1e-4:
                        ux, uy = dx / n, dy / n
                        if abs(ux) >= cos10:
                            best_dir = [1.0 if ux > 0.0 else -1.0, 0.0]
                        elif abs(uy) >= cos10:
                            best_dir = [0.0, 1.0 if uy > 0.0 else -1.0]
                        else:
                            best_dir = [round(ux, 4), round(uy, 4)]
                        best_d = d
            if best_dir is not None:
                c["arrow_dir_2d"] = best_dir
    except Exception:
        pass
    return proc_callouts


def _filter_callout_echoes_from_notes(
    notes: Sequence[str],
    proc_callouts: Sequence[dict[str, Any]],
) -> list[str]:
    """Remove short view-callout echoes (e.g. '1 拔出強度測試方向', '1 單面黑色烤漆(無鹵)') from all_notes
    when they duplicate an existing process_callout or short view-label."""
    def _norm_txt(s: str) -> str:
        s_clean = re.sub(r"^\s*\d+\s*[\.、\)）:]?\s*", "", str(s or "").strip())
        s_clean = re.sub(r"^\s*\d+\s*[\.、\)）:]?\s*", "", s_clean)
        return re.sub(r"[\s\(\)（）\[\]【】\.,。，:;：；]+", "", s_clean).lower()

    callout_norms = [
        _norm_txt(str(c.get("text") or ""))
        for c in proc_callouts
        if isinstance(c, dict) and str(c.get("text") or "").strip()
    ]
    callout_norms = [cn for cn in callout_norms if len(cn) >= 4]
    echo_norms = [_norm_txt(tok) for tok in _SHORT_VIEW_CALLOUT_ECHO_TOKENS]

    cleaned: list[str] = []
    for ln in notes:
        raw_s = str(ln or "").strip()
        if not raw_s:
            continue
        body_s = re.sub(r"^\s*\d+\s*[\.、\)）:]?\s*", "", raw_s)
        body_s = re.sub(r"^\s*\d+\s*[\.、\)）:]?\s*", "", body_s).strip()
        norm_b = _norm_txt(raw_s)
        if len(body_s) <= 32 and norm_b:
            if any(norm_b == cn or (len(norm_b) >= 4 and (norm_b in cn or cn in norm_b)) for cn in callout_norms):
                continue
            if any(en and en in norm_b for en in echo_norms):
                continue
        cleaned.append(raw_s)
    # Clean raw engineering draft placeholders (e.g. '?g', 'TBD RPM', empty 'Rc≤ Rv≤')
    _re_draft_weight = re.compile(r"(?:實際重量|重量)\s*[:：]?\s*\?\s*g", re.IGNORECASE)
    _re_draft_tbd = re.compile(r"\bTBD\s*(?:RPM|W|g|mm|°C|℃)?\b", re.IGNORECASE)
    _re_empty_res = re.compile(r"(?:Rc|Rv)\s*[≤<=]+\s*(?=(?:Rv|Rc|\(|（|\s|$))")
    sanitized_out: list[str] = []
    for ln in cleaned:
        s_l = _re_draft_weight.sub("實際重量: [待工程師確認]", ln)
        s_l = _re_draft_tbd.sub("[待確認]", s_l)
        if _re_empty_res.search(s_l) and not re.search(r"(?:Rc|Rv)\s*[≤<=]+\s*\d", s_l):
            s_l = re.sub(r"參考[^\s(（]*阻值\s*[:：]?\s*(?:(?:Rc|Rv)\s*[≤<=]+\s*)+", "參考阻值: [待工程師確認] ", s_l)
        sanitized_out.append(s_l)
    return sanitized_out


_REF_DXF_DIM_ANCHOR_CACHE: dict[tuple[str, int], dict[str, tuple[str, float, float]]] = {}


_REF_DXF_VISUAL_ENRICH_CACHE: dict[tuple[str, int], dict[str, Any]] = {}


def _clean_dxf_mtext_simple(raw_s: str) -> str:
    """Strip common AutoCAD MTEXT formatting codes into clean single-line text."""
    s = str(raw_s or "")
    s = s.replace("\\P", " ").replace("\\~", " ")
    s = re.sub(r"\\[A-Za-z][^;]*;", "", s)
    s = re.sub(r"[{}]", "", s)
    s = s.replace("%%c", "Ø").replace("%%C", "Ø").replace("%%d", "°").replace("%%D", "°")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _extract_ref_dxf_visual_enrichment(
    ref_dxf_path: Any,
    view_topology: dict[str, Any] | None,
) -> dict[str, Any]:
    """Single-pass LRU-cached extraction of universal 2D geometric annotations from a matched reference DXF:
      - ``dim_anchors``: ``handle -> {view_type, u_mid, v_mid, u1, v1, u2, v2, dp_u, dp_v, tm_u, tm_v, companion_tag}``
      - ``extra_callouts``: view-anchored leader callouts across all layers (incl. multi-branch fans & dual instances)
      - ``overlay_circles``: annotation-layer dashed/hidden reference circles (e.g. impeller clearance envelopes)
    """
    empty_res: dict[str, Any] = {"dim_anchors": {}, "extra_callouts": [], "overlay_circles": [], "datum_symbols": []}
    if not ref_dxf_path or not isinstance(view_topology, dict):
        return empty_res
    views_raw = view_topology.get("views") or []
    view_boxes: list[tuple[str, float, float, float, float]] = []
    for vw in views_raw:
        if not isinstance(vw, dict) or vw.get("is_detail") or vw.get("is_iso"):
            continue
        vt = _normalize_canonical_view(vw.get("view_type"))
        bb = vw.get("bbox")
        if not vt or not isinstance(bb, (list, tuple)) or len(bb) < 4:
            continue
        x0, y0, x1, y1 = float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
        if (x1 - x0) >= 0.4 and (y1 - y0) >= 0.4:
            view_boxes.append((vt, x0, y0, x1, y1))
    if not view_boxes:
        return empty_res

    from drawing_v3_aag.engine.ref_dxf_resolver import resolve_reference_dxf_path
    dxf_p = resolve_reference_dxf_path(ref_dxf_path)
    if dxf_p is None:
        return empty_res
    try:
        mtime_ns = dxf_p.stat().st_mtime_ns
    except OSError:
        return empty_res
    ckey = (str(dxf_p.resolve()), mtime_ns)
    if ckey in _REF_DXF_VISUAL_ENRICH_CACHE:
        return _REF_DXF_VISUAL_ENRICH_CACHE[ckey]

    dim_anchors: dict[str, dict[str, Any]] = {}
    extra_callouts: list[dict[str, Any]] = []
    overlay_circles: list[dict[str, Any]] = []
    datum_symbols: list[dict[str, Any]] = []

    def _nearest_vbox(px: float, py: float, max_pad_mult: float = 0.45) -> tuple[tuple[str, float, float, float, float] | None, float]:
        best_vb = None
        best_d = 1e9
        for vb in view_boxes:
            _, x0, y0, x1, y1 = vb
            dx = max(0.0, x0 - px, px - x1)
            dy = max(0.0, y0 - py, py - y1)
            d = math.hypot(dx, dy)
            if d < best_d:
                best_d = d
                best_vb = vb
        if best_vb is None:
            return None, best_d
        lim = max(25.0, max_pad_mult * max(best_vb[3] - best_vb[1], best_vb[4] - best_vb[2]))
        return (best_vb if best_d <= lim else None), best_d

    try:
        import ezdxf
        doc = ezdxf.readfile(str(dxf_p))
        msp = doc.modelspace()

        layer_lt: dict[str, str] = {}
        try:
            for lyr in doc.layers:
                layer_lt[str(lyr.dxf.name).upper()] = str(getattr(lyr.dxf, "linetype", "") or "").upper()
        except Exception:
            pass

        # Pass 0: Trim annotation/datum-symbol overhang (e.g. ___SHELL yellow Datum [X] triangles)
        # out of view_boxes so normalized (u, v) coordinates strictly span the real part geometry!
        _re_non_geom_lyr = re.compile(
            r"(?:DIM|NOTE|TEXT|CENTER|CEN\b|PHANTOM|HATCH|BORDER|TITLE|FRAME|___SHELL|SECTION|DATUM|SYMBOL|DEFPOINTS|CUT)",
            re.IGNORECASE,
        )
        _gb_accum: list[list[float]] = [[1e9, 1e9, -1e9, -1e9, 0] for _ in view_boxes]
        for ent_g in msp:
            et_g = ent_g.dxftype()
            if et_g not in ("LINE", "ARC", "CIRCLE", "LWPOLYLINE"):
                continue
            lyr_g = str(getattr(ent_g.dxf, "layer", "") or "").upper()
            if _re_non_geom_lyr.search(lyr_g):
                continue
            pts_g: list[tuple[float, float]] = []
            try:
                if et_g == "LINE":
                    pts_g = [(float(ent_g.dxf.start.x), float(ent_g.dxf.start.y)), (float(ent_g.dxf.end.x), float(ent_g.dxf.end.y))]
                elif et_g == "CIRCLE":
                    cx_g, cy_g, r_g = float(ent_g.dxf.center.x), float(ent_g.dxf.center.y), float(ent_g.dxf.radius)
                    pts_g = [(cx_g - r_g, cy_g - r_g), (cx_g + r_g, cy_g + r_g)]
                elif et_g == "ARC":
                    cx_g, cy_g, r_g = float(ent_g.dxf.center.x), float(ent_g.dxf.center.y), float(ent_g.dxf.radius)
                    a1_g, a2_g = math.radians(float(ent_g.dxf.start_angle)), math.radians(float(ent_g.dxf.end_angle))
                    pts_g = [(cx_g + r_g * math.cos(a1_g), cy_g + r_g * math.sin(a1_g)), (cx_g + r_g * math.cos(a2_g), cy_g + r_g * math.sin(a2_g))]
                elif et_g == "LWPOLYLINE":
                    pts_g = [(float(p[0]), float(p[1])) for p in ent_g.get_points("xy")]
            except Exception:
                continue
            if not pts_g:
                continue
            gx_min = min(p[0] for p in pts_g)
            gx_max = max(p[0] for p in pts_g)
            gy_min = min(p[1] for p in pts_g)
            gy_max = max(p[1] for p in pts_g)
            for idx_vb, (_, vx0, vy0, vx1, vy1) in enumerate(view_boxes):
                if gx_min >= vx0 - 0.5 and gx_max <= vx1 + 0.5 and gy_min >= vy0 - 0.5 and gy_max <= vy1 + 0.5:
                    acc = _gb_accum[idx_vb]
                    if gx_min < acc[0]: acc[0] = gx_min
                    if gy_min < acc[1]: acc[1] = gy_min
                    if gx_max > acc[2]: acc[2] = gx_max
                    if gy_max > acc[3]: acc[3] = gy_max
                    acc[4] += 1
                    break
        for idx_vb, (vt_vb, vx0, vy0, vx1, vy1) in enumerate(view_boxes):
            ax0, ay0, ax1, ay1, acnt = _gb_accum[idx_vb]
            if acnt >= 4 and (ax1 - ax0) >= 0.8 and (ay1 - ay0) >= 0.8:
                # Only refine if tight geometry bbox is genuinely inside raw bbox (trims datum/callout tails)
                if (ax1 - ax0) <= (vx1 - vx0) + 1.0 and (ay1 - ay0) <= (vy1 - vy0) + 1.0:
                    view_boxes[idx_vb] = (vt_vb, ax0, ay0, ax1, ay1)

        leaders: list[tuple[tuple[float, float], tuple[float, float], str]] = []
        short_texts: list[tuple[float, float, str, str]] = []
        dim_tm_list: list[tuple[str, float, float]] = []
        single_letters: list[tuple[float, float, str, str]] = []
        small_boxes: list[tuple[float, float, float, float, str, int]] = []
        small_tris: list[tuple[float, float, float, float, str, int]] = []

        for ent in msp:
            et = ent.dxftype()
            lyr_u = str(getattr(ent.dxf, "layer", "") or "").upper()
            if et == "DIMENSION":
                h = str(getattr(ent.dxf, "handle", "") or "").upper()
                if not h:
                    continue
                dt_code = int(getattr(ent.dxf, "dimtype", 0) or 0) & 7
                pts_a: list[tuple[float, float]] = []
                if dt_code in (0, 1):
                    for k_dp in ("defpoint2", "defpoint3"):
                        dp = getattr(ent.dxf, k_dp, None)
                        if dp is not None:
                            pts_a.append((float(dp.x), float(dp.y)))
                elif dt_code in (3, 4):
                    for k_dp in ("defpoint", "defpoint4"):
                        dp = getattr(ent.dxf, k_dp, None)
                        if dp is not None:
                            pts_a.append((float(dp.x), float(dp.y)))
                if not pts_a:
                    continue
                mx = sum(p[0] for p in pts_a) / len(pts_a)
                my = sum(p[1] for p in pts_a) / len(pts_a)
                vb, _ = _nearest_vbox(mx, my, max_pad_mult=0.45)
                if vb is None:
                    continue
                vt_b, x0, y0, x1, y1 = vb
                bw, bh = max(x1 - x0, 1e-3), max(y1 - y0, 1e-3)
                u_n = max(-0.25, min(1.25, (mx - x0) / bw))
                v_n = max(-0.25, min(1.25, (my - y0) / bh))
                u1_n = max(-0.25, min(1.25, (pts_a[0][0] - x0) / bw))
                v1_n = max(-0.25, min(1.25, (pts_a[0][1] - y0) / bh))
                u2_n = max(-0.25, min(1.25, (pts_a[-1][0] - x0) / bw))
                v2_n = max(-0.25, min(1.25, (pts_a[-1][1] - y0) / bh))
                dp_main = getattr(ent.dxf, "defpoint", None)
                dp_u = round((float(dp_main.x) - x0) / bw, 4) if dp_main is not None else round(u_n, 4)
                dp_v = round((float(dp_main.y) - y0) / bh, 4) if dp_main is not None else round(v_n, 4)
                tm_pt = getattr(ent.dxf, "text_midpoint", None)
                tm_u = round((float(tm_pt.x) - x0) / bw, 4) if tm_pt is not None else dp_u
                tm_v = round((float(tm_pt.y) - y0) / bh, 4) if tm_pt is not None else dp_v
                if tm_pt is not None:
                    dim_tm_list.append((h, float(tm_pt.x), float(tm_pt.y)))
                dim_anchors[h] = {
                    "view_type": vt_b,
                    "u_mid": round(u_n, 4),
                    "v_mid": round(v_n, 4),
                    "u1": round(u1_n, 4),
                    "v1": round(v1_n, 4),
                    "u2": round(u2_n, 4),
                    "v2": round(v2_n, 4),
                    "dp_u": dp_u,
                    "dp_v": dp_v,
                    "tm_u": tm_u,
                    "tm_v": tm_v,
                    "companion_tag": None,
                }
            elif et == "LEADER":
                verts = [(float(v[0]), float(v[1])) for v in ent.vertices]
                if len(verts) >= 2:
                    leaders.append((verts[0], verts[-1], lyr_u))
            elif et == "MULTILEADER":
                ctx_data = getattr(ent, "context", None)
                if ctx_data is not None and hasattr(ctx_data, "leaders"):
                    for ldr in ctx_data.leaders:
                        for ln in getattr(ldr, "lines", []) or []:
                            vts = getattr(ln, "vertices", []) or []
                            if len(vts) >= 2:
                                leaders.append(((float(vts[0][0]), float(vts[0][1])), (float(vts[-1][0]), float(vts[-1][1])), lyr_u))
            elif et in ("TEXT", "MTEXT"):
                raw_t = ent.dxf.text if et == "TEXT" else ent.text
                cln = _clean_dxf_mtext_simple(raw_t)
                if hasattr(ent.dxf, "insert"):
                    ins = ent.dxf.insert
                    if 2 <= len(cln) <= 56:
                        short_texts.append((float(ins.x), float(ins.y), cln, lyr_u))
                    elif len(cln) == 1 and "A" <= cln <= "Z" and cln not in ("I", "O", "Q"):
                        single_letters.append((float(ins.x), float(ins.y), cln, lyr_u))
            elif et in ("LWPOLYLINE", "SOLID"):
                try:
                    col_e = int(getattr(ent.dxf, "color", 256) or 256)
                    if et == "LWPOLYLINE":
                        pts_p = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
                    else:
                        pts_p = [
                            (float(ent.dxf.vtx0.x), float(ent.dxf.vtx0.y)),
                            (float(ent.dxf.vtx1.x), float(ent.dxf.vtx1.y)),
                            (float(ent.dxf.vtx2.x), float(ent.dxf.vtx2.y)),
                            (float(ent.dxf.vtx3.x), float(ent.dxf.vtx3.y)),
                        ]
                    if 3 <= len(pts_p) <= 6:
                        px0, px1 = min(p[0] for p in pts_p), max(p[0] for p in pts_p)
                        py0, py1 = min(p[1] for p in pts_p), max(p[1] for p in pts_p)
                        pw_p, ph_p = px1 - px0, py1 - py0
                        if 1.4 <= pw_p <= 9.5 and 1.4 <= ph_p <= 9.5:
                            if 0.65 <= (pw_p / max(ph_p, 1e-6)) <= 1.55 and len(pts_p) >= 4:
                                small_boxes.append((px0, py0, px1, py1, lyr_u, col_e))
                            if col_e == 2 or "SHELL" in lyr_u or "DATUM" in lyr_u or et == "SOLID":
                                small_tris.append((px0, py0, px1, py1, lyr_u, col_e))
                except Exception:
                    pass
            elif et == "CIRCLE":
                if lyr_u in ("DIM", "CENTER", "PHANTOM", "HIDDEN", "NOTES", "DIM_REF"):
                    ent_lt = str(getattr(ent.dxf, "linetype", "") or "").upper()
                    eff_lt = layer_lt.get(lyr_u, "") if (not ent_lt or ent_lt == "BYLAYER") else ent_lt
                    if any(tok in eff_lt for tok in ("HIDDEN", "DASH", "PHANTOM", "CENTER")):
                        r_c = float(ent.dxf.radius)
                        cx_c, cy_c = float(ent.dxf.center.x), float(ent.dxf.center.y)
                        if r_c >= 4.0:
                            vb_c, d_c = _nearest_vbox(cx_c, cy_c, max_pad_mult=0.10)
                            if vb_c is not None and d_c <= 2.5:
                                vt_c, x0, y0, x1, y1 = vb_c
                                overlay_circles.append({
                                    "view_type": vt_c,
                                    "u_c": round((cx_c - x0) / max(x1 - x0, 1e-3), 4),
                                    "v_c": round((cy_c - y0) / max(y1 - y0, 1e-3), 4),
                                    "r_mm": round(r_c, 3),
                                    "layer": lyr_u,
                                })

        _re_bare_num = re.compile(r"^[\(\)（）\+\-±°∅ØRCM\d\.\s,/:;xX×\*]+$")
        _re_skip_txt = re.compile(
            r"^(?:NOTES?\s*:|\d+\s*[\.、]|REV\b|SCALE\b|TITLE\b|DATE\b|MODEL\b|PART\s*NO|FORCECON|SECTION\b|DETAIL\b|.*VIEW$|SHEET\b|THIRD\b|UNIT)",
            re.IGNORECASE,
        )
        for tx, ty, cln, lyr_u in short_texts:
            if _re_bare_num.match(cln) or _re_skip_txt.match(cln):
                continue
            near_ldrs = [
                (tip, tail, l_lyr)
                for tip, tail, l_lyr in leaders
                if math.hypot(tail[0] - tx, tail[1] - ty) <= 36.0
                or math.hypot(tip[0] - tx, tip[1] - ty) <= 14.0
            ]
            if not near_ldrs and len(cln) <= 18 and (
                (cln.startswith("(") and cln.endswith(")")) or (cln.startswith("（") and cln.endswith("）"))
            ):
                if dim_tm_list and lyr_u in ("DIM", "NOTES", "0", "DIMENSIONS"):
                    best_h, best_d_tm = None, 16.5
                    for h_dm, dmx, dmy in dim_tm_list:
                        d_tm = math.hypot(dmx - tx, dmy - ty)
                        if d_tm < best_d_tm:
                            best_d_tm = d_tm
                            best_h = h_dm
                    if best_h is not None and best_h in dim_anchors and not dim_anchors[best_h].get("companion_tag"):
                        dim_anchors[best_h]["companion_tag"] = cln
                continue

            if near_ldrs:
                tail_ldrs = [
                    (tip, tail, l_lyr)
                    for tip, tail, l_lyr in near_ldrs
                    if math.hypot(tail[0] - tx, tail[1] - ty) <= 36.0
                ]
                if not tail_ldrs:
                    continue
                # Nearest-owner assignment: only claim leaders whose tail isn't much closer to another callout text!
                owned_tail_ldrs = []
                for tip, tail, l_lyr in tail_ldrs:
                    d_self = math.hypot(tail[0] - tx, tail[1] - ty)
                    min_other = min(
                        (
                            math.hypot(tail[0] - otx, tail[1] - oty)
                            for otx, oty, ocln, _ in short_texts
                            if not (abs(otx - tx) < 1e-3 and abs(oty - ty) < 1e-3)
                            and not _re_bare_num.match(ocln)
                            and not _re_skip_txt.match(ocln)
                        ),
                        default=1e9,
                    )
                    if d_self <= min_other + 1.5:
                        owned_tail_ldrs.append((tip, tail, l_lyr))
                if not owned_tail_ldrs:
                    continue
                anchor_tail = min(owned_tail_ldrs, key=lambda item: math.hypot(item[1][0] - tx, item[1][1] - ty))[1]
                # Only merge leaders into a multi-branch fan when they literally share a common tail point (<= 2.5 mm)!
                fan_ldrs = [
                    (tip, tail, l_lyr)
                    for tip, tail, l_lyr in owned_tail_ldrs
                    if math.hypot(tail[0] - anchor_tail[0], tail[1] - anchor_tail[1]) <= 2.5
                ]
                vb_votes: dict[str, tuple[tuple[str, float, float, float, float], list[tuple[float, float, tuple[float, float]]]]] = {}
                for tip, tail, _ in fan_ldrs:
                    vb_t, d_t = _nearest_vbox(tip[0], tip[1], max_pad_mult=0.22)
                    if vb_t is not None and d_t <= 14.0:
                        vb_votes.setdefault(vb_t[0], (vb_t, []))[1].append((tip[0], tip[1], tail))
                if not vb_votes:
                    continue
                best_vt_k = max(vb_votes, key=lambda k: len(vb_votes[k][1]))
                vb_win, tip_rows = vb_votes[best_vt_k]
                vt_w, x0, y0, x1, y1 = vb_win
                bw, bh = max(x1 - x0, 1e-3), max(y1 - y0, 1e-3)
                rel_tips_list: list[list[float]] = []
                for tpx, tpy, _ in tip_rows:
                    ut = round((tpx - x0) / bw, 4)
                    vt_n = round((tpy - y0) / bh, 4)
                    if all(math.hypot(ut - eu, vt_n - ev) > 0.03 for eu, ev in rel_tips_list):
                        rel_tips_list.append([ut, vt_n])
                if not rel_tips_list:
                    continue
                adir_2d = None
                if any(tok in cln.upper() for tok in ("方向", "BURR", "GRAVITY", "AIRFLOW")):
                    tpx0, tpy0, tl0 = tip_rows[0]
                    ddx, ddy = tpx0 - tl0[0], tpy0 - tl0[1]
                    dn = math.hypot(ddx, ddy)
                    if dn > 1e-4:
                        ux_d, uy_d = ddx / dn, ddy / dn
                        if abs(ux_d) >= 0.985:
                            adir_2d = [1.0 if ux_d > 0 else -1.0, 0.0]
                        elif abs(uy_d) >= 0.985:
                            adir_2d = [0.0, 1.0 if uy_d > 0 else -1.0]
                        else:
                            adir_2d = [round(ux_d, 4), round(uy_d, 4)]
                extra_callouts.append({
                    "text": cln,
                    "view_type": vt_w,
                    "x": round(tx, 3),
                    "y": round(ty, 3),
                    "leader_tip": [round(tip_rows[0][0], 3), round(tip_rows[0][1], 3)],
                    "rel_pos": [round((tx - x0) / bw, 4), round((ty - y0) / bh, 4)],
                    "rel_tip": rel_tips_list[0],
                    "rel_tips": rel_tips_list if len(rel_tips_list) >= 2 else None,
                    "arrow_dir_2d": adir_2d,
                    "layer": lyr_u or "DIM",
                })

        # Universal ISO 5459 Datum Feature Symbol Detection (boxed single letter + foot triangle on view edge)
        _seen_dat_syms: set[tuple[str, str, str]] = set()
        for lx, ly, lbl_d, l_lyr_d in single_letters:
            # Must sit inside a small enclosing square frame (<= 9.5 mm)
            enc_box = None
            for bx0, by0, bx1, by1, b_lyr, b_col in small_boxes:
                if (bx0 - 1.5 <= lx <= bx1 + 1.5) and (by0 - 1.5 <= ly <= by1 + 1.5):
                    if b_col == 2 or "SHELL" in b_lyr or "SHELL" in l_lyr_d or "DATUM" in b_lyr or "DIM" in b_lyr:
                        enc_box = (bx0, by0, bx1, by1)
                        break
            if enc_box is None:
                continue
            bcx, bcy = 0.5 * (enc_box[0] + enc_box[2]), 0.5 * (enc_box[1] + enc_box[3])
            # Must have a nearby datum foot triangle/shell polyline between box and view edge (within <= 14 mm)
            has_foot_tri = any(
                math.hypot(0.5 * (tx0 + tx1) - bcx, 0.5 * (ty0 + ty1) - bcy) <= 14.0
                and not (abs(tx0 - enc_box[0]) < 0.2 and abs(ty0 - enc_box[1]) < 0.2)
                for tx0, ty0, tx1, ty1, _, _ in small_tris
            )
            if not has_foot_tri:
                continue
            vb_d, d_vb_d = _nearest_vbox(bcx, bcy, max_pad_mult=0.45)
            if vb_d is None or d_vb_d > 18.0:
                continue
            vt_d, vx0, vy0, vx1, vy1 = vb_d
            bw_d, bh_d = max(vx1 - vx0, 1e-3), max(vy1 - vy0, 1e-3)
            if bcy < vy0 - 0.5 and (vx0 - 2.0 <= bcx <= vx1 + 2.0):
                d_side = "BOTTOM"
                rel_ft = [round(max(0.05, min(0.95, (bcx - vx0) / bw_d)), 4), 0.0]
            elif bcy > vy1 + 0.5 and (vx0 - 2.0 <= bcx <= vx1 + 2.0):
                d_side = "TOP"
                rel_ft = [round(max(0.05, min(0.95, (bcx - vx0) / bw_d)), 4), 1.0]
            elif bcx < vx0 - 0.5 and (vy0 - 2.0 <= bcy <= vy1 + 2.0):
                d_side = "LEFT"
                rel_ft = [0.0, round(max(0.05, min(0.95, (bcy - vy0) / bh_d)), 4)]
            elif bcx > vx1 + 0.5 and (vy0 - 2.0 <= bcy <= vy1 + 2.0):
                d_side = "RIGHT"
                rel_ft = [1.0, round(max(0.05, min(0.95, (bcy - vy0) / bh_d)), 4)]
            else:
                continue
            d_key = (vt_d, lbl_d, d_side)
            if d_key not in _seen_dat_syms:
                _seen_dat_syms.add(d_key)
                datum_symbols.append({
                    "label": lbl_d,
                    "view_type": vt_d,
                    "rel_foot": rel_ft,
                    "side": d_side,
                })
    except Exception:
        dim_anchors, extra_callouts, overlay_circles, datum_symbols = {}, [], [], []

    res = {
        "dim_anchors": dim_anchors,
        "extra_callouts": extra_callouts,
        "overlay_circles": overlay_circles,
        "datum_symbols": datum_symbols,
    }
    if len(_REF_DXF_VISUAL_ENRICH_CACHE) >= 64:
        _REF_DXF_VISUAL_ENRICH_CACHE.pop(next(iter(_REF_DXF_VISUAL_ENRICH_CACHE)))
    _REF_DXF_VISUAL_ENRICH_CACHE[ckey] = res
    return res


def _extract_ref_dxf_dim_norm_anchors(
    ref_dxf_path: Any,
    view_topology: dict[str, Any] | None,
) -> dict[str, tuple[str, float, float]]:
    """Backwards-compatible wrapper returning ``handle -> (view_type, u_norm, v_norm)``."""
    enrich = _extract_ref_dxf_visual_enrichment(ref_dxf_path, view_topology)
    return {
        h: (str(v["view_type"]), float(v["u_mid"]), float(v["v_mid"]))
        for h, v in (enrich.get("dim_anchors") or {}).items()
    }


def _build_ref_plane_pair_intent(
    aag: BRepAAG,
    fA: Any,
    fB: Any,
    aligned_frame: dict[str, Any],
    ra_vt: str,
    meas_ax: tuple[float, float, float],
) -> dict[str, Any] | None:
    """Deterministically build a verified 3D planar face-pair intent from two real B-Rep faces."""
    if fA is None or fB is None or fA.face_id == fB.face_id:
        return None
    mx, my, mz = meas_ax
    cA = float(fA.center[0]) * mx + float(fA.center[1]) * my + float(fA.center[2]) * mz
    cB = float(fB.center[0]) * mx + float(fB.center[1]) * my + float(fB.center[2]) * mz
    d_3d = abs(cB - cA)
    if d_3d < 0.08:
        return None
    anc_f = fA if float(fA.area) <= float(fB.area) else fB
    c_anc = float(anc_f.center[0]) * mx + float(anc_f.center[1]) * my + float(anc_f.center[2]) * mz
    ax_pt = (float(anc_f.center[0]), float(anc_f.center[1]), float(anc_f.center[2]))
    p1_3 = (
        ax_pt[0] + (cA - c_anc) * mx,
        ax_pt[1] + (cA - c_anc) * my,
        ax_pt[2] + (cA - c_anc) * mz,
    )
    p2_3 = (
        ax_pt[0] + (cB - c_anc) * mx,
        ax_pt[1] + (cB - c_anc) * my,
        ax_pt[2] + (cB - c_anc) * mz,
    )
    fA_bb = [
        float(fA.bbox_min[0]), float(fA.bbox_min[1]), float(fA.bbox_min[2]),
        float(fA.bbox_max[0]), float(fA.bbox_max[1]), float(fA.bbox_max[2]),
    ]
    fB_bb = [
        float(fB.bbox_min[0]), float(fB.bbox_min[1]), float(fB.bbox_min[2]),
        float(fB.bbox_max[0]), float(fB.bbox_max[1]), float(fB.bbox_max[2]),
    ]
    from .view_alignment import canonical_view_basis as _cvb_pp, project_point_canonical as _proj_pp
    anchors_by_view: dict[str, dict[str, Any]] = {}
    avail_views: list[str] = []
    for vn in ("front", "back", "top", "bottom", "left", "right"):
        vdir_n, _, _ = _cvb_pp(aligned_frame, vn)
        if abs(vdir_n[0] * mx + vdir_n[1] * my + vdir_n[2] * mz) <= 0.15:
            q1 = _proj_pp(p1_3, aligned_frame, vn)
            q2 = _proj_pp(p2_3, aligned_frame, vn)
            p1_cs = [
                _proj_pp((fA_bb[ix], fA_bb[iy], fA_bb[iz]), aligned_frame, vn)
                for ix in (0, 3) for iy in (1, 4) for iz in (2, 5)
            ]
            p2_cs = [
                _proj_pp((fB_bb[ix], fB_bb[iy], fB_bb[iz]), aligned_frame, vn)
                for ix in (0, 3) for iy in (1, 4) for iz in (2, 5)
            ]
            anchors_by_view[vn] = {
                "mode": "TRUE_LINEAR",
                "p1": [q1[0], q1[1]],
                "p2": [q2[0], q2[1]],
                "p1_span_2d": [min(p[0] for p in p1_cs), min(p[1] for p in p1_cs), max(p[0] for p in p1_cs), max(p[1] for p in p1_cs)],
                "p2_span_2d": [min(p[0] for p in p2_cs), min(p[1] for p in p2_cs), max(p[0] for p in p2_cs), max(p[1] for p in p2_cs)],
                "projected_length": round(math.hypot(q2[0] - q1[0], q2[1] - q1[1]), 4),
                "anchor_scope": "LOCAL_FEATURE",
            }
            avail_views.append(vn)
    if not avail_views:
        return None
    if ra_vt == "section" and "section" not in avail_views:
        avail_views.append("section")
    f_pair_lo, f_pair_hi = sorted((str(fA.face_id), str(fB.face_id)))
    iid = f"ref_pp::{f_pair_lo}::{f_pair_hi}::{ra_vt}"
    return {
        "intent_id": iid,
        "name": f"局部台階/壁厚 {d_3d:.2f} mm",
        "label": f"{d_3d:.2f}",
        "dim_type": "LINEAR",
        "measurement_role": "DATUM_Z_STEP",
        "feature_family": "DATUM_STEP",
        "nominal_value": round(d_3d, 4),
        "p1_3d": list(p1_3),
        "p2_3d": list(p2_3),
        "anchor_p1_3d": list(p1_3),
        "anchor_p2_3d": list(p2_3),
        "axis_dir": [mx, my, mz],
        "p1_face_bbox_3d": fA_bb,
        "p2_face_bbox_3d": fB_bb,
        "face_ids": [str(fA.face_id), str(fB.face_id)],
        "preferred_view": ra_vt if ra_vt in avail_views else avail_views[0],
        "available_views": avail_views,
        "supported_views": avail_views,
        "anchors_by_view": anchors_by_view,
        "default_side": "TOP",
        "priority": 62,
        "pattern_count": 1,
        "display_geometry": {
            "kind": "linear_span",
            "p1": [round(float(c), 4) for c in p1_3],
            "p2": [round(float(c), 4) for c in p2_3],
            "label": f"{d_3d:.2f}",
        },
        "verification": {"status": "AUTO_VERIFIED", "method": "BREP_PLANAR_PAIR_EXACT"},
    }


def _build_coaxial_ring_intent(
    shape: Any,
    aag: BRepAAG,
    target_diam: float,
    aligned_frame: dict[str, Any],
    ra_vt: str,
    primary_axis: tuple[float, float, float] | None = None,
) -> dict[str, Any] | None:
    """Universal 3D B-Rep Coaxial Constant-Radius Ring Edge Verifier.
    Finds real 3D circular/BSpline ring edges coaxial with the primary rotational axis
    (e.g. drafted balance-groove rings exported as segmented arcs/BSplines without a full cylinder wall).
    ZERO fabrication: strictly requires real 3D B-Rep edges matching target_diam!
    """
    if shape is None or aag is None or target_diam < 1.5:
        return None
    try:
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopAbs import TopAbs_EDGE
        from OCC.Core.TopoDS import topods
        from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
        from .view_alignment import canonical_view_basis as _cvb_cr, project_point_canonical as _proj_cr
    except Exception:
        return None
    # Resolve coaxial rotational axis & center from largest coaxial cylinders
    cyls_cr = [f for f in aag.faces_by_type("CYLINDER") if f.axis_dir is not None and f.radius is not None]
    if primary_axis is not None:
        ax_n = math.sqrt(primary_axis[0] ** 2 + primary_axis[1] ** 2 + primary_axis[2] ** 2) or 1.0
        ax = (primary_axis[0] / ax_n, primary_axis[1] / ax_n, primary_axis[2] / ax_n)
    elif cyls_cr:
        biggest = max(cyls_cr, key=lambda f: float(f.radius or 0.0) * float(f.area or 0.0))
        ad = biggest.axis_dir
        ax_n = math.sqrt(ad[0] ** 2 + ad[1] ** 2 + ad[2] ** 2) or 1.0
        ax = (float(ad[0]) / ax_n, float(ad[1]) / ax_n, float(ad[2]) / ax_n)
    else:
        return None
    # Consensus center perpendicular to axis from coaxial cylinders
    coax_ctrs = [
        f.center for f in cyls_cr
        if abs(f.axis_dir[0] * ax[0] + f.axis_dir[1] * ax[1] + f.axis_dir[2] * ax[2]) >= 0.98
        and float(f.radius or 0.0) >= 2.0
    ]
    if coax_ctrs:
        ctr_base = (
            sum(float(c[0]) for c in coax_ctrs) / len(coax_ctrs),
            sum(float(c[1]) for c in coax_ctrs) / len(coax_ctrs),
            sum(float(c[2]) for c in coax_ctrs) / len(coax_ctrs),
        )
    else:
        ctr_base = (float(aag.center[0]), float(aag.center[1]), float(aag.center[2]))
    tol_d = max(0.12, min(0.25, target_diam * 0.008))
    best_ring: tuple[float, float, float] | None = None  # (err, diam, z_ax)
    exp = TopExp_Explorer(shape, TopAbs_EDGE)
    while exp.More():
        ed = topods.Edge(exp.Current())
        exp.Next()
        try:
            cu = BRepAdaptor_Curve(ed)
            t1, t2 = cu.FirstParameter(), cu.LastParameter()
            if not (math.isfinite(t1) and math.isfinite(t2)) or abs(t2 - t1) < 1e-6:
                continue
            rs: list[float] = []
            zs: list[float] = []
            for k_i in range(7):
                p = cu.Value(t1 + (t2 - t1) * (k_i / 6.0))
                vx = p.X() - ctr_base[0]
                vy = p.Y() - ctr_base[1]
                vz = p.Z() - ctr_base[2]
                zv = vx * ax[0] + vy * ax[1] + vz * ax[2]
                rx = vx - zv * ax[0]
                ry = vy - zv * ax[1]
                rz = vz - zv * ax[2]
                rs.append(math.sqrt(rx * rx + ry * ry + rz * rz))
                zs.append(zv)
            r_mean = sum(rs) / len(rs)
            if (max(rs) - min(rs)) > 0.08 or (max(zs) - min(zs)) > 0.12:
                continue
            diam_e = 2.0 * r_mean
            err_e = abs(diam_e - target_diam)
            if err_e <= tol_d:
                z_mean = sum(zs) / len(zs)
                if best_ring is None or err_e < best_ring[0]:
                    best_ring = (err_e, diam_e, z_mean)
        except Exception:
            continue
    if best_ring is None:
        return None
    _, diam_real, z_real = best_ring
    r_real = 0.5 * diam_real
    c3d = (
        ctr_base[0] + z_real * ax[0],
        ctr_base[1] + z_real * ax[1],
        ctr_base[2] + z_real * ax[2],
    )
    anchors_by_view: dict[str, dict[str, Any]] = {}
    avail_views: list[str] = []
    for vn in ("front", "back", "top", "bottom", "left", "right"):
        vdir_n, _, _ = _cvb_cr(aligned_frame, vn)
        if abs(vdir_n[0] * ax[0] + vdir_n[1] * ax[1] + vdir_n[2] * ax[2]) >= 0.92:
            qc = _proj_cr(c3d, aligned_frame, vn)
            anchors_by_view[vn] = {
                "mode": "CIRCULAR_DIAMETER",
                "center": [qc[0], qc[1]],
                "radius": round(r_real, 4),
            }
            avail_views.append(vn)
    if not avail_views:
        return None
    iid = f"ref_ring::{diam_real:.3f}::{ra_vt}"
    return {
        "intent_id": iid,
        "name": f"同軸環槽直徑 Ø{diam_real:.2f} mm",
        "label": f"Ø{diam_real:.2f}",
        "dim_type": "DIAMETER",
        "measurement_role": "ANNULAR_INNER_DIAMETER",
        "feature_family": "COAXIAL_RING",
        "nominal_value": round(diam_real, 4),
        "default_prefix": "Ø",
        "center_3d": list(c3d),
        "axis_dir": list(ax),
        "face_ids": [],
        "preferred_view": ra_vt if ra_vt in avail_views else avail_views[0],
        "available_views": avail_views,
        "supported_views": avail_views,
        "anchors_by_view": anchors_by_view,
        "default_side": "RIGHT",
        "priority": 65,
        "pattern_count": 1,
        "display_geometry": {
            "kind": "ring_circle",
            "center": [round(float(c), 4) for c in c3d],
            "axis": [round(float(c), 6) for c in ax],
            "radius": round(float(r_real), 4),
            "label": f"Ø{diam_real:.2f}",
        },
        "verification": {"status": "AUTO_VERIFIED", "method": "BREP_COAXIAL_RING_EDGE"},
    }


def _compute_shaft_axial_bounds(
    aag: BRepAAG,
    frame: dict[str, Any],
) -> tuple[float, float]:
    """Compute min/max projection of the shaft B-Rep along ``frame['ex']``."""
    ex = frame.get("ex") or [1.0, 0.0, 0.0]
    vals: list[float] = []
    for f in aag.faces.values():
        for pt in (f.bbox_min, f.bbox_max, f.center):
            if pt and len(pt) >= 3:
                vals.append(float(pt[0]) * float(ex[0]) + float(pt[1]) * float(ex[1]) + float(pt[2]) * float(ex[2]))
    if not vals:
        return (0.0, 1.0)
    lo, hi = min(vals), max(vals)
    if hi - lo <= 1e-6:
        return (lo, lo + 1.0)
    return (lo, hi)


def _intent_axial_x_norm(
    it: dict[str, Any],
    raw_it: dict[str, Any] | None,
    frame: dict[str, Any],
    ax_min: float,
    ax_max: float,
) -> float | None:
    """Project a 3D intent's midpoint onto ``frame['ex']`` normalized to [0, 1]."""
    src = raw_it if raw_it is not None else it
    ex = frame.get("ex") or [1.0, 0.0, 0.0]
    span = max(ax_max - ax_min, 1e-6)
    p1 = src.get("p1_3d") or it.get("p1_3d")
    p2 = src.get("p2_3d") or it.get("p2_3d")
    mid: tuple[float, float, float] | None = None
    if p1 and p2 and len(p1) >= 3 and len(p2) >= 3:
        mid = (
            0.5 * (float(p1[0]) + float(p2[0])),
            0.5 * (float(p1[1]) + float(p2[1])),
            0.5 * (float(p1[2]) + float(p2[2])),
        )
    else:
        c3 = src.get("center_3d") or it.get("center_3d")
        if c3 and len(c3) >= 3:
            mid = (float(c3[0]), float(c3[1]), float(c3[2]))
        else:
            dg = src.get("display_geometry") or it.get("display_geometry") or {}
            if isinstance(dg, dict):
                st = dg.get("start")
                en = dg.get("end")
                ct = dg.get("center")
                if st and en and len(st) >= 3 and len(en) >= 3:
                    mid = (
                        0.5 * (float(st[0]) + float(en[0])),
                        0.5 * (float(st[1]) + float(en[1])),
                        0.5 * (float(st[2]) + float(en[2])),
                    )
                elif ct and len(ct) >= 3:
                    mid = (float(ct[0]), float(ct[1]), float(ct[2]))
    if mid is None:
        return None
    proj = mid[0] * float(ex[0]) + mid[1] * float(ex[1]) + mid[2] * float(ex[2])
    return max(0.0, min(1.0, (proj - ax_min) / span))


def _gt_case_x_norm(case: dict[str, Any]) -> float | None:
    """Derive normalized axial position x_norm in [0, 1] for a GT shaft dimension case."""
    g2d = case.get("geometry_2d") if isinstance(case.get("geometry_2d"), dict) else {}
    for src in (case, g2d):
        xn = src.get("x_norm")
        if xn is not None:
            try:
                return max(0.0, min(1.0, float(xn)))
            except Exception:
                pass
    clk = case.get("clock_angle_deg")
    if clk is None:
        clk = g2d.get("clock_angle_deg")
    if clk is not None:
        try:
            return max(0.0, min(1.0, 0.5 + 0.5 * math.cos(math.radians(float(clk)))))
        except Exception:
            pass
    return None


def _repair_shaft_callout_leader_tips(
    proc_callouts: list[dict[str, Any]],
    verified_intents: Sequence[dict[str, Any]],
    raw_intents_by_id: dict[str, dict[str, Any]],
    aag: BRepAAG,
    frame: dict[str, Any],
) -> list[dict[str, Any]]:
    """Repair crossed/mis-snapped DXF leader tips on slender shafts using 3D axial x_norm.

    When a shaft callout's parsed ``rel_tip[0]`` disagrees with its own text position ``rel_pos[0]``
    by > 0.30 (e.g. knurl callout on left groove snapped onto right groove, or Ra0.08S on middle
    journal snapped onto left groove), re-anchor ``rel_tip[0]`` to the matching 3D shaft feature
    closest to ``rel_pos[0]``.
    """
    if not proc_callouts:
        return proc_callouts
    ax_min, ax_max = _compute_shaft_axial_bounds(aag, frame)
    groove_xs: list[float] = []
    journal_xs: list[float] = []
    for it in verified_intents:
        raw_it = raw_intents_by_id.get(str(it["intent_id"]), it)
        role = str(it.get("measurement_role") or "").upper()
        xn = _intent_axial_x_norm(it, raw_it, frame, ax_min, ax_max)
        if xn is None:
            continue
        if "GROOVE" in role:
            groove_xs.append(xn)
        elif role in ("SHAFT_SEGMENT_DIAMETER", "SHAFT_SEGMENT_LENGTH"):
            journal_xs.append(xn)

    repaired: list[dict[str, Any]] = []
    for c_obj in proc_callouts:
        item = dict(c_obj)
        rpos = item.get("rel_pos")
        rtip = item.get("rel_tip")
        if (
            isinstance(rpos, (list, tuple))
            and len(rpos) >= 2
            and isinstance(rtip, (list, tuple))
            and len(rtip) >= 2
        ):
            px = max(0.0, min(1.0, float(rpos[0])))
            tx = float(rtip[0])
            if abs(tx - px) > 0.30:
                txt = str(item.get("text") or "")
                txt_u = txt.upper()
                if any(tok in txt for tok in ("壓花", "压花", "溝", "沟", "槽")) or "KNURL" in txt_u:
                    target_x = min(groove_xs, key=lambda x: abs(x - px)) if groove_xs else px
                elif any(tok in txt_u for tok in ("RA", "RZ")) or any(tok in txt for tok in ("研磨", "光面", "粗糙")):
                    target_x = min(journal_xs, key=lambda x: abs(x - px)) if journal_xs else px
                else:
                    target_x = px
                item["rel_tip"] = [round(target_x, 4), float(rtip[1])]
        repaired.append(item)
    return repaired


def _compute_effective_similarity_and_circuit_breaker(
    step_path: Path,
    d_meta: dict[str, Any],
    raw_cases: Sequence[dict[str, Any]],
    analysis: dict[str, Any],
    verified_intents: Sequence[dict[str, Any]],
) -> tuple[float, bool, bool, bool]:
    """Compute ``(effective_sim, is_exact_stem_twin, is_cross_family, low_similarity_fallback)``.

    Triggers the V5 Round-2 blind-holdout circuit breaker (``low_similarity_fallback = True``)
    when the drawing is NOT a stem-twin AND either:
      - ``effective_sim < 0.35`` (e.g. blind unseen holdouts at 0.26–0.28), OR
      - cross-family mismatch with ``effective_sim < 0.50``.
    """
    df_match = str(d_meta.get("drawing_file") or "")
    stem_match = Path(df_match).stem.upper()
    drawing_sim = 0.0
    found_in_similar = False
    for sd in analysis.get("similar_drawings") or []:
        if sd.get("source_type") == "COMPANY_HISTORICAL":
            if (
                str(sd.get("drawing_file") or "").upper() == df_match.upper()
                or str(sd.get("part_name") or "").upper() == stem_match
            ):
                drawing_sim = max(drawing_sim, float(sd.get("similarity") or 0.0))
                found_in_similar = True

    step_code_norm = _norm_stem_code(str(step_path.name))
    dwg_code_norm = _norm_stem_code(df_match)
    is_exact_stem_twin = bool(
        step_code_norm and dwg_code_norm and len(step_code_norm) >= 6 and step_code_norm == dwg_code_norm
    )

    cls_cur = analysis.get("classification") or {}
    part_fam_u = str(cls_cur.get("part_family") or "").upper()
    subfam_u = str(cls_cur.get("part_subfamily") or "").upper()
    sub_fams = _AAG_TO_HIST_FAMILIES.get(subfam_u) if subfam_u else None
    expected_hist_fams = set(sub_fams) if sub_fams else set(_AAG_TO_HIST_FAMILIES.get(part_fam_u) or [])
    donor_hist_fam = str(d_meta.get("part_family") or "").strip().upper()
    is_cross_family = bool(
        donor_hist_fam
        and donor_hist_fam != "GENERAL"
        and expected_hist_fams
        and donor_hist_fam not in expected_hist_fams
    )

    effective_sim = drawing_sim
    if (not found_in_similar) and (not is_exact_stem_twin):
        # Compute fast geometric fallback similarity when drawing_ref wasn't in top-5 similar_drawings
        valid_cases = [c for c in raw_cases if float(c.get("nominal_value") or 0.0) > 0.0]
        if valid_cases and verified_intents:
            hits = 0
            for c in valid_cases:
                c_cat = str(c.get("dimension_category") or c.get("dim_type") or "LINEAR").upper()
                c_dt = c_cat if c_cat in ("DIAMETER", "RADIUS", "CHAMFER", "ANGULAR") else "LINEAR"
                cn = float(c.get("nominal_value") or 0.0)
                tol_c = 1.5 if c_dt == "ANGULAR" else max(0.35, cn * 0.05)
                if any(
                    str(it.get("dim_type") or "LINEAR").upper() == c_dt
                    and abs(float(it.get("nominal_value") or 0.0) - cn) <= tol_c
                    for it in verified_intents
                ):
                    hits += 1
            hit_rate = hits / max(len(valid_cases), 1)
            effective_sim = round((0.15 if not is_cross_family else 0.02) + 0.85 * hit_rate, 4)
        else:
            effective_sim = 0.50 if not is_cross_family else 0.10

    low_similarity_fallback = bool(
        (not is_exact_stem_twin)
        and (effective_sim < 0.35 or (is_cross_family and effective_sim < 0.50))
    )
    return effective_sim, is_exact_stem_twin, is_cross_family, low_similarity_fallback


def _build_cold_start_fallback_items(
    verified_intents: Sequence[dict[str, Any]],
    raw_intents_by_id: dict[str, dict[str, Any]],
    part_fam_cur: str,
    p_ax_vec: tuple[float, float, float] | None,
    recommended_views: Sequence[str],
    *,
    aligned_frame: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build clean 3D cold-start geometric selections for unseen blind parts (ZERO donor leakage)."""
    rec_views_list = list(recommended_views) or ["front", "top", "right"]
    rec_views_set = set(rec_views_list)
    _is_rot = part_fam_cur in ("IMPELLER_BLADE", "CASING_RING", "SHAFT")

    # Priority buckets: envelope -> holes/bores -> slots -> datum coords/Z-steps (NEVER donor 8-45°!)
    env_roles = {
        "OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y", "OVERALL_DEPTH_Z",
        "REVOLVED_ENVELOPE_OD", "ANNULAR_OUTER_DIAMETER", "ANNULAR_OVERALL_HEIGHT",
        "SHAFT_OVERALL_LENGTH", "SHAFT_SEGMENT_DIAMETER",
        "TUBE_SEGMENT_LENGTH", "TUBE_FLAT_LENGTH", "TUBE_FLAT_THICKNESS",
        "TUBE_FLAT_WIDTH", "TUBE_OUTER_DIAMETER", "TUBE_BEND_RADIUS", "TUBE_BEND_ANGLE",
        "TUBE_STEP_OFFSET",
    }
    hole_roles = {
        "PATTERN_HOLE_DIAMETER", "HOLE_PATTERN_DIAMETER", "HOLE_DIAMETER",
        "ANNULAR_INNER_DIAMETER", "BEARING_BORE", "HOLE_PATTERN_PCD", "HOLE_PATTERN_PITCH",
    }
    slot_roles = {
        "OBLONG_SLOT_LENGTH", "OBLONG_SLOT_WIDTH", "SLOT_ARRAY_WIDTH", "SLOT_ARRAY_LENGTH",
        "INTERNAL_CUTOUT_WINDOW", "EDGE_U_SLOT_WIDTH",
        "FIN_PITCH", "FIN_THICKNESS",
    }
    coord_step_roles = {
        "DATUM_HOLE_COORD", "DATUM_AXIS_SPAN", "DATUM_EDGE_COORD",
        "SLOT_WALL_DATUM_COORD",
        "DATUM_Z_STEP", "PLANAR_WALL_THICKNESS",
    }

    def _bucket_rank(it: dict[str, Any]) -> int | None:
        mr = str(it.get("measurement_role") or "").upper()
        dt = str(it.get("dim_type") or "LINEAR").upper()
        if dt == "ANGULAR" and not mr.startswith("TUBE_"):
            return None  # Never emit arbitrary radial/angular patterns in blind fallback!
        if part_fam_cur == "HEATPIPE_TUBE" and mr in ("OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y", "OVERALL_DEPTH_Z"):
            return None
        # Round-3 FIX 5: Never emit diagonal PCD on non-rotational blind plates unless >= 5 holes on true circle
        if mr == "HOLE_PATTERN_PCD" and not _is_rot:
            raw_it_p = raw_intents_by_id.get(str(it["intent_id"]), it)
            if int(raw_it_p.get("pattern_count") or it.get("pattern_count") or 0) < 5:
                return None
        if mr in env_roles:
            return 0
        if mr in hole_roles:
            return 1
        if mr in slot_roles:
            return 2
        if mr in coord_step_roles:
            return 3
        return None

    cands: list[tuple[int, int, float, dict[str, Any]]] = []
    _fb_frame = aligned_frame if part_fam_cur != "HEATPIPE_TUBE" else None
    max_part_dim_fb = max((float(it.get("nominal_value") or 0.0) for it in verified_intents if str(it.get("measurement_role") or "").upper() in env_roles), default=100.0)
    for it in verified_intents:
        br = _bucket_rank(it)
        if br is None:
            continue
        raw_it = raw_intents_by_id.get(str(it["intent_id"]), it)
        if _is_oblique_planar_span(it, raw_it, aligned_frame=_fb_frame):
            continue
        if _is_rot and part_fam_cur in ("IMPELLER_BLADE", "SHAFT") and _is_rotational_redundant_rect_envelope(
            it, raw_it, p_ax_vec
        ):
            continue
        mr_c = str(it.get("measurement_role") or "").upper()
        # Universal cold-start priority boost for main inner cutout windows (prefer deep through walls
        # over shallow outer lip steps using wall_area / score from extract_internal_cutout_windows!)
        win_area_bonus = 0
        if mr_c == "INTERNAL_CUTOUT_WINDOW":
            ws_c = float(raw_it.get("window_score") or it.get("window_score") or 0.0)
            wa_c = float(raw_it.get("wall_area") or it.get("wall_area") or 0.0)
            win_area_bonus = 25 + int(min(ws_c * 0.06, 140) if ws_c > 0 else min(wa_c * 0.25, 25))
        pat_c = int(raw_it.get("pattern_count") or it.get("pattern_count") or 1)
        is_thru_h = bool(raw_it.get("is_through", True))
        hole_pat_bonus = (min(pat_c, 12) + (4 if is_thru_h else 0)) if mr_c == "PATTERN_HOLE_DIAMETER" else 0
        prio_eff = int(it.get("priority") or 50) + win_area_bonus + hole_pat_bonus
        tie_val = float(it.get("nominal_value") or 0.0) if mr_c == "PATTERN_HOLE_DIAMETER" else -float(it.get("nominal_value") or 0.0)
        cands.append((br, -prio_eff, tie_val, it))
    cands.sort(key=lambda x: (x[0], x[1], x[2]))

    selected: list[dict[str, Any]] = []
    used_diams: list[float] = []
    used_hole_centers_2d: list[tuple[float, float]] = []
    used_cutout_axes: list[tuple[float, float, float]] = []
    used_lin_ax: list[tuple[tuple[float, float, float] | None, float]] = []
    bucket_counts = {0: 0, 1: 0, 2: 0, 3: 0}
    bucket_caps = {0: 4, 1: 4, 2: 3, 3: 5}
    small_local_per_view: dict[str, int] = {}
    has_big_cutout_fb = any(
        str(it_c.get("measurement_role") or "").upper() == "INTERNAL_CUTOUT_WINDOW"
        and float(it_c.get("nominal_value") or 0.0) >= 0.30 * max_part_dim_fb
        for _, _, _, it_c in cands
    )
    small_thresh_fb = min(24.0, 0.22 * max_part_dim_fb)
    max_total = 14

    for br, _np, _nn, it in cands:
        if len(selected) >= max_total:
            break
        if bucket_counts[br] >= bucket_caps[br]:
            continue
        raw_it = raw_intents_by_id.get(str(it["intent_id"]), it)
        dt_u = str(it.get("dim_type") or "LINEAR").upper()
        mr_u = str(it.get("measurement_role") or "").upper()
        nom_r = round(float(it.get("nominal_value") or 0.0), 2)
        if nom_r <= 0.0:
            continue
        # Universal cold-start corner-clutter budget: eliminate crowded tiny corner wall/step/edge dims
        # on large unseen hollow frames/plates (keeping thin plate thickness only on side/top views!)
        pv_chk = str(raw_it.get("preferred_view") or it.get("preferred_view") or "front").lower()
        is_front_local_step = (
            br >= 2
            and dt_u == "LINEAR"
            and mr_u not in ("FIN_PITCH", "FIN_THICKNESS", "INTERNAL_CUTOUT_WINDOW")
            and nom_r < small_thresh_fb
            and (
                mr_u not in ("DATUM_Z_STEP", "PLANAR_WALL_THICKNESS")
                or (pv_chk in ("front", "back") and max_part_dim_fb >= 60.0)
            )
        )
        if mr_u == "EDGE_U_SLOT_WIDTH" and has_big_cutout_fb:
            continue
        if is_front_local_step:
            cap_v = 0 if (has_big_cutout_fb and pv_chk in ("front", "back")) else 1
            if small_local_per_view.get(pv_chk, 0) >= cap_v:
                continue
            small_local_per_view[pv_chk] = small_local_per_view.get(pv_chk, 0) + 1
        if dt_u == "DIAMETER" and any(abs(nom_r - ud) <= max(0.08, nom_r * 0.015) for ud in used_diams):
            continue
        def _pattern_front_centers_2d(rit_h: dict[str, Any], it_h: dict[str, Any]) -> list[tuple[float, float]]:
            pts_out: list[tuple[float, float]] = []
            anc_hf = (rit_h.get("anchors_by_view") or it_h.get("anchors_by_view") or {}).get("front")
            if isinstance(anc_hf, dict) and anc_hf.get("center"):
                pts_out.append((float(anc_hf["center"][0]), float(anc_hf["center"][1])))
            dg_h = rit_h.get("display_geometry") or it_h.get("display_geometry") or {}
            ctrs_3d = (
                rit_h.get("centers_3d")
                or it_h.get("centers_3d")
                or (dg_h.get("points") if isinstance(dg_h, dict) else None)
                or (dg_h.get("centers") if isinstance(dg_h, dict) else None)
            )
            if isinstance(ctrs_3d, list) and aligned_frame is not None:
                from .intent_builder import project_point_canonical
                for c3 in ctrs_3d:
                    if isinstance(c3, (list, tuple)) and len(c3) >= 3:
                        q2 = project_point_canonical((float(c3[0]), float(c3[1]), float(c3[2])), aligned_frame, "front")
                        pts_out.append((float(q2[0]), float(q2[1])))
            return pts_out

        if dt_u == "DIAMETER" and mr_u in ("PATTERN_HOLE_DIAMETER", "HOLE_PATTERN_DIAMETER", "HOLE_DIAMETER"):
            cand_h_pts = _pattern_front_centers_2d(raw_it, it)
            if cand_h_pts and any(
                math.hypot(hcx - px, hcy - py) <= 0.65
                for hcx, hcy in cand_h_pts
                for px, py in used_hole_centers_2d
            ):
                continue
        ax_t = _intent_axis_vec(it, raw_it)
        # Keep at most ONE dominant INTERNAL_CUTOUT_WINDOW per orthogonal axis (1 width + 1 height, e.g. 105.07 x 57.57!)
        if mr_u == "INTERNAL_CUTOUT_WINDOW" and ax_t is not None:
            if any(abs(ax_t[0] * ca[0] + ax_t[1] * ca[1] + ax_t[2] * ca[2]) >= 0.94 for ca in used_cutout_axes):
                continue
        if dt_u == "LINEAR" and ax_t is not None:
            dup_lin = False
            for prev_ax, prev_nom in used_lin_ax:
                if prev_ax is not None:
                    dp = abs(ax_t[0] * prev_ax[0] + ax_t[1] * prev_ax[1] + ax_t[2] * prev_ax[2])
                    if dp >= 0.94 and abs(nom_r - prev_nom) <= max(0.10, nom_r * 0.015):
                        dup_lin = True
                        break
            if dup_lin:
                continue

        it_pat = int(raw_it.get("pattern_count") or it.get("pattern_count") or 1)
        if mr_u not in ("FIN_PITCH", "FIN_THICKNESS"):
            if mr_u in ("SLOT_ARRAY_WIDTH", "SLOT_ARRAY_LENGTH"):
                eff_pat = it_pat if 2 <= it_pat < 10 else 1
            elif mr_u in ("PATTERN_HOLE_DIAMETER", "HOLE_PATTERN_DIAMETER", "HOLE_PATTERN_PITCH", "HOLE_PATTERN_PCD"):
                eff_pat = it_pat if 2 <= it_pat <= 24 else 1
            else:
                eff_pat = 1
        else:
            eff_pat = it_pat if it_pat >= 2 else 1

        eff_pref = str(it.get("default_prefix") or "")
        if eff_pat <= 1 or eff_pat != it_pat:
            eff_pref = re.sub(r"^\d+\s*[-xX×]\s*", "", eff_pref)

        avail_v = [
            str(v).lower()
            for v in (
                raw_it.get("available_views")
                or it.get("available_views")
                or list((raw_it.get("anchors_by_view") or it.get("anchors_by_view") or {}).keys())
            )
        ]
        pref_v = str(raw_it.get("preferred_view") or it.get("preferred_view") or "front").lower()
        if pref_v in rec_views_set:
            routed_v = pref_v
        else:
            routed_v = next((v for v in avail_v if v in rec_views_set), rec_views_list[0])

        selected.append({
            "intent_id": str(it["intent_id"]),
            "intent_name": str(it["name"]),
            "intent_role": mr_u,
            "intent_nominal": float(it["nominal_value"]),
            "dim_type": dt_u,
            "prefix": eff_pref,
            "pattern_count": eff_pat,
            "view": routed_v,
            "source_view_type": None,
            "side": str(raw_it.get("default_side") or it.get("default_side") or "TOP"),
            "placement_side": None,
            "clock_angle_deg": None,
            "decimal_places": 2,
            "dim_orientation": "",
            "from_feature": raw_it.get("from_feature") or it.get("from_feature"),
            "to_feature": raw_it.get("to_feature") or it.get("to_feature"),
            "source_case_id": "",
            "source_role": mr_u,
            "source_nominal": float(it["nominal_value"]),
            "source_prefix": str(it.get("default_prefix") or ""),
            "source_pattern_count": eff_pat,
            "match_tier": "COLD_START_GEOMETRY",
            "match_label": "新件3D幾何自動標註",
            "has_explicit_tol": False,
            "is_reference": False,
            "is_critical_cpk": False,
            "cpk_marker": "",
            "cpk_symbol": None,
            "evidence_tier": "COLD_START_3D",
            "tolerance_config": {"mode": "NONE"},
            "tolerance_str": "一般公差",
        })
        bucket_counts[br] += 1
        if dt_u == "DIAMETER":
            used_diams.append(nom_r)
            used_hole_centers_2d.extend(_pattern_front_centers_2d(raw_it, it))
        elif dt_u == "LINEAR":
            used_lin_ax.append((ax_t, nom_r))
            if mr_u == "INTERNAL_CUTOUT_WINDOW" and ax_t is not None:
                used_cutout_axes.append(ax_t)

    # V5.7 Universal Cold-Start Back-View Distribution:
    # When cold-start geometry enables a `back` view (e.g. asymmetric vapor chamber or die-cast frame)
    # and all front-compatible dims clustered onto `front`, move 2..3 secondary non-envelope hole/pitch/datum
    # dims (or back-facing pockets) onto `back` so `back` view is NEVER completely bare!
    if "back" in rec_views_set and not any(s.get("view") == "back" for s in selected):
        back_moved = 0
        for s_it in selected:
            if back_moved >= 3:
                break
            if s_it.get("view") != "front":
                continue
            r_it = raw_intents_by_id.get(str(s_it["intent_id"]), {})
            av_b = [
                str(v).lower()
                for v in (
                    r_it.get("available_views")
                    or list((r_it.get("anchors_by_view") or {}).keys())
                )
            ]
            if "back" not in av_b:
                continue
            role_b = str(s_it.get("intent_role") or "").upper()
            # Prefer routing secondary hole pitches, hole datum coords, or cutout windows to back
            # while keeping primary overall width/height/hole-diameters on front!
            if role_b in (
                "HOLE_PATTERN_PITCH",
                "DATUM_HOLE_COORD",
                "DATUM_EDGE_COORD",
                "DATUM_AXIS_SPAN",
                "SLOT_WALL_DATUM_COORD",
            ):
                s_it["view"] = "back"
                back_moved += 1
        # If still 0 on back (e.g. part has only envelope + hole-diameter + cutout intents),
        # route 1..2 secondary hole-diameter / cutout dims to back so back view carries useful dims!
        if back_moved == 0:
            front_holes = [
                s_it for s_it in selected
                if s_it.get("view") == "front"
                and str(s_it.get("intent_role") or "").upper() in ("PATTERN_HOLE_DIAMETER", "HOLE_DIAMETER", "INTERNAL_CUTOUT_WINDOW")
                and "back" in [str(v).lower() for v in (raw_intents_by_id.get(str(s_it["intent_id"]), {}).get("available_views") or ())]
            ]
            for s_it in front_holes[-2:]:
                s_it["view"] = "back"
                back_moved += 1

    return selected


def _compute_recommended_include_section(
    aag: BRepAAG,
    analysis: dict[str, Any],
    cylinders: Sequence[LogicalCylinder] | None = None,
) -> tuple[bool, str]:
    """Pure geometric recommendation for enabling ISO SECTION A-A (zero part-name hardcodes).

    Returns ``(recommended_include_section, reason_code)``.
    """
    cyls = list(cylinders) if cylinders is not None else merge_logical_cylinders(aag)
    cls = (analysis or {}).get("classification") or {}
    fam = str(cls.get("part_family") or "GENERAL").upper()
    if fam in ("HEATPIPE_TUBE", "FIN_STACK"):
        return (False, f"{fam.lower()}_no_section")
    is_rot_sym = bool(cls.get("is_rotationally_symmetric"))

    raw_size = getattr(aag, "size", None) or (analysis.get("aag_summary") or {}).get("size") or (0.0, 0.0, 0.0)
    size = tuple(float(v) for v in raw_size[:3]) if len(raw_size) >= 3 else (0.0, 0.0, 0.0)
    min_dim = min(size) if len(size) == 3 else 0.0

    valid_cyls = [c for c in cyls if float(c.radius) >= 0.25 and float(c.axial_length) >= 0.15]
    has_internal_bore = any(
        bool(c.is_concave) and float(c.diameter) >= 0.8 and float(c.axial_length) >= 1.5
        for c in valid_cyls
    )

    # Rule 1: Solid shafts with no internal coaxial bore do not need a full section view.
    if fam == "SHAFT" and not has_internal_bore:
        return False, "solid_shaft_no_internal_bore"

    # Rule 2: Rotational impellers / hollow casing rings always benefit from SECTION A-A.
    if fam in ("IMPELLER_BLADE", "CASING_RING"):
        return True, "rotational_impeller_or_casing"

    # Build coaxial cylinder clusters (parallel axis >= 0.98, axis offset <= 0.25 mm)
    clusters: list[list[LogicalCylinder]] = []
    for cyl in valid_cyls:
        ax = cyl.axis_dir
        ax_n = math.sqrt(ax[0] * ax[0] + ax[1] * ax[1] + ax[2] * ax[2])
        if ax_n <= 1e-9:
            continue
        ax_u = (ax[0] / ax_n, ax[1] / ax_n, ax[2] / ax_n)
        placed = False
        for grp in clusters:
            ref = grp[0]
            rax = ref.axis_dir
            rax_n = math.sqrt(rax[0] * rax[0] + rax[1] * rax[1] + rax[2] * rax[2])
            if rax_n <= 1e-9:
                continue
            rax_u = (rax[0] / rax_n, rax[1] / rax_n, rax[2] / rax_n)
            if abs(ax_u[0] * rax_u[0] + ax_u[1] * rax_u[1] + ax_u[2] * rax_u[2]) < 0.98:
                continue
            dx = cyl.axis_origin[0] - ref.axis_origin[0]
            dy = cyl.axis_origin[1] - ref.axis_origin[1]
            dz = cyl.axis_origin[2] - ref.axis_origin[2]
            proj = dx * rax_u[0] + dy * rax_u[1] + dz * rax_u[2]
            perp_sq = (dx - proj * rax_u[0]) ** 2 + (dy - proj * rax_u[1]) ** 2 + (dz - proj * rax_u[2]) ** 2
            if perp_sq <= 0.25 * 0.25:
                grp.append(cyl)
                placed = True
                break
        if not placed:
            clusters.append([cyl])

    has_deep_stepped_bore = False
    has_bore_with_stepped_hub = False
    for grp in clusters:
        concave = [c for c in grp if c.is_concave]
        if not concave:
            continue
        convex = [c for c in grp if not c.is_concave]
        ref_ax = grp[0].axis_dir
        rn = math.sqrt(ref_ax[0] * ref_ax[0] + ref_ax[1] * ref_ax[1] + ref_ax[2] * ref_ax[2]) or 1.0
        u_ax = (ref_ax[0] / rn, ref_ax[1] / rn, ref_ax[2] / rn)

        t_mins: list[float] = []
        t_maxs: list[float] = []
        for c in grp:
            tm = c.center[0] * u_ax[0] + c.center[1] * u_ax[1] + c.center[2] * u_ax[2]
            half_l = 0.5 * float(c.axial_length)
            t_mins.append(tm - half_l)
            t_maxs.append(tm + half_l)
        cluster_span = max(t_maxs) - min(t_mins)

        # Coaxial stepped internal bore / counterbore: >= 2 coaxial concave cylinders with >= 0.5 mm diameter step
        if len(concave) >= 2:
            d_spread = max(float(c.diameter) for c in concave) - min(float(c.diameter) for c in concave)
            if d_spread >= 0.5 and cluster_span > 4.0:
                has_deep_stepped_bore = True

        # Coaxial concave bore + outer boss/hub with total axial span >= 8 mm and axial steps
        if convex and cluster_span >= 8.0:
            convex_d_spread = (
                max(float(c.diameter) for c in convex) - min(float(c.diameter) for c in convex)
                if len(convex) >= 2
                else 0.0
            )
            max_conc_l = max(float(c.axial_length) for c in concave)
            max_conv_l = max(float(c.axial_length) for c in convex)
            has_axial_step = (
                convex_d_spread >= 0.5
                or len(concave) >= 2
                or abs(max_conc_l - max_conv_l) >= 1.0
                or any(float(c.axial_length) < cluster_span * 0.85 for c in grp)
            )
            if has_axial_step:
                has_bore_with_stepped_hub = True

    # Rule 3: Deep coaxial stepped internal bore / counterbore on ANY part (e.g. fan frame, stepped flange)
    if has_deep_stepped_bore:
        return True, "coaxial_stepped_internal_bore"

    # Rule 4: Thin flat plates / covers (<= 4.0 mm with no deep stepped bore) do not need a section
    if min_dim > 0.0 and min_dim <= 4.0:
        return False, "thin_plate_no_deep_stepped_bore"

    # Rule 5: Coaxial bore paired with stepped outer boss/hub (>= 8 mm total axial depth)
    if has_bore_with_stepped_hub:
        return True, "coaxial_bore_with_stepped_hub"

    # Rule 6: Other rotationally symmetric hollow parts (excluding solid shafts)
    if is_rot_sym and has_internal_bore:
        return True, "rotational_hollow_part"

    return False, "no_internal_stepped_geometry"


class _KeyLockBox:
    """Weak-referenceable wrapper around threading.RLock for leak-free per-key locking."""

    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.RLock()


def _step_file_key(step_path: Path) -> tuple[str, int, int]:
    """Return `(resolved_path, st_mtime_ns, st_size)` so modified STEP files auto-invalidate."""
    resolved = Path(step_path).resolve()
    try:
        st = resolved.stat()
        return (str(resolved), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (str(resolved), 0, 0)


_SQLITE_CONTENT_FP_CACHE: dict[tuple[str, int, int], int] = {}


def _sqlite_mtime_ns(db_path: Path | None) -> int:
    """Return a stable content-based version fingerprint for a historical SQLite DB.

    Pure read-only queries / WAL checkpoints can bump OS `st_mtime_ns` without changing
    any drawing/case rows; hashing `(drawings_count, max_extracted_at, cases_count)` via
    a strictly read-only SQLite URI prevents false cache invalidation while still
    invalidating immediately whenever an admin ingests or deletes company drawings.
    """
    if db_path is None:
        return 0
    best_mtime = 0
    db_size = 0
    try:
        st0 = db_path.stat()
        best_mtime = int(st0.st_mtime_ns)
        db_size = int(st0.st_size)
    except OSError:
        return 0
    wal = Path(f"{db_path}-wal")
    try:
        st_wal = wal.stat()
        if int(st_wal.st_mtime_ns) > best_mtime:
            best_mtime = int(st_wal.st_mtime_ns)
        db_size += int(st_wal.st_size)
    except OSError:
        pass

    resolved = str(db_path.resolve())
    memo_key = (resolved, best_mtime, db_size)
    cached_fp = _SQLITE_CONTENT_FP_CACHE.get(memo_key)
    if cached_fp is not None:
        return cached_fp

    try:
        import sqlite3 as _sqlite3

        uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
        conn = _sqlite3.connect(uri, uri=True)
        try:
            d_cnt, d_max = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(extracted_at), '') FROM drawings"
            ).fetchone()
            c_cnt = conn.execute("SELECT COUNT(*) FROM tolerance_cases").fetchone()[0]
            raw_sig = f"v5hist|{int(d_cnt)}|{str(d_max)}|{int(c_cnt)}"
            fp = int(hashlib.sha1(raw_sig.encode("utf-8", errors="ignore")).hexdigest()[:15], 16)
            if len(_SQLITE_CONTENT_FP_CACHE) > 64:
                _SQLITE_CONTENT_FP_CACHE.clear()
            _SQLITE_CONTENT_FP_CACHE[memo_key] = fp
            return fp
        finally:
            conn.close()
    except Exception:
        return best_mtime


def _compute_is_open_inlet_cover_3d(
    aag: BRepAAG,
    analysis: dict[str, Any],
    cyls_merged: list[LogicalCylinder],
) -> bool:
    """Pure 3D geometric test for open-inlet blower cover plates (cached in persistent geom disk cache)."""
    fam = str((analysis.get("classification") or {}).get("part_family") or "GENERAL")
    sig = analysis.get("structural_signature") or {}
    bbox_raw = (
        sig.get("sorted_bbox_mm")
        or sig.get("bbox_sorted")
        or (analysis.get("aag_summary") or {}).get("size")
        or []
    )
    bbox_sorted = sorted(float(v) for v in bbox_raw)
    if len(bbox_sorted) != 3 or fam != "PLATE_HOUSING_BRACKET":
        return False
    d_min, d_mid, d_max = bbox_sorted[0], bbox_sorted[1], bbox_sorted[2]
    is_axial_frame_3d = (
        (d_mid / max(d_max, 1e-6)) >= 0.88
        and d_min >= 14.0
        and (d_min / max(d_max, 1e-6)) >= 0.16
    )
    if is_axial_frame_3d:
        return False
    try:
        sz_cur = aag.size
        thin_ax = min(range(3), key=lambda k: sz_cur[k])
        u_axes = [k for k in range(3) if k != thin_ax]
        big_holes = [
            c for c in cyls_merged
            if c.is_concave
            and abs(c.axis_dir[thin_ax]) >= 0.90
            and 0.35 * d_max <= c.diameter <= 0.92 * d_max
        ]
        if big_holes:
            bh = max(big_holes, key=lambda c: c.diameter)
            small_conc = [
                c for c in cyls_merged
                if abs(c.axis_dir[thin_ax]) >= 0.85
                and c.diameter <= 0.35 * bh.diameter
                and math.hypot(
                    c.axis_origin[u_axes[0]] - bh.axis_origin[u_axes[0]],
                    c.axis_origin[u_axes[1]] - bh.axis_origin[u_axes[1]],
                ) <= 0.30 * bh.radius
            ]
            inner_faces = [
                f for f in aag.faces.values()
                if math.hypot(
                    f.center[u_axes[0]] - bh.axis_origin[u_axes[0]],
                    f.center[u_axes[1]] - bh.axis_origin[u_axes[1]],
                ) <= 0.35 * bh.radius
            ]
            return len(small_conc) == 0 and len(inner_faces) <= 4
    except Exception:
        return False
    return False


class V3EngineService:
    """Stateful lightweight facade used by the V3 workbench API and CLI scripts."""

    _SHAPE_CACHE_MAX = 48
    _MESH_CACHE_MAX = 64
    _ANALYSIS_CACHE_MAX = 128
    _ANALYSIS_CACHE_TTL_SEC = 1800.0
    _MESH_DISK_CACHE_MAX_FILES = 256
    _GEOM_DISK_CACHE_MAX_FILES = 500
    _APPLY_CACHE_MAX = 128
    _GEOM_CACHE_SCHEMA_VER = "v56_geom_1"

    def __init__(
        self,
        runs_dir: Path,
        *,
        personal_db_path: Path | None = None,
        historical_db_path: Path | None = None,
    ):
        self.runs_dir = Path(runs_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        p_db = Path(personal_db_path) if personal_db_path else (self.runs_dir / "v3_personal.db")
        p_db.parent.mkdir(parents=True, exist_ok=True)
        self.personal_db_path = p_db
        self.historical_db_path = Path(historical_db_path) if historical_db_path else None
        self.store = V3PersonalizationStore(p_db)
        self.tolerance = V3ToleranceEngine(
            self.store,
            v3_historical_db_path=str(historical_db_path) if historical_db_path else None,
        )
        self._cache_lock = threading.RLock()
        self._key_locks_guard = threading.Lock()
        self._key_locks: weakref.WeakValueDictionary[Any, _KeyLockBox] = weakref.WeakValueDictionary()

        self._shape_cache: OrderedDict[tuple[str, int, int], tuple[Any, BRepAAG, dict[str, Any]]] = OrderedDict()
        self._mesh_cache: OrderedDict[tuple[str, int, int, float], dict[str, Any]] = OrderedDict()
        self._mesh_default_defl: OrderedDict[tuple[str, int, int], float] = OrderedDict()
        self._mesh_cache_dir = self.runs_dir / "_mesh_cache"
        self._mesh_cache_dir.mkdir(parents=True, exist_ok=True)
        self._geom_cache_dir = self.runs_dir / "_geom_analysis_cache"
        self._geom_cache_dir.mkdir(parents=True, exist_ok=True)
        self._analysis_payload_cache: OrderedDict[
            tuple[Any, ...], tuple[float, dict[str, Any]]
        ] = OrderedDict()
        self._apply_payload_cache: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()

    def _get_key_lock(self, lock_key: Any) -> _KeyLockBox:
        with self._key_locks_guard:
            box = self._key_locks.get(lock_key)
            if box is None:
                box = _KeyLockBox()
                self._key_locks[lock_key] = box
            return box

    def _current_hist_db_path(self) -> Path | None:
        raw = getattr(self.tolerance, "_v3_hist_db_path", None)
        if raw:
            p = Path(raw)
            return p if p.exists() else None
        hstore = getattr(self.tolerance, "_v3_hist_store", None)
        if hstore is not None and getattr(hstore, "db_path", None) is not None:
            p = Path(hstore.db_path)
            return p if p.exists() else None
        try:
            from ..historical_v3.schema_store import DEFAULT_V3_HIST_DB
            return DEFAULT_V3_HIST_DB if DEFAULT_V3_HIST_DB.is_file() else None
        except Exception:
            return None

    def _analysis_cache_key(
        self,
        step_path: Path,
        *,
        profile_id: str,
        customer_id: str | None,
        reference_source_mode: str | None = None,
    ) -> tuple[str, int, int, str, str, str, int, int, int]:
        resolved_str, mtime_ns, size = _step_file_key(step_path)
        p_ref_ver, g_ref_ver = self.store.get_ref_state_version(profile_id)
        h_mtime = _sqlite_mtime_ns(self._current_hist_db_path())
        return (
            resolved_str,
            mtime_ns,
            size,
            str(profile_id or ""),
            str(customer_id or ""),
            str(reference_source_mode or ""),
            p_ref_ver,
            g_ref_ver,
            h_mtime,
        )

    def _lookup_analysis_cache(
        self,
        analysis_key: tuple[Any, ...],
    ) -> dict[str, Any] | None:
        now = time.monotonic()
        with self._cache_lock:
            entry = self._analysis_payload_cache.get(analysis_key)
            if entry is None:
                return None
            ts, payload = entry
            if (now - ts) > self._ANALYSIS_CACHE_TTL_SEC:
                self._analysis_payload_cache.pop(analysis_key, None)
                return None
            self._analysis_payload_cache.move_to_end(analysis_key)
            return payload

    def _store_analysis_cache(
        self,
        analysis_key: tuple[Any, ...],
        payload: dict[str, Any],
    ) -> None:
        now = time.monotonic()
        with self._cache_lock:
            stale = [
                k for k in self._analysis_payload_cache
                if k[0] == analysis_key[0]
                and k[3] == analysis_key[3]
                and k[4] == analysis_key[4]
                and k != analysis_key
            ]
            for sk in stale:
                self._analysis_payload_cache.pop(sk, None)
            self._analysis_payload_cache[analysis_key] = (now, copy.deepcopy(payload))
            self._analysis_payload_cache.move_to_end(analysis_key)
            while len(self._analysis_payload_cache) > self._ANALYSIS_CACHE_MAX:
                self._analysis_payload_cache.popitem(last=False)

    def _geom_disk_file(self, shape_key: tuple[str, int, int]) -> Path:
        digest = hashlib.sha1(
            f"{shape_key[0]}|{shape_key[1]}|{shape_key[2]}|{self._GEOM_CACHE_SCHEMA_VER}".encode(
                "utf-8", errors="ignore"
            )
        ).hexdigest()
        return self._geom_cache_dir / f"geom_{digest}.json"

    def _read_geom_disk_cache(self, shape_key: tuple[str, int, int]) -> dict[str, Any] | None:
        disk_path = self._geom_disk_file(shape_key)
        if not disk_path.is_file():
            return None
        try:
            data = json.loads(disk_path.read_text(encoding="utf-8"))
            if (
                isinstance(data, dict)
                and data.get("schema_version") == self._GEOM_CACHE_SCHEMA_VER
                and isinstance(data.get("analysis"), dict)
                and isinstance(data["analysis"].get("intents"), list)
            ):
                return data
        except Exception:
            return None
        return None

    def _write_geom_disk_cache(self, shape_key: tuple[str, int, int], bundle: dict[str, Any]) -> None:
        try:
            self._geom_cache_dir.mkdir(parents=True, exist_ok=True)
            disk_path = self._geom_disk_file(shape_key)
            tid = threading.get_ident()
            tmp_path = disk_path.with_suffix(f".{tid}.tmp")
            tmp_path.write_text(
                json.dumps(bundle, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(str(tmp_path), str(disk_path))
            self._prune_geom_disk_cache()
        except Exception:
            pass

    def _comp_sim_disk_file(self, shape_key: tuple[str, int, int], h_path_str: str, h_mtime: int) -> Path:
        digest = hashlib.sha1(
            f"{shape_key[0]}|{shape_key[1]}|{shape_key[2]}|{h_path_str}|{h_mtime}|{self._GEOM_CACHE_SCHEMA_VER}".encode(
                "utf-8", errors="ignore"
            )
        ).hexdigest()
        return self._geom_cache_dir / f"csim_{digest}.json"

    def _read_comp_sim_disk_cache(
        self,
        shape_key: tuple[str, int, int],
        h_path_str: str,
        h_mtime: int,
    ) -> dict[str, Any] | None:
        disk_path = self._comp_sim_disk_file(shape_key, h_path_str, h_mtime)
        if not disk_path.is_file():
            return None
        try:
            data = json.loads(disk_path.read_text(encoding="utf-8"))
            if (
                isinstance(data, dict)
                and data.get("schema_version") == self._GEOM_CACHE_SCHEMA_VER
                and isinstance(data.get("company_similar"), list)
                and isinstance(data.get("hist_priors"), dict)
            ):
                return data
        except Exception:
            return None
        return None

    def _write_comp_sim_disk_cache(
        self,
        shape_key: tuple[str, int, int],
        h_path_str: str,
        h_mtime: int,
        *,
        hist_priors: dict[str, Any],
        company_similar: list[dict[str, Any]],
    ) -> None:
        try:
            self._geom_cache_dir.mkdir(parents=True, exist_ok=True)
            disk_path = self._comp_sim_disk_file(shape_key, h_path_str, h_mtime)
            tid = threading.get_ident()
            tmp_path = disk_path.with_suffix(f".{tid}.tmp")
            tmp_path.write_text(
                json.dumps(
                    {
                        "schema_version": self._GEOM_CACHE_SCHEMA_VER,
                        "hist_priors": hist_priors,
                        "company_similar": company_similar,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=str,
                ),
                encoding="utf-8",
            )
            os.replace(str(tmp_path), str(disk_path))
            self._prune_geom_disk_cache()
        except Exception:
            pass

    def _apply_disk_file(self, apply_key: tuple[Any, ...]) -> Path:
        raw = "|".join(str(x) for x in apply_key)
        digest = hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()
        return self._geom_cache_dir / f"apply_{digest}.json"

    def _read_apply_disk_cache(self, apply_key: tuple[Any, ...]) -> dict[str, Any] | None:
        disk_path = self._apply_disk_file(apply_key)
        if not disk_path.is_file():
            return None
        try:
            data = json.loads(disk_path.read_text(encoding="utf-8"))
            if (
                isinstance(data, dict)
                and data.get("schema_version") == self._GEOM_CACHE_SCHEMA_VER
                and isinstance(data.get("payload"), dict)
            ):
                return data["payload"]
        except Exception:
            return None
        return None

    def _write_apply_disk_cache(self, apply_key: tuple[Any, ...], payload: dict[str, Any]) -> None:
        try:
            self._geom_cache_dir.mkdir(parents=True, exist_ok=True)
            disk_path = self._apply_disk_file(apply_key)
            tid = threading.get_ident()
            tmp_path = disk_path.with_suffix(f".{tid}.tmp")
            tmp_path.write_text(
                json.dumps(
                    {"schema_version": self._GEOM_CACHE_SCHEMA_VER, "payload": payload},
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=str,
                ),
                encoding="utf-8",
            )
            os.replace(str(tmp_path), str(disk_path))
            self._prune_geom_disk_cache()
        except Exception:
            pass

    def _prune_geom_disk_cache(self) -> None:
        try:
            json_files = [p for p in self._geom_cache_dir.glob("*.json") if not p.name.endswith(".tmp")]
            if len(json_files) > self._GEOM_DISK_CACHE_MAX_FILES:
                json_files.sort(key=lambda p: p.stat().st_mtime_ns)
                for old in json_files[: len(json_files) - int(self._GEOM_DISK_CACHE_MAX_FILES * 0.85)]:
                    try:
                        old.unlink(missing_ok=True)
                    except OSError:
                        pass
        except Exception:
            pass

    def _apply_cache_key(
        self,
        step_path: Path,
        drawing_ref: str,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
    ) -> tuple[Any, ...]:
        resolved_str, mtime_ns, size = _step_file_key(step_path)
        profile = self.store.get_profile(profile_id)
        display_format = str(profile.get("tolerance_display_format") or "LIMITS")
        eff_mode = str(profile.get("reference_source_mode") or "COMPANY_ONLY").strip().upper()
        use_personal = eff_mode in ("PERSONAL_ONLY", "BOTH")
        demo_ver = 0
        if use_personal and self.store.has_demonstration_rules(profile_id, customer_id=customer_id):
            p_ver, _ = self.store.get_ref_state_version(profile_id)
            demo_ver = p_ver
        h_mtime = _sqlite_mtime_ns(self._current_hist_db_path())
        return (
            resolved_str,
            mtime_ns,
            size,
            str(drawing_ref or "").strip(),
            display_format,
            h_mtime,
            demo_ver,
            self._GEOM_CACHE_SCHEMA_VER,
            "v5.7.0_sz_blind6",
        )

    def is_company_apply_cached(
        self,
        step_path: Path,
        drawing_ref: str,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
    ) -> bool:
        """Fast thread-safe check for whether company rule mapping is in RAM or persistent disk cache."""
        key = self._apply_cache_key(
            step_path,
            drawing_ref,
            profile_id=profile_id,
            customer_id=customer_id,
        )
        with self._cache_lock:
            if key in self._apply_payload_cache:
                return True
        return self._apply_disk_file(key).is_file()

    def is_analysis_cached(
        self,
        step_path: Path,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        reference_source_mode: str | None = None,
    ) -> bool:
        """Fast thread-safe check for RAM payload cache OR zero-OCC persistent 3D geometry disk cache."""
        key = self._analysis_cache_key(
            step_path,
            profile_id=profile_id,
            customer_id=customer_id,
            reference_source_mode=reference_source_mode,
        )
        if self._lookup_analysis_cache(key) is not None:
            return True
        shape_key = _step_file_key(step_path)
        if not self._geom_disk_file(shape_key).is_file():
            return False
        profile = self.store.get_profile(profile_id)
        eff_mode = str(reference_source_mode or profile.get("reference_source_mode") or "COMPANY_ONLY").strip().upper()
        if eff_mode == "COMPANY_ONLY":
            return True
        if not self.store.has_demonstration_rules(profile_id, customer_id=customer_id):
            return True
        with self._cache_lock:
            return shape_key in self._shape_cache

    def is_mesh_cached(
        self,
        step_path: Path,
        *,
        linear_deflection: float | None = None,
    ) -> bool:
        """Fast thread-safe check for whether an up-to-date face mesh is in RAM or persistent disk cache."""
        shape_key = _step_file_key(step_path)
        with self._cache_lock:
            defl = (
                round(float(linear_deflection), 4)
                if linear_deflection is not None
                else self._mesh_default_defl.get(shape_key)
            )
            if defl is not None and (*shape_key, defl) in self._mesh_cache:
                return True
        if linear_deflection is not None:
            return self._mesh_disk_file_for_defl(shape_key, round(float(linear_deflection), 4)).is_file()
        return self._mesh_auto_meta_file(shape_key).is_file()

    def invalidate_analysis_cache(
        self,
        *,
        profile_id: str | None = None,
        step_path: Path | None = None,
    ) -> int:
        """Evict cached analysis payloads matching optional profile_id / step_path filter."""
        resolved_filter = str(Path(step_path).resolve()) if step_path is not None else None
        profile_filter = str(profile_id) if profile_id is not None else None
        with self._cache_lock:
            to_drop = [
                k for k in self._analysis_payload_cache
                if (resolved_filter is None or k[0] == resolved_filter)
                and (profile_filter is None or k[3] == profile_filter)
            ]
            for k in to_drop:
                self._analysis_payload_cache.pop(k, None)
            return len(to_drop)

    def get_cached_shape_and_aag(self, step_path: Path) -> tuple[Any, BRepAAG] | None:
        """Thread-safe lookup of `(shape, aag)` from the LRU `_shape_cache`."""
        shape_key = _step_file_key(step_path)
        with self._cache_lock:
            cached = self._shape_cache.get(shape_key)
            if cached is None:
                return None
            self._shape_cache.move_to_end(shape_key)
            return (cached[0], cached[1])

    def _ensure_shape_loaded(
        self,
        step_path: Path,
        *,
        force_refresh: bool = False,
    ) -> tuple[tuple[str, int, int], Any, BRepAAG, dict[str, Any]]:
        """Thread-safe LRU loader with per-key lock so concurrent requests never double-parse."""
        shape_key = _step_file_key(step_path)
        if not force_refresh:
            with self._cache_lock:
                cached = self._shape_cache.get(shape_key)
                if cached is not None:
                    self._shape_cache.move_to_end(shape_key)
                    return shape_key, cached[0], cached[1], cached[2]

        lock_box = self._get_key_lock(("shape", shape_key))
        with lock_box.lock:
            if not force_refresh:
                with self._cache_lock:
                    cached = self._shape_cache.get(shape_key)
                    if cached is not None:
                        self._shape_cache.move_to_end(shape_key)
                        return shape_key, cached[0], cached[1], cached[2]

            shape = load_step(shape_key[0])
            if shape is None or shape.IsNull():
                raise ValueError(f"無法解析 STEP 模型：{Path(step_path).name}")
            aag = BRepAAG(shape)
            analysis = build_v3_analysis(shape, aag=aag)
            with self._cache_lock:
                stale_keys = [k for k in self._shape_cache if k[0] == shape_key[0] and k != shape_key]
                for sk in stale_keys:
                    self._shape_cache.pop(sk, None)
                self._shape_cache[shape_key] = (shape, aag, analysis)
                self._shape_cache.move_to_end(shape_key)
                while len(self._shape_cache) > self._SHAPE_CACHE_MAX:
                    self._shape_cache.popitem(last=False)
            return shape_key, shape, aag, analysis

    def _mesh_disk_file_for_defl(self, shape_key: tuple[str, int, int], defl_rounded: float) -> Path:
        digest = hashlib.sha1(
            f"{shape_key[0]}|{shape_key[1]}|{shape_key[2]}|{defl_rounded:.4f}".encode("utf-8", errors="ignore")
        ).hexdigest()
        return self._mesh_cache_dir / f"{digest}.json"

    def _mesh_auto_meta_file(self, shape_key: tuple[str, int, int]) -> Path:
        digest = hashlib.sha1(
            f"{shape_key[0]}|{shape_key[1]}|{shape_key[2]}|auto".encode("utf-8", errors="ignore")
        ).hexdigest()
        return self._mesh_cache_dir / f"{digest}.meta.json"

    def _read_mesh_disk_cache(
        self,
        shape_key: tuple[str, int, int],
        linear_deflection: float | None,
    ) -> tuple[float, dict[str, Any]] | None:
        try:
            if linear_deflection is not None:
                defl_rounded = round(float(linear_deflection), 4)
                disk_path = self._mesh_disk_file_for_defl(shape_key, defl_rounded)
                if disk_path.is_file():
                    data = json.loads(disk_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and "positions" in data and "face_ranges" in data:
                        return (defl_rounded, data)
                return None

            meta_path = self._mesh_auto_meta_file(shape_key)
            if not meta_path.is_file():
                return None
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict) or "defl" not in meta:
                return None
            defl_rounded = round(float(meta["defl"]), 4)
            disk_path = self._mesh_disk_file_for_defl(shape_key, defl_rounded)
            if not disk_path.is_file():
                return None
            data = json.loads(disk_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "positions" in data and "face_ranges" in data:
                return (defl_rounded, data)
        except Exception:
            return None
        return None

    def _write_mesh_disk_cache(
        self,
        shape_key: tuple[str, int, int],
        defl_rounded: float,
        payload: dict[str, Any],
        *,
        is_default: bool,
    ) -> None:
        try:
            self._mesh_cache_dir.mkdir(parents=True, exist_ok=True)
            disk_path = self._mesh_disk_file_for_defl(shape_key, defl_rounded)
            tid = threading.get_ident()
            tmp_path = disk_path.with_suffix(f".{tid}.tmp")
            tmp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(str(tmp_path), str(disk_path))
            if is_default:
                meta_path = self._mesh_auto_meta_file(shape_key)
                meta_tmp = meta_path.with_suffix(f".{tid}.tmp")
                meta_tmp.write_text(
                    json.dumps({"defl": defl_rounded, "mesh_file": disk_path.name}, separators=(",", ":")),
                    encoding="utf-8",
                )
                os.replace(str(meta_tmp), str(meta_path))
            # Bounded disk cache pruning
            json_files = [p for p in self._mesh_cache_dir.glob("*.json") if not p.name.endswith(".tmp")]
            if len(json_files) > self._MESH_DISK_CACHE_MAX_FILES * 2:
                json_files.sort(key=lambda p: p.stat().st_mtime_ns)
                for old in json_files[: len(json_files) - self._MESH_DISK_CACHE_MAX_FILES]:
                    try:
                        old.unlink(missing_ok=True)
                    except OSError:
                        pass
        except Exception:
            pass

    def load_and_analyse(
        self,
        step_path: Path,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        reference_source_mode: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        analysis_key = self._analysis_cache_key(
            step_path,
            profile_id=profile_id,
            customer_id=customer_id,
            reference_source_mode=reference_source_mode,
        )
        if not force_refresh:
            cached = self._lookup_analysis_cache(analysis_key)
            if cached is not None:
                return copy.deepcopy(cached)

        lock_box = self._get_key_lock(("analysis", analysis_key))
        with lock_box.lock:
            if not force_refresh:
                cached = self._lookup_analysis_cache(analysis_key)
                if cached is not None:
                    return copy.deepcopy(cached)

            payload = self._compute_analysis_payload(
                step_path,
                profile_id=profile_id,
                customer_id=customer_id,
                reference_source_mode=reference_source_mode,
                force_refresh=force_refresh,
            )
            final_key = self._analysis_cache_key(
                step_path,
                profile_id=profile_id,
                customer_id=customer_id,
                reference_source_mode=reference_source_mode,
            )
            self._store_analysis_cache(final_key, payload)
            return copy.deepcopy(payload)

    def _compute_analysis_payload(
        self,
        step_path: Path,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        reference_source_mode: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        # Respect engineer's reference_source_mode preference (Default: COMPANY_ONLY)
        profile = self.store.get_profile(profile_id)
        eff_ref_mode = str(reference_source_mode or profile.get("reference_source_mode") or "COMPANY_ONLY").strip().upper()
        if eff_ref_mode not in ("COMPANY_ONLY", "PERSONAL_ONLY", "BOTH"):
            eff_ref_mode = "COMPANY_ONLY"
        use_company = eff_ref_mode in ("COMPANY_ONLY", "BOTH")
        use_personal = eff_ref_mode in ("PERSONAL_ONLY", "BOTH")

        shape_key = _step_file_key(step_path)
        geom_bundle = None if force_refresh else self._read_geom_disk_cache(shape_key)
        aag: BRepAAG | None = None
        cyls_merged: list[LogicalCylinder] | None = None
        cached_is_open_inlet: bool | None = None
        cached_rec_section: tuple[bool, str] | None = None
        aag_size: Any = None

        if geom_bundle is not None:
            analysis = copy.deepcopy(geom_bundle["analysis"])
            aag_size = geom_bundle.get("aag_size") or (analysis.get("aag_summary") or {}).get("size")
            cached_is_open_inlet = bool(geom_bundle.get("is_open_inlet_cover_3d", False))
            cached_rec_section = (
                bool(geom_bundle.get("recommended_include_section", False)),
                str(geom_bundle.get("recommended_section_reason") or ""),
            )
            fam = str(analysis["classification"].get("part_family") or "GENERAL")
            demo_rules = (
                self.store.list_demonstration_rules(
                    profile_id=profile_id, customer_id=customer_id, part_family=fam
                )
                if use_personal
                else []
            )
            if demo_rules:
                _, _, aag, raw_ana = self._ensure_shape_loaded(step_path, force_refresh=force_refresh)
                analysis = copy.deepcopy(raw_ana)
                aag_size = aag.size
        else:
            shape_key, _, aag, raw_ana = self._ensure_shape_loaded(step_path, force_refresh=force_refresh)
            analysis = copy.deepcopy(raw_ana)
            aag_size = aag.size
            cyls_merged = merge_logical_cylinders(aag)
            cached_is_open_inlet = _compute_is_open_inlet_cover_3d(aag, analysis, cyls_merged)
            cached_rec_section = _compute_recommended_include_section(aag, analysis, cyls_merged)
            self._write_geom_disk_cache(
                shape_key,
                {
                    "schema_version": self._GEOM_CACHE_SCHEMA_VER,
                    "analysis": raw_ana,
                    "aag_size": list(aag.size),
                    "is_open_inlet_cover_3d": cached_is_open_inlet,
                    "recommended_include_section": cached_rec_section[0],
                    "recommended_section_reason": cached_rec_section[1],
                },
            )
            fam = str(analysis["classification"].get("part_family") or "GENERAL")
            demo_rules = (
                self.store.list_demonstration_rules(
                    profile_id=profile_id, customer_id=customer_id, part_family=fam
                )
                if use_personal
                else []
            )

        # Attach personalized/customer selection habits + empirical company historical priors
        habits = self.store.get_habit_defaults(profile_id, fam, customer_id=customer_id) if use_personal else {}
        hist_priors: dict[str, dict[str, Any]] = {}
        h_db_path = self._current_hist_db_path() if use_company else None
        h_path_str = str(h_db_path.resolve()) if h_db_path is not None else ""
        h_mtime = _sqlite_mtime_ns(h_db_path) if h_db_path is not None else 0
        cached_comp_sim = (
            None
            if (force_refresh or not use_company or not h_path_str)
            else self._read_comp_sim_disk_cache(shape_key, h_path_str, h_mtime)
        )
        hstore = None
        if cached_comp_sim is not None:
            hist_priors = copy.deepcopy(cached_comp_sim["hist_priors"])
        elif use_company:
            hstore = self.tolerance._get_v3_hist_store()
            if hstore is not None:
                try:
                    hist_fams = _AAG_TO_HIST_FAMILIES.get(fam)
                    hist_priors = hstore.get_selection_priors(hist_fams)
                    if not hist_priors and hist_fams:
                        hist_priors = hstore.get_selection_priors(None)
                except Exception:
                    hist_priors = {}

        # Transfer saved engineer/customer Learn-by-Demonstration rules via AAG face signatures
        matched_demos = match_demonstration_rules(aag, demo_rules) if (aag is not None and demo_rules) else []
        demo_intents: list[dict[str, Any]] = []
        for dm in matched_demos:
            v_intent = _make_verified_intent(
                intent_id=dm["intent_id"],
                name=dm["name"],
                category="demonstrated",
                source_layer="DEMONSTRATED_RULE",
                feature_family=dm["feature_family"],
                measurement_role=dm["measurement_role"],
                dim_type=dm["dim_type"],
                nominal_value=dm["nominal_value"],
                unit=dm["unit"],
                prefix=dm.get("prefix", ""),
                face_ids=dm["face_ids"],
                p1_3d=dm["p1_3d"],
                p2_3d=dm["p2_3d"],
                display_geometry=dm["display_geometry"],
                axis_dir=dm.get("axis_dir"),
                center_3d=dm.get("axis_origin"),
                radius=dm.get("radius"),
                priority=99,
                canonical_frame=analysis.get("canonical_frame"),
                extra={
                    "default_selected": True,
                    "demonstration_rule_id": dm["demonstration_rule_id"],
                    "demonstration_similarity": dm["demonstration_similarity"],
                    "demonstration_source_part": dm["demonstration_source_part"],
                    "inherited_tolerance_config": dm.get("inherited_tolerance_config"),
                    "inherited_fit_function": dm.get("inherited_fit_function", "AUTO"),
                    "selection_reason": {
                        "auto_selected": True,
                        "score": round(float(dm.get("demonstration_similarity") or 0.95), 3),
                        "source": "DEMONSTRATED_RULE",
                        "badge": f"示範學習 ({dm.get('demonstration_source_part') or '已記憶'})",
                        "detail": "依工程師先前 3D 點面示範的 AAG 拓樸指紋自動匹配並勾選",
                    },
                },
            )
            if dm.get("inherited_view") in (v_intent.get("supported_views") or []):
                v_intent["preferred_view"] = dm["inherited_view"]
            if dm.get("inherited_side"):
                v_intent["default_side"] = dm["inherited_side"]
            demo_intents.append(v_intent)

        # Bayesian Historical-Prior + Engineer/Customer Habit Auto-Selection
        # Pass 1: score every intent transparently (posterior, caps, badges).
        # Pass 2: select cleanly in core-geometry priority order with deduplication
        #         (no oblique wall spikes, no single-hole duplicates already covered by a hole pattern,
        #         no duplicate (dim_type, nominal±0.05, axis), and core envelope/pattern floor).
        enriched_intents = list(demo_intents)
        raw_intents_list = list(analysis["intents"])
        cls_ana = analysis.get("classification") or {}
        p_ax_ana_raw = cls_ana.get("primary_axis")
        p_ax_ana = (
            (float(p_ax_ana_raw[0]), float(p_ax_ana_raw[1]), float(p_ax_ana_raw[2]))
            if (p_ax_ana_raw and len(p_ax_ana_raw) == 3)
            else None
        )
        dom_od_id, dom_od_ax = _detect_dominant_circular_envelope(raw_intents_list, aag_size)
        rot_env_ax = p_ax_ana if fam in ("IMPELLER_BLADE", "CASING_RING", "SHAFT") else dom_od_ax
        if rot_env_ax is None and dom_od_ax is not None:
            rot_env_ax = dom_od_ax
        axial_env_role = _axial_overall_role_for_axis(rot_env_ax)

        # Collect B-Rep face_ids already covered by PATTERN_HOLE_DIAMETER / HOLE_PATTERN_DIAMETER intents so cold-start
        # does not redundantly auto-pick individual holes inside the same pattern.
        pattern_hole_face_ids: set[str] = set()
        for it in raw_intents_list:
            if str(it.get("measurement_role") or "").upper() in ("PATTERN_HOLE_DIAMETER", "HOLE_PATTERN_DIAMETER"):
                for fid in it.get("face_ids") or ():
                    pattern_hole_face_ids.add(str(fid))

        scored_entries: list[dict[str, Any]] = []
        any_personal_signal = False
        for idx_i, it in enumerate(raw_intents_list):
            role = str(it.get("measurement_role") or "")
            role_u = role.upper()
            dim_type = str(it.get("dim_type") or "LINEAR").upper()
            priority = int(it.get("priority", 0))
            h = habits.get(role)

            # 1. Empirical company historical prior from CORE_MECHANICAL drawings
            matched_prior: dict[str, Any] | None = None
            matched_prior_role = ""
            if hist_priors:
                for hr in _target_hist_roles(dim_type, role):
                    pr = hist_priors.get(hr)
                    if pr and (matched_prior is None or pr["presence_rate"] > matched_prior["presence_rate"]):
                        matched_prior = pr
                        matched_prior_role = hr

            if matched_prior is not None:
                p_hist = float(matched_prior["presence_rate"])
                cpk_boost = 0.08 if int(matched_prior.get("cpk_count", 0)) > 0 else 0.0
                base_p = max(p_hist, 0.56) if priority >= 88 else p_hist
                p0 = min(0.95, base_p + cpk_boost)
                hist_cap = max(1, min(4, int(math.ceil(float(matched_prior.get("avg_per_dwg", 1.5))))))
            else:
                p_hist = 0.65 if priority >= 84 else 0.25
                cpk_boost = 0.0
                p0 = p_hist
                hist_cap = 2 if priority >= 84 else 1

            # 2. Engineer personal + customer-scoped habit counts
            u_sel = int(h["selected_count"]) if h else 0
            u_shown = int(h["shown_count"]) if h else 0
            c_sel = int(h.get("customer_selected_count", 0)) if h else 0
            c_shown = int(h.get("customer_shown_count", 0)) if h else 0

            # 3. Bayesian smooth posterior blending
            w_hist = 2.0
            posterior = (w_hist * p0 + float(u_sel) + 1.5 * float(c_sel)) / (
                w_hist + float(u_shown) + 1.5 * float(c_shown)
            )
            posterior = round(min(1.0, max(0.0, posterior)), 3)

            if h and (c_sel > 0 or u_sel > 0):
                role_cap = max(1, min(6, int(math.ceil(float(h.get("avg_instances", 1.0))))))
            else:
                role_cap = hist_cap

            has_personal_signal = (u_shown > 0 or c_shown > 0)
            if has_personal_signal:
                any_personal_signal = True

            # Universal core geometry priority tier (zero model/part-name assumptions):
            #   Tier 0: Primary outer envelope (dominant circular OD + axial height, OR prismatic W x H x D)
            #   Tier 1: All hole patterns (N x Ø + PCD / Pitch / Angle)
            #   Tier 2: Primary bores, stepped bosses, axial heights, orthogonal wall thicknesses, radial slot angles
            #   Tier 3: All remaining secondary features
            iid_s = str(it.get("intent_id") or "")
            if dom_od_id is not None or fam in ("IMPELLER_BLADE", "SHAFT"):
                is_tier0 = (
                    (dom_od_id is not None and iid_s == dom_od_id)
                    or role_u in ("REVOLVED_ENVELOPE_OD", "SHAFT_OVERALL_LENGTH", "ANNULAR_OVERALL_HEIGHT")
                    or (role_u == axial_env_role)
                )
            else:
                is_tier0 = role_u in ("OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y", "OVERALL_DEPTH_Z")

            if is_tier0:
                core_tier = 0
            elif role_u in (
                "PATTERN_HOLE_DIAMETER",
                "HOLE_PATTERN_DIAMETER",
                "HOLE_PATTERN_PCD",
                "HOLE_PATTERN_PITCH",
                "HOLE_PATTERN_ANGLE",
                "INTERNAL_CUTOUT_WINDOW",
                "EDGE_U_SLOT_WIDTH",
                "DATUM_Z_STEP",
            ):
                core_tier = 1
            elif role_u in (
                "ANNULAR_INNER_DIAMETER",
                "ANNULAR_OUTER_DIAMETER",
                "BOSS_DIAMETER",
                "ANNULAR_AXIAL_HEIGHT",
                "PLANAR_WALL_THICKNESS",
                "RADIAL_SLOT_WIDTH_ANGLE",
                "RADIAL_SLOT_HALF_ANGLE",
            ):
                core_tier = 2
            else:
                core_tier = 3

            # Build transparent human-readable selection_reason badge
            if c_shown > 0:
                src_tag = "CUSTOMER_HABIT"
                badge = f"客戶習慣 {c_sel}/{c_shown}"
            elif u_shown > 0:
                src_tag = "PERSONAL_HABIT"
                badge = f"個人習慣 {u_sel}/{u_shown}"
            elif matched_prior is not None:
                src_tag = "COMPANY_HISTORY"
                pct = int(round(p_hist * 100))
                cpk_txt = " · CPK" if int(matched_prior.get("cpk_count", 0)) > 0 else ""
                badge = f"歷史圖常標 {pct}%{cpk_txt}"
            else:
                src_tag = "CORE_FALLBACK"
                badge = "核心特徵"

            detail_parts: list[str] = []
            if matched_prior is not None:
                detail_parts.append(
                    f"歷史圖庫 {matched_prior['drawing_count']}/{matched_prior['total_drawings']} 張 "
                    f"({int(round(p_hist * 100))}%, {matched_prior_role})"
                )
            if u_shown > 0:
                detail_parts.append(f"個人出圖 {u_sel}/{u_shown}")
            if c_shown > 0:
                detail_parts.append(f"該客戶 {c_sel}/{c_shown}")

            scored_entries.append({
                "idx": idx_i,
                "it": it,
                "role": role,
                "role_u": role_u,
                "dim_type": dim_type,
                "priority": priority,
                "habit": h,
                "matched_prior": matched_prior,
                "p_hist": p_hist,
                "posterior": posterior,
                "role_cap": role_cap,
                "core_tier": core_tier,
                "src_tag": src_tag,
                "badge": badge,
                "detail_parts": detail_parts,
                "auto_checked": False,
            })

        # Pass 2: Pick cleanly with deduplication & core geometry guarantees (cold-start cap = 10..12, personal = 14)
        n_core_t1 = sum(1 for e in scored_entries if e["core_tier"] == 1)
        max_total_cap = 14 if any_personal_signal else (12 if n_core_t1 >= 4 else 10)
        pick_order = sorted(
            scored_entries,
            key=lambda e: (
                e["core_tier"] if not any_personal_signal else (0 if e["core_tier"] == 0 else 1),
                -e["posterior"],
                -e["priority"],
                e["idx"],
            ),
        )
        role_picked_counts: dict[str, int] = {}
        total_auto_picked = 0
        picked_diams: list[tuple[float, tuple[float, float, float] | None]] = []
        picked_linears: list[tuple[float, tuple[float, float, float] | None]] = []
        picked_angulars: list[tuple[str, float, int]] = []

        for entry in pick_order:
            if total_auto_picked >= max_total_cap:
                break
            it = entry["it"]
            role = entry["role"]
            role_u = entry["role_u"]
            dim_type = entry["dim_type"]
            nom = round(float(it.get("nominal_value") or 0.0), 4)
            ax_v = _intent_axis_vec(it)

            # GAP-05 / GAP-04: Never clutter blind cold-start drawings with opt-out micro-features
            # (shallow recesses, fine axial steps <1.5mm, phase offsets) unless taught via personal habit.
            if bool(it.get("cold_start_opt_out")) and not entry.get("habit"):
                continue
            # P0-1: Never auto-select oblique non-orthogonal planar walls/spans
            if _is_oblique_planar_span(it):
                continue
            # P0-3: Never auto-select redundant rectangular envelopes perpendicular to a circular axis
            if _is_rotational_redundant_rect_envelope(it, None, rot_env_ax):
                continue
            # P0-2: Skip single-hole diameters whose B-Rep faces are already covered by a HOLE_PATTERN_DIAMETER
            if (
                dim_type == "DIAMETER"
                and role_u in ("HOLE_DIAMETER", "INNER_DIAMETER", "BORE_DIAMETER")
                and int(it.get("pattern_count") or 1) <= 1
                and pattern_hole_face_ids
            ):
                fids_cur = {str(fid) for fid in (it.get("face_ids") or ())}
                if fids_cur and fids_cur.issubset(pattern_hole_face_ids):
                    continue
            # P0-2: Deduplicate identical (dim_type, nominal±0.05, axis)
            if dim_type == "DIAMETER":
                if any(
                    abs(nom - pn) <= 0.05
                    and (
                        ax_v is None
                        or pax is None
                        or abs(ax_v[0] * pax[0] + ax_v[1] * pax[1] + ax_v[2] * pax[2]) >= 0.94
                    )
                    for pn, pax in picked_diams
                ):
                    continue
            elif dim_type == "LINEAR":
                if ax_v is not None and any(
                    pax is not None
                    and abs(ax_v[0] * pax[0] + ax_v[1] * pax[1] + ax_v[2] * pax[2]) >= 0.94
                    and abs(nom - pn) <= 0.05
                    for pn, pax in picked_linears
                ):
                    continue
            elif dim_type == "ANGULAR":
                it_pat_cur = int(it.get("pattern_count") or 1)
                if any(pr == role_u and abs(nom - pn) <= 0.25 and pp == it_pat_cur for pr, pn, pp in picked_angulars):
                    continue

            used_in_role = role_picked_counts.get(role, 0)
            core_tier = entry["core_tier"]
            eff_role_cap = (
                max(entry["role_cap"], 3 if core_tier == 1 else 2)
                if (not any_personal_signal and core_tier in (0, 1))
                else entry["role_cap"]
            )
            eligible = (
                (not any_personal_signal and core_tier in (0, 1))
                or entry["posterior"] >= 0.52
            )
            if eligible and used_in_role < eff_role_cap:
                entry["auto_checked"] = True
                role_picked_counts[role] = used_in_role + 1
                total_auto_picked += 1
                if dim_type == "DIAMETER":
                    picked_diams.append((nom, ax_v))
                elif dim_type == "LINEAR":
                    picked_linears.append((nom, ax_v))
                elif dim_type == "ANGULAR":
                    picked_angulars.append((role_u, nom, int(it.get("pattern_count") or 1)))

        for entry in scored_entries:
            it = entry["it"]
            h = entry["habit"]
            auto_checked = entry["auto_checked"]
            matched_prior = entry["matched_prior"]
            enriched = dict(it)
            enriched["habit"] = h
            enriched["default_selected"] = auto_checked
            enriched["selection_reason"] = {
                "auto_selected": auto_checked,
                "score": entry["posterior"],
                "source": entry["src_tag"],
                "badge": entry["badge"],
                "detail": " · ".join(entry["detail_parts"]) or "核心幾何優先度兜底",
                "historical_presence_rate": round(entry["p_hist"], 3) if matched_prior else None,
            }
            if h and h.get("preferred_view") in (it.get("supported_views") or []):
                enriched["preferred_view"] = h["preferred_view"]
            if h and h.get("preferred_side"):
                enriched["default_side"] = h["preferred_side"]
            enriched_intents.append(enriched)

        personal_similar = (
            self.store.find_similar_drawings(
                analysis["structural_signature"],
                profile_id=profile_id,
                min_similarity=0.72,
                limit=15,
                include_company_saved=use_company,
                only_company_saved=False,
            )
            if (use_personal or use_company)
            else []
        )
        tagged_similar: list[dict[str, Any]] = []
        cust_sim_cnt = 0
        pers_sim_cnt = 0
        comp_saved_cnt = 0
        for ps in personal_similar:
            tdb = str(ps.get("target_db") or ("customer" if ps.get("customer_id") else "personal"))
            if tdb == "company":
                comp_saved_cnt += 1
                tagged_similar.append({
                    **ps,
                    "source_type": "COMPANY_SAVED_SNAPSHOT",
                    "source_label": "公司精選 V5 參考",
                    "is_current_customer_match": False,
                    "can_apply_clone": True,
                })
                continue
            is_customer_snap = (tdb == "customer") or bool(ps.get("customer_id"))
            is_cust_match = bool(is_customer_snap and customer_id and ps.get("customer_id") == customer_id)
            if is_customer_snap:
                cust_sim_cnt += 1
                cname = str(ps.get("customer_name") or "").strip()
                if not cname or cname == "個人通用":
                    cname = "客戶庫"
                tagged_similar.append({
                    **ps,
                    "source_type": "CUSTOMER_SNAPSHOT",
                    "source_label": f"客戶：{cname}",
                    "is_current_customer_match": is_cust_match,
                    "can_apply_clone": True,
                })
            else:
                pers_sim_cnt += 1
                tagged_similar.append({
                    **ps,
                    "source_type": "PERSONAL_SNAPSHOT",
                    "source_label": "個人參考庫",
                    "is_current_customer_match": False,
                    "can_apply_clone": True,
                })

        # Also query Company Historical Official Drawings (v3_historical_tolerances.db) for cold-start & original-drawing traceability!
        company_similar: list[dict[str, Any]] = []
        if cached_comp_sim is not None:
            company_similar = copy.deepcopy(cached_comp_sim["company_similar"])
        elif hstore is not None:
            try:
                sig = analysis.get("structural_signature") or {}
                bbox_raw = sig.get("sorted_bbox_mm") or sig.get("bbox_sorted") or (analysis.get("aag_summary") or {}).get("size") or []
                bbox_sorted = sorted(float(v) for v in bbox_raw)
                nom_anchors: dict[str, Any] = {
                    "diameters_mm": list(sig.get("diameters_mm") or []),
                    "linears_mm": [],
                    "radii_mm": [],
                    "angles_deg": [],
                }
                if len(bbox_sorted) == 3:
                    d_min, d_mid, d_max = bbox_sorted[0], bbox_sorted[1], bbox_sorted[2]
                    nom_anchors["overall_height"] = d_min
                    nom_anchors["overall_width"] = d_mid
                    nom_anchors["overall_length"] = d_max
                    nom_anchors["aspect_min_max"] = round(d_min / max(d_max, 1e-6), 4)
                    nom_anchors["aspect_mid_max"] = round(d_mid / max(d_max, 1e-6), 4)
                    # Pure 3D geometric structural subtype detection (ZERO filenames!)
                    # Restrict is_thin_sheet_3d to genuine thin stamped sheets/dishes (<= 2.6mm or <= 0.042 aspect)
                    # so 4.7mm molded plastic covers aren't penalized as sheet metal!
                    is_thin_sheet_3d = (
                        fam == "PLATE_HOUSING_BRACKET"
                        and d_min <= 2.8
                        and (d_min / max(d_max, 1e-6)) <= 0.045
                    )
                    is_axial_frame_3d = (
                        fam == "PLATE_HOUSING_BRACKET"
                        and (d_mid / max(d_max, 1e-6)) >= 0.88
                        and d_min >= 14.0
                        and (d_min / max(d_max, 1e-6)) >= 0.16
                    )
                    if cached_is_open_inlet is not None:
                        is_open_inlet_cover_3d = cached_is_open_inlet
                    elif aag is not None:
                        if cyls_merged is None:
                            cyls_merged = merge_logical_cylinders(aag)
                        is_open_inlet_cover_3d = _compute_is_open_inlet_cover_3d(aag, analysis, cyls_merged)
                    else:
                        is_open_inlet_cover_3d = False
                    nom_anchors["is_thin_sheet_3d"] = is_thin_sheet_3d
                    nom_anchors["is_axial_frame_3d"] = is_axial_frame_3d
                    nom_anchors["is_open_inlet_cover_3d"] = is_open_inlet_cover_3d
                cls_cur = analysis.get("classification") or {}
                subfam_cur = str(cls_cur.get("part_subfamily") or "").upper()
                nom_anchors["part_family_3d"] = fam
                if subfam_cur:
                    nom_anchors["part_subfamily_3d"] = subfam_cur
                nom_anchors["is_assembly_3d"] = bool(fam == "ASSEMBLY_MODULE")
                nom_anchors["solid_count"] = int((analysis.get("aag_summary") or {}).get("solid_count") or 1)
                fin_m = cls_cur.get("fin_metrics") or {}
                if isinstance(fin_m, dict) and fin_m.get("fin_count"):
                    nom_anchors["fin_count"] = int(fin_m["fin_count"])
                hole_pat_counts = sorted({
                    int(it["pattern_count"])
                    for it in analysis["intents"]
                    if str(it.get("measurement_role") or "").upper() == "PATTERN_HOLE_DIAMETER"
                    and int(it.get("pattern_count") or 0) >= 2
                })
                if hole_pat_counts:
                    nom_anchors["hole_pattern_counts"] = hole_pat_counts
                nom_anchors["is_rotationally_symmetric"] = bool(
                    cls_cur.get("is_rotationally_symmetric")
                )
                for it in analysis["intents"]:
                    mr = str(it.get("measurement_role") or "").upper()
                    dt = str(it.get("dim_type") or "").upper()
                    nv = float(it.get("nominal_value") or 0.0)
                    if nv <= 0:
                        continue
                    if dt == "DIAMETER":
                        nom_anchors["diameters_mm"].append(nv)
                    elif dt == "LINEAR":
                        nom_anchors["linears_mm"].append(nv)
                    elif fam != "ASSEMBLY_MODULE" and dt == "RADIUS":
                        nom_anchors["radii_mm"].append(nv)
                    elif fam != "ASSEMBLY_MODULE" and dt == "ANGULAR":
                        nom_anchors["angles_deg"].append(nv)
                    if "OUTER_DIAMETER" in mr or "SHAFT_SEGMENT_DIAMETER" in mr or mr == "REVOLVED_ENVELOPE_OD":
                        nom_anchors["outer_diameter"] = max(nom_anchors.get("outer_diameter", 0.0), nv)
                    elif "INNER_DIAMETER" in mr or "BORE" in mr:
                        nom_anchors["inner_diameter"] = max(nom_anchors.get("inner_diameter", 0.0), nv)
                # Round-3 FIX 1: Wire 3D tube_spine bend radii & angles directly into nom_anchors
                # for bent heatpipes so tie-scores break cleanly (#1 Top-1 retrieval!) without
                # polluting multi-solid ASSEMBLY_MODULE scoring.
                ts_info = analysis.get("tube_spine") if fam == "HEATPIPE_TUBE" else None
                if isinstance(ts_info, dict):
                    for br_item in (ts_info.get("bend_radii") or []):
                        br_val = float(br_item.get("radius") or 0.0) if isinstance(br_item, dict) else float(br_item or 0.0)
                        if br_val >= 0.5:
                            nom_anchors["radii_mm"].append(br_val)
                    for ba_item in (ts_info.get("bend_angles") or []):
                        ba_val = float(ba_item.get("angle_deg") or 0.0) if isinstance(ba_item, dict) else float(ba_item or 0.0)
                        if 1.0 <= ba_val <= 179.9:
                            nom_anchors["angles_deg"].append(ba_val)
                hist_fams = _AAG_TO_HIST_FAMILIES.get(subfam_cur) or _AAG_TO_HIST_FAMILIES.get(fam)
                if fam == "PLATE_HOUSING_BRACKET" and not subfam_cur:
                    if nom_anchors.get("is_axial_frame_3d"):
                        hist_fams = ["CASING", "PLATE", "BRACKET"]
                    elif nom_anchors.get("is_open_inlet_cover_3d"):
                        hist_fams = ["COVER", "PLATE", "BRACKET"]
                    else:
                        hist_fams = ["CASING", "PLATE", "BRACKET"]
                find_kwargs: dict[str, Any] = {
                    "part_families": hist_fams,
                    "nominal_anchors": nom_anchors,
                    "limit": 5,
                }
                _find_sig = inspect.signature(hstore.find_similar_company_drawings).parameters
                if "allow_domains" in _find_sig or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in _find_sig.values()
                ):
                    find_kwargs["allow_domains"] = (
                        ["ASSEMBLY_MODULE", "CORE_MECHANICAL"]
                        if fam == "ASSEMBLY_MODULE"
                        else ["CORE_MECHANICAL"]
                    )
                company_similar = hstore.find_similar_company_drawings(**find_kwargs)
                if h_path_str:
                    # Re-read mtime AFTER hstore init/query so _init_schema writes don't skew the disk key!
                    h_mtime_post = _sqlite_mtime_ns(h_db_path)
                    self._write_comp_sim_disk_cache(
                        shape_key,
                        h_path_str,
                        h_mtime_post,
                        hist_priors=hist_priors,
                        company_similar=company_similar,
                    )
            except Exception:
                company_similar = []

        # Universal high-confidence twin tie-breaker (ZERO hardcoded part codes):
        # When >=2 company drawings are virtually identical in 3D geometry (both >= 0.65 and within 0.08 of Top-1),
        # prefer the exact geometric twin whose canonical base code matches the uploaded STEP filename/parent folder
        # or STEP PRODUCT header. Never promotes low-similarity (< 0.65) or geometrically mismatched candidates!
        if len(company_similar) >= 2:
            try:
                top1_sim = float(company_similar[0].get("similarity") or 0.0)
                if top1_sim >= 0.65:
                    sp_p = Path(step_path)
                    # Build context string from filename + parent batch dir (for _full_assembly OR single-part batch)
                    ctx_parts = [sp_p.stem.upper()]
                    _is_full_assy_file = sp_p.stem.lower() in ("_full_assembly", "__full_assembly__")
                    _is_single_part_batch = False
                    if not _is_full_assy_file and sp_p.parent.name == "_parts":
                        try:
                            _sibs = [
                                p for p in sp_p.parent.glob("*.stp")
                                if p.stem.lower() not in ("_full_assembly", "__full_assembly__")
                            ]
                            _is_single_part_batch = len(_sibs) <= 1
                        except Exception:
                            _is_single_part_batch = False
                    if (_is_full_assy_file or _is_single_part_batch) and sp_p.parent.parent:
                        ctx_parts.append(sp_p.parent.parent.name.upper())
                    try:
                        from .surface_zones_v5 import parse_step_product_and_color_summary
                        pmeta = parse_step_product_and_color_summary(sp_p)
                        ctx_parts.extend(str(pn).upper() for pn in (pmeta.get("product_names") or [])[:12])
                    except Exception:
                        pass
                    ctx_blob = " ".join(ctx_parts)

                    def _base_code_hit(item: Mapping[str, Any]) -> bool:
                        pn = str(item.get("part_name") or "").upper()
                        base = re.sub(r"(?:[-_]S\d+)+$", "", pn)
                        base = re.sub(r"[-_][RA]\d{1,3}$", "", base)
                        return len(base) >= 7 and base in ctx_blob

                    if not _base_code_hit(company_similar[0]):
                        for idx_t in range(1, len(company_similar)):
                            cand = company_similar[idx_t]
                            csim = float(cand.get("similarity") or 0.0)
                            if csim >= 0.65 and (top1_sim - csim) <= 0.08 and _base_code_hit(cand):
                                promoted = dict(cand)
                                promoted["similarity"] = round(min(0.999, max(csim, top1_sim)), 4)
                                company_similar = [promoted] + company_similar[:idx_t] + company_similar[idx_t + 1 :]
                                break
            except Exception:
                pass

        # Smart-ranked merged list:
        #   - COMPANY_ONLY: Company Historical stays #1 (zero auto-apply shift!), while user's own saved
        #     personal/customer snapshots remain inspectable in the right-panel Personal/Customer tabs.
        #   - PERSONAL_ONLY / BOTH: Customer > Personal > Company Saved V5 > Company Historical Official
        def _similar_sort_key(m: dict[str, Any]) -> tuple[int, int, float]:
            stype = str(m.get("source_type") or "")
            if not use_personal:
                base_rank = {
                    "COMPANY_HISTORICAL": 0,
                    "COMPANY_SAVED_SNAPSHOT": 1,
                    "CUSTOMER_SNAPSHOT": 2,
                    "PERSONAL_SNAPSHOT": 3,
                }.get(stype, 9)
                cust_tie = 0 if m.get("is_current_customer_match") else 1
                return (base_rank, cust_tie, -float(m.get("similarity", 0.0)))
            if stype == "CUSTOMER_SNAPSHOT":
                base_rank = 0 if m.get("is_current_customer_match") else 2
            elif stype == "PERSONAL_SNAPSHOT":
                base_rank = 1
            elif stype == "COMPANY_SAVED_SNAPSHOT":
                base_rank = 3
            elif stype == "COMPANY_HISTORICAL":
                base_rank = 4
            else:
                base_rank = 9
            return (base_rank, 0, -float(m.get("similarity", 0.0)))

        all_similar = sorted(
            tagged_similar + company_similar,
            key=_similar_sort_key,
        )

        if cached_rec_section is not None:
            rec_include_section, rec_section_reason = cached_rec_section
        else:
            assert aag is not None
            cylinders_for_sec = cyls_merged if cyls_merged is not None else merge_logical_cylinders(aag)
            rec_include_section, rec_section_reason = _compute_recommended_include_section(
                aag, analysis, cylinders_for_sec
            )

        # Universal 3-Tier Heatpipe Thermal-Test Zone extraction (Assembly 3D contact + standalone/reference fallback)
        hp_tz_out: dict[str, Any] | None = None
        if str((analysis.get("classification") or {}).get("part_family") or "").upper() == "HEATPIPE_TUBE" and isinstance(analysis.get("tube_spine"), dict):
            try:
                from .heatpipe_thermal_zones import extract_heatpipe_thermal_zones

                top_ref_meta = company_similar[0] if company_similar else None
                tz_res = extract_heatpipe_thermal_zones(
                    aag,
                    analysis["tube_spine"],
                    step_path=step_path,
                    reference_drawing=top_ref_meta,
                )
                if tz_res is not None:
                    analysis["tube_spine"]["thermal_zones"] = tz_res
                    hp_tz_out = tz_res
            except Exception:
                pass

        # V5.7 Universal 4-Layer Surface Zones (Layers 1+2 pure 3D zones available immediately on part load!)
        sz_initial: list[dict[str, Any]] = []
        if aag is not None:
            try:
                from .surface_zones_v5 import extract_surface_zones

                sz_initial = extract_surface_zones(
                    aag,
                    analysis.get("canonical_frame"),
                    step_path=step_path,
                    part_family=str((analysis.get("classification") or {}).get("part_family") or "GENERAL"),
                    is_blind=True,
                )
            except Exception:
                sz_initial = []

        from .. import ENGINE_VERSION as _ENG_VER

        return {
            **analysis,
            "engine_version": _ENG_VER,
            "intents": enriched_intents,
            "surface_zones": sz_initial,
            "heatpipe_thermal_zones": hp_tz_out,
            "reference_source_mode": eff_ref_mode,
            "recommended_include_section": rec_include_section,
            "recommended_section_reason": rec_section_reason,
            "demonstrated_rule_matches": len(demo_intents),
            "historical_prior_roles": len(hist_priors),
            "similar_drawings": all_similar,
            "similar_drawing_counts": {
                "all": len(all_similar),
                "customer": cust_sim_cnt,
                "personal": pers_sim_cnt,
                "company": len(company_similar) + comp_saved_cnt,
            },
            "material_options": MATERIAL_PROCESSES,
            "fit_options": FIT_FUNCTIONS,
        }

    def get_face_mesh(
        self,
        step_path: Path,
        *,
        linear_deflection: float | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        shape_key = _step_file_key(step_path)
        explicit_defl = round(float(linear_deflection), 4) if linear_deflection is not None else None

        if not force_refresh:
            with self._cache_lock:
                known_defl = (
                    explicit_defl
                    if explicit_defl is not None
                    else self._mesh_default_defl.get(shape_key)
                )
                if known_defl is not None:
                    mesh_key = (*shape_key, known_defl)
                    cached_mesh = self._mesh_cache.get(mesh_key)
                    if cached_mesh is not None:
                        self._mesh_cache.move_to_end(mesh_key)
                        return cached_mesh

        lock_token = ("mesh", shape_key, explicit_defl if explicit_defl is not None else "auto")
        lock_box = self._get_key_lock(lock_token)
        with lock_box.lock:
            if not force_refresh:
                with self._cache_lock:
                    known_defl = (
                        explicit_defl
                        if explicit_defl is not None
                        else self._mesh_default_defl.get(shape_key)
                    )
                    if known_defl is not None:
                        mesh_key = (*shape_key, known_defl)
                        cached_mesh = self._mesh_cache.get(mesh_key)
                        if cached_mesh is not None:
                            self._mesh_cache.move_to_end(mesh_key)
                            return cached_mesh

                disk_hit = self._read_mesh_disk_cache(shape_key, explicit_defl)
                if disk_hit is not None:
                    defl_rounded, payload = disk_hit
                    self._store_mesh_in_ram(
                        shape_key,
                        defl_rounded,
                        payload,
                        is_default=(explicit_defl is None),
                    )
                    return payload

            _, _, aag, _ = self._ensure_shape_loaded(step_path)
            defl_rounded = (
                explicit_defl
                if explicit_defl is not None
                else aag.default_mesh_deflection()
            )
            payload = aag.export_face_indexed_mesh(linear_deflection=defl_rounded)
            self._store_mesh_in_ram(
                shape_key,
                defl_rounded,
                payload,
                is_default=(explicit_defl is None),
            )
            self._write_mesh_disk_cache(
                shape_key,
                defl_rounded,
                payload,
                is_default=(explicit_defl is None),
            )
            return payload

    def _store_mesh_in_ram(
        self,
        shape_key: tuple[str, int, int],
        defl_rounded: float,
        payload: dict[str, Any],
        *,
        is_default: bool,
    ) -> None:
        mesh_key = (*shape_key, defl_rounded)
        with self._cache_lock:
            stale_mesh = [
                k for k in self._mesh_cache
                if k[0] == shape_key[0] and (k[1] != shape_key[1] or k[2] != shape_key[2])
            ]
            for sk in stale_mesh:
                self._mesh_cache.pop(sk, None)
            self._mesh_cache[mesh_key] = payload
            self._mesh_cache.move_to_end(mesh_key)
            while len(self._mesh_cache) > self._MESH_CACHE_MAX:
                self._mesh_cache.popitem(last=False)

            if is_default:
                stale_defl = [k for k in self._mesh_default_defl if k[0] == shape_key[0] and k != shape_key]
                for sk in stale_defl:
                    self._mesh_default_defl.pop(sk, None)
                self._mesh_default_defl[shape_key] = defl_rounded
                self._mesh_default_defl.move_to_end(shape_key)
                while len(self._mesh_default_defl) > self._MESH_CACHE_MAX:
                    self._mesh_default_defl.popitem(last=False)

    def measure_picked_faces(self, step_path: Path, face_ids: Sequence[str]) -> list[dict[str, Any]]:
        _, _, aag, _ = self._ensure_shape_loaded(step_path)
        from .intent_builder import _make_verified_intent
        raw_list = measure_faces(aag, face_ids)
        intents = []
        for item in raw_list:
            intents.append(_make_verified_intent(
                intent_id=item["intent_id"],
                name=item["name"],
                category="picked",
                source_layer=item["source_layer"],
                feature_family=item["feature_family"],
                measurement_role=item["measurement_role"],
                dim_type=item["dim_type"],
                nominal_value=item["nominal_value"],
                unit=item["unit"],
                prefix=item.get("prefix", ""),
                face_ids=item["face_ids"],
                p1_3d=item["p1_3d"],
                p2_3d=item["p2_3d"],
                display_geometry=item["display_geometry"],
                axis_dir=item.get("axis_dir"),
                center_3d=item.get("axis_origin"),
                radius=item.get("radius"),
                priority=99,
            ))
        return intents

    def recommend_tolerances(
        self,
        step_path: Path,
        *,
        extra_intents: Sequence[dict[str, Any]] = (),
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        material_process: str = "UNSPECIFIED",
        fit_functions: dict[str, str] | None = None,
        include_company_cases: bool = True,
        company_source: str = "auto",
        reference_drawing_file: str | None = None,
        reference_source_mode: str | None = None,
    ) -> dict[str, Any]:
        analysis = self.load_and_analyse(
            step_path,
            profile_id=profile_id,
            customer_id=customer_id,
            reference_source_mode=reference_source_mode,
        )
        all_intents = list(analysis["intents"]) + list(extra_intents)

        # Feed Top-5 whole-model similar company drawings directly into tolerance scoring
        # (keep all with sim >= 0.35; no destructive 0.65 cutoff).
        similar_drawing_scores: dict[str, float] = {}
        ranked_similar_drawings: list[tuple[str, float, bool]] = []
        seen_ranked_df: set[str] = set()

        comp_similar = [
            m for m in (analysis.get("similar_drawings") or [])
            if m.get("source_type") == "COMPANY_HISTORICAL"
        ]
        ref_clean = str(reference_drawing_file or "").strip()
        if ref_clean:
            ref_stem = Path(ref_clean).stem
            matched_sim = 0.0
            matched_df = ref_clean
            for m in comp_similar:
                df_m = str(m.get("drawing_file") or "").strip()
                pn_m = str(m.get("part_name") or "").strip()
                if (
                    df_m.lower() == ref_clean.lower()
                    or pn_m.lower() == ref_stem.lower()
                    or Path(df_m).stem.lower() == ref_stem.lower()
                ):
                    matched_sim = max(matched_sim, float(m.get("similarity") or 0.0))
                    if df_m:
                        matched_df = df_m
            eff_sim = max(matched_sim, 0.95)
            ranked_similar_drawings.append((matched_df, eff_sim, True))
            seen_ranked_df.add(matched_df.lower())
            seen_ranked_df.add(Path(matched_df).stem.lower())
            similar_drawing_scores[matched_df] = max(similar_drawing_scores.get(matched_df, 0.0), eff_sim)
            similar_drawing_scores[Path(matched_df).stem] = max(
                similar_drawing_scores.get(Path(matched_df).stem, 0.0), eff_sim
            )

        for m in comp_similar[:5]:
            sim_v = float(m.get("similarity") or 0.0)
            if sim_v < 0.35:
                continue
            df = str(m.get("drawing_file") or "").strip()
            pn = str(m.get("part_name") or "").strip()
            if df:
                similar_drawing_scores[df] = max(similar_drawing_scores.get(df, 0.0), sim_v)
            if pn:
                similar_drawing_scores[pn] = max(similar_drawing_scores.get(pn, 0.0), sim_v)
            key_df = (df or pn).lower()
            key_stem = Path(df or pn).stem.lower()
            if key_df and key_df not in seen_ranked_df and key_stem not in seen_ranked_df:
                ranked_similar_drawings.append((df or pn, sim_v, False))
                seen_ranked_df.add(key_df)
                seen_ranked_df.add(key_stem)

        return self.tolerance.recommend_for_intents(
            all_intents,
            part_family=str(analysis["classification"].get("part_family") or "GENERAL"),
            profile_id=profile_id,
            customer_id=customer_id,
            material_process=material_process,
            fit_functions=fit_functions,
            include_company_cases=include_company_cases,
            company_source=company_source,
            similar_drawing_scores=similar_drawing_scores,
            ranked_similar_drawings=ranked_similar_drawings,
            reference_drawing_file=ref_clean or None,
            reference_source_mode=reference_source_mode,
        )

    def map_company_drawing_rules(
        self,
        step_path: Path,
        drawing_ref: str,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Cached company historical drawing rule matching & 3D alignment (RAM + persistent disk)."""
        apply_key = self._apply_cache_key(
            step_path,
            drawing_ref,
            profile_id=profile_id,
            customer_id=customer_id,
        )
        if not force_refresh:
            with self._cache_lock:
                ram_hit = self._apply_payload_cache.get(apply_key)
                if ram_hit is not None:
                    self._apply_payload_cache.move_to_end(apply_key)
                    return copy.deepcopy(ram_hit)

        lock_box = self._get_key_lock(("apply_company", apply_key))
        with lock_box.lock:
            if not force_refresh:
                with self._cache_lock:
                    ram_hit = self._apply_payload_cache.get(apply_key)
                    if ram_hit is not None:
                        self._apply_payload_cache.move_to_end(apply_key)
                        return copy.deepcopy(ram_hit)
                disk_hit = self._read_apply_disk_cache(apply_key)
                if disk_hit is not None:
                    with self._cache_lock:
                        self._apply_payload_cache[apply_key] = copy.deepcopy(disk_hit)
                        self._apply_payload_cache.move_to_end(apply_key)
                        while len(self._apply_payload_cache) > self._APPLY_CACHE_MAX:
                            self._apply_payload_cache.popitem(last=False)
                    return copy.deepcopy(disk_hit)

            result = self._compute_company_drawing_rules(
                step_path,
                drawing_ref,
                profile_id=profile_id,
                customer_id=customer_id,
            )
            with self._cache_lock:
                self._apply_payload_cache[apply_key] = copy.deepcopy(result)
                self._apply_payload_cache.move_to_end(apply_key)
                while len(self._apply_payload_cache) > self._APPLY_CACHE_MAX:
                    self._apply_payload_cache.popitem(last=False)
            self._write_apply_disk_cache(apply_key, result)
            return copy.deepcopy(result)

    def _compute_company_drawing_rules(
        self,
        step_path: Path,
        drawing_ref: str,
        *,
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
    ) -> dict[str, Any]:
        """Safely map a company official historical drawing's extracted features & tolerances
        onto the current 3D model's verified V3 DimensionIntents (Tier A / B / C, 1-to-1 greedy).
        """
        hstore = self.tolerance._get_v3_hist_store()
        if hstore is None:
            raise ValueError("V3 智能歷史公差資料庫尚未建立")
        d_meta, raw_cases = hstore.get_drawing_cases(
            drawing_ref, only_eligible=False, include_general_tol=True, include_reference=True
        )
        if d_meta is None:
            raise ValueError(f"找不到公司原圖紀錄：{drawing_ref}")

        analysis = self.load_and_analyse(step_path, profile_id=profile_id, customer_id=customer_id)
        _, shape, aag, raw_analysis = self._ensure_shape_loaded(step_path)
        raw_intents_by_id = {
            str(it["intent_id"]): it
            for it in (raw_analysis.get("intents") or [])
        }
        profile = self.store.get_profile(profile_id)
        display_format = str(profile.get("tolerance_display_format") or "LIMITS")

        verified_intents = [
            it for it in analysis["intents"]
            if (it.get("verification") or {}).get("status") == "AUTO_VERIFIED"
            and float(it.get("nominal_value") or 0.0) > 0.0
        ]

        # Normalize historical category -> V3 dim_type (with DB parser guard: a linear planar_span /
        # wall_thickness with NO Ø/Φ/M prefix must NEVER remain misclassified as DIAMETER!)
        def _cat_to_dim_type(cat: str, case_obj: dict[str, Any] | None = None) -> str:
            c_up = cat.upper()
            if c_up == "DIAMETER" and isinstance(case_obj, dict):
                c_rl = str(case_obj.get("feature_role") or "").strip().lower()
                c_px = str(case_obj.get("prefix") or "").strip()
                c_rt = str(case_obj.get("raw_text") or "")
                if (
                    c_rl in ("planar_span", "datum_coord", "wall_thickness", "step_height", "overall_length", "overall_width", "overall_height")
                    and not c_px
                    and not any(tok in c_rt for tok in ("Ø", "Φ", "%%C", "%%c", "M"))
                ):
                    return "LINEAR"
            if c_up in ("DIAMETER", "RADIUS", "CHAMFER", "ANGULAR"):
                return c_up
            return "LINEAR"

        # V5 Round-2 FIX 2: Compute effective similarity + blind-holdout donor circuit breaker
        df_match = str(d_meta.get("drawing_file") or "")
        drawing_sim, is_exact_stem_twin, _is_cross_family, low_similarity_fallback = (
            _compute_effective_similarity_and_circuit_breaker(
                step_path, d_meta, raw_cases, analysis, verified_intents
            )
        )

        hist_mat = str(d_meta.get("material_process") or "UNKNOWN").upper()
        ui_mat = _HIST_MAT_TO_UI_MAT.get(hist_mat, "")
        df = str(d_meta.get("drawing_file") or drawing_ref)
        stem = Path(df).stem
        full_meta: dict[str, Any] = {}
        try:
            full_meta = hstore.get_drawing_metadata(df) or {}
        except Exception:
            full_meta = {}

        part_fam_cur = str((analysis.get("classification") or {}).get("part_family") or "").upper()
        p_ax_raw = (analysis.get("classification") or {}).get("primary_axis")
        p_ax_vec = (
            (float(p_ax_raw[0]), float(p_ax_raw[1]), float(p_ax_raw[2]))
            if (p_ax_raw and len(p_ax_raw) == 3)
            else None
        )

        # HARD CIRCUIT-BREAKER (FIX 2): Unseen blind part with low similarity (< 0.35, or cross-family < 0.50)
        # -> Zero donor callouts/notes/CPK/explicit-tols/extra-section/8-45°; pure V5 orthogonal frame + 3D cold-start!
        if low_similarity_fallback:
            fb_alignment_plan = align_3d_to_reference_views(
                shape,
                aag,
                None,
                classification=analysis.get("classification"),
                tube_spine=raw_analysis.get("tube_spine"),
            )
            if part_fam_cur == "SHAFT":
                fb_views = ["front"]
            elif part_fam_cur == "HEATPIPE_TUBE":
                fb_views = ["front", "bottom", "left"]
            elif part_fam_cur in ("IMPELLER_BLADE", "CASING_RING"):
                fb_views = ["front", "right"] + (
                    ["section"] if analysis.get("recommended_include_section") else []
                )
            else:
                fb_views = ["front", "top", "right"]
                try:
                    from .special_views_v5 import detect_cold_start_extra_views

                    cyls_fb = merge_logical_cylinders(aag)
                    is_rot_fb = bool((analysis.get("classification") or {}).get("is_rotationally_symmetric"))
                    for ext_v in detect_cold_start_extra_views(
                        aag, cyls_fb, fb_alignment_plan.get("canonical_axes"), part_family=part_fam_cur, is_rot_sym=is_rot_fb
                    ):
                        if ext_v not in fb_views:
                            fb_views.append(ext_v)
                except Exception:
                    pass
            fb_alignment_plan["recommended_views"] = list(fb_views)
            fb_items = _build_cold_start_fallback_items(
                verified_intents,
                raw_intents_by_id,
                part_fam_cur,
                p_ax_vec,
                fb_views,
                aligned_frame=fb_alignment_plan.get("canonical_axes"),
            )
            gen_tol_fb = full_meta.get("general_tolerance_table") or d_meta.get("general_tolerance_table") or []
            if not isinstance(gen_tol_fb, list):
                gen_tol_fb = []
            sz_fb: list[dict[str, Any]] = []
            try:
                from .surface_zones_v5 import extract_surface_zones

                sz_fb = extract_surface_zones(
                    aag,
                    fb_alignment_plan.get("canonical_axes"),
                    step_path=step_path,
                    part_family=part_fam_cur or "GENERAL",
                    is_blind=True,
                )
            except Exception:
                sz_fb = []
            return {
                "drawing_file": df,
                "part_name": stem,
                "title_raw": "",
                "part_family": part_fam_cur or "GENERAL",
                "material_process": "UNKNOWN",
                "material_raw": "",
                "material_process_ui": "",
                "drawn_by": "",
                "low_similarity_fallback": True,
                "reference_similarity": round(float(drawing_sim), 4),
                "reference_view_topology": {},
                "view_alignment_plan": fb_alignment_plan,
                "recommended_views": fb_views,
                "stepped_section_spec": [],
                "auxiliary_views": [],
                "spec_tables": [],
                "gt_has_detail": False,
                "all_notes": [_LOW_SIM_DISCLAIMER_NOTE],
                "general_tolerance_table": gen_tol_fb,
                "process_callouts": [],
                "ref_overlay_circles": [],
                "ref_datum_symbols": [],
                "surface_zones": sz_fb,
                "heatpipe_thermal_zones": None,
                "matched_count": len(fb_items),
                "unmatched_count": 0,
                "matched_items": fb_items,
                "matched": fb_items,
                "unmatched_cases": [],
            }

        ref_view_topology = full_meta.get("view_topology") or d_meta.get("view_topology") or {}
        if not isinstance(ref_view_topology, dict):
            ref_view_topology = {}
        view_alignment_plan = align_3d_to_reference_views(
            shape,
            aag,
            ref_view_topology,
            classification=analysis.get("classification"),
            tube_spine=raw_analysis.get("tube_spine"),
        )
        _ref_dxf_path = full_meta.get("dxf_path") or d_meta.get("dxf_path")
        try:
            view_alignment_plan = refine_view_alignment_plan(
                shape,
                aag,
                view_alignment_plan,
                ref_view_topology=ref_view_topology,
                ref_dxf_path=_ref_dxf_path,
                classification=analysis.get("classification"),
            )
        except Exception:
            pass
        _sec_inf = str(ref_view_topology.get("section_inference") or "").strip()
        if not _sec_inf:
            for _rv in (ref_view_topology.get("views") or []):
                if isinstance(_rv, dict) and str(_rv.get("section_inference") or "").strip():
                    _cand_inf = str(_rv.get("section_inference")).strip()
                    if _cand_inf == "unlabeled_rotor_internal_dims" or not _sec_inf:
                        _sec_inf = _cand_inf
        if _sec_inf:
            view_alignment_plan["section_inference"] = _sec_inf
        recommended_views = _strip_unrequested_section_view(
            list(
                view_alignment_plan.get("recommended_views")
                or _derive_recommended_views(ref_view_topology)
            ),
            ref_view_topology,
        )
        aligned_frame_plan = view_alignment_plan.get("canonical_axes") or analysis.get("canonical_frame") or DEFAULT_CANONICAL_FRAME
        section_orient_plan = str(view_alignment_plan.get("section_orientation") or "horizontal").lower()
        align_conf_plan = float(view_alignment_plan.get("alignment_confidence") or 0.5)
        cube_so3_active = bool(view_alignment_plan.get("cube_so3_solved"))

        # Preserve DB-requested special views (iso / auxiliary) even if view_alignment_plan only listed ortho views
        derived_rv_all = _derive_recommended_views(ref_view_topology)
        for sp_v in ("auxiliary", "iso"):
            if sp_v in derived_rv_all and sp_v not in recommended_views:
                recommended_views.append(sp_v)
        # Detect oblique sub-bodies in the ACTUAL aligned_frame_plan (e.g. 7.5° tilted fin stack relative to copper baseplate!)
        oblique_sbs_cur = list(raw_analysis.get("oblique_subbodies") or analysis.get("oblique_subbodies") or [])
        if not oblique_sbs_cur:
            try:
                from .special_views_v5 import detect_oblique_subbodies_for_frame

                oblique_sbs_cur = detect_oblique_subbodies_for_frame(aag, aligned_frame_plan)
            except Exception:
                oblique_sbs_cur = []
        if "auxiliary" in recommended_views and not oblique_sbs_cur:
            recommended_views = [v for v in recommended_views if v != "auxiliary"]
        view_alignment_plan["recommended_views"] = list(recommended_views)
        recommended_views_set = set(recommended_views)

        # V5.2 Sprint C3: Extract fast zero-HLR oblique auxiliary intents whenever 3D oblique sub-bodies exist
        # and reference drawing has an auxiliary view!
        has_oblique_aux_intents = False
        if "auxiliary" in recommended_views_set and oblique_sbs_cur:
            try:
                from .special_views_v5 import extract_oblique_auxiliary_intents_fast

                cyls_aux = merge_logical_cylinders(aag)
                aux_its = extract_oblique_auxiliary_intents_fast(
                    aag, aligned_frame_plan, oblique_sbs_cur, cylinders=cyls_aux
                )
                if aux_its:
                    has_oblique_aux_intents = True
                    for ait in aux_its:
                        aid = str(ait["intent_id"])
                        if aid not in raw_intents_by_id:
                            raw_intents_by_id[aid] = ait
                            verified_intents.append(ait)
            except Exception:
                pass

        _is_rot_family = part_fam_cur in ("IMPELLER_BLADE", "CASING_RING", "SHAFT")
        _is_high_sim_or_twin = bool(is_exact_stem_twin or drawing_sim >= 0.72)

        # Universal 2D Reference DXF Visual Enrichment (dim anchors + companion tags + extra leader callouts + overlay circles)
        ref_visual_enrich = (
            _extract_ref_dxf_visual_enrichment(_ref_dxf_path, ref_view_topology)
            if (_is_high_sim_or_twin and _ref_dxf_path and ref_view_topology)
            else {"dim_anchors": {}, "extra_callouts": [], "overlay_circles": []}
        )
        ref_dim_rich: dict[str, dict[str, Any]] = ref_visual_enrich.get("dim_anchors") or {}

        # V5 Round-2 FIX 4 + Round-3 FIX 3 + V5.2 C3 + Spatial Multi-Instance Preservation:
        #   - Skip GT cases belonging to UNMODELED_IN_3D views (boxed detail / 測試DIE, and auxiliary ONLY when
        #     no 3D oblique auxiliary view exists) so they NEVER fake-match onto FRONT/TOP 3D features!
        #   - Preserve distinct spatial instances of the same nominal/view when ref DXF defpoints are >= 0.08 apart!
        dedup_cases: list[dict[str, Any]] = []
        unmodeled_view_cases: list[dict[str, Any]] = []
        seen_ck_counts: dict[tuple[str, str, float, int, str, str, bool], int] = {}
        seen_ck_uvs: dict[tuple[str, str, float, int, str, str, bool], list[tuple[float, float]]] = {}
        for c in raw_cases:
            c_dt = _cat_to_dim_type(str(c.get("dimension_category") or c.get("dim_type") or "LINEAR"), c)
            nom = float(c.get("nominal_value") or 0.0)
            if nom <= 0.0:
                continue
            c_vt_norm_chk = _normalize_canonical_view(c.get("view_type"))
            if _is_unmodeled_gt_view(c.get("view_type"), str(c.get("raw_text") or "")):
                if not (has_oblique_aux_intents and c_vt_norm_chk == "auxiliary" and "測試DIE" not in str(c.get("raw_text") or "")):
                    unmodeled_view_cases.append(c)
                    continue
            is_ref = _is_case_reference(c)
            has_tol = (not is_ref) and bool(c.get("is_explicit_tol")) and str(c.get("tol_mode") or "NONE") != "NONE"
            if has_tol:
                u = c.get("upper_dev")
                l = c.get("lower_dev")
                tol_sig = f"{c.get('fit_class') or ''}:{round(float(u),4) if u is not None else ''}/{round(float(l),4) if l is not None else ''}"
            else:
                tol_sig = "REF" if is_ref else "GEN"
            c_vt_k = _normalize_canonical_view(c.get("view_type")) or ""
            c_kind_k = _case_dim_kind_family(c_dt, _resolve_gt_orientation(c))
            c_pat_k = int(c.get("pattern_count") or 1)
            c_cpk_k = str(c.get("cpk_symbol") or c.get("cpk_marker") or "").strip()
            ck = (c_vt_k, c_kind_k, round(nom, 2), c_pat_k, c_cpk_k, tol_sig, is_ref)
            prev_n = seen_ck_counts.get(ck, 0)
            # Check whether this case has a physically distinct 2D anchor in the reference DXF
            c_hdl_d = str(c.get("entity_handle") or "").upper()
            r_anc_d = ref_dim_rich.get(c_hdl_d)
            is_distinct_spatial = False
            if r_anc_d is not None:
                cur_uv_d = (float(r_anc_d["u_mid"]), float(r_anc_d["v_mid"]))
                prev_uvs_d = seen_ck_uvs.get(ck) or []
                if prev_uvs_d and all(math.hypot(cur_uv_d[0] - pu, cur_uv_d[1] - pv) >= 0.08 for pu, pv in prev_uvs_d):
                    is_distinct_spatial = True
            max_allowed = 4 if is_distinct_spatial else (
                2 if (c_dt == "LINEAR" and nom >= 25.0 and str(c.get("feature_role") or "") in ("overall_length", "overall_width", "hole_pitch", "planar_span")) else 1
            )
            if prev_n >= max_allowed:
                continue
            seen_ck_counts[ck] = prev_n + 1
            if r_anc_d is not None:
                seen_ck_uvs.setdefault(ck, []).append((float(r_anc_d["u_mid"]), float(r_anc_d["v_mid"])))
            dedup_cases.append(c)

        # Build candidate (case, intent) pairs across 3 safe tiers (exact-nominal-first!)
        _TIER_C_ROLES = {
            "overall_length", "overall_height", "overall_width",
            "outer_diameter", "shaft_journal", "shaft_od", "boss_od",
            "bore_id", "bearing_bore", "mounting_hole", "pin_hole",
            "step_length", "step_height", "wall_thickness", "plate_thickness",
            "hole_pcd", "hole_pitch",
        }

        proj_view_bboxes_3d: dict[str, tuple[float, float, float, float]] = {}
        sec_proj_vt_m = "top"
        if ref_dim_rich and aligned_frame_plan and aag is not None and aag.faces:
            try:
                from .view_alignment import canonical_view_basis as _cvb_bb, project_point_canonical as _proj_can_bb
                bb_corners_3d: list[tuple[float, float, float]] = []
                for fn_b in aag.faces.values():
                    bb_corners_3d.append((float(fn_b.bbox_min[0]), float(fn_b.bbox_min[1]), float(fn_b.bbox_min[2])))
                    bb_corners_3d.append((float(fn_b.bbox_max[0]), float(fn_b.bbox_max[1]), float(fn_b.bbox_max[2])))
                for vt_bb in ("front", "back", "top", "bottom", "left", "right"):
                    us_b: list[float] = []
                    vs_b: list[float] = []
                    for pt3_b in bb_corners_3d:
                        u_b, v_b = _proj_can_bb(pt3_b, aligned_frame_plan, vt_bb)
                        us_b.append(u_b)
                        vs_b.append(v_b)
                    if us_b and vs_b:
                        proj_view_bboxes_3d[vt_bb] = (min(us_b), max(us_b), min(vs_b), max(vs_b))
                # Map canonical 'section' to its exact 3D projection view basis (matches special_views_v5 & render_section_view!)
                _has_stepped_sec_m = bool(ref_view_topology.get("stepped_section_spec")) and (not _is_rot_family)
                if _has_stepped_sec_m:
                    sec_proj_vt_m = "bottom"
                elif section_orient_plan == "vertical":
                    sec_proj_vt_m = "right"
                elif isinstance(view_alignment_plan, dict) and bool(view_alignment_plan.get("section_flip_vertical")):
                    sec_proj_vt_m = "bottom"
                else:
                    sec_proj_vt_m = "top"
                if sec_proj_vt_m in proj_view_bboxes_3d:
                    proj_view_bboxes_3d["section"] = proj_view_bboxes_3d[sec_proj_vt_m]

                # Universal 3D B-Rep Ref-Anchored Planar Face-Pair Verifier:
                # For any reference LINEAR dimension on a canonical ortho/section view whose exact local step-to-step
                # planar face pair was not emitted by primary-datum-only extraction, search ALL real B-Rep
                # PLANE faces in ``aag`` at the normalized (u1, v1)-(u2, v2) anchor coordinates and verify
                # true 3D perpendicular distance strictly on the current 3D model (ZERO fabrication!).
                _plane_faces_all = [
                    pf for pf in aag.faces_by_type("PLANE")
                    if pf.outward_normal is not None and float(pf.area) >= 0.35
                ]
                if _plane_faces_all and len(dedup_cases) <= 180:
                    _existing_pp_ids = set(raw_intents_by_id.keys())
                    # Pre-project planar faces per (view, orient) lazily
                    _proj_planes_cache: dict[tuple[str, str], list[tuple[Any, float, float, float, float]]] = {}

                    def _get_proj_planes(vt_p: str, ori_p: str) -> list[tuple[Any, float, float, float, float]]:
                        vt_basis_p = sec_proj_vt_m if vt_p == "section" else vt_p
                        pk = (vt_basis_p, ori_p)
                        if pk in _proj_planes_cache:
                            return _proj_planes_cache[pk]
                        vbb_p = proj_view_bboxes_3d.get(vt_basis_p)
                        if vbb_p is None:
                            _proj_planes_cache[pk] = []
                            return []
                        u_lo_p, u_hi_p, v_lo_p, v_hi_p = vbb_p
                        bw_p, bh_p = max(u_hi_p - u_lo_p, 1e-3), max(v_hi_p - v_lo_p, 1e-3)
                        _vd_p, ur_p, vu_p = _cvb_bb(aligned_frame_plan, vt_basis_p)
                        meas_ax_p = ur_p if ori_p == "H" else vu_p
                        rows_p: list[tuple[Any, float, float, float, float]] = []
                        for pf in _plane_faces_all:
                            n_pf = pf.outward_normal
                            if abs(n_pf[0] * meas_ax_p[0] + n_pf[1] * meas_ax_p[1] + n_pf[2] * meas_ax_p[2]) < 0.98:
                                continue
                            c_3d_val = (
                                float(pf.center[0]) * meas_ax_p[0]
                                + float(pf.center[1]) * meas_ax_p[1]
                                + float(pf.center[2]) * meas_ax_p[2]
                            )
                            us_f, vs_f = [], []
                            for ix in (0, 1):
                                px_i = float(pf.bbox_min[0] if ix == 0 else pf.bbox_max[0])
                                for iy in (0, 1):
                                    py_i = float(pf.bbox_min[1] if iy == 0 else pf.bbox_max[1])
                                    for iz in (0, 1):
                                        pz_i = float(pf.bbox_min[2] if iz == 0 else pf.bbox_max[2])
                                        uq, vq = _proj_can_bb((px_i, py_i, pz_i), aligned_frame_plan, vt_basis_p)
                                        us_f.append((uq - u_lo_p) / bw_p)
                                        vs_f.append((vq - v_lo_p) / bh_p)
                            if ori_p == "H":
                                m_n = 0.5 * (min(us_f) + max(us_f))
                                c_lo, c_hi = min(vs_f), max(vs_f)
                            else:
                                m_n = 0.5 * (min(vs_f) + max(vs_f))
                                c_lo, c_hi = min(us_f), max(us_f)
                            rows_p.append((pf, c_3d_val, m_n, c_lo, c_hi))
                        _proj_planes_cache[pk] = rows_p
                        return rows_p

                    for c_pp in dedup_cases:
                        c_dt_pp = _cat_to_dim_type(str(c_pp.get("dimension_category") or c_pp.get("dim_type") or "LINEAR"), c_pp)
                        if c_dt_pp != "LINEAR":
                            continue
                        c_nom_pp = float(c_pp.get("nominal_value") or 0.0)
                        if not (0.20 <= c_nom_pp <= 45.0):
                            continue
                        hdl_pp = str(c_pp.get("entity_handle") or "").upper()
                        anc_pp = ref_dim_rich.get(hdl_pp)
                        if not anc_pp:
                            continue
                        vt_pp = str(anc_pp.get("view_type") or "")
                        if vt_pp not in proj_view_bboxes_3d:
                            continue
                        vbb_pp = proj_view_bboxes_3d[vt_pp]
                        bw_pp = max(vbb_pp[1] - vbb_pp[0], 1e-3)
                        bh_pp = max(vbb_pp[3] - vbb_pp[2], 1e-3)
                        du_mm = abs(float(anc_pp["u2"]) - float(anc_pp["u1"])) * bw_pp
                        dv_mm = abs(float(anc_pp["v2"]) - float(anc_pp["v1"])) * bh_pp
                        if du_mm >= 1.8 * dv_mm and du_mm >= 0.15:
                            ori_pp = "H"
                            m_lo_t = min(float(anc_pp["u1"]), float(anc_pp["u2"]))
                            m_hi_t = max(float(anc_pp["u1"]), float(anc_pp["u2"]))
                            c_tgt = 0.5 * (float(anc_pp["v1"]) + float(anc_pp["v2"]))
                        elif dv_mm >= 1.8 * du_mm and dv_mm >= 0.15:
                            ori_pp = "V"
                            m_lo_t = min(float(anc_pp["v1"]), float(anc_pp["v2"]))
                            m_hi_t = max(float(anc_pp["v1"]), float(anc_pp["v2"]))
                            c_tgt = 0.5 * (float(anc_pp["u1"]) + float(anc_pp["u2"]))
                        else:
                            continue
                        # Only synthesize on thin/side orthographic views or small local steps (<= 15 mm)
                        _is_thin_vp = min(bw_pp, bh_pp) / max(bw_pp, bh_pp) < 0.30
                        if (not _is_thin_vp) and c_nom_pp > 15.0:
                            continue
                        p_rows = _get_proj_planes(vt_pp, ori_pp)
                        if len(p_rows) < 2:
                            continue
                        cands_lo = [r for r in p_rows if abs(r[2] - m_lo_t) <= 0.055]
                        cands_hi = [r for r in p_rows if abs(r[2] - m_hi_t) <= 0.055]
                        if not cands_lo or not cands_hi:
                            continue
                        best_pair_pp = None
                        best_sc_pp = 1e9
                        nom_cap_pp = max(0.05, min(0.08, c_nom_pp * 0.03))
                        for rA in cands_lo:
                            for rB in cands_hi:
                                if rA[0] is rB[0]:
                                    continue
                                d3_ab = abs(rB[1] - rA[1])
                                err_ab = abs(d3_ab - c_nom_pp)
                                if err_ab > nom_cap_pp:
                                    continue
                                dc_a = 0.0 if (rA[3] - 0.02 <= c_tgt <= rA[4] + 0.02) else min(abs(c_tgt - rA[3]), abs(c_tgt - rA[4]))
                                dc_b = 0.0 if (rB[3] - 0.02 <= c_tgt <= rB[4] + 0.02) else min(abs(c_tgt - rB[3]), abs(c_tgt - rB[4]))
                                dm_ab = abs(rA[2] - m_lo_t) + abs(rB[2] - m_hi_t)
                                # Prefer faces physically containing c_tgt, with tighter local cross-span
                                span_a = max(0.0, rA[4] - rA[3])
                                span_b = max(0.0, rB[4] - rB[3])
                                sc_ab = err_ab * 4.0 + dm_ab * 6.0 + (dc_a + dc_b) * 3.5 + 0.08 * min(span_a, span_b)
                                if sc_ab < best_sc_pp:
                                    best_sc_pp = sc_ab
                                    best_pair_pp = (rA[0], rB[0])
                        if best_pair_pp is not None:
                            vt_b_pp = sec_proj_vt_m if vt_pp == "section" else vt_pp
                            _vd_p2, ur_p2, vu_p2 = _cvb_bb(aligned_frame_plan, vt_b_pp)
                            meas_ax_p2 = ur_p2 if ori_pp == "H" else vu_p2
                            new_it_pp = _build_ref_plane_pair_intent(
                                aag, best_pair_pp[0], best_pair_pp[1], aligned_frame_plan, vt_pp, meas_ax_p2
                            )
                            if new_it_pp is not None and new_it_pp["intent_id"] not in _existing_pp_ids:
                                _existing_pp_ids.add(new_it_pp["intent_id"])
                                raw_intents_by_id[new_it_pp["intent_id"]] = new_it_pp
                                verified_intents.append(new_it_pp)

                # Universal 3D B-Rep Coaxial Constant-Radius Ring Edge Verifier:
                # For any rotational DIAMETER case (e.g. balance-groove ring Ø23.46 on impeller BACK)
                # that has no analytical CYLINDER intent within 0.15 mm, search real 3D coaxial ring edges!
                if _is_rot_family and shape is not None:
                    _existing_diam_noms = [
                        float(vi.get("nominal_value") or 0.0)
                        for vi in verified_intents
                        if str(vi.get("dim_type") or "").upper() == "DIAMETER"
                    ]
                    _existing_ring_ids = set(raw_intents_by_id.keys())
                    for c_rg in dedup_cases:
                        if _cat_to_dim_type(str(c_rg.get("dimension_category") or c_rg.get("dim_type") or "LINEAR"), c_rg) != "DIAMETER":
                            continue
                        c_nom_rg = float(c_rg.get("nominal_value") or 0.0)
                        if not (2.0 <= c_nom_rg <= 200.0):
                            continue
                        if any(abs(ed_n - c_nom_rg) <= max(0.15, c_nom_rg * 0.008) for ed_n in _existing_diam_noms):
                            continue
                        vt_rg = _normalize_canonical_view(c_rg.get("view_type")) or "back"
                        ring_it = _build_coaxial_ring_intent(
                            shape, aag, c_nom_rg, aligned_frame_plan, vt_rg, primary_axis=p_ax_vec
                        )
                        if ring_it is not None and ring_it["intent_id"] not in _existing_ring_ids:
                            _existing_ring_ids.add(ring_it["intent_id"])
                            _existing_diam_noms.append(float(ring_it["nominal_value"]))
                            raw_intents_by_id[ring_it["intent_id"]] = ring_it
                            verified_intents.append(ring_it)
            except Exception:
                proj_view_bboxes_3d = {}

        # FIX 7B: Collect all B-Rep face_ids belonging to OBLONG_SLOT intents so DIAMETER holes
        # never bind to the 180° cylindrical end arcs of an oblong slot when a true circular hole exists!
        oblong_slot_face_ids: set[str] = set()
        for rit in (raw_analysis.get("intents") or []):
            r_fam = str(rit.get("feature_family") or "").upper()
            r_role = str(rit.get("measurement_role") or "").upper()
            if r_fam == "OBLONG_SLOT" or r_role in ("OBLONG_SLOT_WIDTH", "OBLONG_SLOT_LENGTH"):
                oblong_slot_face_ids.update(str(fid) for fid in (rit.get("face_ids") or []))

        # FIX 5B: Precompute 3D axial bounds for SHAFT normalized x_norm proximity matching
        shaft_ax_bounds = (
            _compute_shaft_axial_bounds(aag, aligned_frame_plan)
            if part_fam_cur == "SHAFT"
            else None
        )

        exact_candidates: list[tuple[int, float, int, int, int, int, str, str]] = []
        tier_c_pool: list[tuple[float, float, int, int, int, int]] = []
        for ci, c in enumerate(dedup_cases):
            c_dt = _cat_to_dim_type(str(c.get("dimension_category") or c.get("dim_type") or "LINEAR"), c)
            c_role = str(c.get("feature_role") or "")
            c_nom = float(c.get("nominal_value") or 0.0)
            c_is_inner = any(k in c_role for k in ("bore", "hole"))
            gt_orient = _resolve_gt_orientation(c)
            src_vt_c = _normalize_canonical_view(c.get("view_type"))
            gt_x_norm_c = _gt_case_x_norm(c) if shaft_ax_bounds is not None else None
            for ii, it in enumerate(verified_intents):
                raw_it_g = raw_intents_by_id.get(str(it["intent_id"]), it)
                it_is_aux = bool(it.get("is_auxiliary_feature") or raw_it_g.get("is_auxiliary_feature"))
                # Strict isolation: auxiliary GT cases match ONLY 3D oblique auxiliary intents (and vice versa!)
                if (src_vt_c == "auxiliary") != it_is_aux:
                    continue
                # V5-M4 Gate 2 + FIX 7B: Strict Semantic Feature-Type Lock (NO linear->chamfer, NO hole->fin, NO Ø->oblong_slot)
                sem_ok, sem_adj = _passes_semantic_feature_gate(
                    c,
                    c_dt,
                    it,
                    raw_it_g,
                    part_fam_cur,
                    oblong_slot_face_ids=oblong_slot_face_ids,
                    aag=aag,
                )
                if not sem_ok:
                    continue
                i_dt = str(it.get("dim_type") or "LINEAR").upper()
                is_linear_chamfer_pair = (c_dt == "LINEAR" and i_dt == "CHAMFER")
                if not it_is_aux:
                    # P0-1 + Round-3 FIX 4: Reject oblique spans > 2.5° off the aligned orthogonal frame
                    # (kills 7.48°-tilted world-axis spans on 08_PLATE & 10_NB_MODULE unless GT is explicit ALIGNED!)
                    _frame_for_oblique = (
                        aligned_frame_plan
                        if (not _is_rot_family and part_fam_cur != "HEATPIPE_TUBE")
                        else None
                    )
                    if _is_oblique_planar_span(
                        it,
                        raw_it_g,
                        aligned_frame=_frame_for_oblique,
                        allow_aligned_gt=(gt_orient == "ALIGNED"),
                    ):
                        continue
                    # V5-M4 Gate 1: Strict H/V Orientation Lock in target view's aligned 2D basis
                    if not _passes_orientation_gate(
                        gt_orient,
                        src_vt_c,
                        it,
                        raw_it_g,
                        aligned_frame_plan,
                        section_orientation=section_orient_plan,
                        alignment_confidence=align_conf_plan,
                    ):
                        continue

                i_role = str(it.get("measurement_role") or "").upper()
                i_nom = float(it.get("nominal_value") or 0.0)
                # C4-3 Universal ISO Metric Tap Drill <-> Major Diameter Equivalence (e.g. M2*P0.4 core Ø1.60 <-> M2 Ø2.00)
                eff_i_nom = i_nom
                if c_dt == "DIAMETER":
                    c_raw_tap_u = str(c.get("raw_text") or "").upper()
                    m_gt_tap = re.search(r"(?:^|[^A-Z0-9])M(\d+(?:\.\d+)?)(?:\s*[*×X]\s*P?\d+(?:\.\d+)?)?", c_raw_tap_u)
                    it_tap_h = str(raw_it_g.get("metric_tap_hint") or it.get("metric_tap_hint") or "").upper()
                    if m_gt_tap and it_tap_h and not bool(raw_it_g.get("is_blind") or it.get("is_blind")):
                        m_it_tap = re.match(r"M(\d+(?:\.\d+)?)", it_tap_h)
                        if m_it_tap and abs(float(m_it_tap.group(1)) - float(m_gt_tap.group(1))) < 0.06:
                            eff_i_nom = float(m_gt_tap.group(1))
                i_prio = int(it.get("priority") or 50)
                target_roles = _target_hist_roles(i_dt, i_role)
                role_compat = (not is_linear_chamfer_pair) and (c_role in target_roles)
                role_rank = target_roles.index(c_role) if role_compat else 99
                # Thin DATUM_Z_STEP walls (<= 4.0 mm) are physically equivalent to wall/plate thickness
                # steps so spatial quadrant & face-span geometry (NOT arbitrary extractor source!) wins!
                if role_compat and i_role == "DATUM_Z_STEP" and c_role in ("wall_thickness", "plate_thickness", "step_height") and i_nom <= 4.0:
                    role_rank = min(role_rank, 1)
                nom_err = abs(c_nom - eff_i_nom)
                ref_nom = max(0.05, min(eff_i_nom, c_nom))
                rel_err = nom_err / max(1.0, eff_i_nom)

                # V5-M4 Gate 3 + FIX 5A: Tolerance-Aware Nominal Error Cap (kills catastrophic scrap matches!)
                tol_cap = _tolerance_aware_nominal_cap(
                    c, c_dt, c_nom, eff_i_nom, is_high_sim_or_twin=_is_high_sim_or_twin, intent_role=i_role
                )
                if tol_cap is not None and nom_err > tol_cap:
                    continue

                # V5-M4 Gate 4 (View Ownership compatibility scoring & strict guard — includes FRONT/BACK!)
                view_adj = 0.0
                if src_vt_c and src_vt_c in recommended_views_set:
                    if cube_so3_active:
                        it_avail_c = _intent_views_in_aligned_frame(it, raw_it_g, aligned_frame_plan)
                    else:
                        it_avail_c = [
                            str(v).lower()
                            for v in (
                                raw_it_g.get("available_views")
                                or it.get("available_views")
                                or list((raw_it_g.get("anchors_by_view") or it.get("anchors_by_view") or {}).keys())
                            )
                        ]
                    sec_compat = (
                        src_vt_c == "section"
                        and (
                            i_role == "REVOLVED_ENVELOPE_OD"
                            or any(sv in it_avail_c for sv in ("right", "left", "top", "bottom"))
                            or (
                                i_dt == "DIAMETER"
                                and any(sv in it_avail_c for sv in ("front", "back"))
                            )
                        )
                    )
                    if src_vt_c in it_avail_c or sec_compat:
                        view_adj = -0.006
                    elif src_vt_c in ("front", "back", "top", "bottom", "left", "right", "section"):
                        if align_conf_plan >= 0.78:
                            continue
                        view_adj = 0.030

                # V5.2 Group-1/2 Universal Aligned-Frame Clock-Quadrant Spatial Disambiguation:
                # BONUS-ONLY tie-breaker (NEVER adds a positive penalty that could let an approximate
                # wrong-nominal match beat an exact 0.000 mm match like 59.31 beating 59.40 or 6.50 beating 6.55!).
                if gt_orient == "ALIGNED" and i_role in ("SUBBODY_OBB_SPAN", "BLADE_TIP_WIDTH"):
                    view_adj -= (0.014 if i_role == "BLADE_TIP_WIDTH" else 0.006)
                elif src_vt_c in ("front", "back") and i_role in ("CONCAVE_NOTCH_WIDTH", "CONCAVE_NOTCH_DEPTH"):
                    view_adj -= 0.008
                g2d_ps = c.get("geometry_2d") if isinstance(c.get("geometry_2d"), dict) else {}
                ps_tie = str(c.get("placement_side") or g2d_ps.get("placement_side") or "").strip().upper()
                clk_ps = c.get("clock_angle_deg")
                if clk_ps is None:
                    clk_ps = g2d_ps.get("clock_angle_deg")
                is_quad_tie = (nom_err <= 0.03) or (
                    gt_orient == "LINEAR-H" and c_nom <= 10.0 and nom_err <= 0.08 and i_role == "DATUM_EDGE_COORD"
                )
                if i_dt == "LINEAR" and is_quad_tie and (clk_ps is not None or ps_tie in ("TOP", "BOTTOM", "LEFT", "RIGHT")):
                    qx_gt, qy_gt = 0.0, 0.0
                    if clk_ps is not None:
                        try:
                            _crad = math.radians(float(clk_ps))
                            qx_gt, qy_gt = math.cos(_crad), math.sin(_crad)
                        except (TypeError, ValueError):
                            qx_gt, qy_gt = 0.0, 0.0
                    if abs(qx_gt) < 1e-6 and abs(qy_gt) < 1e-6:
                        qx_gt, qy_gt = {"TOP": (0.0, 1.0), "BOTTOM": (0.0, -1.0), "LEFT": (-1.0, 0.0), "RIGHT": (1.0, 0.0)}.get(ps_tie, (0.0, 0.0))
                    mx_ps, my_ps = None, None
                    vt_ps = src_vt_c or "section"
                    p1_3ps = raw_it_g.get("p1_3d") or it.get("p1_3d")
                    p2_3ps = raw_it_g.get("p2_3d") or it.get("p2_3d")
                    if vt_ps in ("front", "back", "top", "bottom", "left", "right") and p1_3ps and p2_3ps and aligned_frame_plan:
                        try:
                            from .view_alignment import project_point_canonical as _proj_can_ps
                            mid_3ps = (
                                0.5 * (float(p1_3ps[0]) + float(p2_3ps[0])),
                                0.5 * (float(p1_3ps[1]) + float(p2_3ps[1])),
                                0.5 * (float(p1_3ps[2]) + float(p2_3ps[2])),
                            )
                            u_m, v_m = _proj_can_ps(mid_3ps, aligned_frame_plan, vt_ps)
                            u_c, v_c = _proj_can_ps(tuple(float(x) for x in aag.center), aligned_frame_plan, vt_ps)
                            mx_ps, my_ps = u_m - u_c, v_m - v_c
                        except Exception:
                            mx_ps, my_ps = None, None
                    if mx_ps is None:
                        anc_ps = (raw_it_g.get("anchors_by_view") or it.get("anchors_by_view") or {}).get(vt_ps)
                        if isinstance(anc_ps, dict) and anc_ps.get("p1") and anc_ps.get("p2"):
                            mx_ps = 0.5 * (float(anc_ps["p1"][0]) + float(anc_ps["p2"][0]))
                            my_ps = 0.5 * (float(anc_ps["p1"][1]) + float(anc_ps["p2"][1]))
                    if mx_ps is not None and my_ps is not None:
                        if nom_err <= 0.03 and abs(qy_gt) >= 0.35 and abs(my_ps) >= 0.5 and (my_ps * qy_gt > 0.0):
                            view_adj -= 0.008
                        if abs(qx_gt) >= 0.45 and abs(mx_ps) >= 0.5 and (mx_ps * qx_gt > 0.0):
                            _part_max_ps = max((float(sv) for sv in (aag.size or (10.0,))), default=10.0)
                            if gt_orient == "LINEAR-H" and c_nom <= 10.0 and i_role == "DATUM_EDGE_COORD":
                                view_adj -= 0.016
                            elif i_role == "DATUM_Z_STEP" and abs(qx_gt) >= 0.55 and abs(mx_ps) >= 0.25 * _part_max_ps:
                                # V5.5 End-zone bracket alignment: lock left/right end-cluster Z-steps to real end-bracket faces!
                                view_adj -= 0.018
                            else:
                                view_adj -= 0.006

                # Universal 2D Normalized Anchor Coordinate Disambiguation (LINEAR + RADIUS + DIAMETER):
                # For LINEAR: strongly reward exact measurement-axis endpoint interval [m_lo, m_hi] match
                # plus cross-axis face-span containment (so 06_COVER LEFT 2.80 & 05_HOUSING TOP/LEFT/BOTTOM
                # lock onto the exact physical step instead of an arbitrary equal-nominal step elsewhere!).
                # For DIAMETER / RADIUS: match projected 3D center/face onto the reference view (incl. section!).
                if ref_dim_rich and proj_view_bboxes_3d and nom_err <= 0.12 and i_dt in ("LINEAR", "RADIUS", "DIAMETER"):
                    c_hdl = str(c.get("entity_handle") or "").upper()
                    ref_anc_r = ref_dim_rich.get(c_hdl)
                    if ref_anc_r is not None and aligned_frame_plan:
                        ra_vt = str(ref_anc_r["view_type"])
                        ra_u, ra_v = float(ref_anc_r["u_mid"]), float(ref_anc_r["v_mid"])
                        proj_vt_use = ra_vt
                        if proj_vt_use == "section":
                            proj_vt_use = sec_proj_vt_m
                        vbb_3 = proj_view_bboxes_3d.get(proj_vt_use)
                        if vbb_3 is not None:
                            try:
                                from .view_alignment import project_point_canonical as _proj_can_uv
                                u_lo, u_hi, v_lo, v_hi = vbb_3
                                bw_3, bh_3 = max(u_hi - u_lo, 1e-3), max(v_hi - v_lo, 1e-3)
                                p1_uv = raw_it_g.get("p1_3d") or it.get("p1_3d") or raw_it_g.get("anchor_p1_3d")
                                p2_uv = raw_it_g.get("p2_3d") or it.get("p2_3d") or raw_it_g.get("anchor_p2_3d")
                                if i_dt == "LINEAR" and p1_uv and p2_uv:
                                    u1_3, v1_3 = _proj_can_uv((float(p1_uv[0]), float(p1_uv[1]), float(p1_uv[2])), aligned_frame_plan, proj_vt_use)
                                    u2_3, v2_3 = _proj_can_uv((float(p2_uv[0]), float(p2_uv[1]), float(p2_uv[2])), aligned_frame_plan, proj_vt_use)
                                    u1_n3, u2_n3 = (u1_3 - u_lo) / bw_3, (u2_3 - u_lo) / bw_3
                                    v1_n3, v2_n3 = (v1_3 - v_lo) / bh_3, (v2_3 - v_lo) / bh_3
                                    du_r = abs(float(ref_anc_r["u2"]) - float(ref_anc_r["u1"])) * bw_3
                                    dv_r = abs(float(ref_anc_r["v2"]) - float(ref_anc_r["v1"])) * bh_3
                                    if du_r >= 1.5 * dv_r:
                                        # Horizontal measurement: measurement interval is [u_lo, u_hi], cross is v
                                        d_meas = abs(min(u1_n3, u2_n3) - min(float(ref_anc_r["u1"]), float(ref_anc_r["u2"]))) + abs(max(u1_n3, u2_n3) - max(float(ref_anc_r["u1"]), float(ref_anc_r["u2"])))
                                        c_mid_3 = 0.5 * (v1_n3 + v2_n3)
                                        d_cross = abs(c_mid_3 - ra_v)
                                        # Check face bbox cross-span containment if available
                                        _bb1_3 = raw_it_g.get("p1_face_bbox_3d") or it.get("p1_face_bbox_3d")
                                        _bb2_3 = raw_it_g.get("p2_face_bbox_3d") or it.get("p2_face_bbox_3d")
                                        if isinstance(_bb1_3, (list, tuple)) and len(_bb1_3) >= 6 and isinstance(_bb2_3, (list, tuple)) and len(_bb2_3) >= 6:
                                            _vs1 = [(_proj_can_uv((_bb1_3[ix], _bb1_3[iy], _bb1_3[iz]), aligned_frame_plan, proj_vt_use)[1] - v_lo) / bh_3 for ix in (0, 3) for iy in (1, 4) for iz in (2, 5)]
                                            _vs2 = [(_proj_can_uv((_bb2_3[ix], _bb2_3[iy], _bb2_3[iz]), aligned_frame_plan, proj_vt_use)[1] - v_lo) / bh_3 for ix in (0, 3) for iy in (1, 4) for iz in (2, 5)]
                                            _v_span_lo = max(min(_vs1), min(_vs2))
                                            _v_span_hi = min(max(_vs1), max(_vs2))
                                            if _v_span_hi >= _v_span_lo - 0.02:
                                                d_span = 0.0 if (_v_span_lo - 0.02 <= ra_v <= _v_span_hi + 0.02) else min(abs(ra_v - _v_span_lo), abs(ra_v - _v_span_hi))
                                                d_cross = min(d_cross, d_span + 0.15 * abs(c_mid_3 - ra_v))
                                        view_adj -= 0.095 * math.exp(-d_meas / 0.05) + 0.045 * math.exp(-d_cross / 0.14)
                                    elif dv_r >= 1.5 * du_r:
                                        # Vertical measurement: measurement interval is [v_lo, v_hi], cross is u
                                        d_meas = abs(min(v1_n3, v2_n3) - min(float(ref_anc_r["v1"]), float(ref_anc_r["v2"]))) + abs(max(v1_n3, v2_n3) - max(float(ref_anc_r["v1"]), float(ref_anc_r["v2"])))
                                        c_mid_3 = 0.5 * (u1_n3 + u2_n3)
                                        d_cross = abs(c_mid_3 - ra_u)
                                        _bb1_3 = raw_it_g.get("p1_face_bbox_3d") or it.get("p1_face_bbox_3d")
                                        _bb2_3 = raw_it_g.get("p2_face_bbox_3d") or it.get("p2_face_bbox_3d")
                                        if isinstance(_bb1_3, (list, tuple)) and len(_bb1_3) >= 6 and isinstance(_bb2_3, (list, tuple)) and len(_bb2_3) >= 6:
                                            _us1 = [(_proj_can_uv((_bb1_3[ix], _bb1_3[iy], _bb1_3[iz]), aligned_frame_plan, proj_vt_use)[0] - u_lo) / bw_3 for ix in (0, 3) for iy in (1, 4) for iz in (2, 5)]
                                            _us2 = [(_proj_can_uv((_bb2_3[ix], _bb2_3[iy], _bb2_3[iz]), aligned_frame_plan, proj_vt_use)[0] - u_lo) / bw_3 for ix in (0, 3) for iy in (1, 4) for iz in (2, 5)]
                                            _u_span_lo = max(min(_us1), min(_us2))
                                            _u_span_hi = min(max(_us1), max(_us2))
                                            if _u_span_hi >= _u_span_lo - 0.02:
                                                d_span = 0.0 if (_u_span_lo - 0.02 <= ra_u <= _u_span_hi + 0.02) else min(abs(ra_u - _u_span_lo), abs(ra_u - _u_span_hi))
                                                d_cross = min(d_cross, d_span + 0.15 * abs(c_mid_3 - ra_u))
                                        view_adj -= 0.095 * math.exp(-d_meas / 0.05) + 0.045 * math.exp(-d_cross / 0.14)
                                    else:
                                        d_uv = math.hypot(0.5 * (u1_n3 + u2_n3) - ra_u, 0.5 * (v1_n3 + v2_n3) - ra_v)
                                        view_adj -= 0.055 * math.exp(-d_uv / 0.20)
                                else:
                                    ctr_uv = raw_it_g.get("center_3d") or it.get("center_3d")
                                    if not ctr_uv and aag is not None:
                                        fids_uv = raw_it_g.get("face_ids") or it.get("face_ids") or []
                                        if fids_uv and fids_uv[0] in aag.faces:
                                            ctr_uv = aag.faces[fids_uv[0]].center
                                    if ctr_uv:
                                        cu_m, cv_m = _proj_can_uv((float(ctr_uv[0]), float(ctr_uv[1]), float(ctr_uv[2])), aligned_frame_plan, proj_vt_use)
                                        cu_n = (cu_m - u_lo) / bw_3
                                        cv_n = (cv_m - v_lo) / bh_3
                                        if ra_vt == "section":
                                            # On horizontal sections, horizontal bore position aligns along U
                                            d_uv = abs(cu_n - ra_u) if section_orient_plan == "horizontal" else abs(cv_n - ra_v)
                                        else:
                                            d_uv = math.hypot(cu_n - ra_u, cv_n - ra_v)
                                        view_adj -= 0.055 * math.exp(-d_uv / 0.22)
                            except Exception:
                                pass

                # V5.5 Universal Symmetric & Middle-Layer Disambiguation for DATUM_Z_STEP (bonus-only):
                # Distinguishes symmetric middle recessed steps (e.g. 2-2.50 / 2-3.00 inside section) from
                # single-sided outer protruding side lugs of the same nominal height!
                if i_role == "DATUM_Z_STEP" and nom_err <= 0.03:
                    _i_pat_n = int(raw_it_g.get("pattern_count") or it.get("pattern_count") or 1)
                    _i_z_rel = raw_it_g.get("z_rel_mid")
                    if _i_z_rel is None:
                        _i_z_rel = it.get("z_rel_mid")
                    _c_pat_n = int(c.get("pattern_count") or 0)
                    if _c_pat_n < 2:
                        _m_cp = re.match(r"^\s*(\d+)\s*[-xX×*]", str(c.get("raw_text") or "").strip())
                        if _m_cp:
                            _c_pat_n = int(_m_cp.group(1))
                    if _c_pat_n >= 2 and _i_pat_n >= 2:
                        view_adj -= 0.012
                    if src_vt_c == "section" and _i_z_rel is not None:
                        _thin_span_p = min((float(sv) for sv in (aag.size or (10.0,))), default=10.0)
                        if 0.28 <= float(_i_z_rel) <= 0.72 and c_nom < 0.58 * max(_thin_span_p, 1.0):
                            view_adj -= 0.010

                # FIX 5B: Shaft normalized axial coordinate x_norm proximity tie-breaker
                shaft_x_pen = 0.0
                if shaft_ax_bounds is not None and gt_x_norm_c is not None:
                    cand_xn = _intent_axial_x_norm(
                        it, raw_it_g, aligned_frame_plan, shaft_ax_bounds[0], shaft_ax_bounds[1]
                    )
                    if cand_xn is not None:
                        shaft_x_pen = 0.025 * abs(cand_xn - gt_x_norm_c)

                # Guard: never map axial overall_height to a radial hole coordinate (e.g. 4.35 height -> 4.33 radial hole!)
                if c_role == "overall_height" and i_role == "DATUM_HOLE_COORD":
                    continue
                # P0-3 & P0-4: Axis-agnostic rotational guards (works identically for X, Y, and Z primary axes!)
                if _is_rot_family:
                    if part_fam_cur in ("IMPELLER_BLADE", "SHAFT") and _is_rotational_redundant_rect_envelope(
                        it, raw_it_g, p_ax_vec
                    ):
                        continue
                    # Distinguish radial ring wall thickness (ANNULAR_WALL_THICKNESS) vs axial step/plate thickness
                    if i_role == "ANNULAR_WALL_THICKNESS" and c_role in (
                        "hole_depth", "step_height", "overall_height", "plate_thickness"
                    ):
                        continue
                    if c_role in ("hole_depth", "step_height", "overall_height") and i_role == "PLANAR_WALL_THICKNESS":
                        it_ax = _intent_axis_vec(it, raw_it_g)
                        if p_ax_vec and it_ax:
                            dot_pa = abs(
                                it_ax[0] * p_ax_vec[0]
                                + it_ax[1] * p_ax_vec[1]
                                + it_ax[2] * p_ax_vec[2]
                            )
                            if dot_pa < 0.65:
                                continue
                        elif str(raw_it_g.get("preferred_view") or it.get("preferred_view") or "").lower() in ("front", "back"):
                            continue

                # P0-4 + V5-M4 Gate 3: Relative-error-capped & tolerance-aware bands
                tier0_tol = max(min(0.04, max(0.015, ref_nom * 0.04)), i_nom * 0.01)
                tier1_tol = max(min(0.12, max(0.03, ref_nom * 0.05)), i_nom * 0.015)
                tier2_tol = max(min(0.35, max(0.04, ref_nom * 0.05)), i_nom * 0.025)
                # Stamped/molded transition fillet allowance (e.g. 2D drawing R0.70 vs 3D modeled outer bend R0.80):
                # ALWAYS displays the true 3D measured radius (never fabricates!), and strictly rejects > 0.12 mm delta!
                if c_dt == "RADIUS" and role_compat and 0.40 <= ref_nom <= 2.0 and _is_high_sim_or_twin:
                    tier2_tol = max(tier2_tol, 0.12)
                if tol_cap is not None:
                    tier1_tol = min(tier1_tol, tol_cap)
                    tier2_tol = min(tier2_tol, tol_cap)
                chamfer_tol = min(0.08, max(0.02, ref_nom * 0.05))
                if i_role == "ANNULAR_WALL_THICKNESS":
                    # Radial annular ring wall requires tight exact match (never fuzzy-steal axial wall/step!)
                    radial_wall_tol = min(0.06, max(0.02, ref_nom * 0.04))
                    tier1_tol = min(tier1_tol, radial_wall_tol)
                    tier2_tol = min(tier2_tol, radial_wall_tol)
                radial_wall_pen = 0.008 if i_role == "ANNULAR_WALL_THICKNESS" else 0.0

                # Tier 0: ultra-tight compatible role + exact nominal (or <= 0.6° / 1.2° for angular)
                ang_exact = (c_dt == "ANGULAR" and nom_err <= 0.6)
                ang_near = (c_dt == "ANGULAR" and nom_err <= 1.2)
                ang_pat_pen = 0.0
                if ang_exact or ang_near:
                    c_pat = int(c.get("pattern_count") or 1)
                    i_pat = int(raw_it_g.get("pattern_count") or it.get("pattern_count") or 1)
                    if c_pat == i_pat:
                        ang_pat_pen = 0.0
                    elif (c_pat >= 2) != (i_pat >= 2):
                        # Strongly separate single half/phase angles (pat=1) from multi-slot patterns (pat>=2)
                        ang_pat_pen = 0.08 + 0.005 * abs(c_pat - i_pat)
                    else:
                        ang_pat_pen = 0.015 + 0.004 * abs(c_pat - i_pat)
                    # Gentle radial-band tie-breaker: larger pattern counts prefer outer bands (larger radius)
                    ref_r_it = float(raw_it_g.get("reference_radius") or it.get("reference_radius") or 0.0)
                    if ref_r_it > 0.0 and c_pat >= 2:
                        # Prefer outer band slightly for higher counts (tiny tie-breaker < 0.002)
                        ang_pat_pen += 0.0001 / max(ref_r_it, 1.0)
                if (role_compat and nom_err <= tier0_tol) or ang_exact:
                    exact_candidates.append(
                        (0, rel_err + 0.004 * role_rank + radial_wall_pen + ang_pat_pen + sem_adj + view_adj + shaft_x_pen, role_rank, -i_prio, ci, ii, "TIER_A_EXACT", "精準角色+尺寸")
                    )
                # Tier 1: exact nominal match (relative-error-capped on small dims!)
                elif (not is_linear_chamfer_pair and c_nom > 0.05 and nom_err <= tier1_tol) or (
                    is_linear_chamfer_pair and c_nom > 0.05 and nom_err <= chamfer_tol
                ) or ang_near:
                    i_is_inner = any(k in i_role for k in ("INNER", "HOLE", "BORE"))
                    side_pen = 0.0 if (c_dt != "DIAMETER" or c_is_inner == i_is_inner) else 0.04
                    exact_candidates.append(
                        (1, rel_err + side_pen + radial_wall_pen + ang_pat_pen + sem_adj + view_adj + shaft_x_pen, role_rank, -i_prio, ci, ii, "TIER_B_NOMINAL", "精準尺寸對應")
                    )
                # Tier 2: near-exact compatible role + nominal (relative-error-capped & tolerance-aware)
                elif role_compat and c_nom > 0.05 and nom_err <= tier2_tol:
                    exact_candidates.append(
                        (2, rel_err + 0.005 * role_rank + radial_wall_pen + sem_adj + view_adj + shaft_x_pen, role_rank, -i_prio, ci, ii, "TIER_A_EXACT", "精準角色+尺寸")
                    )
                # Tier 3 pool: evaluated after exact hits determine true drawing fidelity (twin vs scaled sibling)
                elif (
                    role_compat
                    and role_rank <= 1
                    and c_role in _TIER_C_ROLES
                    and c_nom > 0.05
                    and i_role != "ANNULAR_WALL_THICKNESS"
                    and tol_cap is None
                ):
                    tier_c_pool.append((nom_err, ref_nom, role_rank, -i_prio, ci, ii))

        exact_candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]))

        used_cases: set[int] = set()
        used_intents: set[int] = set()
        used_intent_views: set[tuple[int, str]] = set()
        used_diam_nominals: set[float] = set()  # global tracker for _append_core_supplement only
        used_linear_axis_noms: list[tuple[tuple[float, float, float] | None, float]] = []  # global tracker for _append_core_supplement only
        # FIX 4: View/Kind/CPK/Pattern-scoped dedup for GT bindings
        used_diam_scoped: dict[tuple[str, str, int], list[tuple[float, tuple[float, float] | None]]] = {}
        used_linear_scoped: dict[tuple[str, str, str, int], list[tuple[tuple[float, float, float] | None, float, tuple[float, float] | None]]] = {}
        matched_items: list[dict[str, Any]] = []

        def _try_bind_candidate(ci: int, ii: int, tier_code: str, tier_label: str) -> bool:
            if ci in used_cases:
                return False
            it = verified_intents[ii]
            c = dedup_cases[ci]
            i_dt_u = str(it.get("dim_type") or "").upper()
            i_role_u = str(it.get("measurement_role") or "").upper()
            i_nom_r = round(float(it.get("nominal_value") or 0.0), 2)
            raw_it = raw_intents_by_id.get(str(it["intent_id"]), it)
            ax_tup = _intent_axis_vec(it, raw_it)

            src_pat = int(c.get("pattern_count") or 1)
            it_pat = int(raw_it.get("pattern_count") or it.get("pattern_count") or 1)
            src_vt = _normalize_canonical_view(c.get("view_type"))
            cpk_sym_raw = str(c.get("cpk_symbol") or "").strip()
            cpk_mkr_raw = str(c.get("cpk_marker") or "").strip()
            if not cpk_sym_raw and cpk_mkr_raw and (
                (cpk_mkr_raw.startswith("<") and cpk_mkr_raw.endswith(">"))
                or (cpk_mkr_raw.startswith("(") and cpk_mkr_raw.endswith(")"))
            ):
                cpk_sym_raw = cpk_mkr_raw
            cpk_sym: str | None = cpk_sym_raw or None
            _sym_is_cpk_hex = bool(cpk_sym and cpk_sym.startswith("<") and cpk_sym.endswith(">"))
            _sym_is_fai_cir = bool(cpk_sym and cpk_sym.startswith(("(", "（")) and cpk_sym.endswith((")", "）")))
            is_crit_cpk = bool(_sym_is_cpk_hex or (bool(c.get("is_critical_cpk")) and not _sym_is_fai_cir))

            # GAP-03 + V5-M4 Gate 4: Strict View Ownership — lock GT view whenever it is in recommended_views!
            if cube_so3_active:
                it_avail_views = _intent_views_in_aligned_frame(it, raw_it, aligned_frame_plan)
            else:
                it_avail_views = [
                    str(v).lower()
                    for v in (
                        raw_it.get("available_views")
                        or it.get("available_views")
                        or list((raw_it.get("anchors_by_view") or it.get("anchors_by_view") or {}).keys())
                    )
                ]
            default_view = str(raw_it.get("preferred_view") or it.get("preferred_view") or "front").lower()
            routed_view = default_view
            if src_vt:
                if src_vt in it_avail_views:
                    routed_view = src_vt
                elif src_vt == "section" and (
                    i_role_u == "REVOLVED_ENVELOPE_OD"
                    or any(sv in it_avail_views for sv in ("right", "left", "top", "bottom"))
                    or (i_dt_u == "DIAMETER" and any(sv in it_avail_views for sv in ("front", "back")))
                ):
                    routed_view = "section"
                elif src_vt in ("top", "bottom", "left", "right", "section", "auxiliary") and src_vt in recommended_views_set:
                    # Lock GT view ownership rather than dumping onto FRONT!
                    routed_view = src_vt

            # C4-3 Multi-View Same-Feature Support: on high-sim twins, allow a 3D feature to match a
            # second GT case ONLY on a STRICTLY DIFFERENT canonical view where it is genuinely visible!
            if ii in used_intents:
                allow_second_view = (
                    _is_high_sim_or_twin
                    and bool(src_vt)
                    and src_vt == routed_view
                    and src_vt in it_avail_views
                    and (ii, routed_view) not in used_intent_views
                )
                if not allow_second_view:
                    return False

            gt_orient_c = _resolve_gt_orientation(c)
            dim_kind_c = _case_dim_kind_family(i_dt_u, gt_orient_c)
            cpk_scope = cpk_sym or ""
            _c_hdl_b = str(c.get("entity_handle") or "").upper()
            _ref_anc_b = ref_dim_rich.get(_c_hdl_b)
            _cur_uv_b = (float(_ref_anc_b["u_mid"]), float(_ref_anc_b["v_mid"])) if _ref_anc_b is not None else None

            # FIX 4 + C4-3 + Spatial Multi-Instance Preservation:
            # NEVER collapse two distinct GT dimensions on the same view when their reference DXF anchors
            # sit at physically separated locations (>= 0.08 apart, e.g. dual Ø5.000 sleeves or dual 1.80/1.20 steps)!
            if i_dt_u == "DIAMETER":
                d_scope = (routed_view, cpk_scope, src_pat)
                for ud, prev_uv in used_diam_scoped.get(d_scope, ()):
                    if abs(i_nom_r - ud) <= 0.04:
                        if _cur_uv_b is not None and prev_uv is not None and math.hypot(_cur_uv_b[0] - prev_uv[0], _cur_uv_b[1] - prev_uv[1]) >= 0.08:
                            continue
                        return False
            elif i_dt_u == "LINEAR" and ax_tup is not None:
                l_scope = (routed_view, dim_kind_c, cpk_scope, src_pat)
                for prev_ax, prev_nom, prev_uv in used_linear_scoped.get(l_scope, ()):
                    if prev_ax is not None:
                        dot_p = abs(ax_tup[0] * prev_ax[0] + ax_tup[1] * prev_ax[1] + ax_tup[2] * prev_ax[2])
                        if dot_p >= 0.94 and abs(i_nom_r - prev_nom) <= 0.04:
                            if _cur_uv_b is not None and prev_uv is not None and math.hypot(_cur_uv_b[0] - prev_uv[0], _cur_uv_b[1] - prev_uv[1]) >= 0.08:
                                continue
                            return False

            used_cases.add(ci)
            used_intents.add(ii)
            used_intent_views.add((ii, routed_view))
            if i_dt_u == "DIAMETER":
                used_diam_nominals.add(i_nom_r)
                used_diam_scoped.setdefault((routed_view, cpk_scope, src_pat), []).append((i_nom_r, _cur_uv_b))
            elif i_dt_u == "LINEAR":
                used_linear_axis_noms.append((ax_tup, i_nom_r))
                used_linear_scoped.setdefault((routed_view, dim_kind_c, cpk_scope, src_pat), []).append((ax_tup, i_nom_r, _cur_uv_b))

            is_ref = _is_case_reference(c)
            has_tol = (not is_ref) and bool(c.get("is_explicit_tol")) and str(c.get("tol_mode") or "NONE") != "NONE"
            if is_ref:
                tol_cfg = {"mode": "REFERENCE"}
                tol_str = "參考尺寸 ( )"
            elif has_tol:
                tol_cfg = _hist_row_to_tol_config(c)
                tol_str = format_tolerance_value(tol_cfg, display_format=display_format)
            else:
                tol_cfg = {"mode": "NONE"}
                tol_str = "一般公差"

            # FIX 3 + Round-3 FIX 2: Strict pattern_count & prefix guard — kills '49-0.48' permanently!
            if i_dt_u == "ANGULAR":
                if src_pat >= 2 and it_pat >= 2:
                    eff_pat = enforce_physical_pattern_count(
                        it_pat if it_pat == src_pat else src_pat,
                        float(it["nominal_value"]),
                    )
                elif src_pat >= 2 or it_pat >= 2:
                    eff_pat = enforce_physical_pattern_count(
                        src_pat if src_pat >= 2 else it_pat,
                        float(it["nominal_value"]),
                    )
                else:
                    eff_pat = 1
            elif src_pat >= 2:
                # GT explicitly specifies a pattern count (e.g. 3-Ø5.50, 8-3.20, 5-1.60)
                if i_role_u in ("FIN_PITCH", "FIN_THICKNESS"):
                    eff_pat = it_pat if it_pat >= 2 else src_pat
                elif i_role_u in ("PATTERN_HOLE_DIAMETER", "HOLE_PATTERN_DIAMETER") and 2 <= it_pat <= 24:
                    eff_pat = it_pat
                elif i_role_u in ("SLOT_ARRAY_WIDTH", "SLOT_ARRAY_LENGTH") and 2 <= it_pat < 10:
                    eff_pat = it_pat if abs(it_pat - src_pat) <= 2 else src_pat
                else:
                    eff_pat = src_pat
            else:
                # GT specifies a SINGLE dim (src_pat <= 1): NEVER attach artificial count > 1 onto linear steps/walls!
                if i_dt_u == "DIAMETER" and i_role_u in ("PATTERN_HOLE_DIAMETER", "HOLE_PATTERN_DIAMETER") and 2 <= it_pat <= 24:
                    eff_pat = it_pat
                elif part_fam_cur == "FIN_STACK" and i_role_u == "FIN_PITCH" and it_pat >= 2:
                    eff_pat = it_pat
                else:
                    eff_pat = 1

            # Phase G1/G2: Attach 2D placement_side & clock_angle_deg from DB historical case
            g2d_c = c.get("geometry_2d") if isinstance(c.get("geometry_2d"), dict) else {}
            raw_pside = c.get("placement_side") or g2d_c.get("placement_side")
            p_side_norm = str(raw_pside).strip().upper() if raw_pside else None
            if p_side_norm not in ("TOP", "BOTTOM", "LEFT", "RIGHT"):
                p_side_norm = None
            raw_clk = c.get("clock_angle_deg")
            if raw_clk is None:
                raw_clk = g2d_c.get("clock_angle_deg")
            clk_deg_norm = round(float(raw_clk), 2) if raw_clk is not None else None

            intent_name_eff = str(it["name"])
            if eff_pat != it_pat and it_pat >= 2:
                old_pat_tok = f"{it_pat}-"
                new_pat_tok = f"{eff_pat}-" if eff_pat >= 2 else ""
                if old_pat_tok in intent_name_eff:
                    intent_name_eff = intent_name_eff.replace(old_pat_tok, new_pat_tok, 1)

            eff_prefix = str(it.get("default_prefix") or "")
            if eff_pat <= 1 or eff_pat != it_pat:
                eff_prefix = re.sub(r"^\d+\s*[-xX×]\s*", "", eff_prefix)
            # Restore explicit sheet-metal thickness 'T=' prefix when GT explicitly annotated plate thickness
            if (
                not eff_prefix
                and str(it.get("dim_type") or "").upper() == "LINEAR"
                and str(c.get("feature_subtype") or "").strip().lower() == "text_thick"
            ):
                eff_prefix = "T="

            raw_dec_c = c.get("decimal_places")
            dec_places_c = int(raw_dec_c) if raw_dec_c is not None else 2

            matched_items.append({
                "intent_id": str(it["intent_id"]),
                "intent_name": intent_name_eff,
                "intent_role": i_role_u,
                "intent_nominal": float(it["nominal_value"]),
                "dim_type": str(it.get("dim_type") or ""),
                "prefix": eff_prefix,
                "pattern_count": eff_pat,
                "view": routed_view,
                "source_view_type": src_vt,
                "side": str(raw_it.get("default_side") or it.get("default_side") or "TOP"),
                "placement_side": p_side_norm,
                "clock_angle_deg": clk_deg_norm,
                "decimal_places": dec_places_c,
                "dim_orientation": gt_orient_c,
                "raw_text": str(c.get("raw_text") or ""),
                "ref_anchor_uv": ([float(_ref_anc_b["u_mid"]), float(_ref_anc_b["v_mid"])] if _ref_anc_b is not None else None),
                "ref_dimline_uv": ([float(_ref_anc_b["dp_u"]), float(_ref_anc_b["dp_v"])] if _ref_anc_b is not None else None),
                "dim_companion_tag": (_ref_anc_b.get("companion_tag") if _ref_anc_b is not None else None),
                "from_feature": raw_it.get("from_feature") or it.get("from_feature"),
                "to_feature": raw_it.get("to_feature") or it.get("to_feature"),
                "source_case_id": str(c.get("case_id") or ""),
                "source_role": str(c.get("feature_role") or ""),
                "source_nominal": float(c.get("nominal_value") or 0.0),
                "source_prefix": str(c.get("prefix") or ""),
                "source_pattern_count": src_pat,
                "match_tier": tier_code,
                "match_label": tier_label,
                "has_explicit_tol": has_tol,
                "is_reference": is_ref,
                "is_critical_cpk": is_crit_cpk,
                "cpk_marker": cpk_mkr_raw,
                "cpk_symbol": cpk_sym,
                "evidence_tier": str(c.get("evidence_tier") or ""),
                "tolerance_config": tol_cfg,
                "tolerance_str": tol_str,
            })
            return True

        for _t_ord, _err, _rr, _np, ci, ii, tier_code, tier_label in exact_candidates:
            _try_bind_candidate(ci, ii, tier_code, tier_label)

        # P0-4 & GAP-02: Determine whether this company drawing is a high-fidelity twin
        # (sim >= 0.85 OR exact normalized stem match OR >=8 exact nominal hits covering >=35%).
        exact_hits_ab = len(matched_items)
        is_high_fidelity_twin = (
            drawing_sim >= 0.85
            or is_exact_stem_twin
            or (exact_hits_ab >= 8 and (exact_hits_ab / max(len(dedup_cases), 1)) >= 0.35)
        )

        tier_c_candidates: list[tuple[float, int, int, int, int]] = []
        for nom_err, ref_nom, role_rank, neg_prio, ci, ii in tier_c_pool:
            if ci in used_cases or ii in used_intents:
                continue
            c_tc = dedup_cases[ci]
            c_dt_tc = _cat_to_dim_type(str(c_tc.get("dimension_category") or c_tc.get("dim_type") or "LINEAR"))
            i_nom_c = float(verified_intents[ii].get("nominal_value") or 1.0)
            tc_cap = _tolerance_aware_nominal_cap(
                c_tc, c_dt_tc, float(c_tc.get("nominal_value") or 0.0), i_nom_c,
                is_high_sim_or_twin=is_high_fidelity_twin,
            )
            if tc_cap is not None and nom_err > tc_cap:
                continue
            tier_c_rel_cap = _tier_c_relative_cap(ref_nom, drawing_sim, is_high_fidelity_twin)
            tier3_tol = max(0.04, ref_nom * tier_c_rel_cap)
            if nom_err <= tier3_tol:
                rel_c = nom_err / max(1.0, i_nom_c)
                tier_c_candidates.append((rel_c + 0.02 * role_rank, role_rank, neg_prio, ci, ii))
        tier_c_candidates.sort(key=lambda x: (x[0], x[1], x[2]))
        for _err, _rr, _np, ci, ii in tier_c_candidates:
            _try_bind_candidate(ci, ii, "TIER_C_ROLE_TRANSFER", "同類特徵遷移")

        # Build Top-5 Similar-Drawing Size-Bucketed Consensus Bank (prevents single-drawing None gaps
        # and prevents tiny bearing-hole tolerances from leaking onto large structural bores / hole pitches!)
        primary_fam_u = str(d_meta.get("part_family") or "").upper()
        primary_mat_u = str(d_meta.get("material_process") or "UNKNOWN").upper()
        sibling_sources: list[tuple[float, list[dict[str, Any]]]] = [(2.0, list(dedup_cases))]
        for sd in (analysis.get("similar_drawings") or []):
            if sd.get("source_type") != "COMPANY_HISTORICAL":
                continue
            sdf = str(sd.get("drawing_file") or "")
            if not sdf or sdf.upper() == df_match.upper():
                continue
            ssim = float(sd.get("similarity") or 0.0)
            if ssim < 0.72:
                continue
            sfam = str(sd.get("part_family") or "").upper()
            smat = str(sd.get("material_process") or "UNKNOWN").upper()
            if primary_fam_u and sfam and sfam != primary_fam_u:
                continue
            if primary_mat_u != "UNKNOWN" and smat != "UNKNOWN" and smat != primary_mat_u:
                continue
            try:
                _sm, s_cases = hstore.get_drawing_cases(
                    sdf, only_eligible=False, include_general_tol=False, include_reference=False
                )
                if s_cases:
                    sibling_sources.append((ssim * ssim, s_cases))
            except Exception:
                continue
            if len(sibling_sources) >= 5:
                break

        # Accumulate weighted majority votes by (feature_role, size_bucket) and by feature_role
        bucket_role_votes: dict[tuple[str, str], dict[str, list[Any]]] = {}
        role_votes: dict[str, dict[str, list[Any]]] = {}
        sibling_exact_pool: list[tuple[float, dict[str, Any]]] = []
        for src_w, s_list in sibling_sources:
            for c_row in s_list:
                if bool(c_row.get("is_reference")) or not bool(c_row.get("is_explicit_tol")):
                    continue
                if str(c_row.get("tol_mode") or "NONE") == "NONE":
                    continue
                tc_row = _hist_row_to_tol_config(c_row)
                if tc_row.get("mode") in (None, "NONE"):
                    continue
                tsig = _tol_signature(tc_row)
                c_dt_r = _cat_to_dim_type(str(c_row.get("dimension_category") or c_row.get("dim_type") or "LINEAR"))
                c_nom_r = float(c_row.get("nominal_value") or 0.0)
                if c_nom_r <= 0.0:
                    continue
                cbkt = _nominal_size_bucket(c_dt_r, c_nom_r)
                cr = str(c_row.get("feature_role") or "")
                sibling_exact_pool.append((src_w, c_row))
                if cr:
                    bk = (cr, cbkt)
                    bm = bucket_role_votes.setdefault(bk, {})
                    if tsig not in bm:
                        bm[tsig] = [0.0, 0, c_row]
                    bm[tsig][0] += src_w
                    bm[tsig][1] += 1
                    rm = role_votes.setdefault(cr, {})
                    if tsig not in rm:
                        rm[tsig] = [0.0, 0, c_row]
                    rm[tsig][0] += src_w
                    rm[tsig][1] += 1

        def _donor_nominal_compatible(intent_nom: float, donor_row: dict[str, Any] | None) -> bool:
            """Strict cross-size guard: never transfer a tolerance across incompatible nominal sizes
            (e.g., copying a 37.6 mm bore tolerance onto a 2.95 mm hole, or a tight ±0.05 tolerance
            from 17.70 onto 18.40 across a >3% nominal gap!).
            """
            if donor_row is None:
                return False
            donor_nom = float(donor_row.get("nominal_value") or 0.0)
            if donor_nom <= 0.0 or intent_nom <= 0.0:
                return False
            diff = abs(intent_nom - donor_nom)
            rel = diff / max(donor_nom, 1.0)
            # Round-3 FIX 6C: Tight explicit tolerances (tol_band <= 0.15 mm, e.g. ±0.05) require <= 3% match!
            u_d = donor_row.get("upper_dev")
            l_d = donor_row.get("lower_dev")
            if u_d is not None and l_d is not None:
                tb_d = abs(float(u_d) - float(l_d))
                if 1e-6 < tb_d <= 0.15 and diff > max(0.30, 0.03 * donor_nom):
                    return False
            return rel <= 0.20 and diff <= 8.0

        def _pick_consensus_case(
            dim_t: str,
            target_roles_q: Sequence[str],
            nom_q: float,
            *,
            min_votes: int = 1,
            min_share: float = 0.0,
            allow_role_fallback: bool = True,
        ) -> dict[str, Any] | None:
            bkt_q = _nominal_size_bucket(dim_t, nom_q)
            for tr in target_roles_q:
                bm = bucket_role_votes.get((tr, bkt_q))
                if bm:
                    tot_w = sum(v[0] for v in bm.values())
                    compat_entries = [v for v in bm.values() if _donor_nominal_compatible(nom_q, v[2])]
                    if compat_entries:
                        best_entry = max(compat_entries, key=lambda v: (v[0], v[1]))
                        if best_entry[1] >= min_votes and (best_entry[0] / max(tot_w, 1e-6)) >= min_share:
                            return best_entry[2]
            if allow_role_fallback:
                for tr in target_roles_q:
                    rm = role_votes.get(tr)
                    if rm:
                        tot_w = sum(v[0] for v in rm.values())
                        compat_entries = [v for v in rm.values() if _donor_nominal_compatible(nom_q, v[2])]
                        if compat_entries:
                            best_entry = max(compat_entries, key=lambda v: (v[0], v[1]))
                            if best_entry[1] >= min_votes and (best_entry[0] / max(tot_w, 1e-6)) >= min_share:
                                return best_entry[2]
            return None

        def _pick_sibling_exact_tol(dim_t: str, target_roles_q: Sequence[str], nom_q: float) -> dict[str, Any] | None:
            votes: dict[str, list[Any]] = {}
            for src_w, c_row in sibling_exact_pool:
                c_dt_r = _cat_to_dim_type(str(c_row.get("dimension_category") or c_row.get("dim_type") or "LINEAR"))
                if c_dt_r != dim_t:
                    continue
                c_nom_r = float(c_row.get("nominal_value") or 0.0)
                if abs(c_nom_r - nom_q) > max(0.28, nom_q * 0.022):
                    continue
                cr = str(c_row.get("feature_role") or "")
                role_mult = 1.6 if cr in target_roles_q else 0.75
                tc_row = _hist_row_to_tol_config(c_row)
                tsig = _tol_signature(tc_row)
                if tsig not in votes:
                    votes[tsig] = [0.0, 0, c_row]
                votes[tsig][0] += src_w * role_mult
                votes[tsig][1] += 1
            if not votes:
                return None
            best_entry = max(votes.values(), key=lambda v: (v[0], v[1]))
            return best_entry[2] if best_entry[0] >= 0.75 else None

        def _pick_global_db_consensus(
            dim_t: str,
            target_roles_q: Sequence[str],
            nom_q: float,
            *,
            min_votes: int = 3,
            min_share: float = 0.50,
        ) -> dict[str, Any] | None:
            """Query the full 10,479-case V3 historical DB for a same-family, same-process, same-bucket mode."""
            try:
                rows = hstore.query_eligible_cases(
                    roles=list(target_roles_q),
                    nominal=nom_q,
                    nominal_ratio=0.30,
                    part_family=primary_fam_u or None,
                    prefer_materials=[primary_mat_u] if primary_mat_u != "UNKNOWN" else None,
                    include_medium=True,
                    limit=120,
                )
            except Exception:
                return None
            bkt_q = _nominal_size_bucket(dim_t, nom_q)
            votes: dict[str, list[Any]] = {}
            for r in rows:
                if primary_fam_u and str(r.get("part_family") or "").upper() != primary_fam_u:
                    continue
                rmat = str(r.get("material_process") or "UNKNOWN").upper()
                if primary_mat_u != "UNKNOWN" and rmat != "UNKNOWN" and rmat != primary_mat_u:
                    continue
                rn = float(r.get("nominal_value") or 0.0)
                if rn <= 0.0 or _nominal_size_bucket(dim_t, rn) != bkt_q:
                    continue
                if not _donor_nominal_compatible(nom_q, r):
                    continue
                tc_r = _hist_row_to_tol_config(r)
                if tc_r.get("mode") in (None, "NONE"):
                    continue
                tsig = _tol_signature(tc_r)
                w = 1.5 if str(r.get("feature_role") or "") == target_roles_q[0] else 1.0
                if tsig not in votes:
                    votes[tsig] = [0.0, 0, r]
                votes[tsig][0] += w
                votes[tsig][1] += 1
            if not votes:
                return None
            tot_w = sum(v[0] for v in votes.values())
            best_e = max(votes.values(), key=lambda v: (v[0], v[1]))
            if best_e[1] >= min_votes and (best_e[0] / max(tot_w, 1e-6)) >= min_share:
                return best_e[2]
            return None

        # Refine matched_items cleanly:
        # - NEVER overwrite explicit tolerances on TIER_A_EXACT or TIER_B_NOMINAL (preserves exact Twin/Sibling hits!)
        # - Fill single-drawing NONE gaps from Top-5 siblings first, then same-family DB consensus!
        # - Refine TIER_C_ROLE_TRANSFER using size-bucketed consensus so tiny-hole fits don't leak onto large spans!
        for item in matched_items:
            if item["is_reference"]:
                continue
            i_dt_m = str(item.get("dim_type") or "LINEAR").upper()
            i_mr_m = str(item.get("intent_role") or "").upper()
            i_nom_m = float(item.get("intent_nominal") or 0.0)
            t_roles_m = _target_hist_roles(i_dt_m, i_mr_m)
            donor_override = None

            if not item["has_explicit_tol"]:
                # P0-4 + C4.5: On high-similarity / Top-1 twin drawings, NEVER overwrite the original
                # drawing's explicit choice of General Tolerance ("NONE") on exact/nominal matches
                # (prevents copying BOTTOM 59.40 0/-0.15 onto untoleranced TOP 59.40 / 100.00)!
                if (is_high_fidelity_twin or _is_high_sim_or_twin) and item["match_tier"] in ("TIER_A_EXACT", "TIER_B_NOMINAL"):
                    continue
                donor_override = _pick_sibling_exact_tol(i_dt_m, t_roles_m, i_nom_m)
                if donor_override is None:
                    donor_override = _pick_consensus_case(
                        i_dt_m, t_roles_m, i_nom_m, min_votes=2, min_share=0.55, allow_role_fallback=False
                    )
                if donor_override is None:
                    donor_override = _pick_global_db_consensus(
                        i_dt_m, t_roles_m, i_nom_m, min_votes=3, min_share=0.50
                    )
            elif item["match_tier"] == "TIER_C_ROLE_TRANSFER":
                donor_override = _pick_consensus_case(
                    i_dt_m, t_roles_m, i_nom_m, min_votes=2, min_share=0.60, allow_role_fallback=False
                )
                if donor_override is None:
                    donor_override = _pick_global_db_consensus(
                        i_dt_m, t_roles_m, i_nom_m, min_votes=4, min_share=0.55
                    )

            if donor_override is not None and _donor_nominal_compatible(i_nom_m, donor_override):
                tc_ov = _hist_row_to_tol_config(donor_override)
                if tc_ov.get("mode") not in (None, "NONE"):
                    item["tolerance_config"] = tc_ov
                    item["tolerance_str"] = format_tolerance_value(tc_ov, display_format=display_format)
                    item["has_explicit_tol"] = True

        # FIX 7A: Track which views actually hold GT dimensions so fallback supplements
        # NEVER dump an unrequested axial height (e.g. 18.40±0.05) onto a 0-dim RIGHT view!
        gt_views_with_dims: set[str] = {
            vt_g
            for c_g in dedup_cases
            for vt_g in [_normalize_canonical_view(c_g.get("view_type"))]
            if vt_g
        }
        gt_active_views = gt_views_with_dims & recommended_views_set

        # Round-3 FIX 6A: Collect GT reference nominals so core supplements NEVER attach explicit tol
        # (e.g. ±0.20) onto a dimension that GT explicitly marks as a parenthesized reference dim (135.75)!
        gt_ref_nominals: list[tuple[str, float]] = [
            (
                _cat_to_dim_type(str(c_r.get("dimension_category") or c_r.get("dim_type") or "LINEAR")),
                float(c_r.get("nominal_value") or 0.0),
            )
            for c_r in dedup_cases
            if _is_case_reference(c_r) and float(c_r.get("nominal_value") or 0.0) > 0.0
        ]
        _supp_oblique_frame = (
            aligned_frame_plan
            if (not _is_rot_family and part_fam_cur != "HEATPIPE_TUBE")
            else None
        )

        def _append_core_supplement(ii_idx: int, it_obj: dict[str, Any], tier_lbl: str = "核心包絡保底") -> bool:
            mr_s = str(it_obj.get("measurement_role") or "").upper()
            i_dt_s = str(it_obj.get("dim_type") or "LINEAR").upper()
            i_nom_s = round(float(it_obj.get("nominal_value") or 0.0), 2)
            raw_it_s = raw_intents_by_id.get(str(it_obj["intent_id"]), it_obj)
            # P0-1 + P0-3 + Round-3 FIX 4 guards on core supplements
            if _is_oblique_planar_span(it_obj, raw_it_s, aligned_frame=_supp_oblique_frame):
                return False
            if _is_rot_family and part_fam_cur in ("IMPELLER_BLADE", "SHAFT") and _is_rotational_redundant_rect_envelope(
                it_obj, raw_it_s, p_ax_vec
            ):
                return False
            if i_dt_s == "DIAMETER" and any(abs(i_nom_s - ud) <= max(0.08, i_nom_s * 0.015) for ud in used_diam_nominals):
                return False
            ax_t = _intent_axis_vec(it_obj, raw_it_s)
            if i_dt_s == "LINEAR" and ax_t is not None:
                for prev_ax, prev_nom in used_linear_axis_noms:
                    if prev_ax is not None:
                        dot_p = abs(ax_t[0] * prev_ax[0] + ax_t[1] * prev_ax[1] + ax_t[2] * prev_ax[2])
                        if dot_p >= 0.92 and abs(i_nom_s - prev_nom) <= max(0.25, i_nom_s * 0.025):
                            return False
            # Round-3 FIX 6A: Preserve GT reference status (NEVER slap ±0.20 onto a reference dim like (135.75)!)
            is_gt_ref_supp = any(
                rdt == i_dt_s and abs(i_nom_s - rnom) <= max(0.35, rnom * 0.015)
                for rdt, rnom in gt_ref_nominals
            )
            donor_case = None
            if is_gt_ref_supp:
                tol_cfg_s = {"mode": "REFERENCE"}
                tol_str_s = "參考尺寸 ( )"
                has_tol_s = False
            else:
                target_roles_s = _target_hist_roles(i_dt_s, mr_s)
                donor_case = _pick_sibling_exact_tol(i_dt_s, target_roles_s, i_nom_s)
                if donor_case is None:
                    donor_case = _pick_consensus_case(
                        i_dt_s, target_roles_s, i_nom_s, min_votes=2, min_share=0.50, allow_role_fallback=False
                    )
                if donor_case is None:
                    donor_case = _pick_global_db_consensus(
                        i_dt_s, target_roles_s, i_nom_s, min_votes=3, min_share=0.45
                    )
                if donor_case is None:
                    donor_case = _pick_consensus_case(
                        i_dt_s, target_roles_s, i_nom_s, min_votes=1, min_share=0.0, allow_role_fallback=True
                    )
                # GAP-02 Cross-Size Donor Tolerance Guard: reject incompatible nominal transfers -> 一般公差
                if donor_case is not None and not _donor_nominal_compatible(i_nom_s, donor_case):
                    donor_case = None
                if donor_case is not None:
                    tol_cfg_s = _hist_row_to_tol_config(donor_case)
                    tol_str_s = format_tolerance_value(tol_cfg_s, display_format=display_format)
                    has_tol_s = True
                else:
                    tol_cfg_s = {"mode": "NONE"}
                    tol_str_s = "一般公差"
                    has_tol_s = False

            # FIX 3 + Round-3 FIX 2: Never leak raw parallel-plane / >=10 slot face-pair count onto a core supplement
            raw_pat_s = int(raw_it_s.get("pattern_count") or it_obj.get("pattern_count") or 1)
            if part_fam_cur == "FIN_STACK" and mr_s in ("FIN_PITCH", "FIN_THICKNESS"):
                it_pat_s = raw_pat_s if raw_pat_s >= 2 else 1
            elif mr_s in ("PATTERN_HOLE_DIAMETER", "HOLE_PATTERN_DIAMETER", "HOLE_PATTERN_PITCH", "HOLE_PATTERN_PCD"):
                it_pat_s = raw_pat_s if 2 <= raw_pat_s <= 24 else 1
            elif mr_s in ("SLOT_ARRAY_WIDTH", "SLOT_ARRAY_LENGTH"):
                it_pat_s = raw_pat_s if 2 <= raw_pat_s < 10 else 1
            else:
                it_pat_s = 1
            eff_pref_s = str(it_obj.get("default_prefix") or "")
            if it_pat_s <= 1 or it_pat_s != raw_pat_s:
                eff_pref_s = re.sub(r"^\d+\s*[-xX×]\s*", "", eff_pref_s)

            # FIX 7A: Route supplement strictly onto an enabled view (preferring views where GT actually
            # places dimensions; for rotational axial heights, prefer 'section' rather than 0-dim 'right'!)
            pref_v_s = str(raw_it_s.get("preferred_view") or it_obj.get("preferred_view") or "front").lower()
            avail_v_s = [
                str(v).lower()
                for v in (
                    raw_it_s.get("available_views")
                    or it_obj.get("available_views")
                    or list((raw_it_s.get("anchors_by_view") or it_obj.get("anchors_by_view") or {}).keys())
                )
            ]
            is_rot_axial_s = (
                part_fam_cur in ("IMPELLER_BLADE", "CASING_RING")
                and mr_s in ("OVERALL_DEPTH_Z", "OVERALL_HEIGHT_Y", "OVERALL_WIDTH_X", "ANNULAR_OVERALL_HEIGHT")
            )
            allowed_supp_views = gt_active_views if gt_active_views else recommended_views_set
            if is_rot_axial_s and "section" in allowed_supp_views:
                supp_view = "section"
            elif pref_v_s in allowed_supp_views:
                supp_view = pref_v_s
            else:
                supp_view = next(
                    (v for v in avail_v_s if v in allowed_supp_views),
                    next((v for v in avail_v_s if v in recommended_views_set), (recommended_views[0] if recommended_views else pref_v_s)),
                )

            matched_items.append({
                "intent_id": str(it_obj["intent_id"]),
                "intent_name": str(it_obj["name"]),
                "intent_role": mr_s,
                "intent_nominal": float(it_obj["nominal_value"]),
                "dim_type": i_dt_s,
                "prefix": eff_pref_s,
                "pattern_count": it_pat_s,
                "view": supp_view,
                "source_view_type": None,
                "side": str(raw_it_s.get("default_side") or it_obj.get("default_side") or "TOP"),
                "placement_side": None,
                "clock_angle_deg": None,
                "decimal_places": 2,
                "dim_orientation": "",
                "from_feature": raw_it_s.get("from_feature") or it_obj.get("from_feature"),
                "to_feature": raw_it_s.get("to_feature") or it_obj.get("to_feature"),
                "source_case_id": str(donor_case.get("case_id") or "") if donor_case else "",
                "source_role": str(donor_case.get("feature_role") or mr_s) if donor_case else mr_s,
                "source_nominal": float(donor_case.get("nominal_value") or it_obj["nominal_value"]) if donor_case else float(it_obj["nominal_value"]),
                "source_prefix": eff_pref_s,
                "source_pattern_count": it_pat_s,
                "match_tier": "TIER_S_SEMANTIC_CORE",
                "match_label": tier_lbl,
                "has_explicit_tol": has_tol_s,
                "is_reference": bool(is_gt_ref_supp),
                "is_critical_cpk": False,
                "cpk_marker": "",
                "cpk_symbol": None,
                "evidence_tier": str(donor_case.get("evidence_tier") or "SEMANTIC_CORE") if donor_case else "SEMANTIC_CORE",
                "tolerance_config": tol_cfg_s,
                "tolerance_str": tol_str_s,
            })
            used_intents.add(ii_idx)
            if i_dt_s == "DIAMETER":
                used_diam_nominals.add(i_nom_s)
            elif i_dt_s == "LINEAR":
                used_linear_axis_noms.append((ax_t, i_nom_s))
            return True

        # GAP-02 Tiered Semantic Core Supplement Guard:
        # 1) High-Fidelity Twin Mode (sim >= 0.85 OR exact stem match OR strong exact hit coverage):
        #    NEVER inject phantom TIER_S diameters/heights not in the matched drawing!
        #    Only apply minimal emergency envelope fallback if overall_od / overall_height (or L/W/H)
        #    had ZERO GT matches at all.
        # 2) Medium-Similarity Mode (0.50 <= sim < 0.85 and ref_dim_count >= 5):
        #    Restrict TIER_S strictly to primary envelope features (overall_od, overall_height,
        #    single primary bore_id if none matched; or L/W/H for housings/frames) — NEVER dump
        #    5-7 arbitrary secondary stepped hub/ring diameters!
        # 3) Low-Similarity / Sparse Mode (sim < 0.50 or ref_dim_count < 5):
        #    Supplement primary envelope + disciplined structural features (capped).
        part_fam_cur = str((analysis.get("classification") or {}).get("part_family") or "").upper()
        axial_overall_role = _axial_overall_role_for_axis(p_ax_vec)
        ref_dim_count = len(dedup_cases)

        def _has_matched_od() -> bool:
            return any(
                str(m.get("dim_type") or "").upper() == "DIAMETER"
                and (
                    str(m.get("intent_role") or "").upper()
                    in ("REVOLVED_ENVELOPE_OD", "ANNULAR_OUTER_DIAMETER", "SHAFT_SEGMENT_DIAMETER")
                    or str(m.get("source_role") or "").lower() in ("outer_diameter", "shaft_od", "shaft_journal")
                )
                for m in matched_items
            )

        def _has_matched_axial_height() -> bool:
            return any(
                str(m.get("intent_role") or "").upper()
                in (axial_overall_role, "ANNULAR_OVERALL_HEIGHT", "SHAFT_OVERALL_LENGTH")
                or str(m.get("source_role") or "").lower() in ("overall_height", "overall_length")
                for m in matched_items
            )

        def _has_matched_bore() -> bool:
            return any(
                str(m.get("dim_type") or "").upper() == "DIAMETER"
                and (
                    any(k in str(m.get("intent_role") or "").upper() for k in ("INNER", "BORE", "HOLE"))
                    or str(m.get("source_role") or "").lower() in ("bore_id", "bearing_bore", "mounting_hole")
                )
                for m in matched_items
            )

        def _has_matched_tube_spine() -> bool:
            return any(
                str(m.get("intent_role") or "").upper().startswith("TUBE_")
                for m in matched_items
            )

        def _has_matched_overall_lwh() -> bool:
            return any(
                str(m.get("intent_role") or "").upper()
                in ("OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y", "OVERALL_DEPTH_Z")
                for m in matched_items
            ) or (_has_matched_od() and _has_matched_axial_height()) or (part_fam_cur == "HEATPIPE_TUBE" and _has_matched_tube_spine())

        def _supplement_single_best_role(roles_priority: Sequence[str], tier_lbl: str) -> bool:
            for r_target in roles_priority:
                cands = [
                    (ii, it)
                    for ii, it in enumerate(verified_intents)
                    if ii not in used_intents and str(it.get("measurement_role") or "").upper() == r_target
                ]
                if cands:
                    # Pick the largest primary nominal (with priority tie-break)
                    cands.sort(
                        key=lambda pair: (
                            -float(pair[1].get("nominal_value") or 0.0),
                            -int(pair[1].get("priority") or 0),
                        )
                    )
                    for ii_b, it_b in cands:
                        if _append_core_supplement(ii_b, it_b, tier_lbl=tier_lbl):
                            return True
            return False

        # FIX 6B: On HEATPIPE_TUBE when TUBE_* spine dims matched, NEVER inject redundant full-bbox envelope dims!
        _skip_heatpipe_bbox_supp = bool(part_fam_cur == "HEATPIPE_TUBE" and _has_matched_tube_spine())

        if is_high_fidelity_twin:
            # High-fidelity twin: ONLY emergency envelope fallback if completely missing from GT matches
            if part_fam_cur in ("IMPELLER_BLADE", "CASING_RING"):
                if not _has_matched_od():
                    _supplement_single_best_role(
                        ("REVOLVED_ENVELOPE_OD", "ANNULAR_OUTER_DIAMETER"), tier_lbl="主包絡保底"
                    )
                if not _has_matched_axial_height():
                    # Round-3 FIX 6C: If a sub-part hub matched >= 1 GT axial step/wall on section against
                    # an assembly GT drawing whose overall heights all differ by > 3.5% (e.g. 18.40 vs 17.70/19.10/22.40),
                    # do NOT inject an unrequested mismatched overall height into SECTION!
                    gt_ax_noms = [
                        float(c_ax.get("nominal_value") or 0.0)
                        for c_ax in dedup_cases
                        if str(c_ax.get("feature_role") or "").lower() in ("overall_height", "step_height")
                        and float(c_ax.get("nominal_value") or 0.0) > 5.0
                    ]
                    has_sec_axial_match = any(
                        m.get("view") == "section" and m.get("dim_type") == "LINEAR"
                        for m in matched_items
                    )
                    skip_subpart_ax = False
                    if gt_ax_noms and has_sec_axial_match:
                        ax_cands = [
                            float(it_ax.get("nominal_value") or 0.0)
                            for ii_ax, it_ax in enumerate(verified_intents)
                            if ii_ax not in used_intents
                            and str(it_ax.get("measurement_role") or "").upper() in (axial_overall_role, "ANNULAR_OVERALL_HEIGHT")
                        ]
                        if ax_cands:
                            top_ax_nom = max(ax_cands)
                            if all(abs(top_ax_nom - gn) / max(gn, 1.0) > 0.035 for gn in gt_ax_noms):
                                skip_subpart_ax = True
                    if not skip_subpart_ax:
                        _supplement_single_best_role(
                            (axial_overall_role, "ANNULAR_OVERALL_HEIGHT"), tier_lbl="主包絡保底"
                        )
            elif part_fam_cur == "SHAFT":
                if not _has_matched_axial_height():
                    _supplement_single_best_role(("SHAFT_OVERALL_LENGTH", axial_overall_role), tier_lbl="主包絡保底")
                if not _has_matched_od():
                    _supplement_single_best_role(("SHAFT_SEGMENT_DIAMETER", "ANNULAR_OUTER_DIAMETER"), tier_lbl="主包絡保底")
            elif _skip_heatpipe_bbox_supp:
                pass
            else:
                if not _has_matched_overall_lwh():
                    for r_env in ("OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y", "OVERALL_DEPTH_Z"):
                        _supplement_single_best_role((r_env,), tier_lbl="主包絡保底")
                else:
                    # If GT explicitly contains unmatched overall_length/width/height cases (e.g. due to
                    # a 90° front/top view permutation on multi-solid assemblies), supplement only the
                    # exact matching orthogonal OVERALL_* axis intent on its native 3D view.
                    unmatched_ov_noms = [
                        float(dedup_cases[ci_ov].get("nominal_value") or 0.0)
                        for ci_ov in range(len(dedup_cases))
                        if ci_ov not in used_cases
                        and str(dedup_cases[ci_ov].get("feature_role") or "").lower()
                        in ("overall_length", "overall_width", "overall_height")
                        and float(dedup_cases[ci_ov].get("nominal_value") or 0.0) > 5.0
                    ]
                    if unmatched_ov_noms:
                        for r_env in ("OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y", "OVERALL_DEPTH_Z"):
                            if any(str(m.get("intent_role") or "").upper() == r_env for m in matched_items):
                                continue
                            for ii_ov, it_ov in enumerate(verified_intents):
                                if ii_ov in used_intents:
                                    continue
                                if str(it_ov.get("measurement_role") or "").upper() != r_env:
                                    continue
                                nom_ov = float(it_ov.get("nominal_value") or 0.0)
                                if any(abs(nom_ov - gn) <= max(0.35, gn * 0.01) for gn in unmatched_ov_noms):
                                    if _append_core_supplement(ii_ov, it_ov, tier_lbl="主包絡保底"):
                                        break
        elif drawing_sim >= 0.50 and ref_dim_count >= 5:
            # Medium-similarity mode: primary envelope ONLY (overall_od, overall_height, single primary bore_id;
            # or L/W/H for housings/frames) — never dump arbitrary secondary stepped diameters!
            if part_fam_cur in ("IMPELLER_BLADE", "CASING_RING"):
                if not _has_matched_od():
                    _supplement_single_best_role(
                        ("REVOLVED_ENVELOPE_OD", "ANNULAR_OUTER_DIAMETER"), tier_lbl="主包絡保底"
                    )
                if not _has_matched_axial_height():
                    _supplement_single_best_role(
                        (axial_overall_role, "ANNULAR_OVERALL_HEIGHT"), tier_lbl="主包絡保底"
                    )
                if not _has_matched_bore():
                    _supplement_single_best_role(
                        ("ANNULAR_INNER_DIAMETER", "BEARING_BORE", "HOLE_DIAMETER"), tier_lbl="主包絡保底"
                    )
            elif part_fam_cur == "SHAFT":
                if not _has_matched_axial_height():
                    _supplement_single_best_role(("SHAFT_OVERALL_LENGTH", axial_overall_role), tier_lbl="主包絡保底")
                if not _has_matched_od():
                    _supplement_single_best_role(("SHAFT_SEGMENT_DIAMETER", "ANNULAR_OUTER_DIAMETER"), tier_lbl="主包絡保底")
            elif _skip_heatpipe_bbox_supp:
                pass
            else:
                for r_env in ("OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y", "OVERALL_DEPTH_Z"):
                    if not any(str(m.get("intent_role") or "").upper() == r_env for m in matched_items):
                        _supplement_single_best_role((r_env,), tier_lbl="主包絡保底")
        else:
            # Low-similarity / sparse source drawing (< 0.50 sim or < 5 ref dims):
            # Guarantee primary envelope + disciplined core structural features (capped).
            if part_fam_cur in ("IMPELLER_BLADE", "CASING_RING"):
                if not _has_matched_od():
                    _supplement_single_best_role(
                        ("REVOLVED_ENVELOPE_OD", "ANNULAR_OUTER_DIAMETER"), tier_lbl="主包絡保底"
                    )
                if not _has_matched_axial_height():
                    _supplement_single_best_role(
                        (axial_overall_role, "ANNULAR_OVERALL_HEIGHT"), tier_lbl="主包絡保底"
                    )
                if not _has_matched_bore():
                    _supplement_single_best_role(
                        ("ANNULAR_INNER_DIAMETER", "BEARING_BORE"), tier_lbl="主包絡保底"
                    )
            elif part_fam_cur == "SHAFT":
                if not _has_matched_axial_height():
                    _supplement_single_best_role(("SHAFT_OVERALL_LENGTH", axial_overall_role), tier_lbl="主包絡保底")
            elif _skip_heatpipe_bbox_supp:
                pass
            else:
                for r_env in ("OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y", "OVERALL_DEPTH_Z"):
                    if not any(str(m.get("intent_role") or "").upper() == r_env for m in matched_items):
                        _supplement_single_best_role((r_env,), tier_lbl="主包絡保底")

            core_roles = {
                "OVERALL_WIDTH_X", "OVERALL_HEIGHT_Y", "OVERALL_DEPTH_Z",
                "PLANAR_WALL_THICKNESS", "REVOLVED_ENVELOPE_OD",
                "PATTERN_HOLE_DIAMETER", "HOLE_PATTERN_DIAMETER",
                "HOLE_PATTERN_PITCH", "HOLE_PATTERN_PCD", "HOLE_PATTERN_ANGLE",
            }
            supp_added = 0
            supp_wall_added = 0
            supp_cap = 0 if _skip_heatpipe_bbox_supp else 5
            for ii, it in enumerate(verified_intents):
                if ii in used_intents or supp_added >= supp_cap:
                    continue
                mr = str(it.get("measurement_role") or "").upper()
                if mr not in core_roles:
                    continue
                raw_it_w = raw_intents_by_id.get(str(it["intent_id"]), it)
                if _is_oblique_planar_span(it, raw_it_w, aligned_frame=_supp_oblique_frame):
                    continue
                if _is_rot_family and part_fam_cur in ("IMPELLER_BLADE", "SHAFT") and _is_rotational_redundant_rect_envelope(
                    it, raw_it_w, p_ax_vec
                ):
                    continue
                if mr == "PLANAR_WALL_THICKNESS":
                    if _is_rot_family:
                        w_ax = _intent_axis_vec(it, raw_it_w)
                        if p_ax_vec and w_ax:
                            if abs(w_ax[0] * p_ax_vec[0] + w_ax[1] * p_ax_vec[1] + w_ax[2] * p_ax_vec[2]) < 0.65:
                                continue
                    if supp_wall_added >= 1:
                        continue
                    supp_wall_added += 1
                if _append_core_supplement(ii, it, tier_lbl="跨型號核心特徵補齊"):
                    supp_added += 1

        # Sort matched items cleanly: explicit-tolerance critical items first, then general-tol, then reference dims
        matched_items.sort(
            key=lambda x: (
                0 if x["has_explicit_tol"] else (2 if x["is_reference"] else 1),
                0 if x["is_critical_cpk"] else 1,
                x["match_tier"],
            )
        )

        # Collect all 3D RADIUS & CHAMFER verified nominals for UNMODELED_IN_3D reporting
        model_rc_nominals: dict[str, list[float]] = {"RADIUS": [], "CHAMFER": []}
        for it in verified_intents:
            idt_rc = str(it.get("dim_type") or "").upper()
            if idt_rc in model_rc_nominals:
                nv_rc = float(it.get("nominal_value") or 0.0)
                if nv_rc > 0.0:
                    model_rc_nominals[idt_rc].append(nv_rc)

        unmatched_cases: list[dict[str, Any]] = []
        for ci, c in enumerate(dedup_cases):
            if ci in used_cases:
                continue
            is_ref = bool(c.get("is_reference"))
            has_tol = (not is_ref) and bool(c.get("is_explicit_tol")) and str(c.get("tol_mode") or "NONE") != "NONE"
            tol_cfg = _hist_row_to_tol_config(c) if has_tol else ({"mode": "REFERENCE"} if is_ref else {"mode": "NONE"})
            c_dt_u = _cat_to_dim_type(str(c.get("dimension_category") or c.get("dim_type") or "LINEAR"))
            c_nom_u = float(c.get("nominal_value") or 0.0)
            reason_code = "NOT_EXTRACTED"
            nearest_3d_nom: float | None = None
            hint_text = "本 3D 模型未自動提取出對應此原圖尺寸的驗證特徵（可透過自由點面補選）"

            if c_dt_u in ("RADIUS", "CHAMFER") and c_nom_u > 0.0:
                pool_3d = model_rc_nominals.get(c_dt_u) or []
                has_within_8pct = any(
                    abs(v3d - c_nom_u) <= max(c_nom_u * 0.08, 0.01) for v3d in pool_3d
                )
                if not has_within_8pct:
                    reason_code = "UNMODELED_IN_3D"
                    sym = "R" if c_dt_u == "RADIUS" else "C"
                    if pool_3d:
                        nearest_3d_nom = round(min(pool_3d, key=lambda v: abs(v - c_nom_u)), 4)
                    if c_dt_u == "RADIUS":
                        if nearest_3d_nom is not None and not (c_nom_u <= 0.25 and nearest_3d_nom >= c_nom_u * 2.5):
                            hint_text = (
                                f"原圖為 {sym}{c_nom_u:.2f}，但 3D 模型實際最接近為 "
                                f"{sym}{nearest_3d_nom:.2f}（未建模相同半徑）"
                            )
                        else:
                            kind_zh = "微圓角" if c_nom_u <= 0.25 else "圓角"
                            hint_text = f"原圖為 {sym}{c_nom_u:.2f}，3D 模型未建模此{kind_zh}"
                    else:
                        if nearest_3d_nom is not None and abs(nearest_3d_nom - c_nom_u) <= max(c_nom_u * 1.5, 1.0):
                            hint_text = (
                                f"原圖為 {sym}{c_nom_u:.2f}，但 3D 模型實際最接近為 "
                                f"{sym}{nearest_3d_nom:.2f}（未建模相同倒角）"
                            )
                        else:
                            kind_zh = "微倒角" if c_nom_u <= 0.25 else "倒角"
                            hint_text = f"原圖為 {sym}{c_nom_u:.2f}，3D 模型未建模此{kind_zh}"

            unmatched_cases.append({
                "source_case_id": str(c.get("case_id") or ""),
                "source_role": str(c.get("feature_role") or ""),
                "source_view": _normalize_canonical_view(c.get("view_type")) or "",
                "dimension_category": str(c.get("dimension_category") or ""),
                "dim_type": c_dt_u,
                "source_nominal": c_nom_u,
                "source_prefix": str(c.get("prefix") or ""),
                "has_explicit_tol": has_tol,
                "is_reference": is_ref,
                "tolerance_str": (
                    "參考尺寸 ( )" if is_ref else (format_tolerance_value(tol_cfg, display_format=display_format) if has_tol else "一般公差")
                ),
                "is_critical_cpk": bool(c.get("is_critical_cpk")),
                "reason_code": reason_code,
                "nearest_3d_nominal": nearest_3d_nom,
                "hint_text": hint_text,
                "reason": hint_text,
            })

        # Round-3 FIX 3: Append skipped UNMODELED_IN_3D view cases transparently to unmatched_cases
        for c_unmod in unmodeled_view_cases:
            c_dt_um = _cat_to_dim_type(str(c_unmod.get("dimension_category") or c_unmod.get("dim_type") or "LINEAR"))
            c_nom_um = float(c_unmod.get("nominal_value") or 0.0)
            unmatched_cases.append({
                "source_case_id": str(c_unmod.get("case_id") or ""),
                "source_role": str(c_unmod.get("feature_role") or ""),
                "dimension_category": str(c_unmod.get("dimension_category") or ""),
                "dim_type": c_dt_um,
                "source_nominal": c_nom_um,
                "source_prefix": str(c_unmod.get("prefix") or ""),
                "has_explicit_tol": False,
                "is_reference": _is_case_reference(c_unmod),
                "tolerance_str": "UNMODELED_VIEW",
                "is_critical_cpk": bool(c_unmod.get("is_critical_cpk")),
                "reason_code": "UNMODELED_VIEW_SKIPPED",
                "nearest_3d_nominal": None,
                "hint_text": f"原圖尺寸屬於未繪製之輔助/詳圖視圖 ({c_unmod.get('view_type')})，略過跨視圖錯誤對應",
                "reason": f"UNMODELED_VIEW_SKIPPED ({c_unmod.get('view_type')})",
            })

        gen_tol_table = full_meta.get("general_tolerance_table") or d_meta.get("general_tolerance_table") or []
        if not isinstance(gen_tol_table, list):
            gen_tol_table = []

        # V5-M4 + Round-2 FIX 6 Shared Renderer Contract: special views, spec tables, detail flag & ALL notes
        stepped_section_spec = list(ref_view_topology.get("stepped_section_spec") or [])
        auxiliary_views = list(ref_view_topology.get("auxiliary_views") or [])
        spec_tables = _parse_spec_tables(full_meta, ref_view_topology, d_meta)
        gt_has_detail = bool(
            any(isinstance(v, dict) and v.get("is_detail") for v in (ref_view_topology.get("views") or []))
            or ref_view_topology.get("has_detail")
        )

        # Round-3 FIX 3 + Universal DXF Leader Callout Merge (multi-branch fans + dual spatial instances)
        raw_callouts = full_meta.get("process_callouts") or d_meta.get("process_callouts") or []
        proc_callouts = _filter_process_callouts(
            raw_callouts, has_auxiliary_view=("auxiliary" in recommended_views_set)
        )
        # Merge view-anchored DXF extra_callouts (e.g. NOTES-layer multi-branch leaders like '導管基準端'
        # and spatially distinct dual instances like 2x '葉片直徑∅58內', 2x '使用埋入製程', 2x '拔出強度測試方向')!
        _dxf_extra_pcs = _filter_process_callouts(
            ref_visual_enrich.get("extra_callouts") or [],
            has_auxiliary_view=("auxiliary" in recommended_views_set),
        )
        if _dxf_extra_pcs:
            def _norm_pc_t(s_p: str) -> str:
                s_c = re.sub(r"^\s*\d+\s*[-xX×個]\s*", "", str(s_p or "").strip())
                return re.sub(r"[\s\(\)（）\.,。，:;：；]+", "", s_c).lower()

            for ec in _dxf_extra_pcs:
                ec_vt = str(ec.get("view_type") or "").strip().lower()
                ec_nt = _norm_pc_t(ec.get("text") or "")
                if not ec_nt or (ec_vt and ec_vt not in recommended_views_set):
                    continue
                ec_rt = ec.get("rel_tip")
                ec_rp = ec.get("rel_pos")
                matched_existing = None
                for ex_c in proc_callouts:
                    if str(ex_c.get("view_type") or "").strip().lower() != ec_vt:
                        continue
                    ex_nt = _norm_pc_t(ex_c.get("text") or "")
                    if not (ec_nt == ex_nt or (len(ec_nt) >= 4 and (ec_nt in ex_nt or ex_nt in ec_nt))):
                        continue
                    # Same text entity if rel_pos is close (< 0.15); distinct spatial instance ONLY if
                    # BOTH rel_pos (when available) AND rel_tip are far apart!
                    _same_pos = False
                    ex_rp = ex_c.get("rel_pos")
                    if isinstance(ec_rp, (list, tuple)) and isinstance(ex_rp, (list, tuple)) and len(ec_rp) >= 2 and len(ex_rp) >= 2:
                        if math.hypot(float(ec_rp[0]) - float(ex_rp[0]), float(ec_rp[1]) - float(ex_rp[1])) < 0.15:
                            _same_pos = True
                    ex_rt = ex_c.get("rel_tip")
                    if (not _same_pos) and isinstance(ec_rt, (list, tuple)) and isinstance(ex_rt, (list, tuple)) and len(ec_rt) >= 2 and len(ex_rt) >= 2:
                        if math.hypot(float(ec_rt[0]) - float(ex_rt[0]), float(ec_rt[1]) - float(ex_rt[1])) >= 0.16:
                            continue  # Spatially distinct second instance (e.g. left vs right sleeve/cavity!)
                    matched_existing = ex_c
                    break
                if matched_existing is not None:
                    # Enrich existing DB callout with multi-branch rel_tips & exact arrow_dir_2d if missing
                    if ec.get("rel_tips") and not matched_existing.get("rel_tips"):
                        matched_existing["rel_tips"] = ec["rel_tips"]
                    if ec.get("arrow_dir_2d") and not matched_existing.get("arrow_dir_2d"):
                        matched_existing["arrow_dir_2d"] = ec["arrow_dir_2d"]
                else:
                    proc_callouts.append(ec)
        if proc_callouts and _ref_dxf_path:
            proc_callouts = _enrich_directional_callout_arrows(proc_callouts, _ref_dxf_path)
        if part_fam_cur == "SHAFT" and proc_callouts:
            proc_callouts = _repair_shaft_callout_leader_tips(
                proc_callouts, verified_intents, raw_intents_by_id, aag, aligned_frame_plan
            )

        # V5.2 Group-2 Universal Opposite-View Datum-Axis Callout Propagation:
        # When a drawing defines a datum axis callout (e.g. '基準軸A') on bottom/front AND its
        # opposite face view (top/back) is rendered with a dimension anchored to that datum axis
        # (e.g. TOP 64.15 from Datum A -> pipe tip), mirror '基準軸A' onto that opposite view too!
        if proc_callouts:
            _opp_v_map = {"bottom": "top", "top": "bottom", "front": "back", "back": "front"}
            _existing_dat_views = {
                (str(pc.get("view_type") or "").strip().lower(), str(pc.get("text") or "").strip())
                for pc in proc_callouts
                if isinstance(pc, dict)
            }
            _extra_dat_callouts: list[dict[str, Any]] = []
            for pc in proc_callouts:
                if not isinstance(pc, dict):
                    continue
                ptxt = str(pc.get("text") or "").strip()
                if not re.search(r"基準軸\s*[A-Z]", ptxt):
                    continue
                pv_src = str(pc.get("view_type") or "").strip().lower()
                pv_opp = _opp_v_map.get(pv_src)
                if not pv_opp or pv_opp not in recommended_views_set:
                    continue
                if (pv_opp, ptxt) in _existing_dat_views:
                    continue
                opp_datum_cands = [
                    mi for mi in matched_items
                    if (str(mi.get("source_view_type") or mi.get("view") or "").lower() in (pv_opp, pv_src))
                    and str(mi.get("from_feature") or "").upper().startswith("DATUM_")
                    and str(mi.get("intent_role") or "").upper() in ("DATUM_SUBBODY_OFFSET", "DATUM_HOLE_COORD", "DATUM_AXIS_SPAN")
                ]
                has_opp_dim = any(
                    str(mi.get("source_view_type") or mi.get("view") or "").lower() == pv_opp
                    for mi in opp_datum_cands
                )
                if has_opp_dim:
                    # Resolve the true engineering Datum-A 3D hole center by consensus frequency across
                    # explicit-tolerance datum dimensions on pv_src + pv_opp (e.g. DATUM_CORNER_4 shared by
                    # BOTTOM 64.45/59.40 and TOP 64.15 -> exact bottom-left copper baseplate mounting hole!)
                    feat_votes: dict[str, tuple[int, list[float]]] = {}
                    for mi_v in opp_datum_cands:
                        ff_k = str(mi_v.get("from_feature") or "").upper()
                        raw_mi_v = raw_intents_by_id.get(str(mi_v.get("intent_id") or ""))
                        p_dat_v = None
                        if isinstance(raw_mi_v, dict):
                            p_dat_v = raw_mi_v.get("anchor_p1_3d") or raw_mi_v.get("p1_3d")
                            if not p_dat_v:
                                _dg_v = raw_mi_v.get("display_geometry")
                                if isinstance(_dg_v, dict) and isinstance(_dg_v.get("points"), (list, tuple)) and _dg_v["points"]:
                                    p_dat_v = _dg_v["points"][0]
                        if p_dat_v and len(p_dat_v) >= 3:
                            wt = 3 if bool(mi_v.get("has_explicit_tol")) else 1
                            prev_w, prev_p = feat_votes.get(ff_k, (0, [float(p_dat_v[0]), float(p_dat_v[1]), float(p_dat_v[2])]))
                            feat_votes[ff_k] = (prev_w + wt, prev_p)
                    pc_dup = dict(pc)
                    pc_dup["view_type"] = pv_opp
                    pc_dup.pop("rel_tip", None)
                    pc_dup["rel_pos"] = [0.46, 0.06]
                    if feat_votes:
                        _, best_p3 = max(feat_votes.values(), key=lambda kv: kv[0])
                        pc_dup["anchor_3d"] = best_p3
                    _extra_dat_callouts.append(pc_dup)
                    _existing_dat_views.add((pv_opp, ptxt))
            if _extra_dat_callouts:
                proc_callouts = list(proc_callouts) + list(_extra_dat_callouts)
        if proc_callouts:
            def _pc_prio_m(pc_o: Any) -> int:
                t_m = str((pc_o.get("text") if isinstance(pc_o, dict) else pc_o) or "")
                has_rt_m = isinstance(pc_o, dict) and bool(pc_o.get("rel_tip"))
                if any(k in t_m for k in ("基準軸", "基準面", "DATUM")):
                    return 0 if has_rt_m else 3
                if any(k in t_m for k in ("條碼", "BARCODE")):
                    return 1
                return 2
            proc_callouts.sort(key=_pc_prio_m)

        # FIX 6D: Filter short view-callout echoes & draft placeholders out of all_notes
        all_notes_raw = _fetch_all_drawing_notes(hstore, df, full_meta or d_meta)
        all_notes = _filter_callout_echoes_from_notes(all_notes_raw, proc_callouts)

        # C5 P0-3 Low-Similarity Notes Isolation Guard (< 0.70 and not exact part twin):
        # Never blindly stamp a weakly-matched sibling's part-specific material, weight, or wattage
        # onto an unseen part as a confirmed spec — quarantine those clauses as pending confirmation!
        if (not is_exact_stem_twin) and drawing_sim < 0.70 and all_notes:
            _re_part_spec_note = re.compile(
                r"(?:材質|材料|MATERIAL|實際重量|重量|WEIGHT|表面處理|烤漆|電鍍|瓦數|Q值|QIN|導測風扇|轉速|RPM|阻值|Rc|Rv)",
                re.IGNORECASE,
            )
            guarded_notes: list[str] = []
            for ln_n in all_notes:
                if _re_part_spec_note.search(ln_n) and "[待工程師確認]" not in ln_n and "[參考相似件" not in ln_n:
                    guarded_notes.append(f"[參考相似件-待工程師確認] {ln_n}")
                else:
                    guarded_notes.append(ln_n)
            all_notes = guarded_notes

        # V5.2 Group-1 Universal UNMODELED_IN_3D Drawing Note Disclosure:
        # When a high-similarity twin drawing has small micro-fillets/chamfers (<= 2.0 mm) proven
        # absent from the 3D STEP B-Rep, disclose them transparently in NOTES instead of fabricating geometry!
        if _is_high_sim_or_twin and unmatched_cases:
            unmod_items: list[str] = []
            seen_um: set[str] = set()
            for uc in unmatched_cases:
                if str(uc.get("reason_code") or "") != "UNMODELED_IN_3D":
                    continue
                udt = str(uc.get("dim_type") or "").upper()
                unom = float(uc.get("source_nominal") or 0.0)
                if udt not in ("RADIUS", "CHAMFER") or not (0.0 < unom <= 2.0):
                    continue
                sym_u = "R" if udt == "RADIUS" else "C"
                uv_u = str(uc.get("source_view") or "").upper()
                tag_u = f"{uv_u} {sym_u}{unom:.2f}".strip()
                if tag_u not in seen_um:
                    seen_um.add(tag_u)
                    unmod_items.append(tag_u)
            if unmod_items:
                all_notes.append(
                    f"※ 3D未建模原圖參考項(依3D實體未捏造): {', '.join(unmod_items[:6])}"
                )

        # V5.7 Universal Surface Zones & Heatpipe Thermal Zones attached to apply response for 3D Feature Selector!
        sz_matched: list[dict[str, Any]] = []
        try:
            from .surface_zones_v5 import extract_surface_zones

            ref_payload_sz = dict(full_meta or d_meta or {})
            ref_payload_sz["view_topology"] = ref_view_topology
            ref_payload_sz["process_callouts"] = proc_callouts
            sz_matched = extract_surface_zones(
                aag,
                view_alignment_plan.get("canonical_axes"),
                step_path=step_path,
                part_family=part_fam_cur or "GENERAL",
                reference_drawing=ref_payload_sz,
                ref_dxf_path=_ref_dxf_path,
                is_blind=False,
                ref_similarity=float(drawing_sim),
            )
        except Exception:
            sz_matched = []

        hp_tz_matched: dict[str, Any] | None = None
        if part_fam_cur == "HEATPIPE_TUBE" and isinstance(raw_analysis.get("tube_spine"), dict):
            try:
                from .heatpipe_thermal_zones import extract_heatpipe_thermal_zones

                ref_payload_tz_m = dict(full_meta or d_meta or {})
                ref_payload_tz_m["cases"] = cases
                ref_payload_tz_m["process_callouts"] = proc_callouts
                ref_payload_tz_m["view_topology"] = ref_view_topology
                if spec_tables:
                    ref_payload_tz_m["spec_tables"] = spec_tables
                hp_tz_matched = extract_heatpipe_thermal_zones(
                    aag,
                    raw_analysis["tube_spine"],
                    step_path=step_path,
                    reference_drawing=ref_payload_tz_m,
                )
            except Exception:
                hp_tz_matched = None

        return {
            "drawing_file": df,
            "part_name": stem,
            "title_raw": str(d_meta.get("title_raw") or ""),
            "part_family": str(d_meta.get("part_family") or "GENERAL"),
            "material_process": hist_mat,
            "material_raw": str(d_meta.get("material_raw") or ""),
            "material_process_ui": ui_mat,
            "drawn_by": str(d_meta.get("drawn_by") or ""),
            "low_similarity_fallback": False,
            "reference_similarity": round(float(drawing_sim), 4),
            "reference_view_topology": ref_view_topology,
            "view_alignment_plan": view_alignment_plan,
            "recommended_views": recommended_views,
            "stepped_section_spec": stepped_section_spec,
            "auxiliary_views": auxiliary_views,
            "spec_tables": spec_tables,
            "gt_has_detail": gt_has_detail,
            "all_notes": all_notes,
            "general_tolerance_table": gen_tol_table,
            "process_callouts": proc_callouts,
            "ref_overlay_circles": list(ref_visual_enrich.get("overlay_circles") or []),
            "ref_datum_symbols": list(ref_visual_enrich.get("datum_symbols") or []),
            "surface_zones": sz_matched,
            "heatpipe_thermal_zones": hp_tz_matched,
            "matched_count": len(matched_items),
            "unmatched_count": len(unmatched_cases),
            "matched_items": matched_items,
            "matched": matched_items,
            "unmatched_cases": unmatched_cases,
        }

    def render_and_optionally_archive(
        self,
        step_path: Path,
        selections: Sequence[dict[str, Any]],
        output_dir: Path,
        *,
        part_name: str = "PART",
        profile_id: str = "default_engineer",
        customer_id: str | None = None,
        material_process: str = "UNSPECIFIED",
        drawing_notes: Sequence[str] = (),
        include_section: bool = False,
        simplified_views: bool = False,
        archive_to_personal: bool = False,
        enabled_views: Sequence[str] | None = None,
        render_theme: str = "dark",
        reference_drawing_file: str | None = None,
        general_tolerance_table: Sequence[dict[str, Any]] | None = None,
        approved_process_callouts: Sequence[dict[str, Any]] | None = None,
        view_alignment_plan: dict[str, Any] | None = None,
        spec_tables: Sequence[dict[str, Any]] | None = None,
        stepped_section_spec: Any = None,
        auxiliary_views: Sequence[Any] | None = None,
        gt_has_detail: bool | None = None,
        surface_zone_overrides: Sequence[dict[str, Any]] | None = None,
        thermal_zone_override: dict[str, Any] | None = None,
        show_datum_symbols: bool = True,
        show_overlay_circles: bool = True,
        balloon_mode: str = "all_sequential",
        balloon_color_scheme: str = "dual",
        balloon_numbering_mode: str = "dual",
        show_bom_balloons: bool = False,
        include_iso: bool | None = None,
    ) -> dict[str, Any]:
        enriched_analysis = self.load_and_analyse(
            step_path, profile_id=profile_id, customer_id=customer_id
        )
        _, shape, aag, _raw_analysis = self._ensure_shape_loaded(step_path)
        mat_entry = MATERIAL_PROCESSES.get(material_process, {})
        mat_label = mat_entry.get("dxf_label") or mat_entry.get("label") or material_process
        render_id = output_dir.name

        # Auto-inherit metadata, all_notes & view_alignment_plan from reference_drawing_file when omitted
        eff_enabled_views = list(enabled_views) if enabled_views else None
        eff_gen_tol = list(general_tolerance_table) if general_tolerance_table else None
        eff_alignment_plan = dict(view_alignment_plan) if isinstance(view_alignment_plan, dict) else None
        eff_drawing_notes = list(drawing_notes) if drawing_notes else []
        eff_proc_callouts = list(approved_process_callouts) if approved_process_callouts is not None else None
        eff_spec_tables: list[dict[str, Any]] | None = list(spec_tables) if spec_tables is not None else None
        eff_stepped_spec: Any = stepped_section_spec
        eff_aux_views: list[Any] | None = list(auxiliary_views) if auxiliary_views is not None else None
        eff_gt_has_detail: bool | None = gt_has_detail
        eff_ref_v5_meta: dict[str, Any] = {}

        if reference_drawing_file:
            hstore = self.tolerance._get_v3_hist_store()
            if hstore is not None:
                try:
                    ref_meta = hstore.get_drawing_metadata(str(reference_drawing_file).strip()) or {}
                    ref_cases_chk: list[dict[str, Any]] = []
                    try:
                        _, ref_cases_chk = hstore.get_drawing_cases(
                            str(reference_drawing_file).strip(),
                            only_eligible=False,
                            include_general_tol=True,
                            include_reference=True,
                        )
                    except Exception:
                        ref_cases_chk = []
                    verified_chk = [
                        it for it in (enriched_analysis.get("intents") or [])
                        if (it.get("verification") or {}).get("status") == "AUTO_VERIFIED"
                        and float(it.get("nominal_value") or 0.0) > 0.0
                    ]
                    _, _, _, ref_is_low_sim = _compute_effective_similarity_and_circuit_breaker(
                        step_path,
                        ref_meta or {"drawing_file": str(reference_drawing_file).strip()},
                        ref_cases_chk,
                        enriched_analysis,
                        verified_chk,
                    )
                    if eff_gen_tol is None and ref_meta.get("general_tolerance_table"):
                        eff_gen_tol = list(ref_meta["general_tolerance_table"])

                    if ref_is_low_sim:
                        # FIX 2: Blind-holdout guard in render_and_optionally_archive — NEVER inherit donor notes/callouts/alignment!
                        if not eff_drawing_notes:
                            eff_drawing_notes = [_LOW_SIM_DISCLAIMER_NOTE]
                        if eff_alignment_plan is None:
                            eff_alignment_plan = align_3d_to_reference_views(
                                shape,
                                aag,
                                None,
                                classification=enriched_analysis.get("classification"),
                                tube_spine=_raw_analysis.get("tube_spine"),
                            )
                        eff_ref_v5_meta = {
                            "stepped_section_spec": [],
                            "auxiliary_views": [],
                            "spec_tables": [],
                            "gt_has_detail": False,
                        }
                        # V5.7 Blind-Holdout Pure 3D Surface Zones (e.g. Vapor Chamber central heat-source contact island + user overrides)
                        try:
                            from .surface_zones_v5 import extract_surface_zones

                            _sz_blind = extract_surface_zones(
                                aag,
                                (eff_alignment_plan or {}).get("canonical_axes"),
                                step_path=step_path,
                                part_family=str((enriched_analysis.get("classification") or {}).get("part_family") or "GENERAL"),
                                user_overrides=surface_zone_overrides,
                                is_blind=True,
                            )
                            if _sz_blind:
                                eff_ref_v5_meta["surface_zones"] = _sz_blind
                        except Exception:
                            pass
                    else:
                        ref_vt = ref_meta.get("view_topology")
                        ref_vt_d = ref_vt if isinstance(ref_vt, dict) else {}
                        parsed_st = _parse_spec_tables(ref_meta, ref_vt_d)
                        parsed_aux = list(ref_vt_d.get("auxiliary_views") or [])
                        parsed_stepped = list(ref_vt_d.get("stepped_section_spec") or [])
                        parsed_detail = bool(
                            any(isinstance(v, dict) and v.get("is_detail") for v in (ref_vt_d.get("views") or []))
                            or ref_vt_d.get("has_detail")
                        )
                        if eff_spec_tables is None:
                            eff_spec_tables = parsed_st
                        if eff_stepped_spec is None:
                            eff_stepped_spec = parsed_stepped
                        if eff_aux_views is None:
                            eff_aux_views = parsed_aux
                        if eff_gt_has_detail is None:
                            eff_gt_has_detail = parsed_detail
                        eff_ref_v5_meta = {
                            "stepped_section_spec": eff_stepped_spec if eff_stepped_spec is not None else [],
                            "auxiliary_views": eff_aux_views if eff_aux_views is not None else [],
                            "spec_tables": eff_spec_tables if eff_spec_tables is not None else [],
                            "gt_has_detail": bool(eff_gt_has_detail),
                        }
                        # Attach universal dashed reference overlay circles (e.g. impeller clearance envelopes)
                        if ref_meta.get("dxf_path") and ref_vt_d:
                            try:
                                _rv_enr = _extract_ref_dxf_visual_enrichment(ref_meta.get("dxf_path"), ref_vt_d)
                                if show_overlay_circles and _rv_enr.get("overlay_circles"):
                                    eff_ref_v5_meta["ref_overlay_circles"] = list(_rv_enr["overlay_circles"])
                                if show_datum_symbols and _rv_enr.get("datum_symbols"):
                                    eff_ref_v5_meta["ref_datum_symbols"] = list(_rv_enr["datum_symbols"])
                            except Exception:
                                pass
                        # Attach universal 3-tier heatpipe thermal-test zones using exact matched reference + assembly context
                        if (
                            str((enriched_analysis.get("classification") or {}).get("part_family") or "").upper() == "HEATPIPE_TUBE"
                            and isinstance(_raw_analysis.get("tube_spine"), dict)
                        ):
                            try:
                                from .heatpipe_thermal_zones import extract_heatpipe_thermal_zones

                                ref_payload_tz = dict(ref_meta) if isinstance(ref_meta, dict) else {}
                                ref_payload_tz["cases"] = ref_cases_chk
                                if eff_spec_tables:
                                    ref_payload_tz["spec_tables"] = eff_spec_tables
                                tz_render = extract_heatpipe_thermal_zones(
                                    aag,
                                    _raw_analysis["tube_spine"],
                                    step_path=step_path,
                                    reference_drawing=ref_payload_tz,
                                    user_override=thermal_zone_override,
                                )
                                if tz_render is not None:
                                    eff_ref_v5_meta["heatpipe_thermal_zones"] = tz_render
                            except Exception:
                                pass
                        # Attach V5.7 universal 4-layer surface zones (STEP attachment + 3D planar paint + ref hatch + user overrides)
                        try:
                            from .surface_zones_v5 import extract_surface_zones

                            _ref_payload_sz_r = dict(ref_meta) if isinstance(ref_meta, dict) else {}
                            _ref_payload_sz_r["view_topology"] = ref_vt_d
                            _ref_sim_r: float | None = None
                            _rf_target = str(ref_meta.get("drawing_file") or reference_drawing_file or "").strip().lower()
                            for _sd_r in (enriched_analysis.get("similar_drawings") or []):
                                if str(_sd_r.get("drawing_file") or "").strip().lower() == _rf_target:
                                    _ref_sim_r = float(_sd_r.get("similarity") or 0.0)
                                    break
                            _sz_ren = extract_surface_zones(
                                aag,
                                (eff_alignment_plan or {}).get("canonical_axes"),
                                step_path=step_path,
                                part_family=str((enriched_analysis.get("classification") or {}).get("part_family") or "GENERAL"),
                                reference_drawing=_ref_payload_sz_r,
                                ref_dxf_path=ref_meta.get("dxf_path"),
                                user_overrides=surface_zone_overrides,
                                is_blind=False,
                                ref_similarity=_ref_sim_r,
                            )
                            if _sz_ren:
                                eff_ref_v5_meta["surface_zones"] = _sz_ren
                        except Exception:
                            pass
                        if not eff_drawing_notes:
                            raw_n = _fetch_all_drawing_notes(
                                hstore, str(ref_meta.get("drawing_file") or reference_drawing_file), ref_meta
                            )
                            ref_pc = _filter_process_callouts(
                                ref_meta.get("process_callouts") or [],
                                has_auxiliary_view=bool(eff_enabled_views and "auxiliary" in eff_enabled_views),
                            )
                            eff_drawing_notes = _filter_callout_echoes_from_notes(raw_n, ref_pc)
                        if eff_alignment_plan is None and ref_vt_d:
                            eff_alignment_plan = align_3d_to_reference_views(
                                shape,
                                aag,
                                ref_vt_d,
                                classification=enriched_analysis.get("classification"),
                                tube_spine=_raw_analysis.get("tube_spine"),
                            )
                        if eff_alignment_plan is not None and not eff_alignment_plan.get("phase_i1_refined"):
                            try:
                                eff_alignment_plan = refine_view_alignment_plan(
                                    shape,
                                    aag,
                                    eff_alignment_plan,
                                    ref_view_topology=ref_vt_d or None,
                                    ref_dxf_path=ref_meta.get("dxf_path"),
                                    classification=enriched_analysis.get("classification"),
                                )
                            except Exception:
                                pass
                        if eff_alignment_plan is not None and ref_vt_d and not eff_alignment_plan.get("section_inference"):
                            _sec_inf_r = str(ref_vt_d.get("section_inference") or "").strip()
                            if not _sec_inf_r:
                                for _rv in (ref_vt_d.get("views") or []):
                                    if isinstance(_rv, dict) and str(_rv.get("section_inference") or "").strip():
                                        _cand_inf = str(_rv.get("section_inference")).strip()
                                        if _cand_inf == "unlabeled_rotor_internal_dims" or not _sec_inf_r:
                                            _sec_inf_r = _cand_inf
                            if _sec_inf_r:
                                eff_alignment_plan["section_inference"] = _sec_inf_r
                        if eff_enabled_views is None:
                            if eff_alignment_plan and eff_alignment_plan.get("recommended_views"):
                                eff_enabled_views = _strip_unrequested_section_view(
                                    list(eff_alignment_plan["recommended_views"]),
                                    ref_vt_d or None,
                                )
                            elif ref_vt_d:
                                eff_enabled_views = _strip_unrequested_section_view(
                                    _derive_recommended_views(ref_vt_d),
                                    ref_vt_d,
                                )
                            if ref_vt_d and eff_enabled_views is not None:
                                _drv_sp = _derive_recommended_views(ref_vt_d)
                                for _sv in ("auxiliary", "iso"):
                                    if _sv in _drv_sp and _sv not in eff_enabled_views:
                                        eff_enabled_views.append(_sv)
                except Exception:
                    pass

        # Also filter auxiliary/detail callouts from caller-provided approved_process_callouts when no aux view is rendered
        if eff_proc_callouts is not None:
            eff_proc_callouts = _filter_process_callouts(
                eff_proc_callouts,
                has_auxiliary_view=bool(eff_enabled_views and "auxiliary" in eff_enabled_views),
            )

        render_analysis = dict(enriched_analysis)
        # Deterministically reconstruct any ref-anchored 3D B-Rep planar-pair intents ('ref_pp::fA::fB::vt')
        # referenced in selections so both harness & web API renders resolve them identically across restarts!
        _existing_r_ids = {str(it.get("intent_id") or "") for it in (render_analysis.get("intents") or [])}
        _extra_pp_intents: list[dict[str, Any]] = []
        _frame_for_pp = (
            (eff_alignment_plan.get("canonical_axes") if isinstance(eff_alignment_plan, dict) else None)
            or render_analysis.get("canonical_frame")
            or DEFAULT_CANONICAL_FRAME
        )
        for _sel_pp in selections:
            _sid_pp = str(_sel_pp.get("intent_id") or "")
            if _sid_pp.startswith("ref_pp::") and _sid_pp not in _existing_r_ids:
                _parts_pp = _sid_pp.split("::")
                if len(_parts_pp) >= 4 and aag is not None:
                    _fA_pp = aag.faces.get(_parts_pp[1])
                    _fB_pp = aag.faces.get(_parts_pp[2])
                    _vt_pp = _parts_pp[3]
                    if _fA_pp is not None and _fB_pp is not None and _fA_pp.outward_normal is not None:
                        _n_pp = _fA_pp.outward_normal
                        _n_len = math.sqrt(_n_pp[0] ** 2 + _n_pp[1] ** 2 + _n_pp[2] ** 2) or 1.0
                        _rec_pp = _build_ref_plane_pair_intent(
                            aag,
                            _fA_pp,
                            _fB_pp,
                            _frame_for_pp,
                            _vt_pp,
                            (float(_n_pp[0]) / _n_len, float(_n_pp[1]) / _n_len, float(_n_pp[2]) / _n_len),
                        )
                        if _rec_pp is not None:
                            _extra_pp_intents.append(_rec_pp)
                            _existing_r_ids.add(_sid_pp)
            elif _sid_pp.startswith("ref_ring::") and _sid_pp not in _existing_r_ids:
                _parts_rg = _sid_pp.split("::")
                if len(_parts_rg) >= 3 and shape is not None and aag is not None:
                    try:
                        _rec_rg = _build_coaxial_ring_intent(
                            shape, aag, float(_parts_rg[1]), _frame_for_pp, _parts_rg[2]
                        )
                        if _rec_rg is not None:
                            _extra_pp_intents.append(_rec_rg)
                            _existing_r_ids.add(_sid_pp)
                    except Exception:
                        pass
        if _extra_pp_intents:
            render_analysis["intents"] = list(render_analysis.get("intents") or []) + _extra_pp_intents
        if _raw_analysis.get("oblique_subbodies") and not render_analysis.get("oblique_subbodies"):
            render_analysis["oblique_subbodies"] = list(_raw_analysis["oblique_subbodies"])
        if _raw_analysis.get("tube_spine") and not render_analysis.get("tube_spine"):
            render_analysis["tube_spine"] = dict(_raw_analysis["tube_spine"])
        if _raw_analysis.get("heatpipe_thermal_zones") and not render_analysis.get("heatpipe_thermal_zones"):
            render_analysis["heatpipe_thermal_zones"] = dict(_raw_analysis["heatpipe_thermal_zones"])
        if eff_alignment_plan is not None:
            render_analysis["view_alignment_plan"] = eff_alignment_plan
        # Ensure standalone renders (no reference_drawing_file) ALSO compute pure 3D surface zones + apply user overrides!
        if "surface_zones" not in eff_ref_v5_meta:
            try:
                from .surface_zones_v5 import extract_surface_zones

                _sz_standalone = extract_surface_zones(
                    aag,
                    (eff_alignment_plan or {}).get("canonical_axes") or render_analysis.get("canonical_frame"),
                    step_path=step_path,
                    part_family=str((enriched_analysis.get("classification") or {}).get("part_family") or "GENERAL"),
                    user_overrides=surface_zone_overrides,
                    is_blind=True,
                )
                if _sz_standalone:
                    eff_ref_v5_meta["surface_zones"] = _sz_standalone
            except Exception:
                pass
        if not show_datum_symbols:
            eff_ref_v5_meta["ref_datum_symbols"] = []
        if not show_overlay_circles:
            eff_ref_v5_meta["ref_overlay_circles"] = []
        if eff_ref_v5_meta:
            render_analysis.update(eff_ref_v5_meta)
        render_kwargs: dict[str, Any] = {
            "part_name": part_name,
            "material_note": mat_label,
            "drawing_notes": eff_drawing_notes,
            "include_section": include_section,
            "simplified_views": simplified_views,
            "enabled_views": eff_enabled_views,
            "render_theme": render_theme,
            "general_tolerance_table": eff_gen_tol,
            "approved_process_callouts": eff_proc_callouts,
        }
        # Forward view_alignment_plan & V5 renderer contract kwargs explicitly when accepted by render_v3_drawing
        _sig_params = inspect.signature(render_v3_drawing).parameters
        _has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in _sig_params.values())
        for _kw_name, _kw_val in (
            ("view_alignment_plan", eff_alignment_plan),
            ("spec_tables", eff_spec_tables),
            ("stepped_section_spec", eff_stepped_spec),
            ("auxiliary_views", eff_aux_views),
            ("gt_has_detail", eff_gt_has_detail),
            ("balloon_mode", balloon_mode),
            ("balloon_color_scheme", balloon_color_scheme),
            ("balloon_numbering_mode", balloon_numbering_mode),
            ("show_bom_balloons", show_bom_balloons),
            ("include_iso", include_iso),
        ):
            if _kw_val is not None and (_kw_name in _sig_params or _has_var_kw):
                render_kwargs[_kw_name] = _kw_val
        if "view_alignment_plan" not in render_kwargs and ("view_alignment_plan" in _sig_params or _has_var_kw):
            render_kwargs["view_alignment_plan"] = eff_alignment_plan

        result = render_v3_drawing(
            shape,
            aag,
            render_analysis,
            selections,
            output_dir,
            **render_kwargs,
        )
        if eff_alignment_plan is not None and isinstance(result, dict):
            result["view_alignment_plan"] = eff_alignment_plan

        archived_cases = []
        if result["success"] and archive_to_personal:
            fam = str(enriched_analysis["classification"].get("part_family") or "GENERAL")
            intents_by_id = {i["intent_id"]: i for i in enriched_analysis["intents"]}
            # Record feature selection habits (both personal + customer-scoped!)
            self.store.record_selection_habits(
                profile_id=profile_id,
                customer_id=customer_id,
                part_family=fam,
                shown_intents=enriched_analysis["intents"],
                selected_items=selections,
            )
            # Enrich selections with readable metadata for snapshot traceability (name/nominal/role/tol)
            from .tolerance_engine import format_tolerance_value
            enriched_snapshot_sels: list[dict[str, Any]] = []
            for sel in selections:
                it_meta = intents_by_id.get(sel.get("intent_id")) or sel.get("intent") or {}
                tcfg = sel.get("tolerance_config")
                tstr = format_tolerance_value(tcfg) if isinstance(tcfg, dict) and tcfg.get("mode") not in (None, "NONE") else ""
                enriched_snapshot_sels.append({
                    **sel,
                    "name": sel.get("name") or it_meta.get("name") or sel.get("intent_id"),
                    "measurement_role": sel.get("measurement_role") or it_meta.get("measurement_role") or "",
                    "nominal_value": sel.get("nominal_value") or it_meta.get("nominal_value"),
                    "tolerance_str": sel.get("tolerance_str") or tstr,
                })
            # Save drawing snapshot for Clone-from-Similar-Drawing with full render traceability
            snap = self.store.save_drawing_snapshot(
                profile_id=profile_id,
                customer_id=customer_id,
                part_name=part_name,
                part_family=fam,
                material_process=material_process,
                structural_signature=enriched_analysis["structural_signature"],
                selections=enriched_snapshot_sels,
                render_id=render_id,
            )
            # Archive each selected feature that has an explicit tolerance AND learn user-picked face demonstrations!
            saved_demos = 0
            for sel in selections:
                intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
                if not intent:
                    continue
                tol_cfg = sel.get("tolerance_config")
                # Save Learn-by-Demonstration topological rule whenever the user picked custom faces or 2D edges!
                if intent.get("source_layer") in ("USER_FACE_PICK", "USER_2D_PICK", "DEMONSTRATED_RULE"):
                    valid_fids = [fid for fid in (intent.get("face_ids") or []) if fid in aag.faces][:2]
                    if valid_fids:
                        face_sigs = [compute_face_signature(aag, fid) for fid in valid_fids]
                        self.store.save_demonstration_rule(
                            profile_id=profile_id,
                            customer_id=customer_id,
                            part_family=fam,
                            source_part_name=part_name,
                            measurement_role=str(intent.get("measurement_role") or "GENERAL_FACE_DISTANCE"),
                            dim_type=str(intent.get("dim_type") or "LINEAR"),
                            face_signatures=face_sigs,
                            preferred_view=sel.get("view") or intent.get("preferred_view"),
                            preferred_side=sel.get("side") or intent.get("default_side"),
                            fit_function=str(sel.get("fit_function") or "AUTO"),
                            tolerance_config=tol_cfg if (tol_cfg and tol_cfg.get("mode") not in (None, "NONE")) else None,
                        )
                        saved_demos += 1
                if not tol_cfg or tol_cfg.get("mode") in (None, "NONE"):
                    continue
                case = self.store.archive_personal_case(
                    profile_id=profile_id,
                    customer_id=customer_id,
                    part_name=part_name,
                    part_family=fam,
                    material_process=material_process,
                    fit_function=str(sel.get("fit_function") or "AUTO"),
                    measurement_role=str(intent.get("measurement_role") or "UNKNOWN"),
                    dim_type=str(intent.get("dim_type") or "LINEAR"),
                    nominal_value=float(intent.get("nominal_value") or 0.0),
                    tolerance_config=tol_cfg,
                    face_signature=",".join(intent.get("face_ids") or []),
                    source_drawing=part_name,
                    render_id=render_id,
                )
                archived_cases.append(case)
            result["archived"] = {
                "snapshot_id": snap["snapshot_id"],
                "archived_case_count": len(archived_cases),
                "saved_demonstration_rules": saved_demos,
            }
            self.invalidate_analysis_cache(profile_id=profile_id)

        return result

    def save_drawing_to_reference_db(
        self,
        step_path: Path,
        selections: Sequence[dict[str, Any]],
        *,
        part_name: str = "PART",
        model_id: str = "",
        part_id: str = "",
        profile_id: str = "default_engineer",
        target_db: str = "personal",
        customer_id: str | None = None,
        material_process: str = "UNSPECIFIED",
        render_id: str = "",
        enabled_views: Sequence[str] | None = None,
        include_section: bool | None = None,
        drawing_notes: Sequence[str] | None = None,
        surface_zones: Sequence[dict[str, Any]] | None = None,
        general_tolerance_table: Sequence[dict[str, Any]] | None = None,
        view_alignment_plan: dict[str, Any] | None = None,
        thermal_zone_override: dict[str, Any] | None = None,
        reference_drawing_file: str | None = None,
        balloon_mode: str | None = None,
        balloon_color_scheme: str | None = None,
        balloon_numbering_mode: str | None = None,
        show_bom_balloons: bool | None = None,
        include_iso: bool | None = None,
    ) -> dict[str, Any]:
        """Explicit engineer save to chosen target DB with Latest-Only Upsert (never stacks duplicates)."""
        from .personalization_store import compute_canonical_part_key
        from .tolerance_engine import format_tolerance_value

        _, _, aag, _raw = self._ensure_shape_loaded(step_path)
        enriched_analysis = self.load_and_analyse(step_path, profile_id=profile_id, customer_id=customer_id)
        fam = str(enriched_analysis["classification"].get("part_family") or "GENERAL")
        intents_by_id = {i["intent_id"]: i for i in enriched_analysis["intents"]}
        tdb = str(target_db or "personal").strip().lower()
        if tdb not in ("personal", "customer", "company"):
            tdb = "customer" if customer_id else "personal"
        eff_cid = customer_id if tdb == "customer" else None
        ckey = compute_canonical_part_key(
            part_name,
            fam,
            model_id=model_id,
            part_id=part_id,
            structural_signature=enriched_analysis.get("structural_signature"),
        )

        # Latest-Only Upsert: deactivate previous tolerance cases for this exact part in target_db
        superseded_cases = self.store.deactivate_cases_for_part(
            profile_id=profile_id,
            target_db=tdb,
            customer_id=eff_cid,
            canonical_part_key=ckey,
        )

        # Compute part max extent (mm) for cross-model relative scale matching
        sig_bbox = (
            (enriched_analysis.get("structural_signature") or {}).get("sorted_bbox_mm")
            or (enriched_analysis.get("aag_summary") or {}).get("size")
            or []
        )
        part_max_extent_mm = max((abs(float(v)) for v in sig_bbox), default=0.0)

        # Enrich selections with readable + cross-model geometric matching metadata
        enriched_snapshot_sels: list[dict[str, Any]] = []
        inferred_views: list[str] = []
        explicit_multi_views: list[str] = []
        for sel in selections:
            it_meta = intents_by_id.get(sel.get("intent_id")) or sel.get("intent") or {}
            tcfg = sel.get("tolerance_config")
            tstr = format_tolerance_value(tcfg) if isinstance(tcfg, dict) and tcfg.get("mode") not in (None, "NONE") else ""
            raw_nom = sel.get("nominal_value") if sel.get("nominal_value") is not None else it_meta.get("nominal_value")
            nom_val = float(raw_nom) if raw_nom is not None else None
            nom_ratio = (
                round(nom_val / part_max_extent_mm, 5)
                if (nom_val is not None and part_max_extent_mm > 1e-6)
                else None
            )
            sel_views = (
                [str(v) for v in sel["views"] if v]
                if isinstance(sel.get("views"), list) and sel.get("views")
                else ([str(sel["view"])] if sel.get("view") else [])
            )
            for sv in sel_views:
                if sv not in inferred_views:
                    inferred_views.append(sv)
            if len(sel_views) >= 2:
                for sv in sel_views:
                    if sv not in explicit_multi_views:
                        explicit_multi_views.append(sv)
            enriched_snapshot_sels.append({
                **sel,
                "name": sel.get("name") or it_meta.get("name") or sel.get("intent_id"),
                "measurement_role": sel.get("measurement_role") or it_meta.get("measurement_role") or "",
                "dim_type": sel.get("dim_type") or it_meta.get("dim_type") or "",
                "nominal_value": nom_val,
                "nominal_ratio": nom_ratio,
                "tolerance_str": sel.get("tolerance_str") or tstr,
            })

        norm_enabled_views = [str(v).strip() for v in (enabled_views or []) if str(v).strip()]
        if not norm_enabled_views and inferred_views:
            norm_enabled_views = list(inferred_views)
        for mv in explicit_multi_views:
            if mv not in norm_enabled_views:
                norm_enabled_views.append(mv)
        norm_notes = [str(n).strip() for n in (drawing_notes or []) if str(n).strip()]
        norm_zones = [dict(z) for z in (surface_zones or []) if isinstance(z, dict)]
        norm_gen_tol = [dict(r) for r in (general_tolerance_table or []) if isinstance(r, dict)] if general_tolerance_table else None
        snapshot_meta: dict[str, Any] = {
            "enabled_views": norm_enabled_views,
            "include_section": (
                bool(include_section)
                if include_section is not None
                else ("section" in norm_enabled_views)
            ),
            "drawing_notes": norm_notes,
            "surface_zones": norm_zones,
            "general_tolerance_table": norm_gen_tol,
            "view_alignment_plan": dict(view_alignment_plan) if isinstance(view_alignment_plan, dict) else None,
            "thermal_zone_override": dict(thermal_zone_override) if isinstance(thermal_zone_override, dict) else None,
            "reference_drawing_file": str(reference_drawing_file).strip() if reference_drawing_file else None,
            "part_max_extent_mm": round(part_max_extent_mm, 3) if part_max_extent_mm > 0 else None,
            "balloon_mode": str(balloon_mode).strip().lower() if balloon_mode else None,
            "balloon_color_scheme": str(balloon_color_scheme).strip().lower() if balloon_color_scheme else None,
            "balloon_numbering_mode": str(balloon_numbering_mode).strip().lower() if balloon_numbering_mode else None,
            "show_bom_balloons": bool(show_bom_balloons) if show_bom_balloons is not None else None,
            "include_iso": bool(include_iso) if include_iso is not None else None,
        }

        snap = self.store.save_drawing_snapshot(
            profile_id=profile_id,
            customer_id=eff_cid,
            part_name=part_name,
            part_family=fam,
            material_process=material_process,
            structural_signature=enriched_analysis["structural_signature"],
            selections=enriched_snapshot_sels,
            render_id=render_id,
            model_id=model_id,
            part_id=part_id,
            target_db=tdb,
            canonical_part_key=ckey,
            snapshot_meta=snapshot_meta,
        )

        # Only record personal/customer selection habits when saving to personal/customer DB
        if tdb in ("personal", "customer"):
            self.store.record_selection_habits(
                profile_id=profile_id,
                customer_id=eff_cid,
                part_family=fam,
                shown_intents=enriched_analysis["intents"],
                selected_items=selections,
            )

        archived_cases = []
        saved_demos = 0
        for sel in selections:
            intent = intents_by_id.get(sel.get("intent_id")) or sel.get("intent")
            if not intent:
                continue
            tol_cfg = sel.get("tolerance_config")
            if tdb in ("personal", "customer") and intent.get("source_layer") in ("USER_FACE_PICK", "USER_2D_PICK", "DEMONSTRATED_RULE"):
                valid_fids = [fid for fid in (intent.get("face_ids") or []) if fid in aag.faces][:2]
                if valid_fids:
                    face_sigs = [compute_face_signature(aag, fid) for fid in valid_fids]
                    self.store.save_demonstration_rule(
                        profile_id=profile_id,
                        customer_id=eff_cid,
                        part_family=fam,
                        source_part_name=part_name,
                        measurement_role=str(intent.get("measurement_role") or "GENERAL_FACE_DISTANCE"),
                        dim_type=str(intent.get("dim_type") or "LINEAR"),
                        face_signatures=face_sigs,
                        preferred_view=sel.get("view") or intent.get("preferred_view"),
                        preferred_side=sel.get("side") or intent.get("default_side"),
                        fit_function=str(sel.get("fit_function") or "AUTO"),
                        tolerance_config=tol_cfg if (tol_cfg and tol_cfg.get("mode") not in (None, "NONE")) else None,
                    )
                    saved_demos += 1
            if not tol_cfg or tol_cfg.get("mode") in (None, "NONE"):
                continue
            case = self.store.archive_personal_case(
                profile_id=profile_id,
                customer_id=eff_cid,
                part_name=part_name,
                part_family=fam,
                material_process=material_process,
                fit_function=str(sel.get("fit_function") or "AUTO"),
                measurement_role=str(intent.get("measurement_role") or "UNKNOWN"),
                dim_type=str(intent.get("dim_type") or "LINEAR"),
                nominal_value=float(intent.get("nominal_value") or 0.0),
                tolerance_config=tol_cfg,
                face_signature=",".join(intent.get("face_ids") or []),
                source_drawing=part_name,
                render_id=render_id,
                canonical_part_key=ckey,
                snapshot_id=snap["snapshot_id"],
                target_db=tdb,
            )
            archived_cases.append(case)

        self.invalidate_analysis_cache(profile_id=None if tdb == "company" else profile_id)
        return {
            "snapshot_id": snap["snapshot_id"],
            "part_name": snap["part_name"],
            "target_db": tdb,
            "customer_id": eff_cid,
            "canonical_part_key": ckey,
            "superseded_snapshots": snap.get("superseded_count", 0),
            "superseded_cases": superseded_cases,
            "archived_case_count": len(archived_cases),
            "saved_demonstration_rules": saved_demos,
        }
