"""V3 BRepAAG 3D Feature Linker for Paired Historical STEP+DXF Drawings.

Replaces legacy canonical_feature_graph matching with V3 BRepAAG Layer 2A+2B
features and fixes the legacy 'multi-instance same-role = ambiguous failure'
bug (e.g., 4 identical Ø3.2 mounting holes sharing the same tolerance IS
unambiguous role verification!).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from OCC.Core.IFSelect import IFSelect_RetDone
from OCC.Core.STEPControl import STEPControl_Reader

from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.engine.brep_aag import (
    BRepAAG,
)
from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.engine.primitive_extractors import (
    extract_all_primitives,
)
from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.engine.semantic_extractors import (
    extract_semantics,
)
from experimental_lab.tolerance_extraction_audit.DRAWING_V3_AAG.historical_v3.dxf_parser_v3 import (
    ParsedDimensionV3,
)


def _load_step_shape(step_path: str):
    reader = STEPControl_Reader()
    status = reader.ReadFile(str(step_path))
    if status != IFSelect_RetDone:
        raise RuntimeError(f"Failed to read STEP: {step_path}")
    reader.TransferRoots()
    return reader.OneShape()


@dataclass
class AagFeatureCandidate:
    feature_id: str
    category: str       # DIAMETER, LINEAR, RADIUS, CHAMFER, ANGULAR
    role: str           # V3 canonical role
    nominal: float
    face_ids: List[str]
    source: str         # primitive or semantic


_ROLE_COMPAT_GROUPS: List[Set[str]] = [
    {"shaft_journal", "shaft_od", "outer_diameter", "boss_od"},
    {"bearing_bore", "bore_id", "mounting_hole", "pin_hole"},
    {"hole_pcd", "outer_diameter", "bore_id"},
    {"overall_length", "overall_height", "overall_width", "step_length", "planar_span"},
    {"wall_thickness", "plate_thickness", "step_height", "planar_span"},
    {"step_length", "locating_shoulder", "step_height", "boss_height", "hole_depth", "planar_span"},
    {"retaining_ring_groove", "step_length", "planar_span"},
    {"hole_pitch", "planar_span"},
    {"pilot_chamfer", "transition_fillet"},
]


def _safe_float(val: Any) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return float(val)
        except ValueError:
            return 0.0
    return 0.0


def _roles_compatible(role_a: str, role_b: str) -> bool:
    if role_a == role_b:
        return True
    for grp in _ROLE_COMPAT_GROUPS:
        if role_a in grp and role_b in grp:
            return True
    return False


class Aag3DLinkerV3:
    """Caches V3 BRepAAG feature catalogs per STEP file and links 2D dims."""

    def __init__(self) -> None:
        self._catalog_cache: Dict[str, Tuple[str, List[AagFeatureCandidate]]] = {}

    @staticmethod
    def _fast_brep_catalog(shape) -> List[AagFeatureCandidate]:
        """Fast O(faces) B-Rep catalog for large >700-face STEP models (overall bounds + cylinders)."""
        from OCC.Core.Bnd import Bnd_Box
        from OCC.Core.BRepAdaptor import BRepAdaptor_Surface
        from OCC.Core.BRepBndLib import brepbndlib
        from OCC.Core.GeomAbs import GeomAbs_Cylinder
        from OCC.Core.TopAbs import TopAbs_FACE, TopAbs_REVERSED
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopoDS import topods

        cands: List[AagFeatureCandidate] = []
        box = Bnd_Box()
        brepbndlib.Add(shape, box)
        if not box.IsVoid():
            x0, y0, z0, x1, y1, z1 = box.Get()
            sizes = sorted([abs(x1 - x0), abs(y1 - y0), abs(z1 - z0)])
            for i, s in enumerate(sizes):
                if s > 0.1:
                    cands.append(
                        AagFeatureCandidate(
                            feature_id=f"fast_overall_{i}",
                            category="LINEAR",
                            role="overall_height" if i == 0 else "overall_length",
                            nominal=round(s, 4),
                            face_ids=[],
                            source="fast_brep_bbox",
                        )
                    )

        max_bbox = max(sizes) if (not box.IsVoid() and sizes) else 50.0
        seen_diams: set[Tuple[str, float]] = set()
        exp = TopExp_Explorer(shape, TopAbs_FACE)
        idx = 0
        while exp.More():
            face = topods.Face(exp.Current())
            surf = BRepAdaptor_Surface(face, True)
            if surf.GetType() == GeomAbs_Cylinder:
                cyl = surf.Cylinder()
                r = float(cyl.Radius())
                diam = round(2.0 * r, 3)
                if 0.3 <= diam <= 500.0:
                    is_concave = face.Orientation() == TopAbs_REVERSED
                    if is_concave:
                        role = "bore_id" if (diam >= 12.0 or diam >= 0.25 * max_bbox) else "mounting_hole"
                    else:
                        role = "outer_diameter" if diam >= 0.50 * max_bbox else "boss_od"
                    key = (role, round(diam, 2))
                    if key not in seen_diams:
                        seen_diams.add(key)
                        cands.append(
                            AagFeatureCandidate(
                                feature_id=f"fast_cyl_{idx}",
                                category="DIAMETER",
                                role=role,
                                nominal=diam,
                                face_ids=[],
                                source="fast_brep_cyl",
                            )
                        )
                        idx += 1
            exp.Next()
        return cands

    def load_step_catalog(self, step_path: str) -> Tuple[str, List[AagFeatureCandidate]]:
        key = os.path.normcase(os.path.abspath(step_path))
        if key in self._catalog_cache:
            return self._catalog_cache[key]

        shape = _load_step_shape(step_path)
        # Check face count: full BRepAAG for parts <= 700 faces; fast direct B-Rep cylinder/bbox scan for larger assemblies
        from OCC.Core.TopAbs import TopAbs_FACE
        from OCC.Core.TopExp import TopExp_Explorer
        fexp = TopExp_Explorer(shape, TopAbs_FACE)
        fcnt = 0
        while fexp.More():
            fcnt += 1
            fexp.Next()

        if fcnt > 700:
            fast_cands = self._fast_brep_catalog(shape)
            self._catalog_cache[key] = ("GENERAL", fast_cands)
            return "GENERAL", fast_cands

        aag = BRepAAG(shape)
        prims = extract_all_primitives(aag)
        sems = extract_semantics(aag, prims)
        cls_info = sems.get("classification") or {}
        part_class = str(cls_info.get("part_family") or cls_info.get("family") or "GENERAL").upper()
        primary_axis = cls_info.get("primary_axis")

        cands: List[AagFeatureCandidate] = []

        # 1. Overall Bounds (dx, dy, dz)
        overall = prims.get("overall") or {}
        sizes = overall.get("size") or []
        if len(sizes) == 3:
            sorted_s = sorted(float(v) for v in sizes)
            for idx, val in enumerate(sorted_s):
                if val > 0.1:
                    r = "overall_height" if idx == 0 else "overall_length"
                    cands.append(
                        AagFeatureCandidate(
                            feature_id=f"overall_dim_{idx}",
                            category="LINEAR",
                            role=r,
                            nominal=round(val, 4),
                            face_ids=[],
                            source="overall_bounds",
                        )
                    )

        # 2. Logical Cylinders (shaft_od, boss_od, bearing_bore, mounting_hole)
        cyls = prims.get("cylinders") or []
        max_od = max((float(c.diameter) for c in cyls if not c.is_concave), default=0.0)

        for ci, c in enumerate(cyls):
            diam = float(c.diameter)
            length = float(c.axial_length)
            if diam <= 0.1:
                continue
            is_hole = bool(c.is_concave)
            fids = [str(f) for f in (c.face_ids or [])]

            # Determine coaxiality to model center/primary axis
            is_coax = False
            if primary_axis is not None:
                dot = abs(sum(float(a) * float(b) for a, b in zip(c.axis_dir, primary_axis)))
                if dot >= 0.99:
                    # Check distance of cylinder center from model center perpendicular to axis
                    diff = [c.center[k] - aag.center[k] for k in range(3)]
                    proj = sum(diff[k] * primary_axis[k] for k in range(3))
                    perp_sq = sum((diff[k] - proj * primary_axis[k]) ** 2 for k in range(3))
                    if perp_sq <= max(1.0, (0.08 * aag.diagonal) ** 2):
                        is_coax = True

            if is_hole:
                role = "bearing_bore" if is_coax else "mounting_hole"
            else:
                if part_class == "SHAFT":
                    role = "shaft_journal" if diam < max_od * 0.92 else "shaft_od"
                else:
                    role = "outer_diameter" if diam >= max_od * 0.90 else "boss_od"

            cands.append(
                AagFeatureCandidate(
                    feature_id=str(c.cylinder_id or f"cyl_{ci}"),
                    category="DIAMETER",
                    role=role,
                    nominal=round(diam, 4),
                    face_ids=fids,
                    source="aag_cylinder",
                )
            )
            if length >= 0.25:
                l_role = "hole_depth" if is_hole else "step_length"
                cands.append(
                    AagFeatureCandidate(
                        feature_id=f"{c.cylinder_id}_len",
                        category="LINEAR",
                        role=l_role,
                        nominal=round(length, 4),
                        face_ids=fids,
                        source="aag_cylinder_len",
                    )
                )

        # 3. Parallel Plane Pairs (wall_thickness / step_height / planar_span)
        for pi, pp in enumerate(prims.get("planar_pairs") or []):
            dist = _safe_float(pp.get("distance"))
            if dist <= 0.1:
                continue
            is_wall = bool(pp.get("is_thin_wall")) or dist <= 3.5
            role = "wall_thickness" if is_wall else "step_height"
            cands.append(
                AagFeatureCandidate(
                    feature_id=str(pp.get("pair_id") or f"plane_pair_{pi}"),
                    category="LINEAR",
                    role=role,
                    nominal=round(dist, 4),
                    face_ids=[str(f) for f in (pp.get("face_ids") or [])],
                    source="aag_plane_pair",
                )
            )

        # 4. Hole Patterns (PCD & Pitch)
        for hpi, hp in enumerate(prims.get("hole_patterns") or []):
            pcd = _safe_float(hp.get("pcd") or hp.get("pcd_diameter"))
            if pcd > 0.5:
                cands.append(
                    AagFeatureCandidate(
                        feature_id=str(hp.get("pattern_id") or f"pcd_{hpi}"),
                        category="DIAMETER",
                        role="hole_pcd",
                        nominal=round(pcd, 4),
                        face_ids=[],
                        source="aag_hole_pattern",
                    )
                )
            for key_p in ("pitch", "pitch_x", "pitch_y"):
                pv = _safe_float(hp.get(key_p))
                if pv > 0.5:
                    cands.append(
                        AagFeatureCandidate(
                            feature_id=f"hp_{hpi}_{key_p}",
                            category="LINEAR",
                            role="hole_pitch",
                            nominal=round(pv, 4),
                            face_ids=[],
                            source="aag_hole_pattern",
                        )
                    )

        # 5. Chamfers & Fillets
        for chi, ch in enumerate(prims.get("chamfers") or []):
            sz = (
                _safe_float(ch.get("leg_length"))
                or _safe_float(ch.get("chamfer_size"))
                or _safe_float(ch.get("width"))
                or _safe_float(ch.get("axial_length"))
                or _safe_float(ch.get("size"))
            )
            if sz > 0.05:
                cands.append(
                    AagFeatureCandidate(
                        feature_id=str(ch.get("chamfer_id") or f"cham_{chi}"),
                        category="CHAMFER",
                        role="pilot_chamfer",
                        nominal=round(sz, 4),
                        face_ids=[str(f) for f in (ch.get("face_ids") or [])],
                        source="aag_chamfer",
                    )
                )
        for fi, fl in enumerate(prims.get("fillets") or []):
            rad = _safe_float(fl.get("radius"))
            if rad > 0.05:
                cands.append(
                    AagFeatureCandidate(
                        feature_id=str(fl.get("fillet_id") or f"fillet_{fi}"),
                        category="RADIUS",
                        role="transition_fillet",
                        nominal=round(rad, 4),
                        face_ids=[str(f) for f in (fl.get("face_ids") or [])],
                        source="aag_fillet",
                    )
                )

        # 6. Semantic Shaft Chains & Annular Composites
        for si, sh in enumerate(sems.get("shaft_chains") or []):
            tot_l = _safe_float(sh.get("total_length"))
            if tot_l > 0.5:
                cands.append(
                    AagFeatureCandidate(
                        feature_id=f"shaft_total_{si}",
                        category="LINEAR",
                        role="overall_length",
                        nominal=round(tot_l, 4),
                        face_ids=[],
                        source="aag_semantic_shaft",
                    )
                )
            for seg_i, seg in enumerate(sh.get("segments") or []):
                sl = _safe_float(seg.get("length")) or _safe_float(seg.get("axial_length"))
                if sl >= 0.25:
                    r = "retaining_ring_groove" if (0.3 <= sl <= 2.2 and seg.get("is_groove")) else "step_length"
                    cands.append(
                        AagFeatureCandidate(
                            feature_id=f"shaft_{si}_seg_{seg_i}",
                            category="LINEAR",
                            role=r,
                            nominal=round(sl, 4),
                            face_ids=[str(f) for f in (seg.get("face_ids") or [])],
                            source="aag_semantic_shaft",
                        )
                    )

        for ai, ann in enumerate(sems.get("annular_composites") or []):
            oh = _safe_float(ann.get("overall_height"))
            if oh > 0.2:
                cands.append(
                    AagFeatureCandidate(
                        feature_id=f"annular_oh_{ai}",
                        category="LINEAR",
                        role="overall_height",
                        nominal=round(oh, 4),
                        face_ids=[],
                        source="aag_semantic_annular",
                    )
                )
            wt = _safe_float(ann.get("wall_thickness"))
            if wt > 0.1:
                cands.append(
                    AagFeatureCandidate(
                        feature_id=f"annular_wt_{ai}",
                        category="LINEAR",
                        role="wall_thickness",
                        nominal=round(wt, 4),
                        face_ids=[],
                        source="aag_semantic_annular",
                    )
                )

        self._catalog_cache[key] = (part_class, cands)
        return part_class, cands

    def link_dimension(
        self,
        step_path: str,
        dim: ParsedDimensionV3,
        inferred_2d_role: str,
        inferred_2d_conf: float,
    ) -> Optional[Dict[str, Any]]:
        """Match a 2D dimension against V3 BRepAAG 3D features."""
        if not step_path or not os.path.exists(step_path):
            return None
        try:
            part_class, cands = self.load_step_catalog(step_path)
        except Exception:
            self._catalog_cache[os.path.normcase(os.path.abspath(step_path))] = ("GENERAL", [])
            return None

        nom = dim.nominal_value
        cat = dim.dimension_category
        tol_match = max(0.06, min(0.25, nom * 0.008))

        matches: List[Tuple[float, AagFeatureCandidate]] = []
        for c in cands:
            if c.category != cat:
                continue
            err = abs(c.nominal - nom)
            if err <= tol_match:
                matches.append((err, c))

        if not matches:
            return None

        matches.sort(key=lambda item: item[0])
        unique_roles: Dict[str, List[Tuple[float, AagFeatureCandidate]]] = {}
        for err, c in matches:
            unique_roles.setdefault(c.role, []).append((err, c))

        # Case A: All 3D matches share ONE canonical role -> UNAMBIGUOUS!
        if len(unique_roles) == 1:
            only_role = next(iter(unique_roles.keys()))
            best_err, best_cand = unique_roles[only_role][0]
            count = len(unique_roles[only_role])
            final_role = (
                inferred_2d_role
                if (inferred_2d_conf >= 0.85 and _roles_compatible(inferred_2d_role, only_role))
                else only_role
            )
            return {
                "verified": True,
                "feature_role": final_role,
                "aag_role": only_role,
                "aag_feature_id": best_cand.feature_id,
                "aag_nominal": best_cand.nominal,
                "nominal_error": round(best_err, 4),
                "matched_instance_count": count,
                "aag_part_family": part_class,
                "confidence": 0.96 if best_err <= 0.02 else 0.93,
                "reason": f"V3 BRepAAG 3D 唯一角色核實 ({only_role}, {count} 處實例, Δ={best_err:.3f}mm)",
            }

        # Case B: Multiple 3D roles share the same nominal -> use 2D geometric role as tie-breaker
        if inferred_2d_role in unique_roles:
            best_err, best_cand = unique_roles[inferred_2d_role][0]
            count = len(unique_roles[inferred_2d_role])
            return {
                "verified": True,
                "feature_role": inferred_2d_role,
                "aag_role": inferred_2d_role,
                "aag_feature_id": best_cand.feature_id,
                "aag_nominal": best_cand.nominal,
                "nominal_error": round(best_err, 4),
                "matched_instance_count": count,
                "aag_part_family": part_class,
                "confidence": 0.92,
                "reason": f"V3 BRepAAG 3D + 2D 幾何一致消歧 ({inferred_2d_role}, Δ={best_err:.3f}mm)",
            }

        compat_roles = [r for r in unique_roles.keys() if _roles_compatible(inferred_2d_role, r)]
        if len(compat_roles) == 1:
            r = compat_roles[0]
            best_err, best_cand = unique_roles[r][0]
            return {
                "verified": True,
                "feature_role": inferred_2d_role if inferred_2d_conf >= 0.82 else r,
                "aag_role": r,
                "aag_feature_id": best_cand.feature_id,
                "aag_nominal": best_cand.nominal,
                "nominal_error": round(best_err, 4),
                "matched_instance_count": len(unique_roles[r]),
                "aag_part_family": part_class,
                "confidence": 0.90,
                "reason": f"V3 BRepAAG 3D 相容角色消歧 ({r} <-> 2D {inferred_2d_role}, Δ={best_err:.3f}mm)",
            }

        return None
