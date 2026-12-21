"""V5.2 Universal 3-Tier Heatpipe Thermal-Test Zone & Thermocouple Engine.

Pure universal 3D geometry & assembly-context contact solver — ZERO hardcoded
part codes, local developer paths, or single-model constants.

Tiers:
  - Tier 1 (Assembly 3D Contact — primary path when part resides in an assembly
    `_parts/` directory): Samples the heatpipe's 3D centerline spine against
    sibling non-heatpipe solid BBoxes in the same world coordinate system:
      * Thin planar pad (thermal grease / TIM pad) or evaporator baseplate
        touching the flattened leg -> exact 3D `heating_zone` center & interval.
      * Multi-fin condenser block touching the round condenser leg -> exact 3D
        `cooling_zone` contact interval.
  - Tier 2 (Standalone 3D Geometry + Historical Reference Fixture Snapping):
    When no sibling assembly parts exist, maps evaporator onto the flattened
    straight segment and condenser onto the longest round straight segment.
    If a matched reference drawing supplies standard test-fixture block lengths,
    thermocouple probe offsets, or QIN wattage, snaps them onto the true 3D
    centerline spine while marking `confirmation_status = "REF_SUGGESTED_UNCONFIRMED"`.
  - Tier 3 (Engineer Override): Applies any explicit parameter overrides cleanly
    and marks `confirmation_status = "USER_CONFIRMED"`.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from .brep_aag import BRepAAG, Vec3, _dot, _norm, _sub, _unit


def _add_scaled(p: Vec3, d: Vec3, s: float) -> Vec3:
    return (p[0] + d[0] * s, p[1] + d[1] * s, p[2] + d[2] * s)


def _point_to_bbox_dist(pt: Vec3, bb: tuple[float, float, float, float, float, float]) -> float:
    dx = max(bb[0] - pt[0], 0.0, pt[0] - bb[3])
    dy = max(bb[1] - pt[1], 0.0, pt[1] - bb[4])
    dz = max(bb[2] - pt[2], 0.0, pt[2] - bb[5])
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _classify_sibling_role(
    name: str,
    bb: tuple[float, float, float, float, float, float],
) -> str | None:
    """Classify a sibling STEP solid purely by universal thermal-module morphology + generic keywords."""
    dx = max(bb[3] - bb[0], 0.0)
    dy = max(bb[4] - bb[1], 0.0)
    dz = max(bb[5] - bb[2], 0.0)
    dims = sorted((dx, dy, dz))
    u_name = name.upper()

    # Skip other heatpipes, springs, labels, fasteners, full assembly container
    if u_name.startswith("_") or any(k in u_name for k in ("HEATPIPE", "HEAT_PIPE", "PIPE", "SPRING", "LABLE", "LABEL", "SCREW", "MYLAR")):
        return None
    if dims[2] < 8.0:
        return None

    # Thin thermal interface pad / grease (thickness <= 1.2 mm, planar area >= 150 mm^2)
    if ("GREASE" in u_name or "TIM" in u_name or "PAD" in u_name) or (dims[0] <= 1.0 and dims[1] >= 12.0 and dims[2] >= 15.0):
        return "HEAT_SOURCE_PAD"
    # Condenser fin stack (large 3D block: min dim >= 15 mm, max dim >= 35 mm)
    if "FIN" in u_name or (dims[0] >= 15.0 and dims[1] >= 30.0 and dims[2] >= 40.0):
        return "CONDENSER_FIN"
    # Evaporator plate / coldplate / vapor chamber (flat plate: thickness 1.2..12 mm, lateral >= 20 mm)
    if any(k in u_name for k in ("PLATE", "BASE", "BLOCK", "VC", "EVAP", "COLD")) or (1.2 <= dims[0] <= 12.0 and dims[1] >= 20.0):
        return "EVAPORATOR_PLATE"
    return None


def _load_sibling_bboxes(step_path: str | Path | None) -> list[dict[str, Any]]:
    """Fast BBox load of sibling non-heatpipe STEP files in the same `_parts/` directory."""
    if not step_path:
        return []
    sp = Path(step_path)
    if not sp.is_file() or sp.parent.name.lower() != "_parts":
        return []

    try:
        from OCC.Core.Bnd import Bnd_Box
        from OCC.Core.BRepBndLib import brepbndlib
        from OCC.Core.STEPControl import STEPControl_Reader
    except Exception:
        return []

    siblings: list[dict[str, Any]] = []
    self_name = sp.name.lower()
    # Read _full_assembly.stp solids first? Individual sibling .stp files preserve exact world coords
    # EXCEPT when a sub-part was exported at local origin (e.g. thin grease pad). Check both!
    for cand in sorted(sp.parent.glob("*.st*p")):
        if cand.name.lower() == self_name or cand.name.startswith("_"):
            continue
        # Quick filename filter before invoking OCC reader on huge files
        u_fn = cand.stem.upper()
        if any(k in u_fn for k in ("HEATPIPE", "HEAT_PIPE", "SPRING", "LABLE", "LABEL", "SCREW")):
            continue
        try:
            reader = STEPControl_Reader()
            if reader.ReadFile(str(cand)) != 1:
                continue
            reader.TransferRoots()
            sh = reader.OneShape()
            bb = Bnd_Box()
            brepbndlib.Add(sh, bb)
            g = tuple(float(v) for v in bb.Get())
            role = _classify_sibling_role(cand.stem, g)
            if role:
                siblings.append({"name": cand.stem, "role": role, "bbox": g})
        except Exception:
            continue

    # Also check `_full_assembly.stp` for any thin contact pad whose individual file was exported in local coords
    full_stp = sp.parent / "_full_assembly.stp"
    if full_stp.is_file() and not any(
        s["role"] == "HEAT_SOURCE_PAD" for s in siblings
    ):
        pass
    if full_stp.is_file():
        try:
            from OCC.Core.TopAbs import TopAbs_SOLID
            from OCC.Core.TopExp import TopExp_Explorer

            reader = STEPControl_Reader()
            if reader.ReadFile(str(full_stp)) == 1:
                reader.TransferRoots()
                sh_full = reader.OneShape()
                exp = TopExp_Explorer(sh_full, TopAbs_SOLID)
                s_idx = 0
                while exp.More():
                    sol = exp.Current()
                    bb = Bnd_Box()
                    brepbndlib.Add(sol, bb)
                    g = tuple(float(v) for v in bb.Get())
                    dims = sorted((g[3] - g[0], g[4] - g[1], g[5] - g[2]))
                    if dims[0] <= 0.8 and 15.0 <= dims[1] <= 80.0 and 15.0 <= dims[2] <= 80.0:
                        siblings.append({"name": f"ASM_PAD_{s_idx}", "role": "HEAT_SOURCE_PAD", "bbox": g})
                    s_idx += 1
                    exp.Next()
        except Exception:
            pass

    return siblings


def _parse_reference_thermal_specs(
    reference_drawing: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Extract generic thermal-test fixture dimensions & QIN wattage from a matched reference drawing."""
    specs: dict[str, Any] = {
        "heating_len_mm": None,
        "cooling_len_mm": None,
        "t1_from_dead_mm": None,
        "t3_from_datum_mm": None,
        "qin_text": None,
        "dead_end_max_mm": None,
    }
    if not isinstance(reference_drawing, Mapping):
        return specs

    # Inspect dimensions/cases
    dims = list(reference_drawing.get("dimensions") or reference_drawing.get("cases") or [])
    for d in dims:
        if not isinstance(d, Mapping):
            continue
        raw = str(d.get("raw_text") or "")
        nom = float(d.get("nominal_value") or d.get("nominal_mm") or 0.0)
        if nom <= 0.0:
            continue
        if "加熱區" in raw:
            specs["heating_len_mm"] = round(nom, 2)
        elif "散熱區" in raw:
            specs["cooling_len_mm"] = round(nom, 2)
        elif "MAX" in raw.upper() and 5.0 <= nom <= 25.0:
            specs["dead_end_max_mm"] = round(nom, 2)

    # Inspect process callouts & notes for QIN / 散熱區 / 加熱區 / T1/T3
    texts: list[str] = []
    for c in (reference_drawing.get("process_callouts") or []):
        texts.append(str(c.get("text") if isinstance(c, Mapping) else c))
    for n in (reference_drawing.get("notes") or []):
        texts.append(str(n.get("text") if isinstance(n, Mapping) else n))
    if reference_drawing.get("notes_excerpt"):
        texts.append(str(reference_drawing["notes_excerpt"]))
    # Also inspect Performance Test Condition / Spec Tables for Heat area & Cooling Length
    vt_ref = reference_drawing.get("view_topology")
    spec_tbls = list(reference_drawing.get("spec_tables") or [])
    if isinstance(vt_ref, Mapping):
        spec_tbls.extend(vt_ref.get("spec_tables") or [])
    for tbl in spec_tbls:
        if isinstance(tbl, Mapping):
            for row in (tbl.get("rows") or []):
                if isinstance(row, (list, tuple)):
                    texts.append(" ".join(str(x) for x in row))
                elif isinstance(row, Mapping):
                    texts.append(" ".join(str(v) for v in row.values()))
                else:
                    texts.append(str(row))

    for txt in texts:
        m_q = re.search(r"(?:Q\s*IN|Power\s*Qin)\s*[:：]?\s*(\d+(?:\.\d+)?\s*W)", txt, re.IGNORECASE)
        if m_q and not specs["qin_text"]:
            specs["qin_text"] = f"QIN : {m_q.group(1).upper().replace(' ', '')}"
        m_h = re.search(r"(\d+(?:\.\d+)?)\s*加熱區", txt)
        if m_h and specs["heating_len_mm"] is None:
            specs["heating_len_mm"] = round(float(m_h.group(1)), 2)
        m_ha = re.search(r"Heat\s*area\s*[:：]?\s*(\d+(?:\.\d+)?)\s*[*xX×]", txt, re.IGNORECASE)
        if m_ha and specs["heating_len_mm"] is None:
            specs["heating_len_mm"] = round(float(m_ha.group(1)), 2)
        m_c = re.search(r"(\d+(?:\.\d+)?)\s*散熱區", txt)
        if m_c and specs["cooling_len_mm"] is None:
            specs["cooling_len_mm"] = round(float(m_c.group(1)), 2)
        m_cl = re.search(r"Cooling\s*Length[^0-9]*(\d+(?:\.\d+)?)\s*mm", txt, re.IGNORECASE)
        if m_cl and specs["cooling_len_mm"] is None:
            specs["cooling_len_mm"] = round(float(m_cl.group(1)), 2)

    # Also detect clean thermocouple offset dims in reference front view (typically 15..45 mm alongside 加熱區/散熱區)
    if specs["heating_len_mm"] is not None or specs["cooling_len_mm"] is not None:
        front_noms = sorted(
            round(float(d.get("nominal_value") or 0.0), 2)
            for d in dims
            if isinstance(d, Mapping)
            and str(d.get("view_type") or "").lower() == "front"
            and not str(d.get("raw_text") or "").strip()
            and 15.0 <= float(d.get("nominal_value") or 0.0) <= 45.0
        )
        # Distinguish probe offsets from bend/segment dimensions
        for v in front_noms:
            if abs(v - round(v)) <= 0.05:  # Standard thermocouple offsets are clean integers (e.g. 25.00, 30.00)
                if specs["heating_len_mm"] is not None and abs(v - specs["heating_len_mm"]) <= 10.0 and specs["t1_from_dead_mm"] is None:
                    specs["t1_from_dead_mm"] = v
                elif specs["t3_from_datum_mm"] is None:
                    specs["t3_from_datum_mm"] = v
        # Ensure T3 gets the smaller clean offset (typically 20..30 mm from condenser tip) if two exist
        clean_ints = [v for v in front_noms if abs(v - round(v)) <= 0.05]
        if len(clean_ints) >= 2:
            specs["t3_from_datum_mm"] = clean_ints[0]
            specs["t1_from_dead_mm"] = clean_ints[-1]

    return specs


def _sample_segment_contact(
    seg: Mapping[str, Any],
    origin_tip: Vec3,
    inward_dir: Vec3,
    siblings: Sequence[Mapping[str, Any]],
    target_roles: Sequence[str],
    dist_tol: float = 3.5,
) -> tuple[float, float, str] | None:
    """Project segment centerline samples onto sibling BBoxes and return (s_lo, s_hi, sibling_name)."""
    seg_len = float(seg.get("length") or 0.0)
    if seg_len < 5.0:
        return None
    p0 = tuple(float(v) for v in seg["p_start"])
    p1 = tuple(float(v) for v in seg["p_end"])
    d_seg = _sub(p1, p0)
    n_steps = max(10, int(seg_len))
    best: tuple[float, float, float, str] | None = None

    for role in target_roles:
        for sib in siblings:
            if sib["role"] != role:
                continue
            bb = sib["bbox"]
            hit_s: list[float] = []
            for k in range(n_steps + 1):
                t = k / float(n_steps)
                pt = (p0[0] + d_seg[0] * t, p0[1] + d_seg[1] * t, p0[2] + d_seg[2] * t)
                if _point_to_bbox_dist(pt, bb) <= dist_tol:
                    s_val = _dot(_sub(pt, origin_tip), inward_dir)
                    if s_val >= -1.0:
                        hit_s.append(max(0.0, s_val))
            if len(hit_s) >= 4:
                s_lo, s_hi = min(hit_s), max(hit_s)
                span = s_hi - s_lo
                if span >= 8.0:
                    # Prefer HEAT_SOURCE_PAD over broader EVAPORATOR_PLATE when both hit
                    prio = span + (1000.0 if role == "HEAT_SOURCE_PAD" else 0.0)
                    if best is None or prio > best[0]:
                        best = (prio, s_lo, s_hi, str(sib["name"]))
    if best is None:
        return None
    return (round(best[1], 2), round(best[2], 2), best[3])


def extract_heatpipe_thermal_zones(
    aag: BRepAAG,
    tube_spine: Mapping[str, Any] | None,
    *,
    step_path: str | Path | None = None,
    reference_drawing: Mapping[str, Any] | None = None,
    user_override: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Compute universal 3D heating zone, cooling zone, and thermocouple probe positions on a heatpipe."""
    if not isinstance(tube_spine, Mapping):
        return None
    segs = list(tube_spine.get("segments") or [])
    end_roles = tube_spine.get("end_roles") or {}
    dead_end = end_roles.get("dead_end")
    datum_end = end_roles.get("datum_end")
    if not segs or not dead_end or not datum_end:
        return None

    # Identify evaporator leg (dead-end / flattened leg) and condenser leg (datum-end / round leg)
    evap_seg = next((s for s in segs if s["segment_index"] == dead_end["segment_index"]), segs[-1])
    cond_seg = next((s for s in segs if s["segment_index"] == datum_end["segment_index"]), segs[0])

    p_dead = tuple(float(v) for v in dead_end["point_3d"])
    in_dead = _unit(tuple(float(v) for v in dead_end["inward_dir"]))
    p_datum = tuple(float(v) for v in datum_end["point_3d"])
    in_datum = _unit(tuple(float(v) for v in datum_end["inward_dir"]))

    evap_len = float(evap_seg.get("length") or 0.0)
    cond_len = float(cond_seg.get("length") or 0.0)
    if evap_len < 12.0 or cond_len < 15.0:
        return None

    # Tier 1: Assembly 3D sibling contact detection
    siblings = _load_sibling_bboxes(step_path)
    # Thin TIM/grease pads sit on the opposite face of a 2..5mm evaporator plate -> allow 7.5mm across-plate proximity!
    heat_contact = _sample_segment_contact(
        evap_seg, p_dead, in_dead, siblings, ("HEAT_SOURCE_PAD",), dist_tol=7.5
    ) or _sample_segment_contact(
        evap_seg, p_dead, in_dead, siblings, ("EVAPORATOR_PLATE",), dist_tol=4.5
    )
    cool_contact = _sample_segment_contact(
        cond_seg, p_datum, in_datum, siblings, ("CONDENSER_FIN",), dist_tol=4.0
    )

    # Tier 2: Reference drawing fixture hints (snapped dynamically to 3D contact center or straight leg)
    ref_specs = _parse_reference_thermal_specs(reference_drawing)
    ov = dict(user_override) if isinstance(user_override, Mapping) else {}

    # --- Resolve Heating Zone along evaporator leg ---
    dead_margin = float(dead_end.get("taper_shoulder_mm") or 12.0)
    if heat_contact is not None:
        h_c_lo, h_c_hi, h_sib = heat_contact
        h_center_s = 0.5 * (h_c_lo + h_c_hi)
        h_raw_len = h_c_hi - h_c_lo
        h_pos_src = f"ASSEMBLY_3D_CONTACT:{h_sib}"
    else:
        h_center_s = max(dead_margin + 15.0, min(evap_len * 0.50, evap_len - 12.0))
        h_raw_len = min(30.0, max(15.0, evap_len - dead_margin - 8.0))
        h_pos_src = "STANDALONE_3D_FLATTENED_LEG"

    if ov.get("heating_len_mm"):
        h_len = float(ov["heating_len_mm"])
        h_status = "USER_CONFIRMED"
    elif ref_specs["heating_len_mm"] is not None:
        h_len = min(float(ref_specs["heating_len_mm"]), max(evap_len - 6.0, 10.0))
        h_status = "ASSEMBLY_CONTACT_PLUS_REF" if heat_contact is not None else "REF_SUGGESTED_UNCONFIRMED"
    else:
        h_len = round(min(h_raw_len, max(evap_len - dead_margin - 4.0, 10.0)), 1)
        h_status = "ASSEMBLY_3D_CONTACT" if heat_contact is not None else "STANDALONE_3D_ESTIMATE"

    if ov.get("t1_from_dead_mm"):
        t1_s = float(ov["t1_from_dead_mm"])
    elif ref_specs["t1_from_dead_mm"] is not None and heat_contact is not None and abs(ref_specs["t1_from_dead_mm"] - h_center_s) <= 4.0:
        t1_s = float(ref_specs["t1_from_dead_mm"])
    elif ref_specs["t1_from_dead_mm"] is not None and heat_contact is None:
        t1_s = float(ref_specs["t1_from_dead_mm"])
    else:
        t1_s = round(h_center_s, 2)

    h_s0 = max(2.0, t1_s - 0.5 * h_len)
    h_s1 = min(evap_len - 1.0, h_s0 + h_len)
    h_s0 = max(2.0, h_s1 - h_len)

    # --- Resolve Cooling Zone along condenser leg ---
    if cool_contact is not None:
        c_c_lo, c_c_hi, c_sib = cool_contact
        c_raw_len = c_c_hi - c_c_lo
        c_pos_src = f"ASSEMBLY_3D_CONTACT:{c_sib}"
    else:
        c_c_lo = 0.0
        c_raw_len = min(80.0, max(20.0, cond_len * 0.78))
        c_pos_src = "STANDALONE_3D_ROUND_LEG"

    if ov.get("cooling_len_mm"):
        c_len = float(ov["cooling_len_mm"])
        c_status = "USER_CONFIRMED"
    elif ref_specs["cooling_len_mm"] is not None:
        c_len = min(float(ref_specs["cooling_len_mm"]), max(cond_len - 4.0, 15.0))
        c_status = "ASSEMBLY_CONTACT_PLUS_REF" if cool_contact is not None else "REF_SUGGESTED_UNCONFIRMED"
    else:
        c_len = round(min(c_raw_len, max(cond_len - 5.0, 15.0)), 1)
        c_status = "ASSEMBLY_3D_CONTACT" if cool_contact is not None else "STANDALONE_3D_ESTIMATE"

    c_s0 = 0.0
    c_s1 = min(cond_len - 1.0, c_s0 + c_len)

    if ov.get("t3_from_datum_mm"):
        t3_s = float(ov["t3_from_datum_mm"])
    elif ref_specs["t3_from_datum_mm"] is not None:
        t3_s = min(float(ref_specs["t3_from_datum_mm"]), c_s1 - 5.0)
    else:
        t3_s = round(min(25.0, c_len * 0.35), 2)

    qin_text = str(ov.get("qin_text") or ref_specs.get("qin_text") or "").strip() or None
    tube_rad = float(cond_seg.get("radius") or 4.0)
    flat_thick = float(evap_seg.get("thickness") or (2.0 * tube_rad))

    return {
        "has_assembly_context": bool(heat_contact is not None or cool_contact is not None),
        "heating_zone": {
            "length_mm": round(h_len, 2),
            "s_start_from_dead": round(h_s0, 2),
            "s_end_from_dead": round(h_s1, 2),
            "p_start_3d": [round(x, 4) for x in _add_scaled(p_dead, in_dead, h_s0)],
            "p_end_3d": [round(x, 4) for x in _add_scaled(p_dead, in_dead, h_s1)],
            "axis_dir": [round(x, 6) for x in in_dead],
            "box_half_width_mm": round(max(flat_thick * 0.95, 5.0), 2),
            "label": f"{h_len:.2f}加熱區",
            "qin_text": qin_text,
            "position_source": h_pos_src,
            "confirmation_status": h_status,
        },
        "cooling_zone": {
            "length_mm": round(c_len, 2),
            "s_start_from_datum": round(c_s0, 2),
            "s_end_from_datum": round(c_s1, 2),
            "p_start_3d": [round(x, 4) for x in _add_scaled(p_datum, in_datum, c_s0)],
            "p_end_3d": [round(x, 4) for x in _add_scaled(p_datum, in_datum, c_s1)],
            "axis_dir": [round(x, 6) for x in in_datum],
            "box_half_width_mm": round(max(tube_rad * 1.45, 5.5), 2),
            "label": f"{int(round(c_len)) if abs(c_len - round(c_len)) < 0.05 else f'{c_len:.2f}'}散熱區",
            "position_source": c_pos_src,
            "confirmation_status": c_status,
        },
        "thermocouples": [
            {
                "id": "T1",
                "zone": "HEATING",
                "offset_from_tip_mm": round(t1_s, 2),
                "tip_3d": [round(x, 4) for x in p_dead],
                "point_3d": [round(x, 4) for x in _add_scaled(p_dead, in_dead, t1_s)],
                "axis_dir": [round(x, 6) for x in in_dead],
            },
            {
                "id": "T3",
                "zone": "COOLING",
                "offset_from_tip_mm": round(t3_s, 2),
                "tip_3d": [round(x, 4) for x in p_datum],
                "point_3d": [round(x, 4) for x in _add_scaled(p_datum, in_datum, t3_s)],
                "axis_dir": [round(x, 6) for x in in_datum],
            },
        ],
        "dead_end_label": (
            f"無效端 {ref_specs['dead_end_max_mm']:.2f}MAX"
            if ref_specs.get("dead_end_max_mm")
            else (
                f"無效端 {dead_end['taper_shoulder_mm']:.2f}MAX"
                if dead_end.get("taper_shoulder_mm")
                else "無效端"
            )
        ),
        "dead_end_mm": ref_specs.get("dead_end_max_mm") or dead_end.get("taper_shoulder_mm"),
        "dead_end": dead_end,
        "datum_end": datum_end,
    }
