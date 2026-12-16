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


def extract_chamfers_and_fillets(aag: BRepAAG) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract chamfers (small CONE faces) and fillets/rounds (TORUS or smooth partial CYLINDER)."""
    chamfers: list[dict[str, Any]] = []
    fillets: list[dict[str, Any]] = []
    max_local_size = max(5.0, aag.diagonal * 0.25)

    for idx, face in enumerate(aag.faces_by_type("CONE"), start=1):
        ax_len = float(face.axial_length or 0.0)
        if ax_len <= 0.05 or ax_len > max_local_size:
            continue
        angle = float(face.semi_angle_deg or 0.0)
        if angle < 5.0 or angle > 85.0:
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

    return chamfers, fillets


def extract_parallel_plane_pairs(aag: BRepAAG, max_pairs: int = 12) -> list[dict[str, Any]]:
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
            pairs.append({
                "id": f"planar_span_{len(pairs) + 1:03d}",
                "face_ids": [fa.face_id, fb.face_id],
                "solid_index": fa.solid_index,
                "distance": dist,
                "axis_dir": ax,
                "p1": p1,
                "p2": p2,
                "min_area": min_area,
                "is_thin_wall": is_thin,
                "role": "PLANAR_WALL_THICKNESS" if is_thin else "PLANAR_SPAN_DISTANCE",
            })

    pairs.sort(key=lambda item: (not item["is_thin_wall"], -item["min_area"], item["distance"]))
    return pairs[:max_pairs]


def extract_hole_patterns(cylinders: Sequence[LogicalCylinder]) -> list[dict[str, Any]]:
    """Cluster same-radius parallel holes into PCD (bolt circle), rectangular grid, or linear pitch."""
    holes = [c for c in cylinders if c.is_concave and c.total_angular_span_deg >= 180.0]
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

        pattern_kind = "RECTANGULAR_HOLE_PATTERN" if is_rect else ("CIRCULAR_PCD_PATTERN" if is_pcd else "LINEAR_HOLE_PATTERN")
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
        if is_rect:
            # Find pair with largest X span and largest Y span
            info["pitch_x"] = abs(ux[-1] - ux[0])
            info["pitch_y"] = abs(vy[-1] - vy[0])
            # Anchor pairs along u and v
            ordered_x = sorted(zip(pts_2d, pts_3d), key=lambda t: (round(t[0][1], 1), t[0][0]))
            info["p_x1"], info["p_x2"] = ordered_x[0][1], ordered_x[1][1]
            ordered_y = sorted(zip(pts_2d, pts_3d), key=lambda t: (round(t[0][0], 1), t[0][1]))
            info["p_y1"], info["p_y2"] = ordered_y[0][1], ordered_y[1][1]
        elif is_pcd:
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


def extract_all_primitives(aag: BRepAAG) -> dict[str, Any]:
    """Run full Layer 2A primitive extraction on a BRepAAG."""
    cylinders = merge_logical_cylinders(aag)
    chamfers, fillets = extract_chamfers_and_fillets(aag)
    planar_pairs = extract_parallel_plane_pairs(aag)
    hole_patterns = extract_hole_patterns(cylinders)
    return {
        "overall": {
            "bbox_min": aag.bbox_min,
            "bbox_max": aag.bbox_max,
            "center": aag.center,
            "size": aag.size,
        },
        "cylinders": cylinders,
        "chamfers": chamfers,
        "fillets": fillets,
        "planar_pairs": planar_pairs,
        "hole_patterns": hole_patterns,
    }
