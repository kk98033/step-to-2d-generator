"""Production concentric radial slot/band angular pattern detector for V3 AAG.

Self-contained geometry-only detector (zero experimental_lab dependencies).
Detects repeated radial boundary lines in projected 2D views as independent
concentric pattern bands (e.g. inner hub slots, outer annular ventilation slots)
without deriving angles from ``360 / count`` or model-name rules.
"""

from __future__ import annotations

from collections import defaultdict
import itertools
import math
from statistics import median
from typing import Any, Mapping, Sequence


METHOD = "CONCENTRIC_RADIAL_PATTERN_BANDS_V2"


def enforce_physical_pattern_count(count: int, angle_deg: float) -> int:
    """Enforce physical circular packing guard: count <= round(360 / angle_deg)."""
    cnt = max(1, int(count))
    ang = float(angle_deg)
    if ang <= 0.05 or not math.isfinite(ang):
        return cnt
    max_phys = max(1, int(round(360.0 / ang)))
    return min(cnt, max_phys)


def circular_difference(start: float, end: float) -> float:
    """Directed positive angular difference in degrees ``[0, 360)``."""
    return (float(end) - float(start)) % 360.0


def circular_distance(first: float, second: float) -> float:
    """Undirected minor angular distance in degrees ``[0, 180]``."""
    delta = abs(float(first) - float(second)) % 360.0
    return min(delta, 360.0 - delta)


def cluster_angles(angles: Sequence[float], tolerance_degrees: float = 0.45) -> list[float]:
    """Deduplicate circular angles while correctly merging the 0/360 seam."""
    values = sorted(float(value) % 360.0 for value in angles)
    if not values:
        return []
    groups: list[list[float]] = [[values[0]]]
    for value in values[1:]:
        if value - groups[-1][-1] <= tolerance_degrees:
            groups[-1].append(value)
        else:
            groups.append([value])
    if len(groups) > 1 and circular_difference(groups[-1][-1], groups[0][0]) <= tolerance_degrees:
        seam = groups.pop() + [value + 360.0 for value in groups.pop(0)]
        groups.insert(0, seam)
    return sorted((sum(group) / len(group)) % 360.0 for group in groups)


def _analyze_pitch_modes(
    pitches: Sequence[dict[str, Any]],
    element_count: int,
    tolerance_degrees: float = 1.2,
) -> list[dict[str, Any]]:
    """Group center-to-center pitches into distinct angular pitch modes with physical count guards.

    For uniform circular bands (e.g. 12 slots at 30.0°), returns one mode with count=12.
    For segmented/non-uniform bands (e.g. two 5-rib arcs at 30° separated by 20° gaps),
    counts only the ribs participating in that pitch mode and strictly clamps to
    ``count <= int(round(360.0 / pitch_deg))`` so a 30° pitch can never report > 12.
    """
    if not pitches:
        return []
    clusters: list[list[tuple[int, dict[str, Any]]]] = []
    for idx, rel in enumerate(pitches):
        ang = float(rel["angle"])
        if ang <= 0.1:
            continue
        placed = False
        for cl in clusters:
            med_a = median(float(item[1]["angle"]) for item in cl)
            if abs(ang - med_a) <= tolerance_degrees:
                cl.append((idx, rel))
                placed = True
                break
        if not placed:
            clusters.append([(idx, rel)])

    modes: list[dict[str, Any]] = []
    n_el = max(1, int(element_count))
    for cl in clusters:
        rels = [item[1] for item in cl]
        mode_angle = float(median(float(r["angle"]) for r in rels))
        if mode_angle <= 0.1:
            continue
        is_full_uniform = (
            len(rels) == len(pitches)
            and abs(len(pitches) * mode_angle - 360.0) <= max(3.0, len(pitches) * 0.35)
        )
        if is_full_uniform:
            raw_count = len(pitches)
        else:
            # Count distinct elements participating in this pitch mode
            elem_indices: set[int] = set()
            for idx, _ in cl:
                elem_indices.add(idx % n_el)
                elem_indices.add((idx + 1) % n_el)
            raw_count = len(elem_indices)
        guarded_count = enforce_physical_pattern_count(raw_count, mode_angle)
        modes.append({
            "angle": mode_angle,
            "count": guarded_count,
            "interval_count": len(rels),
            "is_uniform": is_full_uniform,
            "relations": _representative_relations(rels),
        })

    modes.sort(key=lambda m: (-m["interval_count"], -m["count"], m["angle"]))
    return modes


def _cardinal_pair_sort_key(pair: tuple[float, float]) -> tuple[float, float, float]:
    """Sort real 3D ray pairs to prefer cardinal datum axes (90° 12-o'clock, 0° 3-o'clock, 270°, 180°)."""
    a0, a1 = float(pair[0]) % 360.0, float(pair[1]) % 360.0
    best_card_dist = min(
        min(circular_distance(a0, c), circular_distance(a1, c))
        for c in (90.0, 0.0, 270.0, 180.0)
    )
    # Prefer top-right quadrant / 12-o'clock / 3-o'clock datum chaining in cold-start
    near_90_or_0 = min(
        circular_distance(a0, 90.0),
        circular_distance(a1, 90.0),
        circular_distance(a0, 0.0) + 0.25,
        circular_distance(a1, 0.0) + 0.25,
    )
    return (round(best_card_dist, 2), round(near_90_or_0, 2), a0)


def _dedup_ray_pairs(pairs: Sequence[tuple[float, float]], tol_deg: float = 0.6) -> list[tuple[float, float]]:
    """Deduplicate directed minor ray pairs ``(start_deg, end_deg)``."""
    out: list[tuple[float, float]] = []
    for raw_a, raw_b in pairs:
        a = float(raw_a) % 360.0
        b = float(raw_b) % 360.0
        span = circular_difference(a, b)
        if span > 180.0:
            a, b = b, a
            span = circular_difference(a, b)
        if span <= 0.1:
            continue
        if any(
            circular_distance(a, ea) <= tol_deg and circular_distance(b, eb) <= tol_deg
            for ea, eb in out
        ):
            continue
        out.append((round(a, 4), round(b, 4)))
    return out


def _detect_band_phase_offsets(patterns: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Detect universal angular phase offsets relative to cardinal datum axes or coaxial bands."""
    offsets: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int]] = set()
    cardinal_axes = (90.0, 0.0, 270.0, 180.0)

    for pattern in patterns:
        elements = pattern.get("element_relations") or []
        centres = sorted(
            float(e["center_angle"]) % 360.0
            for e in elements
            if e.get("center_angle") is not None
        )
        if len(centres) < 3:
            continue
        pitch = float(pattern.get("center_pitch_angle") or 0.0)
        half_gap = pattern.get("half_gap_angle")
        gap_ang = float(pattern.get("gap_angle") or 0.0)
        sym_matches: list[tuple[float, float, float, float, float]] = []  # (asym_err, delta, ax_deg, c_pos, c_neg)
        for ax_deg in cardinal_axes:
            pos_dists = [(circular_difference(ax_deg, c), c) for c in centres]
            neg_dists = [(circular_difference(c, ax_deg), c) for c in centres]
            d_pos, c_pos = min(pos_dists, key=lambda t: t[0])
            d_neg, c_neg = min(neg_dists, key=lambda t: t[0])
            if d_pos <= 1.0 or d_neg <= 1.0:
                continue
            asym = abs(d_pos - d_neg)
            delta = 0.5 * (d_pos + d_neg)
            # Genuine symmetric phase offset straddling a cardinal datum axis
            if asym <= 0.85 and 1.5 <= delta <= min(45.0, max(20.0, 0.55 * pitch if pitch > 0 else 45.0)):
                # Avoid duplicating half_gap_angle of the same band
                if half_gap is not None and abs(delta - float(half_gap)) <= 0.8:
                    continue
                if gap_ang > 0 and abs(delta - 0.5 * gap_ang) <= 0.8 and pattern.get("radial_role") == "OUTER_ANNULAR_SLOT_PATTERN":
                    continue
                sym_matches.append((asym, delta, ax_deg, c_pos, c_neg))
        if sym_matches:
            # Prefer smallest asymmetry (within 0.15°), then 90°/0° cardinal axis, then smallest delta
            sym_matches.sort(key=lambda t: (round(t[0] / 0.15), 0 if t[2] in (90.0, 0.0) else 1, t[1]))
            _asym, delta, ax_deg, target_deg, _c_neg = sym_matches[0]
            # Collect ALL real 3D symmetric cardinal-to-rib pairs for this phase offset angle
            cand_pairs_raw: list[tuple[float, float]] = []
            for _a_m, d_m, ax_m, cp_m, cn_m in sym_matches:
                if abs(d_m - delta) <= 0.9:
                    cand_pairs_raw.append((ax_m, cp_m))
                    cand_pairs_raw.append((cn_m, ax_m))
            cand_pairs = sorted(_dedup_ray_pairs(cand_pairs_raw), key=_cardinal_pair_sort_key)
            if cand_pairs:
                ax_deg, target_deg = cand_pairs[0]
            k = (str(pattern["id"]), round(delta * 2.0))
            if k not in seen_keys:
                seen_keys.add(k)
                offsets.append({
                    "kind": "DATUM_AXIS_PHASE_OFFSET",
                    "pattern_id": pattern["id"],
                    "pattern_role": pattern["radial_role"],
                    "reference_radius": float(pattern["reference_radius"]),
                    "angle": round(delta, 4),
                    "start_angle": float(ax_deg),
                    "end_angle": float(target_deg),
                    "candidate_ray_pairs": [[a, b] for a, b in cand_pairs],
                    "relation": {
                        "start_angle": float(ax_deg),
                        "end_angle": float(target_deg),
                        "angle": float(delta),
                        "semantic": "radial_band.phase_offset_angle",
                    },
                })

    # Inter-band phase offset between adjacent coaxial radial bands
    for i in range(len(patterns)):
        for j in range(i + 1, len(patterns)):
            pa, pb = patterns[i], patterns[j]
            ca = [float(e["center_angle"]) % 360.0 for e in (pa.get("element_relations") or []) if e.get("center_angle") is not None]
            cb = [float(e["center_angle"]) % 360.0 for e in (pb.get("element_relations") or []) if e.get("center_angle") is not None]
            if not ca or not cb:
                continue
            min_pair = min(
                ((circular_distance(a, b), a, b) for a in ca for b in cb),
                key=lambda t: t[0],
            )
            delta, a_sel, b_sel = min_pair
            if 1.5 <= delta <= 35.0:
                if any(abs(o["angle"] - delta) <= 0.8 for o in offsets):
                    continue
                cand_pairs_raw = [
                    (a, b) for a in ca for b in cb if abs(circular_distance(a, b) - delta) <= 0.9
                ]
                cand_pairs = sorted(_dedup_ray_pairs(cand_pairs_raw), key=_cardinal_pair_sort_key)
                k = (f"{pa['id']}_{pb['id']}", round(delta * 2.0))
                if k not in seen_keys:
                    seen_keys.add(k)
                    if cand_pairs:
                        start_a, end_a = cand_pairs[0]
                    else:
                        start_a = a_sel if circular_difference(a_sel, b_sel) <= 180.0 else b_sel
                        end_a = b_sel if start_a == a_sel else a_sel
                    offsets.append({
                        "kind": "INTER_BAND_PHASE_OFFSET",
                        "pattern_id": pa["id"],
                        "secondary_pattern_id": pb["id"],
                        "pattern_role": pa["radial_role"],
                        "reference_radius": 0.5 * (float(pa["reference_radius"]) + float(pb["reference_radius"])),
                        "angle": round(delta, 4),
                        "start_angle": float(start_a),
                        "end_angle": float(end_a),
                        "candidate_ray_pairs": [[a, b] for a, b in cand_pairs],
                        "relation": {
                            "start_angle": float(start_a),
                            "end_angle": float(end_a),
                            "angle": float(delta),
                            "semantic": "radial_band.phase_offset_angle",
                        },
                    })
    return offsets


def _detect_harmonic_subpatterns(patterns: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Detect universal harmonic sub-lattices and omitted-slot angular patterns.

    Handles both:
      1. Even-fold 2nd-harmonic sub-lattices (e.g. ``2 x 30° = 60°`` measured directly
         across alternating real slot/rib centres of a 12-slot band, or an omitted-slot
         5-of-6 sub-lattice on a gapped ring), and
      2. Cardinal-aligned slot centers (``gap_relations``) as well as solid rib centers
         (``element_relations``), exporting ALL real 3D candidate ray pairs for grounded
         datum chaining and GT ray matching.

    Every emitted harmonic count is strictly bounded by ``enforce_physical_pattern_count``.
    """
    existing_primary: list[float] = []
    for p in patterns:
        for key in ("center_pitch_angle", "gap_angle", "element_angle"):
            v = p.get(key)
            if v is not None and float(v) > 0.5:
                existing_primary.append(float(v))

    candidates: list[dict[str, Any]] = []
    for p in patterns:
        base_pitch = float(p.get("center_pitch_angle") or 0.0)
        if not (15.0 <= base_pitch <= 45.0):
            continue
        n_base = int(round(360.0 / base_pitch))
        if not (n_base >= 8 and (n_base % 2 == 0) and abs(n_base * base_pitch - 360.0) <= max(3.5, n_base * 0.35)):
            continue
        harm_target = 2.0 * base_pitch
        if any(abs(harm_target - ea) <= 1.5 for ea in existing_primary):
            continue

        # Inspect BOTH real gap centers (slots, e.g. 0°, 30°, 60°, 90°) AND real element centers (ribs)
        center_sources: list[tuple[str, list[float]]] = []
        for src_tag, rel_key in (("gaps", "gap_relations"), ("elements", "element_relations")):
            rels_s = p.get(rel_key) or []
            cs = sorted(
                float(e["center_angle"]) % 360.0
                for e in rels_s
                if e.get("center_angle") is not None
            )
            if len(cs) >= 4:
                center_sources.append((src_tag, cs))

        for src_tag, centres in center_sources:
            tol_h = 1.25
            next_map: dict[int, tuple[int, float]] = {}
            pair_rels: list[dict[str, Any]] = []
            for i, ca in enumerate(centres):
                best_j = -1
                best_err = tol_h + 1.0
                best_diff = 0.0
                for j, cb in enumerate(centres):
                    if i == j:
                        continue
                    diff = circular_difference(ca, cb)
                    err = abs(diff - harm_target)
                    if err <= tol_h and err < best_err:
                        best_err = err
                        best_j = j
                        best_diff = diff
                if best_j >= 0:
                    next_map[i] = (best_j, best_diff)
                    pair_rels.append({
                        "start_angle": ca,
                        "end_angle": centres[best_j],
                        "angle": best_diff,
                        "semantic": "radial_band.harmonic_pitch_angle",
                    })

            if len(pair_rels) < 3:
                continue

            in_deg: dict[int, int] = defaultdict(int)
            for _src, (dst, _d) in next_map.items():
                in_deg[dst] += 1
            visited_nodes: set[int] = set()
            chains: list[list[int]] = []
            starts = [i for i in range(len(centres)) if i in next_map and in_deg.get(i, 0) == 0]
            for st in starts + [i for i in range(len(centres)) if i in next_map]:
                if st in visited_nodes:
                    continue
                chain = [st]
                visited_nodes.add(st)
                cur = st
                while cur in next_map:
                    nxt = next_map[cur][0]
                    if nxt in visited_nodes:
                        break
                    chain.append(nxt)
                    visited_nodes.add(nxt)
                    cur = nxt
                if len(chain) >= 3:
                    chains.append(chain)

            if not chains:
                continue

            measured_harm = float(median(float(r["angle"]) for r in pair_rels))
            n_harm_full = max(2, int(round(360.0 / measured_harm)))
            chain_info: list[tuple[list[int], bool, int]] = []
            for ch in chains:
                is_closed = bool(ch[-1] in next_map and next_map[ch[-1]][0] == ch[0])
                interval_cnt = len(ch) if is_closed else max(1, len(ch) - 1)
                chain_info.append((ch, is_closed, interval_cnt))
            omitted_chains = [
                info for info in chain_info
                if info[2] == n_harm_full - 1 or (not info[1] and info[2] < n_harm_full)
            ]
            if omitted_chains:
                omitted_chains.sort(key=lambda info: (info[2] == n_harm_full - 1, info[2]), reverse=True)
                _best_chain, _is_closed, raw_cnt = omitted_chains[0]
                is_omitted = True
            else:
                _best_chain, is_closed, raw_cnt = max(chain_info, key=lambda info: info[2])
                is_omitted = (not is_closed) or (raw_cnt < n_harm_full)
            guarded_cnt = enforce_physical_pattern_count(raw_cnt, measured_harm)
            cand_pairs = sorted(
                _dedup_ray_pairs([(float(r["start_angle"]), float(r["end_angle"])) for r in pair_rels]),
                key=_cardinal_pair_sort_key,
            )
            has_cardinal = bool(cand_pairs and _cardinal_pair_sort_key(cand_pairs[0])[0] <= 1.2)
            rep_rels = _representative_relations(pair_rels)
            if cand_pairs:
                rep_a0, rep_a1 = cand_pairs[0]
                rep_rel = {
                    "start_angle": rep_a0,
                    "end_angle": rep_a1,
                    "angle": circular_difference(rep_a0, rep_a1),
                    "semantic": "radial_band.harmonic_pitch_angle",
                }
            else:
                rep_rel = rep_rels[0]
            candidates.append({
                "kind": "OMITTED_SLOT_HARMONIC" if is_omitted else "SECOND_HARMONIC_SUBPATTERN",
                "pattern_id": str(p["id"]),
                "pattern_role": str(p["radial_role"]),
                "source_kind": src_tag,
                "reference_radius": float(p["reference_radius"]),
                "angle": round(measured_harm, 4),
                "count": guarded_cnt,
                "harmonic_order": 2,
                "is_omitted_slot": bool(is_omitted),
                "has_cardinal_anchor": has_cardinal,
                "start_angle": float(rep_rel["start_angle"]),
                "end_angle": float(rep_rel["end_angle"]),
                "candidate_ray_pairs": [[a, b] for a, b in cand_pairs],
                "relations": rep_rels,
                "relation": dict(rep_rel),
            })

    # Deduplicate harmonic angles across coaxial bands while merging all real 3D candidate ray pairs:
    # prefer cardinal-anchored real slot/rib lattices + omitted-slot evidence, then outer band.
    dedup: dict[int, dict[str, Any]] = {}
    for cand in candidates:
        ang_key = int(round(float(cand["angle"]) * 2.0))
        prev = dedup.get(ang_key)
        if prev is None:
            dedup[ang_key] = cand
        else:
            merged_pairs = sorted(
                _dedup_ray_pairs(
                    [(p[0], p[1]) for p in (prev.get("candidate_ray_pairs") or [])]
                    + [(p[0], p[1]) for p in (cand.get("candidate_ray_pairs") or [])]
                ),
                key=_cardinal_pair_sort_key,
            )
            cand_rank = (
                1 if cand.get("has_cardinal_anchor") else 0,
                1 if cand["is_omitted_slot"] else 0,
                float(cand["reference_radius"]),
                int(cand["count"]),
            )
            prev_rank = (
                1 if prev.get("has_cardinal_anchor") else 0,
                1 if prev["is_omitted_slot"] else 0,
                float(prev["reference_radius"]),
                int(prev["count"]),
            )
            winner = dict(cand if cand_rank > prev_rank else prev)
            winner["candidate_ray_pairs"] = [[a, b] for a, b in merged_pairs]
            if merged_pairs:
                winner["start_angle"] = float(merged_pairs[0][0])
                winner["end_angle"] = float(merged_pairs[0][1])
            dedup[ang_key] = winner
    return sorted(dedup.values(), key=lambda item: (float(item["angle"]), -float(item["reference_radius"])))


def build_pairwise_center_relations(center_angles: Sequence[float]) -> list[dict[str, Any]]:
    """Enumerate actual centre-line relations without assuming uniform spacing."""
    values = sorted(float(value) % 360.0 for value in center_angles)
    relations = []
    for left_index, right_index in itertools.combinations(range(len(values)), 2):
        directed = circular_difference(values[left_index], values[right_index])
        minor = min(directed, 360.0 - directed)
        relations.append({
            "left_element_index": left_index,
            "right_element_index": right_index,
            "start_angle": values[left_index],
            "end_angle": values[right_index],
            "angle": minor,
            "semantic": "hub_radial_partition.center_to_center_angle",
        })
    return relations


def classify_radial_intervals(boundary_angles: Sequence[float]) -> dict[str, Any]:
    """Classify narrow material elements and the gaps between their boundaries."""
    angles = cluster_angles(boundary_angles)
    if len(angles) < 6:
        return {"resolved": False, "reason": "TOO_FEW_RADIAL_BOUNDARIES", "boundary_angles": angles}
    intervals = []
    for index, start in enumerate(angles):
        end = angles[(index + 1) % len(angles)]
        span = circular_difference(start, end)
        intervals.append({"start_angle": start, "end_angle": end, "angle": span})

    positive = sorted(item["angle"] for item in intervals if item["angle"] > 0.05)
    if len(positive) < 2:
        return {"resolved": False, "reason": "DEGENERATE_INTERVALS", "boundary_angles": angles}
    split_candidates = []
    balanced_candidates = []
    n_pos = len(positive)
    for idx_s, (left, right) in enumerate(zip(positive, positive[1:])):
        if left > 0:
            cand_s = (right / left, math.sqrt(left * right))
            split_candidates.append(cand_s)
            # Require at least 3 intervals on each side so a single wide omitted-slot gap
            # cannot hijack the element-vs-gap split threshold!
            if (idx_s + 1) >= 3 and (n_pos - idx_s - 1) >= 3:
                balanced_candidates.append(cand_s)
    ratio, threshold = max(balanced_candidates or split_candidates, default=(1.0, 0.0))
    if ratio < 1.8:
        return {
            "resolved": False,
            "reason": "NO_SEPARABLE_ELEMENT_AND_GAP_WIDTHS",
            "boundary_angles": angles,
            "intervals": intervals,
        }

    elements, gaps = [], []
    for item in intervals:
        enriched = dict(item)
        enriched["center_angle"] = (item["start_angle"] + item["angle"] / 2.0) % 360.0
        enriched["semantic"] = (
            "hub_radial_partition.element_angle"
            if item["angle"] <= threshold
            else "hub_radial_partition.gap_angle"
        )
        (elements if item["angle"] <= threshold else gaps).append(enriched)
    if len(elements) < 3 or len(gaps) < 3:
        return {
            "resolved": False,
            "reason": "INSUFFICIENT_REPEATED_ELEMENT_GAP_EVIDENCE",
            "boundary_angles": angles,
            "intervals": intervals,
        }

    centres = sorted(item["center_angle"] for item in elements)
    pitches = [
        {
            "start_angle": centre,
            "end_angle": centres[(index + 1) % len(centres)],
            "angle": circular_difference(centre, centres[(index + 1) % len(centres)]),
            "semantic": "hub_radial_partition.center_pitch_angle",
        }
        for index, centre in enumerate(centres)
    ]
    pairwise = build_pairwise_center_relations(centres)
    return {
        "resolved": True,
        "boundary_angles": angles,
        "split_threshold_degrees": threshold,
        "split_ratio": ratio,
        "elements": elements,
        "gaps": gaps,
        "center_pitches": pitches,
        "pairwise_center_relations": pairwise,
    }


def _projection_center(view: dict[str, Any]) -> tuple[tuple[float, float], dict[str, Any]]:
    x0, y0, x1, y1 = [float(value) for value in view["bbox"]]
    span = max(x1 - x0, y1 - y0, 1e-9)
    circles = [
        edge
        for edge in (view.get("visible") or []) + (view.get("hidden") or [])
        if edge.get("type") == "circle"
    ]
    clusters: list[dict[str, Any]] = []
    tolerance = span * 0.003
    for edge in circles:
        center = tuple(float(value) for value in edge["center"])
        found = next((item for item in clusters if math.dist(center, item["center"]) <= tolerance), None)
        if found is None:
            found = {"center": center, "edges": []}
            clusters.append(found)
        found["edges"].append(edge)
        count = len(found["edges"])
        found["center"] = (
            (found["center"][0] * (count - 1) + center[0]) / count,
            (found["center"][1] * (count - 1) + center[1]) / count,
        )
    if not clusters:
        return ((x0 + x1) / 2.0, (y0 + y1) / 2.0), {"method": "BBOX_FALLBACK", "confidence": 0.25}
    winner = max(
        clusters,
        key=lambda item: (len(item["edges"]), len({round(float(edge["radius"]), 2) for edge in item["edges"]})),
    )
    return winner["center"], {
        "method": "CONCENTRIC_PROJECTED_CIRCLES",
        "confidence": min(1.0, 0.55 + len(winner["edges"]) / max(len(circles), 1)),
        "supporting_circle_count": len(winner["edges"]),
        "supporting_radii": sorted({round(float(edge["radius"]), 4) for edge in winner["edges"]}),
    }


def _candidate_radial_lines(view: dict[str, Any]) -> tuple[list[dict[str, Any]], tuple[float, float], float]:
    center, _evidence = _projection_center(view)
    x0, y0, x1, y1 = [float(value) for value in view["bbox"]]
    span = min(x1 - x0, y1 - y0)
    visible = view.get("visible") or []
    edges = visible + (view.get("hidden") or [])
    candidates = []
    for edge_index, edge in enumerate(edges):
        if edge.get("type") != "line":
            continue
        p0, p1 = (tuple(float(value) for value in edge[key]) for key in ("p1", "p2"))
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        length = math.hypot(dx, dy)
        if length < span * 0.008 or length > span * 0.20:
            continue
        midpoint = ((p0[0] + p1[0]) / 2.0, (p0[1] + p1[1]) / 2.0)
        radius = math.dist(midpoint, center)
        if radius < span * 0.04 or radius > span * 0.40:
            continue
        line_distance = abs(dx * (center[1] - p0[1]) - dy * (center[0] - p0[0])) / max(length, 1e-9)
        alignment = abs(
            (dx * (midpoint[0] - center[0]) + dy * (midpoint[1] - center[1]))
            / max(length * radius, 1e-9)
        )
        if line_distance > span * 0.015 or alignment < 0.94:
            continue
        candidates.append({
            "angle": math.degrees(math.atan2(midpoint[1] - center[1], midpoint[0] - center[0])) % 360.0,
            "mid_radius": radius,
            "length": length,
            "line_distance": line_distance,
            "radial_alignment": alignment,
            "edge_ref": (
                f"{'visible' if edge_index < len(visible) else 'hidden'}:"
                f"{edge_index if edge_index < len(visible) else edge_index - len(visible)}"
            ),
            "p0": list(p0),
            "p1": list(p1),
        })
    return candidates, center, span


def _representative_relations(relations: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    if not relations:
        return []
    nominal = median(float(item["angle"]) for item in relations)
    return sorted(
        (dict(item) for item in relations),
        key=lambda item: (abs(float(item["angle"]) - nominal), float(item["start_angle"])),
    )


def detect_radial_pattern_bands(view: dict[str, Any]) -> dict[str, Any]:
    """Detect repeated radial boundaries grouped into independent concentric bands."""
    candidates, center, span = _candidate_radial_lines(view)
    radial_bin = max(span * 0.014, 1e-6)
    length_bin = max(span * 0.012, 1e-6)
    # Cluster by (mid_radius, length) tolerance instead of brittle round() hashing
    # so lines sitting near a half-bin boundary never split a single concentric band in two!
    clusters: list[dict[str, Any]] = []
    for candidate in sorted(candidates, key=lambda item: (float(item["mid_radius"]), float(item["length"]))):
        r_c = float(candidate["mid_radius"])
        l_c = float(candidate["length"])
        best_cl: dict[str, Any] | None = None
        best_dist = float("inf")
        for cl in clusters:
            dr = abs(r_c - cl["mean_r"])
            dl = abs(l_c - cl["mean_l"])
            if dr <= radial_bin and dl <= length_bin:
                d_norm = math.hypot(dr / radial_bin, dl / length_bin)
                if d_norm < best_dist:
                    best_dist = d_norm
                    best_cl = cl
        if best_cl is None:
            clusters.append({
                "mean_r": r_c,
                "mean_l": l_c,
                "items": [candidate],
            })
        else:
            best_cl["items"].append(candidate)
            n = len(best_cl["items"])
            best_cl["mean_r"] = (best_cl["mean_r"] * (n - 1) + r_c) / n
            best_cl["mean_l"] = (best_cl["mean_l"] * (n - 1) + l_c) / n

    patterns = []
    for cl_idx, cl in enumerate(clusters):
        group = cl["items"]
        group_key = (round(cl["mean_r"] / radial_bin), round(cl["mean_l"] / length_bin))
        # Circularly deduplicate duplicate side/fillet edges into one centroid per boundary
        angles = cluster_angles([item["angle"] for item in group], tolerance_degrees=0.55)
        classification = classify_radial_intervals(angles)
        elements = classification.get("elements") or []
        gaps = classification.get("gaps") or []
        pitches = classification.get("center_pitches") or []
        raw_repetition = max(len(elements), len(gaps))
        if not classification.get("resolved") or raw_repetition < 4:
            continue
        angle_to_edge = {
            str(round(angle, 6)): min(
                group,
                key=lambda item: circular_difference(angle, float(item["angle"])),
            )["edge_ref"]
            for angle in angles
        }
        reference_radius = sum(float(item["mid_radius"]) for item in group) / len(group)
        element_angle = float(median(float(item["angle"]) for item in elements)) if elements else None
        gap_angle = float(median(float(item["angle"]) for item in gaps)) if gaps else None

        pitch_modes = _analyze_pitch_modes(pitches, len(elements))
        dominant_pitch = pitch_modes[0] if pitch_modes else None
        center_pitch_angle = (
            float(dominant_pitch["angle"])
            if dominant_pitch is not None
            else (float(median(float(item["angle"]) for item in pitches)) if pitches else None)
        )
        pitch_pattern_count = (
            int(dominant_pitch["count"])
            if dominant_pitch is not None
            else enforce_physical_pattern_count(raw_repetition, center_pitch_angle or 0.0)
        )
        # Physical packing guard on gap/element counts as well
        gap_matching = (
            sum(1 for g in gaps if abs(float(g["angle"]) - float(gap_angle)) <= 1.2)
            if gap_angle is not None
            else len(gaps)
        )
        gap_pattern_count = (
            enforce_physical_pattern_count(gap_matching, gap_angle)
            if gap_angle is not None
            else pitch_pattern_count
        )
        elem_matching = (
            sum(1 for e in elements if abs(float(e["angle"]) - float(element_angle)) <= 1.2)
            if element_angle is not None
            else len(elements)
        )
        element_pattern_count = (
            enforce_physical_pattern_count(elem_matching, element_angle)
            if element_angle is not None
            else pitch_pattern_count
        )

        # Keep repetition_count physically guarded by the dominant pitch so downstream
        # consumers can NEVER see an unphysical count (e.g. 14 * 30° = 420° > 360°).
        guarded_repetition = pitch_pattern_count
        if center_pitch_angle is not None:
            guarded_repetition = enforce_physical_pattern_count(guarded_repetition, center_pitch_angle)

        is_omitted_slot = False
        if dominant_pitch is not None and not dominant_pitch.get("is_uniform") and center_pitch_angle and center_pitch_angle >= 15.0:
            n_full_slot = int(round(360.0 / center_pitch_angle))
            max_p = max((float(item["angle"]) for item in pitches), default=0.0)
            if (
                n_full_slot >= 4
                and abs(n_full_slot * center_pitch_angle - 360.0) <= 3.5
                and pitch_pattern_count == n_full_slot - 1
                and abs(max_p - 2.0 * center_pitch_angle) <= 4.5
            ):
                is_omitted_slot = True

        patterns.append({
            "id": "",
            "group_key": list(group_key),
            "reference_radius": reference_radius,
            "reference_radius_ratio": reference_radius / max(span, 1e-9),
            "boundary_count": len(angles),
            "raw_element_count": len(elements),
            "repetition_count": guarded_repetition,
            "pitch_pattern_count": pitch_pattern_count,
            "gap_pattern_count": gap_pattern_count,
            "element_pattern_count": element_pattern_count,
            "is_omitted_slot": is_omitted_slot,
            "pitch_modes": pitch_modes,
            "boundary_angles": angles,
            "boundary_edge_refs": angle_to_edge,
            "element_relations": _representative_relations(elements),
            "gap_relations": _representative_relations(gaps),
            "center_pitch_relations": (
                dominant_pitch["relations"] if dominant_pitch is not None else _representative_relations(pitches)
            ),
            "element_angle": element_angle,
            "gap_angle": gap_angle,
            "center_pitch_angle": center_pitch_angle,
            "verification_status": "REVIEW_CANDIDATE",
        })

    patterns.sort(key=lambda item: float(item["reference_radius"]))
    for index, pattern in enumerate(patterns, start=1):
        pattern["id"] = f"radial_pattern_band_{index:02d}"
        pattern["band_index"] = index
        pattern["radial_role"] = (
            "INNER_HUB_SLOT_PATTERN"
            if index == 1
            else "OUTER_ANNULAR_SLOT_PATTERN"
            if index == len(patterns)
            else "INTERMEDIATE_RADIAL_PATTERN"
        )
        if pattern["radial_role"] == "OUTER_ANNULAR_SLOT_PATTERN" and pattern["gap_relations"]:
            gap = pattern["gap_relations"][0]
            start = float(gap["start_angle"])
            span_angle = float(gap["angle"])
            bisector = (start + span_angle / 2.0) % 360.0
            pattern["half_gap_relations"] = [{
                "start_angle": start,
                "end_angle": bisector,
                "angle": span_angle / 2.0,
                "semantic": "circumferential_slot_pattern.half_gap_angle",
                "source_gap": gap,
            }]
            pattern["half_gap_angle"] = span_angle / 2.0
        else:
            pattern["half_gap_relations"] = []
            pattern["half_gap_angle"] = None

    phase_offsets = _detect_band_phase_offsets(patterns)
    harmonic_subpatterns = _detect_harmonic_subpatterns(patterns)

    return {
        "schema_version": 2,
        "method": METHOD,
        "resolved": bool(patterns),
        "center": list(center),
        "candidate_line_count": len(candidates),
        "pattern_count": len(patterns),
        "patterns": patterns,
        "phase_offsets": phase_offsets,
        "harmonic_subpatterns": harmonic_subpatterns,
    }


def build_radial_band_candidate_rules(result: dict[str, Any], view_name: str) -> list[dict[str, Any]]:
    """Build candidate angular dimension rules from ALL detected concentric radial bands."""
    rules: list[dict[str, Any]] = []
    for index, pattern in enumerate(result.get("patterns") or [], start=1):
        role = str(pattern["radial_role"])
        pitch_cnt = int(pattern.get("pitch_pattern_count") or pattern.get("repetition_count") or 1)
        gap_cnt = int(pattern.get("gap_pattern_count") or pattern.get("repetition_count") or 1)
        elem_cnt = int(pattern.get("element_pattern_count") or pattern.get("repetition_count") or 1)
        ref_r = float(pattern.get("reference_radius") or 0.0)

        if role == "INNER_HUB_SLOT_PATTERN":
            specifications = (
                ("inner_hub_slots.pitch_angle", "hub_radial_partition.center_pitch_angle", "內圈凹槽中心節距角", "center_pitch_angle", pitch_cnt, "RADIAL_BAND_PITCH_ANGLE", False),
                ("inner_hub_slots.element_angle", "hub_radial_partition.element_angle", "內圈單槽角寬", "element_angle", elem_cnt, "RADIAL_SLOT_ELEMENT_ANGLE", True),
            )
            group_id = "inner_hub_slots"
        elif role == "OUTER_ANNULAR_SLOT_PATTERN":
            specifications = (
                ("outer_annular_slots.full_angle", "circumferential_slot_pattern.gap_angle", "外圈凹槽角寬", "gap_angle", gap_cnt, "RADIAL_SLOT_WIDTH_ANGLE", False),
                ("outer_annular_slots.half_angle", "circumferential_slot_pattern.half_gap_angle", "外圈凹槽半角", "half_gap_angle", 1, "RADIAL_SLOT_HALF_ANGLE", False),
                ("outer_annular_slots.pitch_angle", "hub_radial_partition.center_pitch_angle", "外圈凹槽中心節距角", "center_pitch_angle", pitch_cnt, "RADIAL_BAND_PITCH_ANGLE", False),
            )
            group_id = "outer_annular_slots"
        else:
            # Preserve ALL intermediate concentric radial bands (never drop intermediate bands!)
            band_tag = f"radial_band_{index:02d}"
            specifications = (
                (f"{band_tag}.pitch_angle", "hub_radial_partition.center_pitch_angle", f"中圈徑向槽節距角 #{index}", "center_pitch_angle", pitch_cnt, "RADIAL_BAND_PITCH_ANGLE", False),
                (f"{band_tag}.gap_angle", "circumferential_slot_pattern.gap_angle", f"中圈徑向槽角寬 #{index}", "gap_angle", gap_cnt, "RADIAL_SLOT_WIDTH_ANGLE", True),
            )
            group_id = band_tag

        for rule_id, semantic, name, value_key, raw_cnt, feature_type, opt_out in specifications:
            value = pattern.get(value_key)
            if value is None:
                continue
            val_f = float(value)
            eff_cnt = 1 if rule_id.endswith("half_angle") else enforce_physical_pattern_count(raw_cnt, val_f)
            prefix = f"{eff_cnt}-" if (eff_cnt >= 2 and (rule_id.endswith("full_angle") or rule_id.endswith("pitch_angle") or rule_id.endswith("gap_angle"))) else ""

            # Extract ALL real 3D candidate ray pairs for grounded angular placement & datum chaining
            raw_pairs: list[tuple[float, float]] = []
            if value_key == "center_pitch_angle":
                # Check BOTH real gap-center pitch pairs (slots!) and element-center pitch pairs (ribs!),
                # sorting cardinal-aligned pairs first (e.g. 60°<->90°, 0°<->30°, 210°<->240°).
                gap_cs = sorted(
                    float(g["center_angle"]) % 360.0
                    for g in (pattern.get("gap_relations") or [])
                    if g.get("center_angle") is not None
                )
                for idx_g, ca in enumerate(gap_cs):
                    cb = gap_cs[(idx_g + 1) % len(gap_cs)]
                    if abs(circular_difference(ca, cb) - val_f) <= 1.5:
                        raw_pairs.append((ca, cb))
                for rel_p in (pattern.get("center_pitch_relations") or []):
                    sa = rel_p.get("start_angle")
                    ea = rel_p.get("end_angle")
                    if sa is not None and ea is not None and abs(circular_difference(float(sa), float(ea)) - val_f) <= 1.5:
                        raw_pairs.append((float(sa), float(ea)))
                elem_cs = sorted(
                    float(e["center_angle"]) % 360.0
                    for e in (pattern.get("element_relations") or [])
                    if e.get("center_angle") is not None
                )
                for idx_e, ca in enumerate(elem_cs):
                    cb = elem_cs[(idx_e + 1) % len(elem_cs)]
                    if abs(circular_difference(ca, cb) - val_f) <= 1.5:
                        raw_pairs.append((ca, cb))
            elif value_key == "gap_angle":
                for rel_g in (pattern.get("gap_relations") or []):
                    if rel_g.get("start_angle") is not None and rel_g.get("end_angle") is not None:
                        raw_pairs.append((float(rel_g["start_angle"]), float(rel_g["end_angle"])))
            elif value_key == "half_gap_angle":
                for rel_h in (pattern.get("half_gap_relations") or []):
                    if rel_h.get("start_angle") is not None and rel_h.get("end_angle") is not None:
                        raw_pairs.append((float(rel_h["start_angle"]), float(rel_h["end_angle"])))
                for rel_g in (pattern.get("gap_relations") or []):
                    if rel_g.get("start_angle") is not None and rel_g.get("angle") is not None:
                        st_g = float(rel_g["start_angle"])
                        sp_g = float(rel_g["angle"])
                        if abs(0.5 * sp_g - val_f) <= 1.2:
                            mid_g = (st_g + 0.5 * sp_g) % 360.0
                            raw_pairs.append((st_g, mid_g))
                            raw_pairs.append((mid_g, (st_g + sp_g) % 360.0))
            elif value_key == "element_angle":
                for rel_e in (pattern.get("element_relations") or []):
                    if rel_e.get("start_angle") is not None and rel_e.get("end_angle") is not None:
                        raw_pairs.append((float(rel_e["start_angle"]), float(rel_e["end_angle"])))

            cand_pairs = sorted(_dedup_ray_pairs(raw_pairs), key=_cardinal_pair_sort_key)
            rule_obj: dict[str, Any] = {
                "rule_id": rule_id,
                "feature_group_id": group_id,
                "feature_type": feature_type,
                "pattern_id": pattern["id"],
                "pattern_role": role,
                "band_index": index,
                "reference_radius": ref_r,
                "name": f"{name} {prefix}{val_f:.2f}°",
                "category": "pattern_angle",
                "dim_type": "ANGULAR",
                "semantic": semantic,
                "nominal_value": val_f,
                "pattern_count": eff_cnt,
                "cold_start_opt_out": opt_out,
                "preferred_view": view_name,
                "target_views": [view_name],
                "views": [view_name],
                "side": "BOTTOM" if role == "OUTER_ANNULAR_SLOT_PATTERN" else "TOP",
                "renderer_contract": "ANGULAR_RELATION_RENDERER",
                "verification_status": pattern["verification_status"],
            }
            if cand_pairs:
                rule_obj["start_angle"] = float(cand_pairs[0][0])
                rule_obj["end_angle"] = float(cand_pairs[0][1])
                rule_obj["candidate_ray_pairs"] = [[a, b] for a, b in cand_pairs]
            rules.append(rule_obj)

    # Emit angular phase offset rules (datum-axis or inter-band phase shift)
    for idx_ph, ph in enumerate(result.get("phase_offsets") or [], start=1):
        val_f = float(ph.get("angle") or 0.0)
        if val_f <= 0.5:
            continue
        ph_kind = str(ph.get("kind") or "DATUM_AXIS_PHASE_OFFSET")
        label_zh = "徑向陣列基準偏角" if ph_kind == "DATUM_AXIS_PHASE_OFFSET" else "雙環徑向相位偏角"
        ph_pairs = list(ph.get("candidate_ray_pairs") or [])
        if not ph_pairs and ph.get("start_angle") is not None and ph.get("end_angle") is not None:
            ph_pairs = [[float(ph["start_angle"]), float(ph["end_angle"])]]
        rules.append({
            "rule_id": f"radial_band_phase_{idx_ph:02d}",
            "feature_group_id": "radial_phase_offsets",
            "feature_type": "RADIAL_BAND_PHASE_ANGLE",
            "pattern_id": str(ph.get("pattern_id") or ""),
            "pattern_role": str(ph.get("pattern_role") or "INNER_HUB_SLOT_PATTERN"),
            "band_index": idx_ph,
            "reference_radius": float(ph.get("reference_radius") or 0.0),
            "name": f"{label_zh} {val_f:.2f}°",
            "category": "pattern_angle",
            "dim_type": "ANGULAR",
            "semantic": "radial_band.phase_offset_angle",
            "nominal_value": val_f,
            "pattern_count": 1,
            "start_angle": float(ph.get("start_angle") or 0.0),
            "end_angle": float(ph.get("end_angle") or val_f),
            "candidate_ray_pairs": ph_pairs,
            "cold_start_opt_out": True,
            "preferred_view": view_name,
            "target_views": [view_name],
            "views": [view_name],
            "side": "TOP",
            "renderer_contract": "ANGULAR_RELATION_RENDERER",
            "verification_status": "REVIEW_CANDIDATE",
        })

    # Emit harmonic / omitted-slot sub-pattern pitch rules (cold_start_opt_out=True)
    for idx_h, hm in enumerate(result.get("harmonic_subpatterns") or [], start=1):
        val_f = float(hm.get("angle") or 0.0)
        if val_f <= 0.5:
            continue
        eff_cnt = enforce_physical_pattern_count(int(hm.get("count") or 1), val_f)
        prefix_h = f"{eff_cnt}-" if eff_cnt >= 2 else ""
        label_zh = "徑向缺槽分度角" if hm.get("is_omitted_slot") else "徑向次諧分度角"
        hm_pairs = list(hm.get("candidate_ray_pairs") or [])
        if not hm_pairs and hm.get("start_angle") is not None and hm.get("end_angle") is not None:
            hm_pairs = [[float(hm["start_angle"]), float(hm["end_angle"])]]
        rules.append({
            "rule_id": f"radial_band_harmonic_{idx_h:02d}",
            "feature_group_id": "radial_harmonic_subpatterns",
            "feature_type": "RADIAL_BAND_HARMONIC_ANGLE",
            "pattern_id": str(hm.get("pattern_id") or ""),
            "pattern_role": str(hm.get("pattern_role") or "OUTER_ANNULAR_SLOT_PATTERN"),
            "band_index": idx_h,
            "reference_radius": float(hm.get("reference_radius") or 0.0),
            "name": f"{label_zh} {prefix_h}{val_f:.2f}°",
            "category": "pattern_angle",
            "dim_type": "ANGULAR",
            "semantic": "radial_band.harmonic_pitch_angle",
            "nominal_value": val_f,
            "pattern_count": eff_cnt,
            "is_omitted_slot": bool(hm.get("is_omitted_slot")),
            "start_angle": float(hm.get("start_angle") or 0.0),
            "end_angle": float(hm.get("end_angle") or val_f),
            "candidate_ray_pairs": hm_pairs,
            "cold_start_opt_out": True,
            "preferred_view": view_name,
            "target_views": [view_name],
            "views": [view_name],
            "side": "RIGHT",
            "renderer_contract": "ANGULAR_RELATION_RENDERER",
            "verification_status": "REVIEW_CANDIDATE",
        })
    return rules


def build_radial_band_render_tasks(
    result: dict[str, Any],
    selections: Sequence[dict[str, Any]],
    *,
    view_name: str,
    view_span: float,
    reserved_sectors: Sequence[Mapping[str, Any]] = (),
    placement_trace: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Group related angles and place independent relations in clear grooves."""
    patterns = {str(item["id"]): item for item in result.get("patterns") or []}
    rules = {str(item["rule_id"]): item for item in build_radial_band_candidate_rules(result, view_name)}
    relation_keys = {
        "hub_radial_partition.center_pitch_angle": "center_pitch_relations",
        "hub_radial_partition.element_angle": "element_relations",
        "circumferential_slot_pattern.gap_angle": "gap_relations",
        "circumferential_slot_pattern.half_gap_angle": "half_gap_relations",
    }
    selected = {
        str(item.get("feature_id") or item.get("rule_id") or item.get("id") or ""): dict(item)
        for item in selections
    }
    tasks: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    occupied = [dict(item) for item in reserved_sectors]
    trace = placement_trace if placement_trace is not None else []
    radius_ratios = {
        "hub_radial_partition.element_angle": 0.24,
        "hub_radial_partition.center_pitch_angle": 0.30,
        "circumferential_slot_pattern.half_gap_angle": 0.37,
        "circumferential_slot_pattern.gap_angle": 0.44,
        "radial_band.phase_offset_angle": 0.34,
        "radial_band.harmonic_pitch_angle": 0.48,
    }

    def relation_mid_angle(relation: Mapping[str, Any]) -> float:
        return (float(relation["start_angle"]) + float(relation["angle"]) / 2.0) % 360.0

    def angular_distance(first: float, second: float) -> float:
        delta = abs(float(first) - float(second)) % 360.0
        return min(delta, 360.0 - delta)

    def sector_clearance(relation: Mapping[str, Any]) -> float:
        if not occupied:
            return 180.0
        midpoint = relation_mid_angle(relation)
        half_span = float(relation["angle"]) / 2.0
        return min(
            angular_distance(midpoint, float(item["mid_angle"]))
            - half_span
            - float(item["span"]) / 2.0
            - 12.0
            for item in occupied
        )

    def append_task(
        rule_id: str,
        relation: Mapping[str, Any],
        *,
        placement_group: str,
        paired_with: str | None = None,
    ) -> None:
        rule = rules[rule_id]
        selection = selected[rule_id]
        semantic = str(rule["semantic"])
        pattern = patterns[str(rule["pattern_id"])]
        label = str(selection.get("label") or (
            f"{int(rule['pattern_count'])}-{float(relation['angle']):.2f} deg"
            if rule_id.endswith("full_angle")
            else f"{float(relation['angle']):.2f} deg"
        ))
        tasks.append({
            "id": rule_id,
            "semantic": semantic,
            "start_angle": float(relation["start_angle"]),
            "end_angle": float(relation["end_angle"]),
            "angle": float(relation["angle"]),
            "radius": view_span * radius_ratios[semantic],
            "base_radius_factor": 1.0,
            "extend_to_center": True,
            "lane": len(tasks),
            "label": label,
            "center": list(result["center"]),
            "view": str(selection.get("view") or view_name),
            "pattern_id": pattern["id"],
            "pattern_role": pattern["radial_role"],
            "source_relation": dict(relation),
            "placement_group": placement_group,
            "paired_with": paired_with,
        })
        trace.append({
            "rule_id": rule_id,
            "placement_group": placement_group,
            "paired_with": paired_with,
            "mid_angle": relation_mid_angle(relation),
            "span": float(relation["angle"]),
            "clearance_at_selection": sector_clearance(relation),
            "start_angle": float(relation["start_angle"]),
            "end_angle": float(relation["end_angle"]),
        })

    full_id = "outer_annular_slots.full_angle"
    half_id = "outer_annular_slots.half_angle"
    group_specs: list[dict[str, Any]] = []
    if full_id in selected or half_id in selected:
        controlling_id = full_id if full_id in selected else half_id
        rule = rules.get(controlling_id)
        if rule is None:
            rejected.append({"feature_id": controlling_id, "reason": "UNKNOWN_RADIAL_BAND_ANGLE_RULE"})
        else:
            pattern = patterns[str(rule["pattern_id"])]
            relations = pattern.get("gap_relations") or []
            if not relations:
                rejected.append({"feature_id": controlling_id, "reason": "NO_MEASURED_RELATION"})
            else:
                group_specs.append({
                    "kind": "outer_pair",
                    "rule_ids": [
                        rule_id for rule_id in (full_id, half_id)
                        if rule_id in selected and rule_id in rules
                    ],
                    "relations": [dict(item) for item in relations],
                })

    remaining = [rule_id for rule_id in selected if rule_id not in {full_id, half_id}]
    remaining.sort(
        key=lambda rule_id: float(rules.get(rule_id, {}).get("nominal_value") or 0.0),
        reverse=True,
    )
    for rule_id in remaining:
        rule = rules.get(rule_id)
        if rule is None:
            rejected.append({"feature_id": rule_id, "reason": "UNKNOWN_RADIAL_BAND_ANGLE_RULE"})
            continue
        pattern = patterns[str(rule["pattern_id"])]
        relations = pattern.get(relation_keys[str(rule["semantic"])]) or []
        if not relations:
            rejected.append({"feature_id": rule_id, "reason": "NO_MEASURED_RELATION"})
            continue
        group_specs.append({
            "kind": "independent",
            "rule_ids": [rule_id],
            "relations": [dict(item) for item in relations],
        })

    def combination_score(relations: Sequence[Mapping[str, Any]]) -> tuple[float, ...]:
        midpoint_separations = [
            angular_distance(relation_mid_angle(first), relation_mid_angle(second))
            for index, first in enumerate(relations)
            for second in relations[index + 1:]
        ]
        edge_separations = [
            angular_distance(relation_mid_angle(first), relation_mid_angle(second))
            - float(first["angle"]) / 2.0
            - float(second["angle"]) / 2.0
            for index, first in enumerate(relations)
            for second in relations[index + 1:]
        ]
        reserved_clearances = [
            min(
                (
                    angular_distance(relation_mid_angle(relation), float(item["mid_angle"]))
                    - float(relation["angle"]) / 2.0
                    - float(item["span"]) / 2.0
                    - 12.0
                    for item in reserved_sectors
                ),
                default=180.0,
            )
            for relation in relations
        ]
        return (
            min(midpoint_separations, default=180.0),
            min(edge_separations, default=180.0),
            min(reserved_clearances, default=180.0),
            -sum(
                angular_distance(relation_mid_angle(relation), 270.0)
                for relation in relations
            ),
        )

    chosen_relations = (
        [
            dict(item)
            for item in max(
                itertools.product(*(spec["relations"] for spec in group_specs)),
                key=combination_score,
            )
        ]
        if group_specs
        else []
    )

    for spec, relation in zip(group_specs, chosen_relations):
        if spec["kind"] == "outer_pair":
            group_id = f"outer_gap_at_{relation_mid_angle(relation):.3f}"
            if full_id in spec["rule_ids"]:
                append_task(
                    full_id,
                    relation,
                    placement_group=group_id,
                    paired_with=half_id if half_id in spec["rule_ids"] else None,
                )
            if half_id in spec["rule_ids"]:
                half_angle = float(relation["angle"]) / 2.0
                half_relation = {
                    **dict(relation),
                    "end_angle": (float(relation["start_angle"]) + half_angle) % 360.0,
                    "angle": half_angle,
                    "semantic": "circumferential_slot_pattern.half_gap_angle",
                    "derived_from_full_gap": True,
                }
                append_task(
                    half_id,
                    half_relation,
                    placement_group=group_id,
                    paired_with=full_id if full_id in spec["rule_ids"] else None,
                )
        else:
            rule_id = str(spec["rule_ids"][0])
            group_id = f"independent_{rule_id}"
            append_task(rule_id, relation, placement_group=group_id)
        occupied.append({
            "mid_angle": relation_mid_angle(relation),
            "span": float(relation["angle"]),
            "kind": group_id,
        })
    return tasks, rejected
