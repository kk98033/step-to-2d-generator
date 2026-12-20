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


def extract_parallel_plane_pairs(aag: BRepAAG, max_pairs: int = 28) -> list[dict[str, Any]]:
    """Find opposing parallel planar faces representing plate/wall thickness or overall spans."""
    planes = [
        f for f in aag.faces_by_type("PLANE")
        if f.outward_normal is not None and f.plane_d is not None and f.area > 0.25
    ]
    planes.sort(key=lambda f: -f.area)
    planes = planes[:80]  # Bound pairwise work on very large assemblies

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
    return pairs[:max_pairs]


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
        if c.is_concave and 135.0 <= c.total_angular_span_deg <= 225.0 and 0.25 <= c.radius <= 30.0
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
            if ca.solid_index != cb.solid_index:
                continue
            if abs(ca.radius - cb.radius) > max(0.04, ca.radius * 0.025):
                continue
            if not _axes_parallel(ca.axis_dir, cb.axis_dir):
                continue
            # Require overlapping axial ranges on the same face/depth
            ax = ca.axis_dir
            za_lo, za_hi = ca.axial_min, ca.axial_max
            zb_lo, zb_hi = cb.axial_min, cb.axial_max
            ov = min(za_hi, zb_hi) - max(za_lo, zb_lo)
            min_l = max(0.1, min(ca.axial_length, cb.axial_length))
            if ov < min_l * 0.65:
                continue
            dc_vec = _sub(cb.center, ca.center)
            # Remove tiny axial component
            ax_comp = _dot(dc_vec, ax)
            lat_vec = (dc_vec[0] - ax_comp * ax[0], dc_vec[1] - ax_comp * ax[1], dc_vec[2] - ax_comp * ax[2])
            dc = _norm(lat_vec)
            if dc < 0.15 or dc > max(ca.radius * 28.0, 50.0):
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
        })
    return slots


def extract_hole_patterns(
    cylinders: Sequence[LogicalCylinder],
    skip_cylinder_ids: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Cluster same-radius parallel holes into PCD (bolt circle), rectangular grid, or linear pitch."""
    skip_set = set(skip_cylinder_ids)
    holes = [
        c for c in cylinders
        if c.is_concave and c.total_angular_span_deg >= 180.0 and c.cylinder_id not in skip_set
    ]
    clusters: list[list[LogicalCylinder]] = []
    for h in holes:
        placed = False
        for cl in clusters:
            ref = cl[0]
            if ref.solid_index != h.solid_index:
                continue
            if abs(ref.radius - h.radius) > max(0.03, ref.radius * 0.015):
                continue
            if not _axes_parallel(ref.axis_dir, h.axis_dir):
                continue
            # Ensure not coaxial (coaxial holes are stepped counterbores, not a spatial pattern)
            if any(_axes_coaxial(other.axis_origin, other.axis_dir, h.axis_origin, h.axis_dir, dist_tol=0.1) for other in cl):
                continue
            cl.append(h)
            placed = True
            break
        if not placed:
            clusters.append([h])

    patterns: list[dict[str, Any]] = []
    for p_idx, cl in enumerate(clusters, start=1):
        if len(cl) < 2:
            continue
        ax = cl[0].axis_dir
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
        pts_3d = [h.center for h in cl]
        pts_2d = [(_dot(p, u), _dot(p, v)) for p in pts_3d]
        cx = sum(p[0] for p in pts_2d) / len(pts_2d)
        cy = sum(p[1] for p in pts_2d) / len(pts_2d)
        radii = [math.hypot(p[0] - cx, p[1] - cy) for p in pts_2d]
        mean_r = sum(radii) / len(radii)

        # Check circular bolt circle (PCD)
        is_pcd = len(cl) >= 3 and mean_r > cl[0].radius * 1.1 and max(abs(r - mean_r) for r in radii) <= max(0.08, mean_r * 0.015)

        # Check rectangular pattern (2 distinct X and 2 distinct Y bands)
        def _unique_sorted(vals: list[float], tol: float = 0.15) -> list[float]:
            out: list[float] = []
            for val in sorted(vals):
                if not out or abs(val - out[-1]) > tol:
                    out.append(val)
            return out

        ux = _unique_sorted([p[0] for p in pts_2d])
        vy = _unique_sorted([p[1] for p in pts_2d])
        is_rect = (len(cl) == 4 and len(ux) == 2 and len(vy) == 2)

        # When 4 holes lie on a circle concentric with an enclosing full-360° outer circular
        # flange/boss cylinder, express them as CIRCULAR_PCD_PATTERN (PCD Ø...) rather than square pitch.
        has_concentric_outer_flange = False
        if is_pcd and is_rect:
            mean_z_chk = sum(_dot(p, ax) for p in pts_3d) / len(pts_3d)
            pcd_ctr_3d = (
                cx * u[0] + cy * v[0] + mean_z_chk * ax[0],
                cx * u[1] + cy * v[1] + mean_z_chk * ax[1],
                cx * u[2] + cy * v[2] + mean_z_chk * ax[2],
            )
            for oc in cylinders:
                if oc.solid_index != cl[0].solid_index or oc.is_concave:
                    continue
                if oc.total_angular_span_deg < 300.0:
                    continue
                if not _axes_parallel(oc.axis_dir, ax, cos_tol=0.96):
                    continue
                if oc.radius <= mean_r + cl[0].radius * 0.5:
                    continue
                if _point_line_distance(pcd_ctr_3d, oc.axis_origin, _canonical_axis(oc.axis_dir)) <= max(0.35, mean_r * 0.02):
                    has_concentric_outer_flange = True
                    break

        pattern_kind = (
            "CIRCULAR_PCD_PATTERN"
            if (is_pcd and (has_concentric_outer_flange or not is_rect))
            else ("RECTANGULAR_HOLE_PATTERN" if is_rect else "LINEAR_HOLE_PATTERN")
        )
        face_ids = [fid for h in cl for fid in h.face_ids]
        info: dict[str, Any] = {
            "id": f"hole_pattern_{p_idx:03d}",
            "pattern_kind": pattern_kind,
            "solid_index": cl[0].solid_index,
            "count": len(cl),
            "hole_diameter": cl[0].diameter,
            "axis_dir": ax,
            "centers_3d": pts_3d,
            "face_ids": face_ids,
            "cylinder_ids": [h.cylinder_id for h in cl],
        }
        if pattern_kind == "RECTANGULAR_HOLE_PATTERN":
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
        if {fa.surface_type, fb.surface_type} != {"CONE", "PLANE"}:
            continue
        cone = fa if fa.surface_type == "CONE" else fb
        plane = fb if fa.surface_type == "CONE" else fa
        if not cone.axis_dir or not plane.outward_normal:
            continue
        ax = _canonical_axis(cone.axis_dir)
        if abs(_dot(ax, _unit(plane.outward_normal))) < 0.94:
            continue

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
    hole_patterns = extract_hole_patterns(cylinders, skip_cylinder_ids=slot_cyl_ids)
    conical_end_circles = extract_conical_end_circles(aag, cylinders)
    shallow_circles = extract_shallow_circular_features(
        aag, cylinders, conical_end_circles=conical_end_circles, primary_axis=primary_axis
    )
    revolved_ods = extract_revolved_envelope_od(shape, aag, cylinders, primary_axis=primary_axis)
    planar_angles = extract_planar_dihedral_angles(aag)
    datum_spans = extract_datum_feature_spans(aag, cylinders, hole_patterns)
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
        "hole_patterns": hole_patterns,
        "conical_end_circles": conical_end_circles,
        "shallow_circles": shallow_circles,
        "revolved_ods": revolved_ods,
        "planar_angles": planar_angles,
        "datum_spans": datum_spans,
    }
