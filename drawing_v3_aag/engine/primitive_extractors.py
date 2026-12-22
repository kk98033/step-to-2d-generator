"""Phase 2A: Generic AAG geometric primitive extractors (fallback for ANY CAD part).

Works on arbitrary mechanical parts (shafts, housings, stamped dishes, brackets,
plates, blocks) without any part-name assumptions or hardcoded coordinates.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

from .brep_aag import BRepAAG, FaceNode, Vec3, _canonical_axis, _dot, _norm, _sub, _unit


def _point_line_distance(point: Vec3, line_origin: Vec3, line_dir: Vec3) -> float:
    rel = _sub(point, line_origin)
    proj = _dot(rel, line_dir)
    perp = (rel[0] - proj * line_dir[0], rel[1] - proj * line_dir[1], rel[2] - proj * line_dir[2])
    return _norm(perp)


def _axes_parallel(a: Vec3, b: Vec3, cos_tol: float = 0.996) -> bool:
    return abs(_dot(_unit(a), _unit(b))) >= cos_tol


def _axes_coaxial(
    orig_a: Vec3,
    dir_a: Vec3,
    orig_b: Vec3,
    dir_b: Vec3,
    dist_tol: float = 0.05,
) -> bool:
    if not _axes_parallel(dir_a, dir_b):
        return False
    return _point_line_distance(orig_b, orig_a, _canonical_axis(dir_a)) <= dist_tol


@dataclass
class LogicalCylinder:
    """Merged coaxial cylindrical feature (combines split 180-deg STEP half-cylinders)."""

    cylinder_id: str
    solid_index: int
    is_concave: bool
    radius: float
    diameter: float
    axis_origin: Vec3
    axis_dir: Vec3
    axial_min: float
    axial_max: float
    axial_length: float
    total_angular_span_deg: float
    face_ids: list[str]
    is_through: bool = False
    has_concave_shoulder: bool = False
    center: Vec3 = (0.0, 0.0, 0.0)

    def endpoint_3d(self, t: float) -> Vec3:
        return (
            self.axis_origin[0] + t * self.axis_dir[0],
            self.axis_origin[1] + t * self.axis_dir[1],
            self.axis_origin[2] + t * self.axis_dir[2],
        )


def merge_logical_cylinders(aag: BRepAAG) -> list[LogicalCylinder]:
    """Merge split coaxial cylinder faces on the same solid into logical holes/shafts."""
    raw = [
        f for f in aag.faces_by_type("CYLINDER")
        if f.radius is not None and f.axis_origin is not None and f.axis_dir is not None
        and f.axial_min is not None and f.axial_max is not None
        and f.is_concave is not None
    ]
    # Skip tiny sliver/fillet cylinders with very small angular span (< 100 deg) and tiny radius
    groups: list[list[FaceNode]] = []
    for face in raw:
        placed = False
        for grp in groups:
            ref = grp[0]
            if ref.solid_index != face.solid_index or ref.is_concave != face.is_concave:
                continue
            if abs((ref.radius or 0.0) - (face.radius or 0.0)) > max(0.02, (ref.radius or 0.0) * 0.004):
                continue
            if not _axes_coaxial(ref.axis_origin, ref.axis_dir, face.axis_origin, face.axis_dir, dist_tol=max(0.04, (ref.radius or 0.0) * 0.01)):
                continue
            # Check axial overlap or touching along shared axis
            ax = ref.axis_dir
            org = ref.axis_origin
            t0 = _dot(_sub(face.axis_origin, org), ax) + (face.axial_min or 0.0)
            t1 = _dot(_sub(face.axis_origin, org), ax) + (face.axial_max or 0.0)
            if t0 > t1:
                t0, t1 = t1, t0
            g_min = min(
                _dot(_sub(g.axis_origin, org), ax) + min(g.axial_min or 0.0, g.axial_max or 0.0)
                for g in grp
            )
            g_max = max(
                _dot(_sub(g.axis_origin, org), ax) + max(g.axial_min or 0.0, g.axial_max or 0.0)
                for g in grp
            )
            # Only merge if axially overlapping or touching (not two separate grooves at different Z!)
            overlap = min(t1, g_max) - max(t0, g_min)
            if overlap >= -0.05:
                grp.append(face)
                placed = True
                break
        if not placed:
            groups.append([face])

    logical: list[LogicalCylinder] = []
    for idx, grp in enumerate(groups, start=1):
        ref = grp[0]
        ax = _canonical_axis(ref.axis_dir)
        org = ref.axis_origin
        spans = []
        total_ang = 0.0
        for g in grp:
            # Re-project face vertices / extents onto canonical (org, ax)
            p_lo = (
                g.axis_origin[0] + (g.axial_min or 0.0) * g.axis_dir[0],
                g.axis_origin[1] + (g.axial_min or 0.0) * g.axis_dir[1],
                g.axis_origin[2] + (g.axial_min or 0.0) * g.axis_dir[2],
            )
            p_hi = (
                g.axis_origin[0] + (g.axial_max or 0.0) * g.axis_dir[0],
                g.axis_origin[1] + (g.axial_max or 0.0) * g.axis_dir[1],
                g.axis_origin[2] + (g.axial_max or 0.0) * g.axis_dir[2],
            )
            t_lo = _dot(_sub(p_lo, org), ax)
            t_hi = _dot(_sub(p_hi, org), ax)
            spans.append((min(t_lo, t_hi), max(t_lo, t_hi)))
            total_ang += float(g.angular_span_deg or 0.0)
        ax_min = min(s[0] for s in spans)
        ax_max = max(s[1] for s in spans)
        ax_len = max(0.0, ax_max - ax_min)
        if ax_len < 1e-4:
            continue
        # Exclude partial smooth fillet cylinders (< 140 deg total span with smooth neighbors)
        if total_ang < 140.0:
            smooth_cnt = sum(
                1 for g in grp for _, e in aag.get_neighbors(g.face_id, concavity="SMOOTH")
            )
            if smooth_cnt >= 1:
                continue

        fids = [g.face_id for g in grp]
        # Classify through vs blind & concave shoulder via AAG neighbors
        end_plane_normals: list[Vec3] = []
        has_concave = False
        for fid in fids:
            for nbr, edge in aag.get_neighbors(fid):
                if edge.concavity == "CONCAVE":
                    has_concave = True
                if nbr.surface_type == "PLANE" and nbr.outward_normal and _axes_parallel(nbr.outward_normal, ax, cos_tol=0.95):
                    end_plane_normals.append(nbr.outward_normal)
        has_pos_end = any(_dot(n, ax) > 0.9 for n in end_plane_normals)
        has_neg_end = any(_dot(n, ax) < -0.9 for n in end_plane_normals)
        is_through = bool(ref.is_concave and has_pos_end and has_neg_end)

        mid_t = 0.5 * (ax_min + ax_max)
        center = (org[0] + mid_t * ax[0], org[1] + mid_t * ax[1], org[2] + mid_t * ax[2])
        radius = sum(float(g.radius or 0.0) for g in grp) / len(grp)
        tag = "HOLE" if ref.is_concave else "BOSS"
        logical.append(LogicalCylinder(
            cylinder_id=f"S{ref.solid_index:02d}_{tag}_{idx:03d}",
            solid_index=ref.solid_index,
            is_concave=bool(ref.is_concave),
            radius=radius,
            diameter=radius * 2.0,
            axis_origin=org,
            axis_dir=ax,
            axial_min=ax_min,
            axial_max=ax_max,
            axial_length=ax_len,
            total_angular_span_deg=min(360.0, total_ang),
            face_ids=fids,
            is_through=is_through,
            has_concave_shoulder=has_concave,
            center=center,
        ))
    return logical


def extract_chamfers_and_fillets(aag: BRepAAG) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract 45-deg chamfers (C callouts), non-45-deg conical tapers (TRUE_LINEAR axial spans),
    and fillets/rounds (TORUS or smooth partial CYLINDER).
    """
    chamfers: list[dict[str, Any]] = []
    tapers: list[dict[str, Any]] = []
    fillets: list[dict[str, Any]] = []
    max_local_size = max(5.0, aag.diagonal * 0.25)

    for idx, face in enumerate(aag.faces_by_type("CONE"), start=1):
        ax_len = float(face.axial_length or 0.0)
        if ax_len <= 0.05 or ax_len > max_local_size:
            continue
        angle = float(face.semi_angle_deg or 0.0)
        if angle < 5.0 or angle > 85.0:
            continue
        # ISO/CNS engineering rule: "C" chamfer notation applies ONLY to ~45° bevels.
        # Non-45° conical tapers (e.g. 21° / 37° pilot noses) must be dimensioned as linear axial length!
        is_45_chamfer = abs(angle - 45.0) <= 6.5
        if (not is_45_chamfer) and ax_len >= 0.35 and face.axis_origin and face.axis_dir and face.axial_min is not None and face.axial_max is not None:
            org = face.axis_origin
            ax = face.axis_dir
            t0, t1 = float(face.axial_min), float(face.axial_max)
            p_start = (org[0] + t0 * ax[0], org[1] + t0 * ax[1], org[2] + t0 * ax[2])
            p_end = (org[0] + t1 * ax[0], org[1] + t1 * ax[1], org[2] + t1 * ax[2])
            tapers.append({
                "id": f"taper_{len(tapers) + 1:03d}",
                "face_ids": [face.face_id],
                "solid_index": face.solid_index,
                "axial_length": ax_len,
                "angle_deg": angle,
                "min_diameter": (face.min_radius or 0.0) * 2.0,
                "max_diameter": (face.max_radius or 0.0) * 2.0,
                "axis_origin": org,
                "axis_dir": ax,
                "p_start": p_start,
                "p_end": p_end,
                "center": face.center,
                "size": face.size,
                "is_concave": face.is_concave,
            })
            continue

        chamfers.append({
            "id": f"chamfer_{idx:03d}",
            "face_ids": [face.face_id],
            "solid_index": face.solid_index,
            "width": ax_len,
            "angle_deg": angle,
            "min_diameter": (face.min_radius or 0.0) * 2.0,
            "max_diameter": (face.max_radius or 0.0) * 2.0,
            "axis_origin": face.axis_origin,
            "axis_dir": face.axis_dir,
            "center": face.center,
            "size": face.size,
            "is_concave": face.is_concave,
        })

    # Fillets from TORUS faces
    f_idx = 0
    for face in aag.faces_by_type("TORUS"):
        r_minor = float(face.minor_radius or 0.0)
        if r_minor <= 0.03 or r_minor > max_local_size:
            continue
        smooth_cnt = len(aag.get_neighbors(face.face_id, concavity="SMOOTH"))
        f_idx += 1
        fillets.append({
            "id": f"fillet_tor_{f_idx:03d}",
            "face_ids": [face.face_id],
            "solid_index": face.solid_index,
            "radius": r_minor,
            "major_radius": float(face.radius or 0.0),
            "smooth_edges": smooth_cnt,
            "center": face.center,
            "size": face.size,
            "axis_dir": face.axis_dir,
            "is_concave": face.is_concave,
        })

    # Linear fillets from smooth partial CYLINDER faces (< 140 deg)
    for face in aag.faces_by_type("CYLINDER"):
        ang = float(face.angular_span_deg or 360.0)
        r = float(face.radius or 0.0)
        if ang >= 140.0 or r <= 0.03 or r > max_local_size:
            continue
        smooth_cnt = len(aag.get_neighbors(face.face_id, concavity="SMOOTH"))
        if smooth_cnt == 0:
            continue
        f_idx += 1
        fillets.append({
            "id": f"fillet_cyl_{f_idx:03d}",
            "face_ids": [face.face_id],
            "solid_index": face.solid_index,
            "radius": r,
            "smooth_edges": smooth_cnt,
            "center": face.center,
            "size": face.size,
            "axis_dir": face.axis_dir,
            "is_concave": face.is_concave,
        })

    chamfers.sort(key=lambda item: (-item["width"], item["id"]))
    tapers.sort(key=lambda item: (-item["axial_length"], item["id"]))
    fillets.sort(key=lambda item: (-item["radius"], item["id"]))
    return chamfers, tapers, fillets


def _face_bbox_3d_list(face: Any) -> list[float]:
    return [
        float(face.bbox_min[0]),
        float(face.bbox_min[1]),
        float(face.bbox_min[2]),
        float(face.bbox_max[0]),
        float(face.bbox_max[1]),
        float(face.bbox_max[2]),
    ]


def _union_bboxes_3d(bboxes: Sequence[Sequence[float]]) -> list[float] | None:
    valid = [b for b in bboxes if b is not None and len(b) == 6]
    if not valid:
        return None
    return [
        min(float(b[0]) for b in valid),
        min(float(b[1]) for b in valid),
        min(float(b[2]) for b in valid),
        max(float(b[3]) for b in valid),
        max(float(b[4]) for b in valid),
        max(float(b[5]) for b in valid),
    ]


def _lateral_span_ratio_3d(
    face_bbox_3d: Sequence[float],
    part_bmin: Vec3,
    part_bmax: Vec3,
    axis_dir: Vec3,
) -> float:
    """Compute lateral span ratio of a 3D face bbox perpendicular to ``axis_dir`` vs overall part."""
    ax = _unit(axis_dir)
    seed = (1.0, 0.0, 0.0) if abs(ax[0]) < 0.8 else (0.0, 1.0, 0.0)
    u_lat = _unit((
        seed[1] * ax[2] - seed[2] * ax[1],
        seed[2] * ax[0] - seed[0] * ax[2],
        seed[0] * ax[1] - seed[1] * ax[0],
    ))
    v_lat = _unit((
        ax[1] * u_lat[2] - ax[2] * u_lat[1],
        ax[2] * u_lat[0] - ax[0] * u_lat[2],
        ax[0] * u_lat[1] - ax[1] * u_lat[0],
    ))

    def _span_along(b: Sequence[float], vec: Vec3) -> float:
        vals = [
            x * vec[0] + y * vec[1] + z * vec[2]
            for x in (float(b[0]), float(b[3]))
            for y in (float(b[1]), float(b[4]))
            for z in (float(b[2]), float(b[5]))
        ]
        return max(vals) - min(vals)

    part_b = [
        float(part_bmin[0]), float(part_bmin[1]), float(part_bmin[2]),
        float(part_bmax[0]), float(part_bmax[1]), float(part_bmax[2]),
    ]
    pu = max(_span_along(part_b, u_lat), 1e-6)
    pv = max(_span_along(part_b, v_lat), 1e-6)
    fu = _span_along(face_bbox_3d, u_lat)
    fv = _span_along(face_bbox_3d, v_lat)
    return min(1.0, max(fu / pu, fv / pv))


def _is_internal_feature_pair(
    p1_bbox: Sequence[float] | None,
    p2_bbox: Sequence[float] | None,
    part_bmin: Vec3,
    part_bmax: Vec3,
    axis_dir: Vec3,
    threshold: float = 0.78,
) -> bool:
    ratios: list[float] = []
    if p1_bbox is not None and len(p1_bbox) == 6:
        ratios.append(_lateral_span_ratio_3d(p1_bbox, part_bmin, part_bmax, axis_dir))
    if p2_bbox is not None and len(p2_bbox) == 6:
        ratios.append(_lateral_span_ratio_3d(p2_bbox, part_bmin, part_bmax, axis_dir))
    if not ratios:
        return False
    return min(ratios) < threshold


def extract_parallel_plane_pairs(aag: BRepAAG, max_pairs: int = 48) -> list[dict[str, Any]]:
    """Find opposing parallel planar faces representing plate/wall thickness or overall spans."""
    planes = [
        f for f in aag.faces_by_type("PLANE")
        if f.outward_normal is not None and f.plane_d is not None and f.area > 0.25
    ]
    planes.sort(key=lambda f: -f.area)
    planes = planes[:200]  # Bound pairwise work while retaining thin outer flange walls

    pairs: list[dict[str, Any]] = []
    seen_dist_keys: set[tuple[int, int, int, int]] = set()
    for i in range(len(planes)):
        fa = planes[i]
        na = fa.outward_normal
        assert na is not None
        for j in range(i + 1, len(planes)):
            fb = planes[j]
            if fa.solid_index != fb.solid_index:
                continue
            nb = fb.outward_normal
            assert nb is not None
            # Opposing outward normals => material thickness or span between opposite sides
            if _dot(na, nb) > -0.996:
                continue
            # Signed distance along na from fb to fa
            dist = _dot(_sub(fa.center, fb.center), na)
            if dist <= 0.15:
                continue
            # Check lateral bbox overlap perpendicular to na
            overlap_ok = True
            for axis_i in range(3):
                if abs(na[axis_i]) > 0.9:
                    continue
                lo = max(fa.bbox_min[axis_i], fb.bbox_min[axis_i])
                hi = min(fa.bbox_max[axis_i], fb.bbox_max[axis_i])
                span_min = min(fa.size[axis_i], fb.size[axis_i])
                if span_min > 0.2 and (hi - lo) < span_min * 0.25:
                    overlap_ok = False
                    break
            if not overlap_ok:
                continue
            ax = _canonical_axis(na)
            key = (fa.solid_index, round(abs(ax[0]) * 10), round(abs(ax[1]) * 10), round(dist * 20))
            if key in seen_dist_keys:
                continue
            seen_dist_keys.add(key)
            # Compute clean 3D measurement anchors on both planes at lateral overlap midpoint
            mid_lat = [0.5 * (max(fa.bbox_min[k], fb.bbox_min[k]) + min(fa.bbox_max[k], fb.bbox_max[k])) for k in range(3)]
            # Project mid_lat onto plane fa and plane fb
            da = (fa.plane_d or 0.0) - _dot(mid_lat, na)
            p1 = (mid_lat[0] + da * na[0], mid_lat[1] + da * na[1], mid_lat[2] + da * na[2])
            p2 = (p1[0] - dist * na[0], p1[1] - dist * na[1], p1[2] - dist * na[2])
            min_area = min(fa.area, fb.area)
            is_thin = dist <= max(3.5, aag.diagonal * 0.12)
            p1_fbbox = _face_bbox_3d_list(fa)
            p2_fbbox = _face_bbox_3d_list(fb)
            is_internal = _is_internal_feature_pair(p1_fbbox, p2_fbbox, aag.bbox_min, aag.bbox_max, ax)
            pairs.append({
                "id": f"planar_span_{len(pairs) + 1:03d}",
                "face_ids": [fa.face_id, fb.face_id],
                "solid_index": fa.solid_index,
                "distance": dist,
                "axis_dir": ax,
                "p1": p1,
                "p2": p2,
                "p1_face_bbox_3d": p1_fbbox,
                "p2_face_bbox_3d": p2_fbbox,
                "is_internal_feature": is_internal,
                "min_area": min_area,
                "is_thin_wall": is_thin,
                "role": "PLANAR_WALL_THICKNESS" if is_thin else "PLANAR_SPAN_DISTANCE",
            })

    pairs.sort(key=lambda item: (not item["is_thin_wall"], -item["min_area"], item["distance"]))
    out_pairs = pairs[:max_pairs]

    # V5.3 Universal Small Precision Concave Alignment-Notch / Keyway Extractor:
    # Kept strictly separate from main wall-thickness pairs (and restricted to tiny precision faces
    # 0.12 <= area <= 1.2 mm^2 so fin-stack blade gaps NEVER pollute retrieval histograms!).
    small_planes = [
        f for f in aag.faces_by_type("PLANE")
        if f.outward_normal is not None and f.plane_d is not None and 0.12 <= f.area <= 1.20
    ]
    if 2 <= len(small_planes) <= 60:
        aag_sz = aag.size or (1.0, 1.0, 1.0)
        thin_axis_idx = min(range(3), key=lambda k: aag_sz[k])
        notch_pairs: list[dict[str, Any]] = []
        seen_nkeys: set[tuple[int, int, int, int]] = set()
        for ia in range(len(small_planes)):
            fa = small_planes[ia]
            na = fa.outward_normal
            assert na is not None
            if abs(na[thin_axis_idx]) > 0.25:
                continue  # Only broad-plane alignment notches visible in FRONT/BACK
            for ib in range(ia + 1, len(small_planes)):
                fb = small_planes[ib]
                if fa.solid_index != fb.solid_index:
                    continue
                nb = fb.outward_normal
                assert nb is not None
                if _dot(na, nb) > -0.996:
                    continue
                signed_d = _dot(_sub(fa.center, fb.center), na)
                if not (-10.0 <= signed_d <= -0.40):
                    continue  # Concave inward-facing opposing notch walls only
                if max(fa.area, fb.area) > 1.8 * min(fa.area, fb.area):
                    continue
                ov_ok = True
                for ak in range(3):
                    if abs(na[ak]) > 0.9:
                        continue
                    lo_k = max(fa.bbox_min[ak], fb.bbox_min[ak])
                    hi_k = min(fa.bbox_max[ak], fb.bbox_max[ak])
                    sp_k = min(fa.size[ak], fb.size[ak])
                    if sp_k > 0.15 and (hi_k - lo_k) < sp_k * 0.65:
                        ov_ok = False
                        break
                if not ov_ok:
                    continue
                dist_n = abs(signed_d)
                ax_n = _canonical_axis(na)
                nkey = (fa.solid_index, round(abs(ax_n[0]) * 10), round(abs(ax_n[1]) * 10), round(dist_n * 20))
                if nkey in seen_nkeys:
                    continue
                seen_nkeys.add(nkey)
                mid_l = [0.5 * (max(fa.bbox_min[k], fb.bbox_min[k]) + min(fa.bbox_max[k], fb.bbox_max[k])) for k in range(3)]
                da_n = (fa.plane_d or 0.0) - _dot(mid_l, na)
                p1_n = (mid_l[0] + da_n * na[0], mid_l[1] + da_n * na[1], mid_l[2] + da_n * na[2])
                p2_n = (p1_n[0] + dist_n * na[0], p1_n[1] + dist_n * na[1], p1_n[2] + dist_n * na[2])
                p1_bb = _face_bbox_3d_list(fa)
                p2_bb = _face_bbox_3d_list(fb)
                notch_pairs.append({
                    "id": f"planar_notch_{len(notch_pairs) + 1:03d}",
                    "face_ids": [fa.face_id, fb.face_id],
                    "solid_index": fa.solid_index,
                    "distance": dist_n,
                    "axis_dir": ax_n,
                    "p1": p1_n,
                    "p2": p2_n,
                    "p1_face_bbox_3d": p1_bb,
                    "p2_face_bbox_3d": p2_bb,
                    "is_internal_feature": True,
                    "min_area": min(fa.area, fb.area),
                    "is_thin_wall": True,
                    "role": "CONCAVE_NOTCH_WIDTH",
                })
                # Also emit the true transverse in-plane notch depth (including adjacent corner fillets,
                # floor cylinder/plane, and surrounding coaxial ring curvature so a 0.80mm ring notch with
                # R0.2 corner fillets measures its exact 0.800mm radial depth instead of truncated 0.585mm!)
                w_axis_idx = max((k for k in range(3) if k != thin_axis_idx), key=lambda k: abs(ax_n[k]))
                lo_w_n = min(fa.center[w_axis_idx], fb.center[w_axis_idx])
                hi_w_n = max(fa.center[w_axis_idx], fb.center[w_axis_idx])
                w_mid_n = 0.5 * (lo_w_n + hi_w_n)
                lo_z_n = max(fa.bbox_min[thin_axis_idx], fb.bbox_min[thin_axis_idx])
                hi_z_n = min(fa.bbox_max[thin_axis_idx], fb.bbox_max[thin_axis_idx])
                for tk in range(3):
                    if tk == thin_axis_idx or abs(ax_n[tk]) > 0.25:
                        continue
                    lo_t = max(fa.bbox_min[tk], fb.bbox_min[tk])
                    hi_t = min(fa.bbox_max[tk], fb.bbox_max[tk])
                    if hi_t - lo_t < 0.20:
                        continue
                    eff_lo_t, eff_hi_t = lo_t, hi_t
                    # 1. Include adjacent concave notch floor / R-fillet faces nestled inside [lo_w_n, hi_w_n].
                    # If the notch floor is a coaxial CYLINDER (R >= 3.0), evaluate its EXACT radius at notch
                    # centerline w_mid_n (e.g. R=13.000 -> -13.000, NOT the curved corner at -12.958!).
                    floor_cyl_found = False
                    for fc in aag.faces.values():
                        if fc.solid_index != fa.solid_index or fc.face_id in (fa.face_id, fb.face_id):
                            continue
                        if fc.bbox_max[thin_axis_idx] < lo_z_n - 0.10 or fc.bbox_min[thin_axis_idx] > hi_z_n + 0.10:
                            continue
                        if fc.bbox_min[w_axis_idx] >= lo_w_n - 0.12 and fc.bbox_max[w_axis_idx] <= hi_w_n + 0.12:
                            if fc.surface_type == "CYLINDER" and fc.area <= 6.0:
                                r_fl = getattr(fc, "radius", None)
                                ax_fl = getattr(fc, "axis_dir", None)
                                ori_fl = getattr(fc, "axis_origin", None)
                                if r_fl and float(r_fl) >= 3.0 and ax_fl is not None and ori_fl is not None and abs(ax_fl[thin_axis_idx]) >= 0.96:
                                    if fc.bbox_min[tk] <= hi_t + 0.35 and fc.bbox_max[tk] >= lo_t - 0.35:
                                        rv_fl = float(r_fl)
                                        cw_fl, ct_fl = float(ori_fl[w_axis_idx]), float(ori_fl[tk])
                                        if abs(w_mid_n - cw_fl) < rv_fl - 0.1:
                                            sgn_fl = -1.0 if (fc.center[tk] < ct_fl) else 1.0
                                            t_fl_mid = ct_fl + sgn_fl * math.sqrt(max(0.0, rv_fl * rv_fl - (w_mid_n - cw_fl) ** 2))
                                            if t_fl_mid > eff_hi_t and (t_fl_mid - hi_t) <= 0.35:
                                                eff_hi_t = t_fl_mid
                                                floor_cyl_found = True
                                            elif t_fl_mid < eff_lo_t and (lo_t - t_fl_mid) <= 0.35:
                                                eff_lo_t = t_fl_mid
                                                floor_cyl_found = True
                    if not floor_cyl_found:
                        for fc in aag.faces.values():
                            if fc.solid_index != fa.solid_index or fc.face_id in (fa.face_id, fb.face_id):
                                continue
                            if fc.bbox_max[thin_axis_idx] < lo_z_n - 0.10 or fc.bbox_min[thin_axis_idx] > hi_z_n + 0.10:
                                continue
                            if fc.bbox_min[w_axis_idx] >= lo_w_n - 0.12 and fc.bbox_max[w_axis_idx] <= hi_w_n + 0.12:
                                if fc.surface_type in ("CYLINDER", "PLANE") and fc.area <= 4.5:
                                    if fc.bbox_min[tk] <= hi_t + 0.35 and fc.bbox_max[tk] >= lo_t - 0.35:
                                        if fc.bbox_max[tk] > eff_hi_t and (fc.bbox_max[tk] - hi_t) <= 0.35:
                                            eff_hi_t = fc.bbox_max[tk]
                                        if fc.bbox_min[tk] < eff_lo_t and (lo_t - fc.bbox_min[tk]) <= 0.35:
                                            eff_lo_t = fc.bbox_min[tk]
                    # 2. Include surrounding coaxial cylindrical ring curvature at notch centerline w_mid_n
                    for fc in aag.faces_by_type("CYLINDER"):
                        if fc.solid_index != fa.solid_index:
                            continue
                        r_fc = getattr(fc, "radius", None)
                        ax_fc = getattr(fc, "axis_dir", None)
                        ori_fc = getattr(fc, "axis_origin", None)
                        if not r_fc or float(r_fc) < 3.0 or ax_fc is None or ori_fc is None:
                            continue
                        if abs(ax_fc[thin_axis_idx]) < 0.96:
                            continue
                        if fc.bbox_max[thin_axis_idx] < lo_z_n - 0.10 or fc.bbox_min[thin_axis_idx] > hi_z_n + 0.10:
                            continue
                        r_v = float(r_fc)
                        cw, ct = float(ori_fc[w_axis_idx]), float(ori_fc[tk])
                        if abs(w_mid_n - cw) >= r_v - 0.15:
                            continue
                        for end_t, is_lo_end in ((lo_t, True), (hi_t, False)):
                            r_chk = math.hypot(fa.center[w_axis_idx] - cw, end_t - ct)
                            if abs(r_chk - r_v) <= 0.08:
                                sgn_t = -1.0 if (end_t < ct) else 1.0
                                t_at_mid = ct + sgn_t * math.sqrt(max(0.0, r_v * r_v - (w_mid_n - cw) ** 2))
                                if is_lo_end and t_at_mid < eff_lo_t and (lo_t - t_at_mid) <= 0.35:
                                    eff_lo_t = t_at_mid
                                elif (not is_lo_end) and t_at_mid > eff_hi_t and (t_at_mid - hi_t) <= 0.35:
                                    eff_hi_t = t_at_mid
                    dep_t = eff_hi_t - eff_lo_t
                    if 0.30 <= dep_t <= 4.0:
                        dp1 = list(mid_l)
                        dp2 = list(mid_l)
                        dp1[w_axis_idx] = w_mid_n
                        dp2[w_axis_idx] = w_mid_n
                        dp1[tk] = eff_lo_t
                        dp2[tk] = eff_hi_t
                        t_ax = (1.0 if tk == 0 else 0.0, 1.0 if tk == 1 else 0.0, 1.0 if tk == 2 else 0.0)
                        notch_pairs.append({
                            "id": f"planar_notch_{len(notch_pairs) + 1:03d}",
                            "face_ids": [fa.face_id, fb.face_id],
                            "solid_index": fa.solid_index,
                            "distance": dep_t,
                            "axis_dir": t_ax,
                            "p1": tuple(dp1),
                            "p2": tuple(dp2),
                            "p1_face_bbox_3d": p1_bb,
                            "p2_face_bbox_3d": p2_bb,
                            "is_internal_feature": True,
                            "min_area": min(fa.area, fb.area),
                            "is_thin_wall": True,
                            "role": "CONCAVE_NOTCH_DEPTH",
                        })
        notch_pairs.sort(key=lambda item: (-item["min_area"], item["distance"]))
        out_pairs.extend(notch_pairs[:4])
    return out_pairs


def extract_oblong_slots(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
) -> list[dict[str, Any]]:
    """Universal 3D oblong / stadium slot & keyway detector (2 semicircular concave cylinders + tangent parallel planes).

    Captures fan dynamic-balancing slots (2.00 x 3.66), sheet-metal mounting slots, keyways, and slide slots:
      - slot_width  = 2 * r
      - slot_length = d_centers + 2 * r (exact outer-arc to outer-arc span)
      - slot_depth  = axial_length
    """
    semis = [
        c for c in cylinders
        if 135.0 <= c.total_angular_span_deg <= 225.0 and 0.25 <= c.radius <= 30.0
    ]
    if len(semis) < 2:
        return []

    planes = [f for f in aag.faces.values() if f.surface_type == "PLANE" and f.outward_normal is not None]
    used: set[int] = set()
    slots: list[dict[str, Any]] = []
    for i in range(len(semis)):
        if i in used:
            continue
        ca = semis[i]
        best_j = -1
        best_d = float("inf")
        for j in range(i + 1, len(semis)):
            if j in used:
                continue
            cb = semis[j]
            if ca.solid_index != cb.solid_index or ca.is_concave != cb.is_concave:
                continue
            if abs(ca.radius - cb.radius) > max(0.04, ca.radius * 0.025):
                continue
            if not _axes_parallel(ca.axis_dir, cb.axis_dir):
                continue
            # Require overlapping axial ranges on the same face/depth (project BOTH ca & cb endpoints
            # into world coordinates along ca.axis_dir so differing local origins/signs never mismatch!)
            ax = ca.axis_dir
            za_p0 = _dot(ca.endpoint_3d(ca.axial_min), ax)
            za_p1 = _dot(ca.endpoint_3d(ca.axial_max), ax)
            za_lo, za_hi = (za_p0, za_p1) if za_p0 <= za_p1 else (za_p1, za_p0)
            zb_p0 = _dot(cb.endpoint_3d(cb.axial_min), ax)
            zb_p1 = _dot(cb.endpoint_3d(cb.axial_max), ax)
            zb_lo, zb_hi = (zb_p0, zb_p1) if zb_p0 <= zb_p1 else (zb_p1, zb_p0)
            ov = min(za_hi, zb_hi) - max(za_lo, zb_lo)
            min_l = max(0.1, min(ca.axial_length, cb.axial_length))
            if ov < min_l * 0.65:
                continue
            dc_vec = _sub(cb.center, ca.center)
            # Remove tiny axial component
            ax_comp = _dot(dc_vec, ax)
            lat_vec = (dc_vec[0] - ax_comp * ax[0], dc_vec[1] - ax_comp * ax[1], dc_vec[2] - ax_comp * ax[2])
            dc = _norm(lat_vec)
            if dc < 0.15 or dc > min(max(ca.radius * 16.0, 10.0), 28.0):
                continue
            if dc < best_d:
                best_d = dc
                best_j = j

        if best_j < 0:
            continue
        cb = semis[best_j]
        ax = _canonical_axis(ca.axis_dir)
        r = 0.5 * (ca.radius + cb.radius)
        dc_vec = _sub(cb.center, ca.center)
        ax_comp = _dot(dc_vec, ax)
        lat_vec = (dc_vec[0] - ax_comp * ax[0], dc_vec[1] - ax_comp * ax[1], dc_vec[2] - ax_comp * ax[2])
        dc = _norm(lat_vec)
        u_len = (lat_vec[0] / dc, lat_vec[1] / dc, lat_vec[2] / dc)
        u_wid = _unit((
            ax[1] * u_len[2] - ax[2] * u_len[1],
            ax[2] * u_len[0] - ax[0] * u_len[2],
            ax[0] * u_len[1] - ax[1] * u_len[0],
        ))
        mid = (
            0.5 * (ca.center[0] + cb.center[0]),
            0.5 * (ca.center[1] + cb.center[1]),
            0.5 * (ca.center[2] + cb.center[2]),
        )

        # Verify at least 1 tangent planar side wall aligned with u_wid at distance ~= r from slot midline
        side_fids: list[str] = []
        for pf in planes:
            if pf.solid_index != ca.solid_index or pf.outward_normal is None:
                continue
            if abs(_dot(pf.outward_normal, u_wid)) < 0.96:
                continue
            rel = _sub(pf.center, mid)
            perp_d = abs(_dot(rel, u_wid))
            along_d = abs(_dot(rel, u_len))
            ax_d = abs(_dot(rel, ax))
            if abs(perp_d - r) <= max(0.12, r * 0.08) and along_d <= dc * 0.65 + 0.25 and ax_d <= max(ca.axial_length, cb.axial_length) * 0.75 + 0.3:
                pf_len_u = sum(abs(float(pf.bbox_max[k] - pf.bbox_min[k]) * u_len[k]) for k in range(3))
                if pf_len_u >= dc * 0.55 - 0.15:
                    side_fids.append(pf.face_id)
        if not side_fids:
            continue

        used.add(i)
        used.add(best_j)
        all_fids = list(dict.fromkeys(list(ca.face_ids) + list(cb.face_ids) + side_fids))
        slot_len = dc + 2.0 * r
        slot_wid = 2.0 * r
        p_len_1 = (ca.center[0] - r * u_len[0], ca.center[1] - r * u_len[1], ca.center[2] - r * u_len[2])
        p_len_2 = (cb.center[0] + r * u_len[0], cb.center[1] + r * u_len[1], cb.center[2] + r * u_len[2])
        p_wid_1 = (mid[0] - r * u_wid[0], mid[1] - r * u_wid[1], mid[2] - r * u_wid[2])
        p_wid_2 = (mid[0] + r * u_wid[0], mid[1] + r * u_wid[1], mid[2] + r * u_wid[2])
        slots.append({
            "id": f"oblong_slot_{len(slots) + 1:02d}",
            "solid_index": ca.solid_index,
            "is_concave": bool(ca.is_concave),
            "length": slot_len,
            "width": slot_wid,
            "depth": 0.5 * (ca.axial_length + cb.axial_length),
            "radius": r,
            "center": mid,
            "axis_dir": ax,
            "u_len": u_len,
            "u_wid": u_wid,
            "p_len_1": p_len_1,
            "p_len_2": p_len_2,
            "p_wid_1": p_wid_1,
            "p_wid_2": p_wid_2,
            "cylinder_ids": [ca.cylinder_id, cb.cylinder_id],
            "face_ids": all_fids,
            "pattern_count": 1,
        })

    groups: dict[tuple[bool, int, int], list[dict[str, Any]]] = {}
    for sl in slots:
        gk = (bool(sl["is_concave"]), round(float(sl["length"]) * 20), round(float(sl["width"]) * 20))
        groups.setdefault(gk, []).append(sl)
    for grp in groups.values():
        cnt = len(grp)
        if cnt >= 2:
            rep_idx = max(
                range(cnt),
                key=lambda k: max(abs(float(grp[k]["u_len"][0])), abs(float(grp[k]["u_len"][1])), abs(float(grp[k]["u_len"][2]))),
            )
            for idx_g, sl in enumerate(grp):
                sl["pattern_count"] = cnt
                sl["is_pattern_rep"] = (idx_g == rep_idx)
        else:
            grp[0]["is_pattern_rep"] = True
    return slots


_ISO_COARSE_TAP_DRILLS: tuple[tuple[str, float, float], ...] = (
    ("M1.4*P0.3", 1.10, 0.06),
    ("M1.6*P0.35", 1.25, 0.07),
    ("M2*P0.4", 1.60, 0.08),
    ("M2.5*P0.45", 2.05, 0.08),
    ("M3*P0.5", 2.50, 0.09),
    ("M3.5*P0.6", 2.90, 0.09),
    ("M4*P0.7", 3.30, 0.10),
    ("M5*P0.8", 4.20, 0.10),
    ("M6*P1.0", 5.00, 0.12),
)


def _classify_hole_station_depth_and_tap(
    aag: BRepAAG | None,
    cyl: LogicalCylinder,
) -> dict[str, Any]:
    """Universal 3D B-Rep classifier distinguishing THROUGH holes (+ ISO tap-drill hints)
    from BLIND holes (planar/conical closed bottom cap with depth < solid thickness along hole axis).
    """
    ax = _unit(cyl.axis_dir)
    depth_mm = float(cyl.axial_length)
    is_blind = False
    is_through = True
    tap_hint: str | None = None

    if aag is not None:
        # Estimate owning solid's extent along hole axis
        s_lo, s_hi = float("inf"), float("-inf")
        for f in aag.faces.values():
            if f.solid_index != cyl.solid_index:
                continue
            bx0, by0, bz0 = f.bbox_min
            bx1, by1, bz1 = f.bbox_max
            lo_f = (
                (bx0 if ax[0] >= 0 else bx1) * ax[0]
                + (by0 if ax[1] >= 0 else by1) * ax[1]
                + (bz0 if ax[2] >= 0 else bz1) * ax[2]
            )
            hi_f = (
                (bx1 if ax[0] >= 0 else bx0) * ax[0]
                + (by1 if ax[1] >= 0 else by0) * ax[1]
                + (bz1 if ax[2] >= 0 else bz0) * ax[2]
            )
            if lo_f < s_lo:
                s_lo = lo_f
            if hi_f > s_hi:
                s_hi = hi_f
        solid_span = max(s_hi - s_lo, 0.0) if math.isfinite(s_lo) else 0.0

        # Check cylinder endpoints along hole axis
        h_lo = _dot(cyl.endpoint_3d(cyl.axial_min), ax)
        h_hi = _dot(cyl.endpoint_3d(cyl.axial_max), ax)
        if h_lo > h_hi:
            h_lo, h_hi = h_hi, h_lo

        # Inspect adjacent faces of cylinder faces for an interior closed bottom cap (PLANE/CONE)
        # while strictly distinguishing open annular counterbore shelves / local flange faces!
        has_interior_bottom_cap = False
        has_open_lo = False
        has_open_hi = False
        hole_area = math.pi * (cyl.radius ** 2)
        end_tol = max(0.20, 0.15 * depth_mm)
        for fid in cyl.face_ids:
            for nb_item in aag.get_neighbors(fid):
                nb_raw = nb_item[0] if isinstance(nb_item, tuple) else nb_item
                nb = nb_raw if hasattr(nb_raw, "face_id") else aag.faces.get(str(nb_raw))
                if nb is None or nb.face_id in cyl.face_ids:
                    continue
                if nb.surface_type == "PLANE" and nb.outward_normal is not None:
                    if abs(_dot(nb.outward_normal, ax)) >= 0.96:
                        nb_pos = _dot(nb.center, ax)
                        # Perpendicular distance from neighbor plane centroid to cylinder axis
                        dc_nb = (
                            nb.center[0] - cyl.axis_origin[0],
                            nb.center[1] - cyl.axis_origin[1],
                            nb.center[2] - cyl.axis_origin[2],
                        )
                        dc_ax = _dot(dc_nb, ax)
                        perp_nb = math.sqrt(
                            max(
                                0.0,
                                (dc_nb[0] - dc_ax * ax[0]) ** 2
                                + (dc_nb[1] - dc_ax * ax[1]) ** 2
                                + (dc_nb[2] - dc_ax * ax[2]) ** 2,
                            )
                        )
                        # True closed circular bottom cap: strictly inside solid, centered on bore axis,
                        # and disk area <= ~1.45 * hole_area (never an annular counterbore shelf or flange!)
                        is_cap_disk = (
                            solid_span > 0.3
                            and (nb_pos > s_lo + 0.22 and nb_pos < s_hi - 0.22)
                            and nb.area <= max(hole_area * 1.45, 3.8)
                            and perp_nb <= max(0.40 * cyl.radius, 0.45)
                        )
                        if is_cap_disk:
                            has_interior_bottom_cap = True
                        else:
                            if abs(nb_pos - h_lo) <= end_tol:
                                has_open_lo = True
                            if abs(nb_pos - h_hi) <= end_tol:
                                has_open_hi = True
                elif nb.surface_type == "CONE" and nb.axis_dir is not None:
                    if abs(_dot(nb.axis_dir, ax)) >= 0.94:
                        if (nb.min_radius or 0.0) <= 0.15:
                            # Drill-point conical bottom!
                            has_interior_bottom_cap = True
                        else:
                            # Countersink / chamfer mouth at an open end
                            nb_pos = _dot(nb.center, ax)
                            if abs(nb_pos - h_lo) <= max(end_tol, cyl.radius):
                                has_open_lo = True
                            if abs(nb_pos - h_hi) <= max(end_tol, cyl.radius):
                                has_open_hi = True

        if has_interior_bottom_cap:
            is_blind = True
            is_through = False
        elif has_open_lo and has_open_hi:
            # Physically open at BOTH axial ends (e.g. counterbored through-hole on a 4mm flange of a 14mm frame)
            is_blind = False
            is_through = True
        elif solid_span >= 0.8 and solid_span <= 30.0 and depth_mm < solid_span * 0.84:
            # Single-block fallback (only when NOT open at both ends, and never on tall fin stacks!)
            inset_lo = max(0.0, h_lo - s_lo)
            inset_hi = max(0.0, s_hi - h_hi)
            if max(inset_lo, inset_hi) >= 0.35 and min(inset_lo, inset_hi) <= 0.45:
                is_blind = True
                is_through = False

    # Match ISO metric coarse tap-drill diameter ONLY when hole is a real small-diameter tap candidate
    if is_through and 0.95 <= cyl.diameter <= 5.25:
        for label, drill_d, tol in _ISO_COARSE_TAP_DRILLS:
            if abs(cyl.diameter - drill_d) <= tol:
                tap_hint = label
                break

    return {
        "hole_depth_type": "BLIND" if is_blind else "THROUGH",
        "is_through": is_through,
        "is_blind": is_blind,
        "blind_depth_mm": round(depth_mm, 3) if is_blind else None,
        "metric_tap_hint": tap_hint,
    }


def extract_hole_patterns(
    cylinders: Sequence[LogicalCylinder],
    skip_cylinder_ids: Sequence[str] = (),
    *,
    aag: BRepAAG | None = None,
) -> list[dict[str, Any]]:
    """Cluster same-radius parallel holes (including cross-solid holes in sub-assemblies)
    into PCD (bolt circle), rectangular grid, or linear pitch patterns.

    Coaxial same-radius holes (e.g. a single through-hole passing through both a stamped
    cover solid and a housing frame solid, or stacked fin layers along one axis) are merged
    into one physical hole station so pattern counts reflect true physical hole counts.
    """
    skip_set = set(skip_cylinder_ids)
    raw_holes = [
        c for c in cylinders
        if c.is_concave and c.total_angular_span_deg >= 180.0 and c.cylinder_id not in skip_set
    ]

    # Step 1: Merge coaxial equal-radius holes (across solids or stacked thin sheets) into unique physical stations
    stations: list[dict[str, Any]] = []
    for h in sorted(raw_holes, key=lambda c: (-c.axial_length, c.solid_index, c.cylinder_id)):
        merged = False
        for st in stations:
            ref: LogicalCylinder = st["rep"]
            if abs(ref.radius - h.radius) > max(0.03, ref.radius * 0.015):
                continue
            if not _axes_coaxial(ref.axis_origin, ref.axis_dir, h.axis_origin, h.axis_dir, dist_tol=max(0.10, ref.radius * 0.04)):
                continue
            st["members"].append(h)
            st["solid_indices"].add(h.solid_index)
            for fid in h.face_ids:
                if fid not in st["face_ids"]:
                    st["face_ids"].append(fid)
            st["cylinder_ids"].append(h.cylinder_id)
            merged = True
            break
        if not merged:
            depth_meta = _classify_hole_station_depth_and_tap(aag, h)
            stations.append({
                "rep": h,
                "members": [h],
                "solid_indices": {h.solid_index},
                "face_ids": list(h.face_ids),
                "cylinder_ids": [h.cylinder_id],
                "depth_meta": depth_meta,
            })

    # Step 2: Cluster non-coaxial equal-radius parallel physical hole stations across solids
    # Keep THROUGH and BLIND holes separated so e.g. 6-M2*P0.4 through holes never merge with Ø2.00 blind holes!
    clusters: list[list[dict[str, Any]]] = []
    for st in stations:
        h = st["rep"]
        st_dt = st["depth_meta"]["hole_depth_type"]
        placed = False
        for cl in clusters:
            ref = cl[0]["rep"]
            if cl[0]["depth_meta"]["hole_depth_type"] != st_dt:
                continue
            if abs(ref.radius - h.radius) > max(0.03, ref.radius * 0.015):
                continue
            if not _axes_parallel(ref.axis_dir, h.axis_dir):
                continue
            if any(_axes_coaxial(other["rep"].axis_origin, other["rep"].axis_dir, h.axis_origin, h.axis_dir, dist_tol=0.12) for other in cl):
                continue
            cl.append(st)
            placed = True
            break
        if not placed:
            clusters.append([st])

    patterns: list[dict[str, Any]] = []
    for p_idx, cl in enumerate(clusters, start=1):
        if len(cl) < 2:
            continue
        rep_cyls = [st["rep"] for st in cl]
        ax = rep_cyls[0].axis_dir
        # Build orthonormal 2D basis (u, v) perpendicular to ax
        seed = (1.0, 0.0, 0.0) if abs(ax[0]) < 0.8 else (0.0, 1.0, 0.0)
        u = _unit((
            seed[1] * ax[2] - seed[2] * ax[1],
            seed[2] * ax[0] - seed[0] * ax[2],
            seed[0] * ax[1] - seed[1] * ax[0],
        ))
        v = _unit((
            ax[1] * u[2] - ax[2] * u[1],
            ax[2] * u[0] - ax[0] * u[2],
            ax[0] * u[1] - ax[1] * u[0],
        ))
        pts_3d = [h.center for h in rep_cyls]
        pts_2d = [(_dot(p, u), _dot(p, v)) for p in pts_3d]
        cx = sum(p[0] for p in pts_2d) / len(pts_2d)
        cy = sum(p[1] for p in pts_2d) / len(pts_2d)
        radii = [math.hypot(p[0] - cx, p[1] - cy) for p in pts_2d]
        mean_r = sum(radii) / len(radii)

        # Check circular bolt circle (PCD)
        is_pcd = len(cl) >= 3 and mean_r > rep_cyls[0].radius * 1.1 and max(abs(r - mean_r) for r in radii) <= max(0.08, mean_r * 0.015)

        # Check rectangular pattern (BOTH world-aligned AND rotated 4-hole rectangles!)
        def _unique_sorted(vals: list[float], tol: float = 0.15) -> list[float]:
            out: list[float] = []
            for val in sorted(vals):
                if not out or abs(val - out[-1]) > tol:
                    out.append(val)
            return out

        ux = _unique_sorted([p[0] for p in pts_2d])
        vy = _unique_sorted([p[1] for p in pts_2d])
        is_rect = (len(cl) == 4 and len(ux) == 2 and len(vy) == 2)
        rot_rect_pitches: tuple[float, float, Vec3, Vec3, Vec3, Vec3] | None = None
        if len(cl) == 4 and not is_rect:
            # Test rotated rectangle in (u, v) plane by ordering the 4 points CCW around centroid
            ccw = sorted(
                range(4),
                key=lambda k: math.atan2(pts_2d[k][1] - cy, pts_2d[k][0] - cx),
            )
            q = [pts_2d[k] for k in ccw]
            e01 = (q[1][0] - q[0][0], q[1][1] - q[0][1])
            e12 = (q[2][0] - q[1][0], q[2][1] - q[1][1])
            e23 = (q[3][0] - q[2][0], q[3][1] - q[2][1])
            e30 = (q[0][0] - q[3][0], q[0][1] - q[3][1])
            l01 = math.hypot(e01[0], e01[1])
            l12 = math.hypot(e12[0], e12[1])
            l23 = math.hypot(e23[0], e23[1])
            l30 = math.hypot(e30[0], e30[1])
            if min(l01, l12, l23, l30) > 1.0:
                opp1_ok = abs(l01 - l23) <= max(0.20, 0.02 * max(l01, l23))
                opp2_ok = abs(l12 - l30) <= max(0.20, 0.02 * max(l12, l30))
                cos_corner = abs((e01[0] * e12[0] + e01[1] * e12[1]) / (l01 * l12))
                if opp1_ok and opp2_ok and cos_corner <= 0.045:
                    is_rect = True
                    rot_rect_pitches = (
                        0.5 * (l01 + l23),
                        0.5 * (l12 + l30),
                        pts_3d[ccw[0]],
                        pts_3d[ccw[1]],
                        pts_3d[ccw[1]],
                        pts_3d[ccw[2]],
                    )

        # Angular regularity check for circular bolt circle (true regular polygon, not 4-corner rectangle!)
        is_regular_circle = False
        if is_pcd and len(cl) >= 3:
            angs = sorted(math.degrees(math.atan2(p[1] - cy, p[0] - cx)) % 360.0 for p in pts_2d)
            gaps = [
                (angs[(i + 1) % len(angs)] - angs[i]) % 360.0
                for i in range(len(angs))
            ]
            step_ideal = 360.0 / len(cl)
            if len(cl) >= 5:
                # Allow uniform spacing OR omitted-hole multiples of step_ideal
                min_gap = min(gaps) if gaps else 0.0
                if min_gap >= 8.0:
                    is_regular_circle = all(
                        abs(g - round(g / max(min_gap, 1e-3)) * min_gap) <= 8.0
                        for g in gaps
                    )
            elif len(cl) == 3:
                # Equilateral 3x120° bolt circle (exclude 90° L-shaped plate corners)
                is_regular_circle = all(abs(g - step_ideal) <= 8.0 for g in gaps)

        # When holes lie on a circle concentric with an enclosing full-360° outer circular
        # flange/boss cylinder, express them as CIRCULAR_PCD_PATTERN (PCD Ø...) rather than square pitch.
        has_concentric_outer_flange = False
        cl_solid_set = {s for st in cl for s in st["solid_indices"]}
        if is_pcd:
            mean_z_chk = sum(_dot(p, ax) for p in pts_3d) / len(pts_3d)
            pcd_ctr_3d = (
                cx * u[0] + cy * v[0] + mean_z_chk * ax[0],
                cx * u[1] + cy * v[1] + mean_z_chk * ax[1],
                cx * u[2] + cy * v[2] + mean_z_chk * ax[2],
            )
            for oc in cylinders:
                if oc.solid_index not in cl_solid_set or oc.is_concave:
                    continue
                if oc.total_angular_span_deg < 300.0:
                    continue
                if not _axes_parallel(oc.axis_dir, ax, cos_tol=0.96):
                    continue
                if oc.radius <= mean_r + rep_cyls[0].radius * 0.5:
                    continue
                if _point_line_distance(pcd_ctr_3d, oc.axis_origin, _canonical_axis(oc.axis_dir)) <= max(0.35, mean_r * 0.02):
                    has_concentric_outer_flange = True
                    break

        # V5 Round-3 FIX 5: NEVER emit diagonal PCD Ø for 4 corner holes on a rectangular plate!
        # Only emit CIRCULAR_PCD_PATTERN when concentric with an enclosing circular flange/boss,
        # OR >= 5 holes on a true regular circle, OR 3 equilateral 120° bolt holes.
        allow_pcd = bool(
            is_pcd
            and (
                has_concentric_outer_flange
                or (len(cl) >= 5 and is_regular_circle)
                or (len(cl) == 3 and is_regular_circle)
            )
        )
        pattern_kind = (
            "CIRCULAR_PCD_PATTERN"
            if allow_pcd
            else ("RECTANGULAR_HOLE_PATTERN" if is_rect else "LINEAR_HOLE_PATTERN")
        )
        face_ids = list(dict.fromkeys(fid for st in cl for fid in st["face_ids"]))
        cyl_ids = list(dict.fromkeys(cid for st in cl for cid in st["cylinder_ids"]))
        dmeta0 = cl[0]["depth_meta"]
        blind_depths = [st["depth_meta"]["blind_depth_mm"] for st in cl if st["depth_meta"]["blind_depth_mm"] is not None]
        info: dict[str, Any] = {
            "id": f"hole_pattern_{p_idx:03d}",
            "pattern_kind": pattern_kind,
            "has_concentric_outer_flange": has_concentric_outer_flange,
            "solid_index": rep_cyls[0].solid_index,
            "solid_indices": sorted(cl_solid_set),
            "count": len(cl),
            "hole_diameter": rep_cyls[0].diameter,
            "hole_depth_type": dmeta0["hole_depth_type"],
            "is_through": bool(dmeta0["is_through"]),
            "is_blind": bool(dmeta0["is_blind"]),
            "blind_depth_mm": round(sum(blind_depths) / len(blind_depths), 3) if blind_depths else None,
            "metric_tap_hint": dmeta0.get("metric_tap_hint"),
            "axis_dir": ax,
            "centers_3d": pts_3d,
            "face_ids": face_ids,
            "cylinder_ids": cyl_ids,
        }
        if pattern_kind == "RECTANGULAR_HOLE_PATTERN":
            if rot_rect_pitches is not None:
                px_val, py_val, px1, px2, py1, py2 = rot_rect_pitches
                info["pitch_x"] = px_val
                info["pitch_y"] = py_val
                info["p_x1"], info["p_x2"] = px1, px2
                info["p_y1"], info["p_y2"] = py1, py2
            else:
                # Find pair with largest X span and largest Y span
                info["pitch_x"] = abs(ux[-1] - ux[0])
                info["pitch_y"] = abs(vy[-1] - vy[0])
                # Anchor pairs along u and v
                ordered_x = sorted(zip(pts_2d, pts_3d), key=lambda t: (round(t[0][1], 1), t[0][0]))
                info["p_x1"], info["p_x2"] = ordered_x[0][1], ordered_x[1][1]
                ordered_y = sorted(zip(pts_2d, pts_3d), key=lambda t: (round(t[0][0], 1), t[0][1]))
                info["p_y1"], info["p_y2"] = ordered_y[0][1], ordered_y[1][1]
        elif pattern_kind == "CIRCULAR_PCD_PATTERN":
            info["pcd_diameter"] = mean_r * 2.0
            # Center 3D point on the plane of holes
            mean_z = sum(_dot(p, ax) for p in pts_3d) / len(pts_3d)
            info["pcd_center_3d"] = (
                cx * u[0] + cy * v[0] + mean_z * ax[0],
                cx * u[1] + cy * v[1] + mean_z * ax[1],
                cx * u[2] + cy * v[2] + mean_z * ax[2],
            )
            # Two antipodal points on the PCD circle
            info["pcd_p1"] = (
                info["pcd_center_3d"][0] - mean_r * u[0],
                info["pcd_center_3d"][1] - mean_r * u[1],
                info["pcd_center_3d"][2] - mean_r * u[2],
            )
            info["pcd_p2"] = (
                info["pcd_center_3d"][0] + mean_r * u[0],
                info["pcd_center_3d"][1] + mean_r * u[1],
                info["pcd_center_3d"][2] + mean_r * u[2],
            )
        else:
            # Linear spacing between two closest / furthest holes
            best_pair = (pts_3d[0], pts_3d[1], _norm(_sub(pts_3d[1], pts_3d[0])))
            for a_i in range(len(pts_3d)):
                for b_i in range(a_i + 1, len(pts_3d)):
                    d = _norm(_sub(pts_3d[b_i], pts_3d[a_i]))
                    if d > best_pair[2]:
                        best_pair = (pts_3d[a_i], pts_3d[b_i], d)
            info["span_distance"] = best_pair[2]
            info["p1"], info["p2"] = best_pair[0], best_pair[1]
        patterns.append(info)

    return patterns


def extract_conical_end_circles(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
) -> list[dict[str, Any]]:
    """Universal B-Rep AAG detector for full circular boundaries where a CONE meets a PLANE.

    Captures turned/tapered shaft tip diameters (e.g. Ø1.80 on chamfered shafts),
    countersunk hole rims, and conical boss end diameters that have no cylindrical face.
    """
    groups: list[dict[str, Any]] = []
    for edge in aag.edges:
        if edge.curve_type != "CIRCLE" or not edge.circle_radius or not edge.circle_center:
            continue
        r = float(edge.circle_radius)
        if r < 0.35:
            continue
        fa = aag.faces.get(edge.face_a)
        fb = aag.faces.get(edge.face_b)
        if fa is None or fb is None:
            continue
        pair_types = {fa.surface_type, fb.surface_type}
        if "CONE" not in pair_types or not (pair_types <= {"CONE", "PLANE", "TORUS"}):
            continue
        cone = fa if fa.surface_type == "CONE" else fb
        other = fb if fa.surface_type == "CONE" else fa
        if not cone.axis_dir:
            continue
        ax = _canonical_axis(cone.axis_dir)
        if other.surface_type == "PLANE":
            if not other.outward_normal or abs(_dot(ax, _unit(other.outward_normal))) < 0.94:
                continue
        elif other.surface_type == "TORUS":
            if other.axis_dir and abs(_dot(ax, _unit(other.axis_dir))) < 0.94:
                continue
        plane = other

        c = edge.circle_center
        placed = False
        for g in groups:
            if g["solid_index"] != cone.solid_index:
                continue
            if abs(g["radius"] - r) <= max(0.04, r * 0.015) and _norm(_sub(g["center"], c)) <= max(0.08, r * 0.05):
                g["total_arc_len"] += float(edge.length)
                for fid in (plane.face_id, cone.face_id):
                    if fid not in g["face_ids"]:
                        g["face_ids"].append(fid)
                placed = True
                break
        if not placed:
            groups.append({
                "solid_index": cone.solid_index,
                "radius": r,
                "diameter": 2.0 * r,
                "center": c,
                "axis_dir": ax,
                "is_concave": bool(cone.is_concave),
                "total_arc_len": float(edge.length),
                "face_ids": [plane.face_id, cone.face_id],
            })

    out: list[dict[str, Any]] = []
    for g in groups:
        circum = 2.0 * math.pi * g["radius"]
        if g["total_arc_len"] < circum * 0.82:
            continue
        # Skip if already covered by an existing coaxial cylinder of the same radius
        covered = any(
            cyl.solid_index == g["solid_index"]
            and abs(cyl.radius - g["radius"]) <= max(0.05, g["radius"] * 0.02)
            and _axes_coaxial(cyl.axis_origin, cyl.axis_dir, g["center"], g["axis_dir"], dist_tol=max(0.08, g["radius"] * 0.04))
            for cyl in cylinders
        )
        if covered:
            continue
        g["id"] = f"conical_end_circle_{len(out) + 1:03d}"
        out.append(g)

    out.sort(key=lambda item: (-item["diameter"], item["id"]))
    return out


def extract_revolved_envelope_od(
    shape: Any,
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
    primary_axis: Vec3 | None = None,
) -> list[dict[str, Any]]:
    """Universal swept/sculpted rotational outer diameter (e.g. impeller blade tips, gear ODs, lobed flanges).

    Computes exact radial envelope 2 * max(r_radial) around the dominant coaxial cylinder axis
    without requiring an analytical outer cylinder face.
    """
    if shape is None or not cylinders:
        return []
    # Find dominant coaxial cylinder axis (prefer cylinders parallel to primary_axis if given)
    best_group: list[LogicalCylinder] = []
    for cyl in cylinders:
        if primary_axis is not None and not _axes_parallel(cyl.axis_dir, primary_axis, cos_tol=0.96):
            continue
        grp = [
            other for other in cylinders
            if _axes_coaxial(cyl.axis_origin, cyl.axis_dir, other.axis_origin, other.axis_dir, dist_tol=0.15)
        ]
        if len(grp) > len(best_group) or (
            len(grp) == len(best_group) and grp and sum(c.diameter for c in grp) > sum(c.diameter for c in best_group)
        ):
            best_group = grp
    if len(best_group) < 2:
        return []

    ax_dir = _canonical_axis(best_group[0].axis_dir)
    # Weighted axis origin from the largest coaxial cylinders (true rotation center, NOT skewed Bnd_Box center!)
    top_cyls = sorted(best_group, key=lambda c: (-c.diameter, -c.axial_length))[:4]
    ax_orig = (
        sum(c.axis_origin[0] for c in top_cyls) / len(top_cyls),
        sum(c.axis_origin[1] for c in top_cyls) / len(top_cyls),
        sum(c.axis_origin[2] for c in top_cyls) / len(top_cyls),
    )

    try:
        from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
        from OCC.Core.TopAbs import TopAbs_EDGE
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopoDS import topods
    except Exception:
        return []

    samples: list[tuple[float, float, Vec3]] = []  # (z_proj, r_radial, pt3d)
    exp = TopExp_Explorer(shape, TopAbs_EDGE)
    while exp.More():
        edge = topods.Edge(exp.Current())
        exp.Next()
        try:
            curve = BRepAdaptor_Curve(edge)
            t0, t1 = curve.FirstParameter(), curve.LastParameter()
            if not (math.isfinite(t0) and math.isfinite(t1)):
                continue
            n_pts = 7 if abs(t1 - t0) > 1e-4 else 1
            for k in range(n_pts):
                t = t0 + (t1 - t0) * (k / max(1, n_pts - 1)) if n_pts > 1 else t0
                p = curve.Value(t)
                pt = (float(p.X()), float(p.Y()), float(p.Z()))
                rel = _sub(pt, ax_orig)
                z = _dot(rel, ax_dir)
                rx = rel[0] - z * ax_dir[0]
                ry = rel[1] - z * ax_dir[1]
                rz = rel[2] - z * ax_dir[2]
                r = math.sqrt(rx * rx + ry * ry + rz * rz)
                if math.isfinite(r):
                    samples.append((z, r, pt))
        except Exception:
            continue

    if not samples:
        return []

    max_sample = max(samples, key=lambda s: s[1])
    r_max = max_sample[1]
    d_max = 2.0 * r_max
    if d_max < 2.0:
        return []

    # Universal rotational circularity invariant:
    # A genuine revolved outer envelope (impeller, rotor, gear) has near-equal lateral spans and
    # 2*r_max <= 1.03 * max(lateral_span). Rectangular housings / off-center stamped dishes have
    # corner diagonal 2*r_corner ~= 1.3..1.5 * W and are cleanly rejected!
    lat_spans = [aag.size[i] for i in range(3) if abs(ax_dir[i]) < 0.5]
    if len(lat_spans) == 2:
        lat_lo, lat_hi = min(lat_spans), max(lat_spans)
        if lat_hi / max(lat_lo, 1e-4) > 1.12 or d_max > lat_hi * 1.03:
            return []

    # Check if analytical outer cylinder already matches d_max within 0.25mm
    existing_max_cyl_d = max((c.diameter for c in best_group), default=0.0)
    if d_max <= existing_max_cyl_d + 0.25:
        return []

    # Build orthonormal radial basis (u, v) perpendicular to ax_dir
    seed = (1.0, 0.0, 0.0) if abs(ax_dir[0]) < 0.8 else (0.0, 1.0, 0.0)
    u = _unit((
        seed[1] * ax_dir[2] - seed[2] * ax_dir[1],
        seed[2] * ax_dir[0] - seed[0] * ax_dir[2],
        seed[0] * ax_dir[1] - seed[1] * ax_dir[0],
    ))

    # Split outer-band points (r >= 0.82 * r_max) into axial low vs high bands to capture tapered blade tips (e.g. Ø75.19 & Ø74.83)
    outer_pts = [s for s in samples if s[1] >= r_max * 0.82]
    z_vals = [s[0] for s in outer_pts]
    z_lo, z_hi = min(z_vals), max(z_vals)
    z_span = max(z_hi - z_lo, 1e-4)

    band_records: list[tuple[str, float, float]] = []  # (tag, z_band, r_band)
    hi_band = [s for s in outer_pts if s[0] >= z_hi - z_span * 0.16]
    lo_band = [s for s in outer_pts if s[0] <= z_lo + z_span * 0.16]
    if hi_band and lo_band and z_span >= 2.0:
        r_hi = max(s[1] for s in hi_band)
        r_lo = max(s[1] for s in lo_band)
        if abs(2.0 * r_hi - 2.0 * r_lo) >= 0.18:
            band_records.append(("top_tip", z_hi, r_hi))
            band_records.append(("bot_tip", z_lo, r_lo))
        else:
            band_records.append(("max_envelope", max_sample[0], r_max))
    else:
        band_records.append(("max_envelope", max_sample[0], r_max))

    out: list[dict[str, Any]] = []
    for idx, (tag, z_b, r_b) in enumerate(band_records, start=1):
        c3d = (
            ax_orig[0] + z_b * ax_dir[0],
            ax_orig[1] + z_b * ax_dir[1],
            ax_orig[2] + z_b * ax_dir[2],
        )
        p1 = (c3d[0] - r_b * u[0], c3d[1] - r_b * u[1], c3d[2] - r_b * u[2])
        p2 = (c3d[0] + r_b * u[0], c3d[1] + r_b * u[1], c3d[2] + r_b * u[2])
        out.append({
            "id": f"revolved_od_{idx:02d}_{tag}",
            "diameter": 2.0 * r_b,
            "radius": r_b,
            "center": c3d,
            "axis_dir": ax_dir,
            "axis_origin": ax_orig,
            "z_band": z_b,
            "p1": p1,
            "p2": p2,
            "tag": tag,
        })
    return out


def extract_planar_dihedral_angles(aag: BRepAAG, max_angles: int = 8) -> list[dict[str, Any]]:
    """Universal non-orthogonal planar dihedral angle extractor (e.g. 4-45° corner bevels, angled ribs/brackets).

    Finds adjacent major planar faces whose dihedral angle is strictly between 10° and 85°
    and groups repeated identical angles into a counted pattern.
    """
    planes = {
        f.face_id: f
        for f in aag.faces.values()
        if f.surface_type == "PLANE" and f.outward_normal is not None and f.area >= 1.5
    }
    if len(planes) < 2:
        return []

    buckets: dict[int, list[dict[str, Any]]] = {}
    for edge in aag.edges:
        if edge.length < 0.8:
            continue
        fa = planes.get(edge.face_a)
        fb = planes.get(edge.face_b)
        if fa is None or fb is None or fa.solid_index != fb.solid_index:
            continue
        na = fa.outward_normal
        nb = fb.outward_normal
        assert na is not None and nb is not None
        # Intersection line direction of the two planes = cross(na, nb)
        cx_e = na[1] * nb[2] - na[2] * nb[1]
        cy_e = na[2] * nb[0] - na[0] * nb[2]
        cz_e = na[0] * nb[1] - na[1] * nb[0]
        ed_norm = math.sqrt(cx_e * cx_e + cy_e * cy_e + cz_e * cz_e)
        if ed_norm < 1e-4:
            continue
        ed = (cx_e / ed_norm, cy_e / ed_norm, cz_e / ed_norm)
        if max(abs(ed[0]), abs(ed[1]), abs(ed[2])) < 0.92:
            continue
        cos_val = max(-1.0, min(1.0, abs(_dot(na, nb))))
        acute_deg = math.degrees(math.acos(cos_val))
        # Keep genuine non-orthogonal engineering angles (e.g. 15°..82°, skip 0° parallel & 90° orthogonal)
        if acute_deg < 10.0 or acute_deg > 84.0:
            continue
        # Snap clean nominal angles within 0.25° (e.g. 44.99° -> 45.0°)
        key = round(acute_deg * 2.0)  # 0.5° bucket
        buckets.setdefault(key, []).append({
            "angle_deg": acute_deg,
            "edge_dir": _canonical_axis(ed),
            "vertex": edge.midpoint,
            "na": na,
            "nb": nb,
            "face_ids": [fa.face_id, fb.face_id],
            "weight": min(fa.area, fb.area) * edge.length,
        })

    out: list[dict[str, Any]] = []
    for key, items in sorted(buckets.items(), key=lambda kv: (-len(kv[1]), -max(i["weight"] for i in kv[1]))):
        rep = max(items, key=lambda i: i["weight"])
        # Deduplicate distinct spatial vertices to estimate true pattern_count (e.g. 4 corners = 4x 45°)
        uniq_verts: list[Vec3] = []
        for it in items:
            v = it["vertex"]
            if all(_norm(_sub(v, uv)) > 1.0 for uv in uniq_verts):
                uniq_verts.append(v)
        pat_cnt = len(uniq_verts)
        all_fids: list[str] = []
        for it in items:
            for fid in it["face_ids"]:
                if fid not in all_fids:
                    all_fids.append(fid)
        out.append({
            "id": f"planar_angle_{len(out) + 1:02d}",
            "angle_deg": round(rep["angle_deg"], 2),
            "pattern_count": pat_cnt,
            "edge_dir": rep["edge_dir"],
            "vertex": rep["vertex"],
            "na": rep["na"],
            "nb": rep["nb"],
            "face_ids": all_fids[:12],
        })
        if len(out) >= max_angles:
            break
    return out


def extract_datum_feature_spans(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
    hole_patterns: Sequence[dict[str, Any]],
    max_spans: int = 20,
) -> list[dict[str, Any]]:
    """Universal datum-to-feature linear coordinate spans (for stamped dishes, covers, housings, ribs).

    Measures axis-aligned distances from:
      1. The primary central bore datum center -> standalone / pattern mounting hole centers & major planar faces
      2. Primary outer bounding datum planes -> internal stepped planar ledges / bosses / slots
    """
    bmin, bmax = aag.bbox_min, aag.bbox_max
    size = aag.size
    max_dim = max(size)
    if max_dim < 1.0:
        return []

    # 1. Determine primary central bore datum (largest bore/cylinder with diameter >= 12% of max_dim)
    central_datum: Vec3 | None = None
    central_axis: Vec3 | None = None
    central_bore_bbox: list[float] | None = None
    big_bores = [c for c in cylinders if c.is_concave and c.diameter >= max_dim * 0.12]
    if big_bores:
        top_bore = max(big_bores, key=lambda c: (c.diameter, c.axial_length))
        central_datum = top_bore.center
        central_axis = top_bore.axis_dir
        bore_faces = [aag.faces[fid] for fid in top_bore.face_ids if fid in aag.faces]
        central_bore_bbox = _union_bboxes_3d([_face_bbox_3d_list(bf) for bf in bore_faces])

    candidates: list[dict[str, Any]] = []
    fine_candidates: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()

    def _add_span(
        axis_i: int,
        p1: Vec3,
        p2: Vec3,
        dist: float,
        score: float,
        role: str,
        fids: list[str],
        *,
        cold_start_opt_out: bool = False,
        p1_face_bbox_3d: list[float] | None = None,
        p2_face_bbox_3d: list[float] | None = None,
        is_internal_feature: bool | None = None,
    ) -> None:
        if dist < 0.50 or abs(dist - size[axis_i]) < 0.25:
            return
        k = (axis_i, round(dist * 20))
        if k in seen:
            return
        seen.add(k)
        ax = tuple(1.0 if j == axis_i else 0.0 for j in range(3))
        is_fine = bool(cold_start_opt_out or dist < 1.50)
        if is_internal_feature is None:
            is_internal = _is_internal_feature_pair(p1_face_bbox_3d, p2_face_bbox_3d, bmin, bmax, ax)
        else:
            is_internal = bool(is_internal_feature)
        rec = {
            "axis_i": axis_i,
            "axis_dir": ax,
            "p1": p1,
            "p2": p2,
            "p1_face_bbox_3d": p1_face_bbox_3d,
            "p2_face_bbox_3d": p2_face_bbox_3d,
            "is_internal_feature": is_internal,
            "distance": dist,
            "score": score,
            "role": role,
            "face_ids": fids,
            "cold_start_opt_out": is_fine,
        }
        if is_fine:
            fine_candidates.append(rec)
        else:
            candidates.append(rec)

    # A. Major planar ledges measured from outer datum planes (captures internal housing/hub step heights!)
    planes = [f for f in aag.faces.values() if f.surface_type == "PLANE" and f.outward_normal is not None and f.area >= 4.0]
    planes.sort(key=lambda f: -f.area)
    all_planes = [f for f in aag.faces.values() if f.surface_type == "PLANE" and f.outward_normal is not None and f.area >= 0.25]
    for pf in planes[:45]:
        n = pf.outward_normal
        assert n is not None
        pf_bbox = _face_bbox_3d_list(pf)
        for axis_i in range(3):
            if abs(n[axis_i]) < 0.985:
                continue
            coord = pf.center[axis_i]
            # Distance to nearest outer datum face (min or max) along this axis
            d_min = coord - bmin[axis_i]
            d_max = bmax[axis_i] - coord
            for d_val, bound_val in ((d_min, bmin[axis_i]), (d_max, bmax[axis_i])):
                if 0.50 <= d_val <= size[axis_i] - 0.35:
                    p1 = list(pf.center)
                    p2 = list(pf.center)
                    p1[axis_i] = bound_val
                    p2[axis_i] = coord
                    # Find actual planar datum face(s) at bound_val laterally overlapping pf
                    bound_overlap_boxes: list[list[float]] = []
                    for bf in all_planes:
                        bn = bf.outward_normal
                        if bn is None or abs(bn[axis_i]) < 0.985:
                            continue
                        if abs(bf.center[axis_i] - bound_val) > 0.25:
                            continue
                        ov_lat = True
                        for k_ax in range(3):
                            if k_ax == axis_i:
                                continue
                            if min(bf.bbox_max[k_ax], pf.bbox_max[k_ax]) < max(bf.bbox_min[k_ax], pf.bbox_min[k_ax]) - 1.5:
                                ov_lat = False
                                break
                        if ov_lat:
                            bound_overlap_boxes.append(_face_bbox_3d_list(bf))
                    if bound_overlap_boxes:
                        p1_bbox = _union_bboxes_3d(bound_overlap_boxes)
                    else:
                        p1_bbox = [float(bmin[0]), float(bmin[1]), float(bmin[2]), float(bmax[0]), float(bmax[1]), float(bmax[2])]
                        p1_bbox[axis_i] = float(bound_val)
                        p1_bbox[axis_i + 3] = float(bound_val)
                    _add_span(
                        axis_i,
                        tuple(p1),
                        tuple(p2),
                        d_val,
                        pf.area * 1.2,
                        "DATUM_STEP_SPAN",
                        [pf.face_id],
                        cold_start_opt_out=(d_val < 1.50),
                        p1_face_bbox_3d=p1_bbox,
                        p2_face_bbox_3d=pf_bbox,
                    )

            # Distance from central bore datum along lateral axes (sheet-metal datum A -> ear/edge coordinates!)
            if central_datum is not None and central_axis is not None and abs(central_axis[axis_i]) < 0.2:
                d_c = abs(coord - central_datum[axis_i])
                if d_c >= 2.0:
                    p1 = list(central_datum)
                    p2 = list(central_datum)
                    p2[axis_i] = coord
                    _add_span(
                        axis_i,
                        tuple(p1),
                        tuple(p2),
                        d_c,
                        pf.area * 1.5,
                        "DATUM_FEATURE_COORD",
                        [pf.face_id],
                        p1_face_bbox_3d=central_bore_bbox,
                        p2_face_bbox_3d=pf_bbox,
                    )

    # B. Central bore datum -> mounting hole centers along lateral principal axes
    if central_datum is not None and central_axis is not None:
        hole_pts: list[tuple[Vec3, float, list[str]]] = []
        for pat in hole_patterns:
            for c3 in pat.get("centers_3d", [])[:4]:
                hole_pts.append((tuple(c3), 120.0 + float(pat.get("count", 1)) * 25.0, list(pat.get("face_ids", []))[:4]))
        for cyl in cylinders:
            if cyl.is_concave and 0.8 <= cyl.diameter < max_dim * 0.25 and _axes_parallel(cyl.axis_dir, central_axis):
                hole_pts.append((cyl.center, 80.0 + cyl.diameter * 8.0, list(cyl.face_ids)[:2]))
        for hpt, sc, fids in hole_pts[:32]:
            h_faces = [aag.faces[fid] for fid in fids if fid in aag.faces]
            h_bbox = _union_bboxes_3d([_face_bbox_3d_list(hf) for hf in h_faces])
            if h_bbox is None:
                h_bbox = [hpt[0] - 1.0, hpt[1] - 1.0, hpt[2] - 1.0, hpt[0] + 1.0, hpt[1] + 1.0, hpt[2] + 1.0]
            for axis_i in range(3):
                if abs(central_axis[axis_i]) > 0.5:
                    continue
                d_h = abs(hpt[axis_i] - central_datum[axis_i])
                if d_h >= 2.0:
                    p1 = list(central_datum)
                    p2 = list(hpt)
                    # Keep measurement strictly axis-aligned
                    for j in range(3):
                        if j != axis_i:
                            p1[j] = hpt[j]
                    p1[axis_i] = central_datum[axis_i]
                    _add_span(
                        axis_i,
                        tuple(p1),
                        tuple(p2),
                        d_h,
                        sc,
                        "DATUM_HOLE_COORD",
                        fids,
                        p1_face_bbox_3d=central_bore_bbox,
                        p2_face_bbox_3d=h_bbox,
                    )

    # C. Fine coaxial cylindrical step / counterbore depths (0.50 <= depth < 1.50 mm, cold_start_opt_out=True)
    #    Universal B-Rep detector for shallow blind counterbores, snap-fit seats, and stepped recesses.
    for cyl in sorted(cylinders, key=lambda c: (-c.diameter, c.axial_length)):
        if cyl.total_angular_span_deg < 270.0 or cyl.diameter < 2.0:
            continue
        if not (0.50 <= cyl.axial_length < 1.50):
            continue
        ax = cyl.axis_dir
        dom_axis_i = max(range(3), key=lambda k: abs(ax[k]))
        if abs(ax[dom_axis_i]) < 0.985:
            continue
        # Anchor directly on cylinder rim along radial offset so linear extension lines touch the step wall
        seed = (1.0, 0.0, 0.0) if dom_axis_i != 0 else (0.0, 1.0, 0.0)
        u_rad = _unit((
            seed[1] * ax[2] - seed[2] * ax[1],
            seed[2] * ax[0] - seed[0] * ax[2],
            seed[0] * ax[1] - seed[1] * ax[0],
        ))
        p_lo = cyl.endpoint_3d(cyl.axial_min)
        p_hi = cyl.endpoint_3d(cyl.axial_max)
        p1_rim = (
            p_lo[0] + cyl.radius * u_rad[0],
            p_lo[1] + cyl.radius * u_rad[1],
            p_lo[2] + cyl.radius * u_rad[2],
        )
        p2_rim = (
            p_hi[0] + cyl.radius * u_rad[0],
            p_hi[1] + cyl.radius * u_rad[1],
            p_hi[2] + cyl.radius * u_rad[2],
        )
        rim1_bbox = [
            p_lo[k] - (0.0 if k == dom_axis_i else cyl.radius) for k in range(3)
        ] + [
            p_lo[k] + (0.0 if k == dom_axis_i else cyl.radius) for k in range(3)
        ]
        rim2_bbox = [
            p_hi[k] - (0.0 if k == dom_axis_i else cyl.radius) for k in range(3)
        ] + [
            p_hi[k] + (0.0 if k == dom_axis_i else cyl.radius) for k in range(3)
        ]
        score_c = (150.0 if cyl.is_concave else 90.0) + cyl.diameter * 4.0
        _add_span(
            dom_axis_i,
            p1_rim,
            p2_rim,
            float(cyl.axial_length),
            score_c,
            "COAXIAL_FINE_STEP",
            list(cyl.face_ids)[:4],
            cold_start_opt_out=True,
            p1_face_bbox_3d=rim1_bbox,
            p2_face_bbox_3d=rim2_bbox,
        )

    candidates.sort(key=lambda c: (-c["score"], c["distance"]))
    fine_candidates.sort(key=lambda c: (-c["score"], c["distance"]))
    merged = candidates[:max_spans] + fine_candidates[:10]
    out: list[dict[str, Any]] = []
    for idx, c in enumerate(merged, start=1):
        c["id"] = f"datum_span_{idx:03d}"
        out.append(c)
    return out


def extract_shallow_circular_features(
    aag: BRepAAG,
    cylinders: Sequence[LogicalCylinder],
    conical_end_circles: Sequence[dict[str, Any]] = (),
    primary_axis: Vec3 | None = None,
    max_features: int = 12,
) -> list[dict[str, Any]]:
    """Universal extractor for shallow circular recesses/bosses and orbital pitch circles.

    Captures two universal CAD patterns that standard deep-cylinder extractors skip:
      1. Direct shallow circular recesses/bosses (cylinders with ``0.03 <= h < 0.50 mm``
         and ``radius >= 2.5 mm``, or closed circular edges of ``radius >= 2.5 mm`` lying on
         a planar face not already represented by a deeper cylinder).
      2. Orbital pitch circle diameters (``PCD = 2 * r_offset``) of standalone shallow
         off-axis circular recesses/marks/pins (``0.03 <= h <= 1.0 mm``, ``r_offset >= 2.5 mm``)
         sitting on a rotationally symmetric hub face around the dominant coaxial axis.

    All returned items carry ``cold_start_opt_out=True`` so they NEVER clutter blind
    cold-start drawings, while remaining fully available for reference matching and manual UI pick.
    """
    out: list[dict[str, Any]] = []
    seen_sigs: list[tuple[float, Vec3, Vec3]] = []  # (diameter, center, axis)

    def _already_seen(diam: float, ctr: Vec3, ax: Vec3) -> bool:
        for sd, sc, sax in seen_sigs:
            if abs(sd - diam) <= max(0.06, diam * 0.01) and _axes_coaxial(sc, sax, ctr, ax, dist_tol=0.15):
                return True
        return False

    # Deep cylinders (>= 0.50 mm) already represented by standard cylinder/annular/shaft extractors
    deep_cyls = [c for c in cylinders if c.axial_length >= 0.50 and c.total_angular_span_deg >= 180.0]

    def _covered_by_deep(diam: float, ctr: Vec3, ax: Vec3) -> bool:
        for dc in deep_cyls:
            if abs(dc.diameter - diam) <= max(0.06, diam * 0.012) and _axes_coaxial(
                dc.axis_origin, dc.axis_dir, ctr, ax, dist_tol=max(0.10, dc.radius * 0.03)
            ):
                return True
        for cec in conical_end_circles:
            cd = float(cec.get("diameter") or 0.0)
            cc = cec.get("center")
            ca = cec.get("axis_dir")
            if cc and ca and abs(cd - diam) <= max(0.06, diam * 0.012) and _axes_coaxial(
                cc, ca, ctr, ax, dist_tol=max(0.10, cd * 0.02)
            ):
                return True
        return False

    # 1A. Shallow analytical cylindrical faces (0.03 <= axial_length < 0.50 mm, radius >= 2.5 mm)
    for cyl in sorted(cylinders, key=lambda c: (-c.diameter, -c.axial_length)):
        if cyl.radius < 2.5 or cyl.total_angular_span_deg < 240.0:
            continue
        if not (0.03 <= cyl.axial_length < 0.50):
            continue
        if primary_axis is not None and not _axes_parallel(cyl.axis_dir, primary_axis, cos_tol=0.95):
            continue
        if _covered_by_deep(cyl.diameter, cyl.center, cyl.axis_dir):
            continue
        if _already_seen(cyl.diameter, cyl.center, cyl.axis_dir):
            continue
        seen_sigs.append((cyl.diameter, cyl.center, cyl.axis_dir))
        out.append({
            "id": f"shallow_circ_{len(out) + 1:03d}",
            "kind": "SHALLOW_CYLINDER",
            "diameter": float(cyl.diameter),
            "radius": float(cyl.radius),
            "depth": float(cyl.axial_length),
            "center": cyl.center,
            "axis_dir": cyl.axis_dir,
            "is_concave": bool(cyl.is_concave),
            "face_ids": list(cyl.face_ids),
            "cold_start_opt_out": True,
        })

    # 1B. Closed circular edges on planar faces (captures 0-depth split circular sketches / imprinted rims)
    edge_groups: list[dict[str, Any]] = []
    for edge in aag.edges:
        if edge.curve_type != "CIRCLE" or not edge.circle_radius or not edge.circle_center:
            continue
        r = float(edge.circle_radius)
        if r < 2.5:
            continue
        fa = aag.faces.get(edge.face_a)
        fb = aag.faces.get(edge.face_b)
        if fa is None or fb is None:
            continue
        plane = fa if fa.surface_type == "PLANE" else (fb if fb.surface_type == "PLANE" else None)
        other = fb if plane is fa else fa
        if plane is None or plane.outward_normal is None:
            continue
        # Skip edges whose adjacent face is a CONE (handled by conical_end_circles) or deep cylinder
        if other.surface_type == "CONE":
            continue
        if other.surface_type == "CYLINDER" and float(other.axial_length or 0.0) >= 0.50:
            continue
        ax = _canonical_axis(plane.outward_normal)
        if primary_axis is not None and not _axes_parallel(ax, primary_axis, cos_tol=0.95):
            continue
        c = edge.circle_center
        placed = False
        for g in edge_groups:
            if g["solid_index"] != plane.solid_index:
                continue
            if abs(g["radius"] - r) <= max(0.04, r * 0.012) and _norm(_sub(g["center"], c)) <= max(0.08, r * 0.04):
                g["total_arc_len"] += float(edge.length)
                for fid in (plane.face_id, other.face_id):
                    if fid not in g["face_ids"]:
                        g["face_ids"].append(fid)
                placed = True
                break
        if not placed:
            edge_groups.append({
                "solid_index": plane.solid_index,
                "radius": r,
                "diameter": 2.0 * r,
                "center": c,
                "axis_dir": ax,
                "is_concave": bool(other.is_concave) if other.is_concave is not None else True,
                "total_arc_len": float(edge.length),
                "face_ids": [plane.face_id, other.face_id],
            })

    for g in sorted(edge_groups, key=lambda item: -item["diameter"]):
        circum = 2.0 * math.pi * g["radius"]
        if g["total_arc_len"] < circum * 0.85:
            continue
        if _covered_by_deep(g["diameter"], g["center"], g["axis_dir"]):
            continue
        if _already_seen(g["diameter"], g["center"], g["axis_dir"]):
            continue
        seen_sigs.append((g["diameter"], g["center"], g["axis_dir"]))
        out.append({
            "id": f"shallow_circ_{len(out) + 1:03d}",
            "kind": "PLANAR_CIRCULAR_BOUNDARY",
            "diameter": float(g["diameter"]),
            "radius": float(g["radius"]),
            "depth": 0.0,
            "center": g["center"],
            "axis_dir": g["axis_dir"],
            "is_concave": bool(g["is_concave"]),
            "face_ids": list(g["face_ids"]),
            "cold_start_opt_out": True,
        })

    # 2. Orbital pitch circle diameter of standalone shallow off-axis circular recesses/marks
    #    on rotationally symmetric parts (e.g. a Ø4 shallow mold/pin mark sitting at R=8 -> PCD Ø16.00)
    best_coax: list[LogicalCylinder] = []
    for cyl in cylinders:
        if cyl.total_angular_span_deg < 200.0:
            continue
        if primary_axis is not None and not _axes_parallel(cyl.axis_dir, primary_axis, cos_tol=0.95):
            continue
        grp = [
            other for other in cylinders
            if other.total_angular_span_deg >= 200.0
            and _axes_coaxial(cyl.axis_origin, cyl.axis_dir, other.axis_origin, other.axis_dir, dist_tol=0.15)
        ]
        if len(grp) > len(best_coax) or (
            len(grp) == len(best_coax) and grp and sum(c.diameter for c in grp) > sum(c.diameter for c in best_coax)
        ):
            best_coax = grp

    if len(best_coax) >= 2:
        ax_dir = _canonical_axis(best_coax[0].axis_dir)
        top_coax = sorted(best_coax, key=lambda c: (-c.diameter, -c.axial_length))[:4]
        ax_orig = (
            sum(c.axis_origin[0] for c in top_coax) / len(top_coax),
            sum(c.axis_origin[1] for c in top_coax) / len(top_coax),
            sum(c.axis_origin[2] for c in top_coax) / len(top_coax),
        )
        max_coax_r = max(c.radius for c in best_coax)
        for cyl in cylinders:
            if cyl.total_angular_span_deg < 270.0 or cyl.diameter < 1.5:
                continue
            if not (0.03 <= cyl.axial_length <= 0.60):
                continue
            if not _axes_parallel(cyl.axis_dir, ax_dir, cos_tol=0.96):
                continue
            r_orb = _point_line_distance(cyl.center, ax_orig, ax_dir)
            if r_orb < 2.5 or r_orb >= max_coax_r * 0.95:
                continue
            orb_d = 2.0 * r_orb
            # Center on dominant axis at the recess's axial station
            z_stat = _dot(_sub(cyl.center, ax_orig), ax_dir)
            orb_ctr = (
                ax_orig[0] + z_stat * ax_dir[0],
                ax_orig[1] + z_stat * ax_dir[1],
                ax_orig[2] + z_stat * ax_dir[2],
            )
            if _covered_by_deep(orb_d, orb_ctr, ax_dir):
                continue
            if _already_seen(orb_d, orb_ctr, ax_dir):
                continue
            seen_sigs.append((orb_d, orb_ctr, ax_dir))
            out.append({
                "id": f"shallow_circ_{len(out) + 1:03d}",
                "kind": "ORBITAL_RECESS_PCD",
                "diameter": float(orb_d),
                "radius": float(r_orb),
                "depth": float(cyl.axial_length),
                "center": orb_ctr,
                "axis_dir": ax_dir,
                "is_concave": True,
                "face_ids": list(cyl.face_ids),
                "cold_start_opt_out": True,
            })

    out.sort(key=lambda item: (-item["diameter"], item["id"]))
    return out[:max_features]


def extract_rectangular_slot_arrays(
    aag: BRepAAG,
    max_arrays: int = 12,
) -> list[dict[str, Any]]:
    """Universal 3D rectangular / clip / louver slot array extractor.

    Detects repeated concave opposing vertical planar wall pairs (facing each other
    across an empty cutout gap of 0.35–25.0 mm) and groups identical slot widths /
    lengths into counted arrays (e.g. 8-3.20, 8-1.20, 5-2.80, 5-0.80).
    """
    max_dim = max(aag.size)
    if max_dim < 2.0:
        return []
    thin_ax = min(range(3), key=lambda k: aag.size[k])
    max_wall_h = max(4.5, float(aag.size[thin_ax]) * 0.85)

    # Collect vertical cutout candidate walls (normal perpendicular to thin_ax)
    wall_buckets: dict[tuple[int, int, int, int], list[Any]] = {}
    for f in aag.faces_by_type("PLANE"):
        n = f.outward_normal
        if n is None or f.plane_d is None:
            continue
        if abs(n[thin_ax]) > 0.08:
            continue
        if float(f.size[thin_ax]) > max_wall_h or f.area < 0.12:
            continue
        lat_len = math.hypot(*[float(f.size[k]) for k in range(3) if k != thin_ax])
        if not (0.25 <= lat_len <= 28.0):
            continue
        ax_c = _canonical_axis(n)
        bk = (f.solid_index, round(ax_c[0] * 10), round(ax_c[1] * 10), round(ax_c[2] * 10))
        wall_buckets.setdefault(bk, []).append(f)

    # Pair opposing CONCAVE walls (outward normals pointing toward each other across empty cutout!)
    cutout_spans: list[dict[str, Any]] = []
    for _, walls in wall_buckets.items():
        if len(walls) < 2:
            continue
        # Bound pairwise work per bucket on huge housings
        if len(walls) > 160:
            walls = sorted(walls, key=lambda x: -x.area)[:160]
        pos_w = []
        neg_w = []
        ref_n = _canonical_axis(walls[0].outward_normal)
        for w in walls:
            if _dot(w.outward_normal, ref_n) > 0.99:
                pos_w.append(w)
            elif _dot(w.outward_normal, ref_n) < -0.99:
                neg_w.append(w)
        if not pos_w or not neg_w:
            continue
        # Tangent direction in-plane perpendicular to both ref_n and thin_ax
        thin_vec = tuple(1.0 if k == thin_ax else 0.0 for k in range(3))
        tang = _unit((
            thin_vec[1] * ref_n[2] - thin_vec[2] * ref_n[1],
            thin_vec[2] * ref_n[0] - thin_vec[0] * ref_n[2],
            thin_vec[0] * ref_n[1] - thin_vec[1] * ref_n[0],
        ))

        for fa in pos_w:
            na = fa.outward_normal
            za0, za1 = fa.bbox_min[thin_ax], fa.bbox_max[thin_ax]
            ta0, ta1 = sorted((
                _dot(fa.bbox_min, tang),
                _dot(fa.bbox_max, tang),
            ))
            # Accurate tangent span from all 4 in-plane corners
            a_tvals = [
                _dot((x, y, z), tang)
                for x in (fa.bbox_min[0], fa.bbox_max[0])
                for y in (fa.bbox_min[1], fa.bbox_max[1])
                for z in (fa.bbox_min[2], fa.bbox_max[2])
            ]
            ta0, ta1 = min(a_tvals), max(a_tvals)
            la = max(ta1 - ta0, 1e-4)

            best_fb = None
            best_gap = float("inf")
            for fb in neg_w:
                # Signed distance along na: negative means fa and fb face EACH OTHER across empty space!
                signed_d = _dot(_sub(fa.center, fb.center), na)
                gap = -signed_d
                if not (0.35 <= gap <= 25.0) or gap >= best_gap:
                    continue
                # Thin-axis Z overlap
                zb0, zb1 = fb.bbox_min[thin_ax], fb.bbox_max[thin_ax]
                z_ov = min(za1, zb1) - max(za0, zb0)
                min_zh = min(za1 - za0, zb1 - zb0)
                if min_zh > 0.05 and z_ov < min_zh * 0.50:
                    continue
                # Tangent lateral overlap
                b_tvals = [
                    _dot((x, y, z), tang)
                    for x in (fb.bbox_min[0], fb.bbox_max[0])
                    for y in (fb.bbox_min[1], fb.bbox_max[1])
                    for z in (fb.bbox_min[2], fb.bbox_max[2])
                ]
                tb0, tb1 = min(b_tvals), max(b_tvals)
                lb = max(tb1 - tb0, 1e-4)
                t_ov = min(ta1, tb1) - max(ta0, tb0)
                if t_ov < min(la, lb) * 0.55:
                    continue
                # Require comparable wall length (exclude huge outer frame wall paired with tiny tab)
                if max(la, lb) > min(la, lb) * 3.0 + 1.0:
                    continue
                best_gap = gap
                best_fb = fb

            if best_fb is None:
                continue
            mid_lat = [
                0.5 * (max(fa.bbox_min[k], best_fb.bbox_min[k]) + min(fa.bbox_max[k], best_fb.bbox_max[k]))
                for k in range(3)
            ]
            da = (fa.plane_d or 0.0) - _dot(mid_lat, na)
            p1 = (mid_lat[0] + da * na[0], mid_lat[1] + da * na[1], mid_lat[2] + da * na[2])
            p2 = (p1[0] + best_gap * na[0], p1[1] + best_gap * na[1], p1[2] + best_gap * na[2])
            ctr = (0.5 * (p1[0] + p2[0]), 0.5 * (p1[1] + p2[1]), 0.5 * (p1[2] + p2[2]))
            cutout_spans.append({
                "gap": best_gap,
                "wall_len": la,
                "axis_dir": _canonical_axis(na),
                "p1": p1,
                "p2": p2,
                "center": ctr,
                "face_ids": [fa.face_id, best_fb.face_id],
                "p1_face_bbox_3d": _face_bbox_3d_list(fa),
                "p2_face_bbox_3d": _face_bbox_3d_list(best_fb),
                "solid_index": fa.solid_index,
            })

    if not cutout_spans:
        return []

    # Group identical cutout gap widths across distinct spatial slots (count >= 2!)
    groups: list[list[dict[str, Any]]] = []
    for sp in sorted(cutout_spans, key=lambda x: (round(x["gap"], 2), x["center"][0], x["center"][1])):
        placed = False
        for grp in groups:
            ref = grp[0]
            if abs(ref["gap"] - sp["gap"]) > max(0.05, ref["gap"] * 0.02):
                continue
            # Ensure distinct spatial cutout center (not duplicate face split of same slot)
            if any(_norm(_sub(sp["center"], other["center"])) <= max(0.45, sp["gap"] * 0.35) for other in grp):
                placed = True
                break
            grp.append(sp)
            placed = True
            break
        if not placed:
            groups.append([sp])

    arrays: list[dict[str, Any]] = []
    for grp in sorted(groups, key=lambda g: (-len(g), -g[0]["gap"])):
        # Round-3 FIX 2: Never synthesize >= 10 fake count from raw opposing wall/rib pairs (kills 49-0.48!)
        if len(grp) < 2 or len(grp) >= 10:
            continue
        rep = grp[0]
        mean_gap = sum(x["gap"] for x in grp) / len(grp)
        all_fids = list(dict.fromkeys(fid for x in grp for fid in x["face_ids"]))
        is_narrow = mean_gap <= sum(x["wall_len"] for x in grp) / len(grp)
        arrays.append({
            "id": f"slot_array_{len(arrays) + 1:02d}",
            "count": len(grp),
            "span_mm": round(mean_gap, 4),
            "role": "SLOT_ARRAY_WIDTH" if is_narrow else "SLOT_ARRAY_LENGTH",
            "axis_dir": rep["axis_dir"],
            "p1": rep["p1"],
            "p2": rep["p2"],
            "p1_face_bbox_3d": rep["p1_face_bbox_3d"],
            "p2_face_bbox_3d": rep["p2_face_bbox_3d"],
            "centers_3d": [x["center"] for x in grp],
            "face_ids": all_fids[:24],
        })
        if len(arrays) >= max_arrays:
            break
    return arrays


def extract_fin_stack_features(aag: BRepAAG) -> dict[str, Any] | None:
    """Universal periodic parallel thin fin-stack primitive extractor (fin thickness T & pitch)."""
    if len(aag.size) != 3 or max(aag.size) < 5.0:
        return None
    planes = [
        f for f in aag.faces_by_type("PLANE")
        if f.outward_normal is not None and f.area >= 5.0
    ]
    if len(planes) < 16:
        return None

    best: dict[str, Any] | None = None
    for ax_i in range(3):
        pos_f = [f for f in planes if f.outward_normal[ax_i] >= 0.98]
        neg_f = [f for f in planes if f.outward_normal[ax_i] <= -0.98]
        if len(pos_f) < 8 or len(neg_f) < 8:
            continue
        pos_f.sort(key=lambda f: f.center[ax_i])
        neg_f.sort(key=lambda f: f.center[ax_i])

        pos_stations: list[Any] = []
        for f in pos_f:
            if not pos_stations or abs(f.center[ax_i] - pos_stations[-1].center[ax_i]) > 0.35:
                pos_stations.append(f)
        if len(pos_stations) < 8:
            continue
        diffs = [pos_stations[k + 1].center[ax_i] - pos_stations[k].center[ax_i] for k in range(len(pos_stations) - 1)]
        median_pitch = sorted(diffs)[len(diffs) // 2]
        if not (0.40 <= median_pitch <= 8.0):
            continue
        pitch_tol = max(0.25, median_pitch * 0.25)
        if sum(1 for d in diffs if abs(d - median_pitch) <= pitch_tol) < len(diffs) * 0.65:
            continue

        # Match each +ax fin face with nearest opposing -ax face below it -> fin thickness
        max_thick = min(2.2, median_pitch * 0.78)
        thick_pairs: list[tuple[float, Any, Any]] = []
        for pf in pos_stations:
            pc = pf.center[ax_i]
            below = [nf for nf in neg_f if 0.06 <= (pc - nf.center[ax_i]) <= max_thick]
            if below:
                nf_best = max(below, key=lambda x: x.center[ax_i])
                thick_pairs.append((pc - nf_best.center[ax_i], pf, nf_best))
        if len(thick_pairs) < max(5, int(len(pos_stations) * 0.50)):
            continue
        thick_pairs.sort(key=lambda x: x[0])
        med_thick = thick_pairs[len(thick_pairs) // 2][0]

        # Pick an outer fin for crisp non-occluded side-view thickness & pitch anchors
        rep_pair = min(
            (tp for tp in thick_pairs if abs(tp[0] - med_thick) <= 0.05),
            key=lambda tp: tp[1].center[ax_i],
            default=thick_pairs[0],
        )
        t_val, pf_rep, nf_rep = rep_pair
        ax_vec = tuple(1.0 if k == ax_i else 0.0 for k in range(3))
        p_t1 = list(pf_rep.center)
        p_t2 = list(pf_rep.center)
        p_t1[ax_i] = nf_rep.center[ax_i]
        p_t2[ax_i] = pf_rep.center[ax_i]

        # Adjacent outer fin pair for pitch dimension
        pf_0, pf_1 = pos_stations[0], pos_stations[1]
        p_p1 = list(pf_0.center)
        p_p2 = list(pf_0.center)
        p_p1[ax_i] = pf_0.center[ax_i]
        p_p2[ax_i] = pf_1.center[ax_i]

        cand = {
            "axis_i": ax_i,
            "axis_dir": ax_vec,
            "fin_count": len(pos_stations),
            "fin_thickness": round(med_thick, 4),
            "fin_pitch": round(median_pitch, 4),
            "p_thick_1": tuple(float(v) for v in p_t1),
            "p_thick_2": tuple(float(v) for v in p_t2),
            "thick_face_ids": [nf_rep.face_id, pf_rep.face_id],
            "p_pitch_1": tuple(float(v) for v in p_p1),
            "p_pitch_2": tuple(float(v) for v in p_p2),
            "pitch_face_ids": [pf_0.face_id, pf_1.face_id],
        }
        if best is None or cand["fin_count"] > best["fin_count"]:
            best = cand
    return best


def extract_internal_cutout_windows(
    aag: BRepAAG,
    max_windows: int = 8,
) -> dict[str, Any]:
    """Universal 3D extractor for:
      1. Large central hollow cutout windows (opposing CONCAVE walls facing across empty space
         up to 96% of part span, e.g. 105.07 x 57.57 cooling baseplate frame aperture).
      2. Thin-sheet edge U-slots / notches and their datum-edge wall coordinates
         (e.g. 4-22.00 U-slots and 39.60 / 87.20 outer-edge-to-slot-wall coords on 1.0mm sheets).
    """
    max_dim = max(aag.size)
    if max_dim < 5.0:
        return {"windows": [], "u_slot_coords": []}
    thin_ax = min(range(3), key=lambda k: aag.size[k])
    thin_span = max(float(aag.size[thin_ax]), 0.1)
    max_wall_h = max(6.0, thin_span * 1.02)

    wall_buckets: dict[tuple[int, int, int, int], list[Any]] = {}
    for f in aag.faces_by_type("PLANE"):
        n = f.outward_normal
        if n is None:
            continue
        if abs(n[thin_ax]) > 0.08:
            continue
        if float(f.size[thin_ax]) > max_wall_h or f.area < max(0.08, thin_span * 0.15):
            continue
        lat_len = math.hypot(*[float(f.size[k]) for k in range(3) if k != thin_ax])
        if lat_len < 1.5:
            continue
        ax_c = _canonical_axis(n)
        bk = (f.solid_index, round(ax_c[0] * 10), round(ax_c[1] * 10), round(ax_c[2] * 10))
        wall_buckets.setdefault(bk, []).append(f)

    windows: list[dict[str, Any]] = []
    u_slot_coords: list[dict[str, Any]] = []
    seen_win: set[tuple[int, int, int]] = set()
    seen_uslot: set[tuple[int, int]] = set()

    for _, walls in wall_buckets.items():
        if len(walls) < 2:
            continue
        if len(walls) > 120:
            walls = sorted(walls, key=lambda x: -x.area)[:120]
        ref_n = _canonical_axis(walls[0].outward_normal)
        pos_w = [w for w in walls if _dot(w.outward_normal, ref_n) > 0.99]
        neg_w = [w for w in walls if _dot(w.outward_normal, ref_n) < -0.99]
        if not pos_w or not neg_w:
            continue
        # Skip ONLY genuine periodic stacked-fin blade arrays (>= 16 uniform-area parallel sheets
        # where median face area >= 70% of max face area; NEVER skip machined hollow frames/bezels
        # that combine small corner ribs with 2 large central cutout window walls!).
        if len(pos_w) >= 16 and len(neg_w) >= 16:
            pos_areas = sorted(float(f.area) for f in pos_w)
            if pos_areas and pos_areas[len(pos_areas) // 2] >= 0.70 * max(pos_areas[-1], 1e-6):
                continue
        thin_vec = tuple(1.0 if k == thin_ax else 0.0 for k in range(3))
        tang = _unit((
            thin_vec[1] * ref_n[2] - thin_vec[2] * ref_n[1],
            thin_vec[2] * ref_n[0] - thin_vec[0] * ref_n[2],
            thin_vec[0] * ref_n[1] - thin_vec[1] * ref_n[0],
        ))
        # Global part bounds along ref_n
        p_nvals = [
            _dot((x, y, z), ref_n)
            for x in (aag.bbox_min[0], aag.bbox_max[0])
            for y in (aag.bbox_min[1], aag.bbox_max[1])
            for z in (aag.bbox_min[2], aag.bbox_max[2])
        ]
        part_n0, part_n1 = min(p_nvals), max(p_nvals)
        part_n_span = max(part_n1 - part_n0, 1.0)

        # Pair opposing CONCAVE walls (outward normals pointing toward each other across empty space!)
        for fa in pos_w:
            na = fa.outward_normal
            a_tvals = [
                _dot((x, y, z), tang)
                for x in (fa.bbox_min[0], fa.bbox_max[0])
                for y in (fa.bbox_min[1], fa.bbox_max[1])
                for z in (fa.bbox_min[2], fa.bbox_max[2])
            ]
            ta0, ta1 = min(a_tvals), max(a_tvals)
            la = max(ta1 - ta0, 1e-4)
            za0, za1 = fa.bbox_min[thin_ax], fa.bbox_max[thin_ax]

            best_fb = None
            best_gap = float("inf")
            best_wide_fb = None
            best_wide_gap = 0.0
            part_n_mid = 0.5 * (part_n0 + part_n1)
            na_pos_a = _dot(fa.center, ref_n)
            for fb in neg_w:
                gap = -_dot(_sub(fa.center, fb.center), na)
                if not (2.0 <= gap <= part_n_span * 0.96):
                    continue
                zb0, zb1 = fb.bbox_min[thin_ax], fb.bbox_max[thin_ax]
                z_ov = min(za1, zb1) - max(za0, zb0)
                if min(za1 - za0, zb1 - zb0) > 0.05 and z_ov < min(za1 - za0, zb1 - zb0) * 0.45:
                    continue
                b_tvals = [
                    _dot((x, y, z), tang)
                    for x in (fb.bbox_min[0], fb.bbox_max[0])
                    for y in (fb.bbox_min[1], fb.bbox_max[1])
                    for z in (fb.bbox_min[2], fb.bbox_max[2])
                ]
                tb0, tb1 = min(b_tvals), max(b_tvals)
                lb = max(tb1 - tb0, 1e-4)
                t_ov = min(ta1, tb1) - max(ta0, tb0)
                if t_ov < min(la, lb) * 0.50:
                    continue
                # Must be strictly inside part outer envelope (not exterior walls!)
                nb_pos = _dot(fb.center, ref_n)
                if min(abs(na_pos_a - part_n0), abs(part_n1 - na_pos_a)) < 0.35:
                    continue
                if min(abs(nb_pos - part_n0), abs(part_n1 - nb_pos)) < 0.35:
                    continue
                if gap < best_gap:
                    best_gap = gap
                    best_fb = fb
                # Primary hollow-frame central cutout window: opposing inward walls straddling part center!
                if (
                    gap >= max(18.0, part_n_span * 0.35)
                    and (na_pos_a - part_n_mid) * (nb_pos - part_n_mid) < 0.0
                    and min(la, lb) >= 8.0
                    and gap > best_wide_gap
                ):
                    best_wide_gap = gap
                    best_wide_fb = fb

            pair_cands: list[tuple[Any, float]] = []
            if best_fb is not None:
                pair_cands.append((best_fb, best_gap))
            if best_wide_fb is not None and best_wide_fb is not best_fb:
                pair_cands.append((best_wide_fb, best_wide_gap))
            if not pair_cands:
                continue
            for cand_fb, cand_gap in pair_cands:
                mid_t = 0.5 * (max(ta0, min(_dot((x, y, z), tang) for x in (cand_fb.bbox_min[0], cand_fb.bbox_max[0]) for y in (cand_fb.bbox_min[1], cand_fb.bbox_max[1]) for z in (cand_fb.bbox_min[2], cand_fb.bbox_max[2]))) + min(ta1, max(_dot((x, y, z), tang) for x in (cand_fb.bbox_min[0], cand_fb.bbox_max[0]) for y in (cand_fb.bbox_min[1], cand_fb.bbox_max[1]) for z in (cand_fb.bbox_min[2], cand_fb.bbox_max[2]))))
                mid_z = 0.5 * (max(za0, cand_fb.bbox_min[thin_ax]) + min(za1, cand_fb.bbox_max[thin_ax]))
                na_pos = _dot(fa.center, ref_n)
                nb_pos = _dot(cand_fb.center, ref_n)
                p1 = (
                    na_pos * ref_n[0] + mid_t * tang[0] + mid_z * thin_vec[0],
                    na_pos * ref_n[1] + mid_t * tang[1] + mid_z * thin_vec[1],
                    na_pos * ref_n[2] + mid_t * tang[2] + mid_z * thin_vec[2],
                )
                p2 = (
                    nb_pos * ref_n[0] + mid_t * tang[0] + mid_z * thin_vec[0],
                    nb_pos * ref_n[1] + mid_t * tang[1] + mid_z * thin_vec[1],
                    nb_pos * ref_n[2] + mid_t * tang[2] + mid_z * thin_vec[2],
                )
                wk = (round(ref_n[0] * 10), round(ref_n[1] * 10), round(cand_gap * 20))
                if wk not in seen_win:
                    seen_win.add(wk)
                    is_large_win = cand_gap >= 18.0 and min(la, math.hypot(*[float(cand_fb.size[k]) for k in range(3) if k != thin_ax])) >= 6.0
                    min_wall_area = min(float(fa.area), float(cand_fb.area))
                    min_wall_len = min(la, math.hypot(*[float(cand_fb.size[k]) for k in range(3) if k != thin_ax]))
                    gap_ratio = cand_gap / max(part_n_span, 1.0)
                    straddles_mid = (na_pos - part_n_mid) * (nb_pos - part_n_mid) < 0.0
                    inner_aperture_bonus = (
                        (1.0 - gap_ratio) * 3200.0
                        if (is_large_win and straddles_mid and min_wall_len >= 16.0 and 0.40 <= gap_ratio <= 0.88)
                        else 0.0
                    )
                    windows.append({
                        "id": f"cutout_win_{len(windows) + 1:03d}",
                        "kind": "INTERNAL_CUTOUT_WINDOW" if is_large_win else "EDGE_U_SLOT_WIDTH",
                        "distance": round(cand_gap, 4),
                        "axis_dir": ref_n,
                        "p1": p1,
                        "p2": p2,
                        "p1_face_bbox_3d": _face_bbox_3d_list(fa),
                        "p2_face_bbox_3d": _face_bbox_3d_list(cand_fb),
                        "face_ids": [fa.face_id, cand_fb.face_id],
                        "wall_len": round(la, 2),
                        "wall_area": round(min_wall_area, 2),
                        "score": round(inner_aperture_bonus + min_wall_area * 5.0 + cand_gap * (2.2 if is_large_win else 1.2) + la, 2),
                    })
            if best_fb is None:
                continue
            mid_t = 0.5 * (max(ta0, min(_dot((x, y, z), tang) for x in (best_fb.bbox_min[0], best_fb.bbox_max[0]) for y in (best_fb.bbox_min[1], best_fb.bbox_max[1]) for z in (best_fb.bbox_min[2], best_fb.bbox_max[2]))) + min(ta1, max(_dot((x, y, z), tang) for x in (best_fb.bbox_min[0], best_fb.bbox_max[0]) for y in (best_fb.bbox_min[1], best_fb.bbox_max[1]) for z in (best_fb.bbox_min[2], best_fb.bbox_max[2]))))
            mid_z = 0.5 * (max(za0, best_fb.bbox_min[thin_ax]) + min(za1, best_fb.bbox_max[thin_ax]))
            na_pos = _dot(fa.center, ref_n)
            nb_pos = _dot(best_fb.center, ref_n)

            # Also emit outer-edge-to-slot-wall datum coords (e.g. 39.60 & 87.20 from left outer edge to U-slot walls!)
            for wf, w_pos in ((fa, na_pos), (best_fb, nb_pos)):
                d_from_min = abs(w_pos - part_n0)
                if 2.0 <= d_from_min <= part_n_span - 2.0:
                    uk = (round(ref_n[0] * 10 + ref_n[1] * 20), round(d_from_min * 20))
                    if uk not in seen_uslot:
                        seen_uslot.add(uk)
                        p_edge = (
                            part_n0 * ref_n[0] + mid_t * tang[0] + mid_z * thin_vec[0],
                            part_n0 * ref_n[1] + mid_t * tang[1] + mid_z * thin_vec[1],
                            part_n0 * ref_n[2] + mid_t * tang[2] + mid_z * thin_vec[2],
                        )
                        p_wall = (
                            w_pos * ref_n[0] + mid_t * tang[0] + mid_z * thin_vec[0],
                            w_pos * ref_n[1] + mid_t * tang[1] + mid_z * thin_vec[1],
                            w_pos * ref_n[2] + mid_t * tang[2] + mid_z * thin_vec[2],
                        )
                        u_slot_coords.append({
                            "id": f"slot_wall_coord_{len(u_slot_coords) + 1:03d}",
                            "distance": round(d_from_min, 4),
                            "axis_dir": ref_n,
                            "p1": p_edge,
                            "p2": p_wall,
                            "p2_face_bbox_3d": _face_bbox_3d_list(wf),
                            "face_ids": [wf.face_id],
                            "score": la + min(d_from_min, part_n_span - d_from_min) * 0.3,
                        })

    windows.sort(key=lambda x: -x["score"])
    u_slot_coords.sort(key=lambda x: -x["score"])
    return {
        "windows": windows[:max_windows],
        "u_slot_coords": u_slot_coords[:12],
    }


def extract_periodic_blade_tip_width(aag: BRepAAG) -> list[dict[str, Any]]:
    """Universal 3D periodic outer blade-tip / tooth-land perpendicular width extractor.

    Detects repeated outer-perimeter cylindrical blade tips (``count >= 12`` coaxial cylinder
    patches at ``R >= 0.88 * R_outer``) and computes the exact perpendicular blade tip thickness
    from the two axial ``LINE`` adjacency edges and their dihedral lean angles:
        ``t_perp = dist_2d(m1, m2) * cos(avg_lean_deg)``
    Emits an ``ALIGNED`` feature anchored cleanly on an upper-left perimeter tip (``~112°``).
    Always marked ``cold_start_opt_out=True`` so zero-history drawings stay unaffected.
    """
    sz = aag.size or (1.0, 1.0, 1.0)
    if max(sz) < 5.0:
        return []
    thin_k = min(range(3), key=lambda k: sz[k])
    u_k, v_k = [k for k in range(3) if k != thin_k]
    r_outer = 0.5 * max(sz[u_k], sz[v_k])
    if r_outer < 8.0:
        return []

    groups: dict[tuple[int, int], list[Any]] = {}
    for f in aag.faces_by_type("CYLINDER"):
        r_f = getattr(f, "radius", None)
        ax_f = getattr(f, "axis_dir", None)
        if not r_f or ax_f is None:
            continue
        rv = float(r_f)
        if rv < 0.88 * r_outer or abs(ax_f[thin_k]) < 0.96:
            continue
        if not (0.08 <= f.area <= 18.0):
            continue
        gk = (f.solid_index, round(rv * 20))
        groups.setdefault(gk, []).append(f)

    out: list[dict[str, Any]] = []
    for (sidx, _rk), faces in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        if len(faces) < 12:
            continue
        areas = sorted(f.area for f in faces)
        med_a = areas[len(areas) // 2]
        uniform = [f for f in faces if abs(f.area - med_a) <= max(0.12, 0.20 * med_a)]
        if len(uniform) < 12:
            continue
        ori0 = getattr(uniform[0], "axis_origin", None) or aag.center
        cu0, cv0 = float(ori0[u_k]), float(ori0[v_k])

        # Prefer a clean upper-left perimeter tip (~112 deg) away from vertical/horizontal centerlines
        def _ang_score(fn: Any) -> float:
            ang = math.degrees(math.atan2(fn.center[v_k] - cv0, fn.center[u_k] - cu0)) % 360.0
            d = abs(((ang - 112.0 + 180.0) % 360.0) - 180.0)
            return d

        for rep_f in sorted(uniform, key=_ang_score)[:6]:
            dz_f = max(rep_f.bbox_max[thin_k] - rep_f.bbox_min[thin_k], 1e-4)
            line_edges = []
            for _nb_id, aedge in aag.neighbors.get(rep_f.face_id, ()):
                if str(getattr(aedge, "curve_type", "") or "").upper() == "LINE":
                    if float(getattr(aedge, "length", 0.0) or 0.0) >= 0.40 * dz_f:
                        line_edges.append(aedge)
            if len(line_edges) < 2:
                continue
            # Pick the pair of axial line edges with largest 2D separation on the tip face
            best_pair = None
            best_d = 0.0
            for ia in range(len(line_edges)):
                for ib in range(ia + 1, len(line_edges)):
                    ma, mb = line_edges[ia].midpoint, line_edges[ib].midpoint
                    d2 = math.hypot(mb[u_k] - ma[u_k], mb[v_k] - ma[v_k])
                    if d2 > best_d:
                        best_d = d2
                        best_pair = (line_edges[ia], line_edges[ib])
            if best_pair is None or not (0.15 <= best_d <= 6.0):
                continue
            ea, eb = best_pair
            m1, m2 = ea.midpoint, eb.midpoint
            th1 = getattr(ea, "dihedral_angle_deg", None)
            th2 = getattr(eb, "dihedral_angle_deg", None)
            lean_rad = 0.0
            if th1 is not None and th2 is not None:
                d1, d2_ang = float(th1) - 90.0, float(th2) - 90.0
                if d1 * d2_ang < 0.0:
                    lean_deg = 0.5 * (abs(d1) + abs(d2_ang))
                    if 0.5 <= lean_deg <= 45.0:
                        lean_rad = math.radians(lean_deg)
            t_perp = best_d * math.cos(lean_rad)
            if not (0.15 <= t_perp <= 6.0):
                continue
            # Compute exact perpendicular chord endpoints at tip (oriented perpendicular to slanted blade walls)
            du_t = m2[u_k] - m1[u_k]
            dv_t = m2[v_k] - m1[v_k]
            l_t = max(math.hypot(du_t, dv_t), 1e-6)
            tu, tv = du_t / l_t, dv_t / l_t
            # Radial outward unit vector at tip midpoint
            mid_u, mid_v = 0.5 * (m1[u_k] + m2[u_k]), 0.5 * (m1[v_k] + m2[v_k])
            ru, rv_vec = mid_u - cu0, mid_v - cv0
            r_len = max(math.hypot(ru, rv_vec), 1e-6)
            ru, rv_vec = ru / r_len, rv_vec / r_len
            # Orient tangent direction clockwise/counterclockwise consistently, then rotate by lean_rad
            # toward the leaned blade normal so dist(p1, p2) == t_perp and aligned ext lines parallel the blade!
            if lean_rad > 1e-4:
                # Choose rotation sign matching dihedral angle sign (acute edge leans inward)
                cross_z = ru * tv - rv_vec * tu
                sgn_l = 1.0 if ((float(th1) < 90.0) == (cross_z >= 0.0)) else -1.0
                ca, sa = math.cos(sgn_l * lean_rad), math.sin(sgn_l * lean_rad)
                pu, pv = tu * ca - tv * sa, tu * sa + tv * ca
            else:
                pu, pv = tu, tv
            p1_3 = [0.0, 0.0, 0.0]
            p2_3 = [0.0, 0.0, 0.0]
            z_m = 0.5 * (m1[thin_k] + m2[thin_k])
            p1_3[thin_k] = z_m
            p2_3[thin_k] = z_m
            p1_3[u_k] = mid_u - 0.5 * t_perp * pu
            p1_3[v_k] = mid_v - 0.5 * t_perp * pv
            p2_3[u_k] = mid_u + 0.5 * t_perp * pu
            p2_3[v_k] = mid_v + 0.5 * t_perp * pv
            ax_3 = [0.0, 0.0, 0.0]
            ax_3[u_k] = pu
            ax_3[v_k] = pv
            out.append({
                "id": f"blade_tip_{len(out) + 1:03d}",
                "face_ids": [rep_f.face_id],
                "solid_index": sidx,
                "distance": round(t_perp, 5),
                "blade_count": len(uniform),
                "outer_radius": float(rep_f.radius),
                "axis_dir": _unit(tuple(ax_3)),
                "p1": tuple(p1_3),
                "p2": tuple(p2_3),
                "p1_face_bbox_3d": _face_bbox_3d_list(rep_f),
                "p2_face_bbox_3d": _face_bbox_3d_list(rep_f),
                "role": "BLADE_TIP_WIDTH",
                "cold_start_opt_out": True,
            })
            break
    return out


def extract_all_primitives(
    aag: BRepAAG,
    shape: Any = None,
    primary_axis: Vec3 | None = None,
) -> dict[str, Any]:
    """Run full Layer 2A primitive extraction on a BRepAAG."""
    cylinders = merge_logical_cylinders(aag)
    chamfers, tapers, fillets = extract_chamfers_and_fillets(aag)
    planar_pairs = extract_parallel_plane_pairs(aag)
    oblong_slots = extract_oblong_slots(aag, cylinders)
    slot_cyl_ids = [cid for sl in oblong_slots for cid in sl.get("cylinder_ids", ())]
    hole_patterns = extract_hole_patterns(cylinders, skip_cylinder_ids=slot_cyl_ids, aag=aag)
    slot_arrays = extract_rectangular_slot_arrays(aag)
    cutout_windows = extract_internal_cutout_windows(aag)
    fin_stack = extract_fin_stack_features(aag)
    conical_end_circles = extract_conical_end_circles(aag, cylinders)
    shallow_circles = extract_shallow_circular_features(
        aag, cylinders, conical_end_circles=conical_end_circles, primary_axis=primary_axis
    )
    revolved_ods = extract_revolved_envelope_od(shape, aag, cylinders, primary_axis=primary_axis)
    planar_angles = extract_planar_dihedral_angles(aag)
    datum_spans = extract_datum_feature_spans(aag, cylinders, hole_patterns)
    blade_tips = extract_periodic_blade_tip_width(aag)
    return {
        "overall": {
            "bbox_min": aag.bbox_min,
            "bbox_max": aag.bbox_max,
            "center": aag.center,
            "size": aag.size,
        },
        "cylinders": cylinders,
        "chamfers": chamfers,
        "tapers": tapers,
        "fillets": fillets,
        "planar_pairs": planar_pairs,
        "oblong_slots": oblong_slots,
        "slot_arrays": slot_arrays,
        "cutout_windows": cutout_windows["windows"],
        "u_slot_coords": cutout_windows["u_slot_coords"],
        "fin_stack": fin_stack,
        "hole_patterns": hole_patterns,
        "conical_end_circles": conical_end_circles,
        "shallow_circles": shallow_circles,
        "revolved_ods": revolved_ods,
        "planar_angles": planar_angles,
        "datum_spans": datum_spans,
        "blade_tips": blade_tips,
    }
