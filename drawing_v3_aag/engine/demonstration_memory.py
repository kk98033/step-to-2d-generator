"""Learn-by-Demonstration: Revision-Invariant AAG Topological Face Signature & Matching.

Records engineer-picked features as portable AAG local topology descriptors
(surface type, concavity, relative position in part bbox, area rank, neighbor
surface histogram, shared-edge concavity histogram) scoped by
``(profile_id, customer_id, part_family)``.

When a revised or similar part arrives with completely different ``face_id``
hashes and slightly modified dimensions, this module re-locates the matching
face(s) on the new model's BRepAAG and re-measures them in 1:1 mm automatically.
"""

from __future__ import annotations

import math
from typing import Any, Sequence

from .brep_aag import BRepAAG, FaceNode
from .face_measurement import measure_faces


def compute_face_signature(aag: BRepAAG, face_id: str) -> dict[str, Any]:
    """Build a scale/revision-invariant topological signature for one B-Rep face."""
    node: FaceNode = aag.faces[face_id]
    bmin, bmax = aag.bbox_min, aag.bbox_max
    size = aag.size
    rel_pos = [
        round((node.center[i] - bmin[i]) / max(size[i], 1e-6), 4)
        for i in range(3)
    ]
    # Area rank percentile across solid faces (0 = smallest, 1 = largest)
    areas = sorted(f.area for f in aag.faces.values())
    rank_idx = sum(1 for a in areas if a <= node.area)
    area_pct = round(rank_idx / max(len(areas), 1), 4)

    nbr_types: dict[str, int] = {}
    edge_concav: dict[str, int] = {}
    for nbr, edge in aag.get_neighbors(face_id):
        nbr_types[nbr.surface_type] = nbr_types.get(nbr.surface_type, 0) + 1
        edge_concav[edge.concavity] = edge_concav.get(edge.concavity, 0) + 1

    return {
        "surface_type": node.surface_type,
        "is_concave": node.is_concave,
        "rel_radius": round((node.radius or 0.0) / max(aag.diagonal, 1e-6), 5) if node.radius is not None else None,
        "rel_pos": rel_pos,
        "area_pct": area_pct,
        "normal_abs": [round(abs(v), 3) for v in node.outward_normal] if node.outward_normal else None,
        "axis_abs": [round(abs(v), 3) for v in node.axis_dir] if node.axis_dir else None,
        "neighbor_types": nbr_types,
        "edge_concavity": edge_concav,
    }


def _hist_cosine(a: dict[str, int], b: dict[str, int]) -> float:
    keys = set(a) | set(b)
    if not keys:
        return 1.0
    dot = sum(float(a.get(k, 0)) * float(b.get(k, 0)) for k in keys)
    na = math.sqrt(sum(float(a.get(k, 0)) ** 2 for k in keys))
    nb = math.sqrt(sum(float(b.get(k, 0)) ** 2 for k in keys))
    return (dot / (na * nb)) if (na > 0 and nb > 0) else 0.0


def face_signature_similarity(sig_a: dict[str, Any], sig_b: dict[str, Any]) -> float:
    """Compare two AAG face topological signatures (0.0 .. 1.0)."""
    if sig_a.get("surface_type") != sig_b.get("surface_type"):
        return 0.0
    if sig_a.get("is_concave") != sig_b.get("is_concave"):
        return 0.0

    score = 0.25  # Exact surface type + concavity match

    # Relative position in bounding box (0.28)
    pa, pb = sig_a.get("rel_pos") or [], sig_b.get("rel_pos") or []
    if len(pa) == 3 and len(pb) == 3:
        dist = math.sqrt(sum((float(x) - float(y)) ** 2 for x, y in zip(pa, pb)))
        score += 0.28 * max(0.0, 1.0 - dist / 0.55)

    # Relative radius or orientation match (0.17)
    ra, rb = sig_a.get("rel_radius"), sig_b.get("rel_radius")
    if ra is not None and rb is not None:
        denom = max(abs(float(ra)), abs(float(rb)), 1e-4)
        score += 0.17 * max(0.0, 1.0 - abs(float(ra) - float(rb)) / (denom * 0.45))
    else:
        na, nb = sig_a.get("normal_abs"), sig_b.get("normal_abs")
        if na and nb:
            dot = sum(float(x) * float(y) for x, y in zip(na, nb))
            score += 0.17 * max(0.0, min(1.0, dot))
        else:
            score += 0.10

    # Area percentile similarity (0.10)
    score += 0.10 * max(0.0, 1.0 - abs(float(sig_a.get("area_pct", 0.5)) - float(sig_b.get("area_pct", 0.5))) / 0.4)

    # AAG neighborhood topology match (0.20)
    nbr_sim = _hist_cosine(sig_a.get("neighbor_types") or {}, sig_b.get("neighbor_types") or {})
    conc_sim = _hist_cosine(sig_a.get("edge_concavity") or {}, sig_b.get("edge_concavity") or {})
    score += 0.20 * (0.5 * nbr_sim + 0.5 * conc_sim)

    return round(min(1.0, score), 4)


def match_demonstration_rules(
    aag: BRepAAG,
    rules: Sequence[dict[str, Any]],
    *,
    min_similarity: float = 0.76,
) -> list[dict[str, Any]]:
    """Transfer saved engineer/customer demonstration rules onto a new model's BRepAAG."""
    if not rules:
        return []
    # Precompute target signatures once
    target_sigs = {fid: compute_face_signature(aag, fid) for fid in aag.face_order}
    transferred: list[dict[str, Any]] = []

    for rule in rules:
        face_sigs = rule.get("face_signatures") or []
        if not face_sigs or len(face_sigs) > 2:
            continue

        matched_fids: list[str] = []
        scores: list[float] = []
        for fsig in face_sigs:
            best_fid = None
            best_score = 0.0
            for fid, tsig in target_sigs.items():
                if fid in matched_fids:
                    continue
                sim = face_signature_similarity(fsig, tsig)
                if sim > best_score:
                    best_score = sim
                    best_fid = fid
            if best_fid is None or best_score < min_similarity:
                matched_fids = []
                break
            matched_fids.append(best_fid)
            scores.append(best_score)

        if len(matched_fids) != len(face_sigs):
            continue

        try:
            measured = measure_faces(aag, matched_fids)
        except Exception:
            continue
        if not measured:
            continue

        # Pick the measurement matching the demonstrated role / dim_type
        target_role = str(rule.get("measurement_role") or "").upper()
        target_dtype = str(rule.get("dim_type") or "").upper()
        chosen = next(
            (m for m in measured if str(m.get("measurement_role")).upper() == target_role),
            None,
        ) or next(
            (m for m in measured if str(m.get("dim_type")).upper() == target_dtype),
            None,
        )
        if chosen is None:
            continue

        avg_sim = round(sum(scores) / len(scores), 4)
        chosen = dict(chosen)
        chosen["intent_id"] = f"demo_{rule['rule_id']}_{chosen['intent_id']}"
        chosen["source_layer"] = "DEMONSTRATED_RULE"
        chosen["demonstration_rule_id"] = rule["rule_id"]
        chosen["demonstration_similarity"] = avg_sim
        chosen["demonstration_source_part"] = rule.get("source_part_name") or ""
        chosen["demonstration_customer_id"] = rule.get("customer_id")
        chosen["inherited_view"] = rule.get("preferred_view")
        chosen["inherited_side"] = rule.get("preferred_side")
        chosen["inherited_fit_function"] = rule.get("fit_function") or "AUTO"
        chosen["inherited_tolerance_config"] = rule.get("tolerance_config")
        chosen["name"] = f"[示範規則] {chosen['name']}"
        transferred.append(chosen)

    return transferred
