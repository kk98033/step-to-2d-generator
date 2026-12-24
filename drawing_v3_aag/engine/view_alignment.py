"""Universal 3D Principal Canonical Frame, ISO Third-Angle Projection Basis,
and 3D-to-2D Silhouette Projection Matcher for V4 Drawing Engine.

Single source of truth imported by ``intent_builder.py``, ``v3_main.py``,
and ``v3_renderer.py``. All orientation, projection, and alignment logic is
100% geometry-driven with zero model-name or coordinate hardcoding.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Mapping, Sequence

logger = logging.getLogger(__name__)

try:
    import numpy as np
except Exception:  # pragma: no cover - numpy is standard in pyoccenv
    np = None  # type: ignore[assignment]

from .brep_aag import BRepAAG

Vec3 = tuple[float, float, float]

CANONICAL_ORTHO_VIEWS: tuple[str, ...] = (
    "front", "back", "top", "bottom", "left", "right",
)
CANONICAL_ALL_VIEWS: tuple[str, ...] = (
    "front", "back", "top", "bottom", "left", "right", "section",
)

DEFAULT_CANONICAL_FRAME: dict[str, Any] = {
    "ex": [1.0, 0.0, 0.0],
    "ey": [0.0, 1.0, 0.0],
    "ez": [0.0, 0.0, 1.0],
    "origin": [0.0, 0.0, 0.0],
    "orientation_kind": "PRISMATIC",
    "extents": [1.0, 1.0, 1.0],
    "rotational_axis": None,
    "axial_aspect": None,
    "snapped_to_world": True,
}

_WORLD_AXES: tuple[Vec3, ...] = (
    (1.0, 0.0, 0.0),
    (0.0, 1.0, 0.0),
    (0.0, 0.0, 1.0),
)


# ---------------------------------------------------------------------------
# Pure 3D Vector & Linear Algebra Helpers
# ---------------------------------------------------------------------------


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return float(a[0]) * float(b[0]) + float(a[1]) * float(b[1]) + float(a[2]) * float(b[2])


def _cross(a: Sequence[float], b: Sequence[float]) -> Vec3:
    return (
        float(a[1]) * float(b[2]) - float(a[2]) * float(b[1]),
        float(a[2]) * float(b[0]) - float(a[0]) * float(b[2]),
        float(a[0]) * float(b[1]) - float(a[1]) * float(b[0]),
    )


def _norm(v: Sequence[float]) -> float:
    return math.sqrt(float(v[0]) ** 2 + float(v[1]) ** 2 + float(v[2]) ** 2)


def _unit(v: Sequence[float]) -> Vec3:
    n = _norm(v)
    if n <= 1e-12:
        raise ValueError("Zero-length vector cannot be normalized")
    return (float(v[0]) / n, float(v[1]) / n, float(v[2]) / n)


def _neg(v: Sequence[float]) -> Vec3:
    return (-float(v[0]), -float(v[1]), -float(v[2]))


def _canonical_positive(v: Sequence[float]) -> Vec3:
    """Make an undirected unit axis canonical (positive largest-magnitude component)."""
    u = _unit(v)
    # Prefer positive sign on the dominant coordinate axis
    dom = max(range(3), key=lambda i: abs(u[i]))
    if u[dom] < 0.0:
        return (-u[0], -u[1], -u[2])
    return u


def _snap_to_world_axis(v: Sequence[float], snap_deg: float = 12.0) -> tuple[Vec3, bool]:
    """Snap a unit vector to the nearest world ±X/±Y/±Z axis if within ``snap_deg``."""
    u = _unit(v)
    cos_thresh = math.cos(math.radians(snap_deg))
    best_ax: Vec3 | None = None
    best_abs = 0.0
    best_sign = 1.0
    for w in _WORLD_AXES:
        d = _dot(u, w)
        if abs(d) > best_abs:
            best_abs = abs(d)
            best_ax = w
            best_sign = 1.0 if d >= 0.0 else -1.0
    if best_ax is not None and best_abs >= cos_thresh:
        return (best_ax[0] * best_sign, best_ax[1] * best_sign, best_ax[2] * best_sign), True
    return u, False


def _pick_perpendicular_axis(primary: Vec3, prefer_order: Sequence[Vec3] = _WORLD_AXES) -> Vec3:
    """Choose a clean unit vector orthogonal to ``primary``, preferring clean world axes."""
    p = _unit(primary)
    for w in prefer_order:
        if abs(_dot(p, w)) < 0.72:
            # Gram-Schmidt orthogonalize
            d = _dot(w, p)
            cand = (w[0] - d * p[0], w[1] - d * p[1], w[2] - d * p[2])
            if _norm(cand) > 1e-6:
                u, _ = _snap_to_world_axis(cand, snap_deg=12.0)
                if abs(_dot(u, p)) < 1e-5:
                    return u
                return _unit(cand)
    # Fallback
    w_fb = (1.0, 0.0, 0.0) if abs(p[0]) < 0.9 else (0.0, 1.0, 0.0)
    d = _dot(w_fb, p)
    return _unit((w_fb[0] - d * p[0], w_fb[1] - d * p[1], w_fb[2] - d * p[2]))


def _orthonormalize_frame(ex: Vec3, ey: Vec3, ez: Vec3) -> tuple[Vec3, Vec3, Vec3]:
    """Ensure strict right-handed orthonormal triad with ``det([ex, ey, ez]) == +1.0``."""
    ux = _unit(ex)
    d_xy = _dot(ey, ux)
    uy_raw = (ey[0] - d_xy * ux[0], ey[1] - d_xy * ux[1], ey[2] - d_xy * ux[2])
    uy = _unit(uy_raw) if _norm(uy_raw) > 1e-6 else _pick_perpendicular_axis(ux)
    uz = _unit(_cross(ux, uy))
    # If input ez pointed opposite to ux x uy, flip uy to match ez? No: callers
    # specify their exact constrained axes; here ensure det == +1 strictly.
    if _dot(uz, ez) < 0.0:
        uy = _neg(uy)
        uz = _unit(_cross(ux, uy))
    return ux, uy, uz


def _sample_shape_points_3d(shape: Any, aag: BRepAAG) -> list[Vec3]:
    """Collect representative 3D points on the part for tight oriented extent computation."""
    pts: list[Vec3] = []
    if shape is not None:
        try:
            from OCC.Core.BRep import BRep_Tool
            from OCC.Core.TopAbs import TopAbs_VERTEX
            from OCC.Core.TopExp import TopExp_Explorer
            from OCC.Core.TopoDS import topods

            exp = TopExp_Explorer(shape, TopAbs_VERTEX)
            while exp.More():
                p = BRep_Tool.Pnt(topods.Vertex(exp.Current()))
                pts.append((float(p.X()), float(p.Y()), float(p.Z())))
                exp.Next()
        except Exception:
            pts = []
    # Also include face bbox corners (important for curved cylinders/spheres with few vertices)
    for f in aag.faces.values():
        b0, b1 = f.bbox_min, f.bbox_max
        pts.append((float(b0[0]), float(b0[1]), float(b0[2])))
        pts.append((float(b1[0]), float(b1[1]), float(b1[2])))
        pts.append((float(f.center[0]), float(f.center[1]), float(f.center[2])))
    if not pts:
        b0, b1 = aag.bbox_min, aag.bbox_max
        for x in (b0[0], b1[0]):
            for y in (b0[1], b1[1]):
                for z in (b0[2], b1[2]):
                    pts.append((float(x), float(y), float(z)))
    return pts


def _extent_along(pts: Sequence[Vec3], axis: Vec3) -> float:
    if not pts:
        return 0.0
    ax = _unit(axis)
    vals = [p[0] * ax[0] + p[1] * ax[1] + p[2] * ax[2] for p in pts]
    return float(max(vals) - min(vals))


def _jacobi_eigh_3x3(mat: list[list[float]]) -> tuple[list[float], list[Vec3]]:
    """Pure-Python 3x3 symmetric Jacobi eigensolver (zero BLAS/LAPACK dependency)."""
    a = [[float(mat[i][j]) for j in range(3)] for i in range(3)]
    v = [[1.0 if i == j else 0.0 for j in range(3)] for i in range(3)]
    for _ in range(30):
        # Find largest off-diagonal element
        p, q = 0, 1
        max_val = abs(a[0][1])
        for i, j in ((0, 2), (1, 2)):
            if abs(a[i][j]) > max_val:
                max_val = abs(a[i][j])
                p, q = i, j
        if max_val < 1e-12:
            break
        diff = a[q][q] - a[p][p]
        if abs(a[p][q]) < abs(diff) * 1e-18:
            t = a[p][q] / diff
        else:
            phi = diff / (2.0 * a[p][q])
            t = 1.0 / (abs(phi) + math.sqrt(phi * phi + 1.0))
            if phi < 0.0:
                t = -t
        c = 1.0 / math.sqrt(1.0 + t * t)
        s = t * c
        tau = s / (1.0 + c)
        apq = a[p][q]
        a[p][q] = a[q][p] = 0.0
        a[p][p] -= t * apq
        a[q][q] += t * apq
        for r in range(3):
            if r != p and r != q:
                arp, arq = a[r][p], a[r][q]
                a[r][p] = a[p][r] = arp - s * (arq + tau * arp)
                a[r][q] = a[q][r] = arq + s * (arp - tau * arq)
        for r in range(3):
            vrp, vrq = v[r][p], v[r][q]
            v[r][p] = vrp - s * (vrq + tau * vrp)
            v[r][q] = vrq + s * (vrp - tau * vrq)
    vals = [a[0][0], a[1][1], a[2][2]]
    vecs = [(v[0][j], v[1][j], v[2][j]) for j in range(3)]
    order = sorted(range(3), key=lambda k: -vals[k])
    return [vals[k] for k in order], [_canonical_positive(vecs[k]) for k in order]


def _pca_principal_axes(pts: Sequence[Vec3]) -> list[Vec3]:
    """Compute 3 orthonormal principal axes via pure-Python 3x3 covariance eigendecomposition."""
    n = len(pts)
    if n < 4:
        return list(_WORLD_AXES)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    mz = sum(p[2] for p in pts) / n
    c00 = c01 = c02 = c11 = c12 = c22 = 0.0
    for px, py, pz in pts:
        dx, dy, dz = px - mx, py - my, pz - mz
        c00 += dx * dx
        c01 += dx * dy
        c02 += dx * dz
        c11 += dy * dy
        c12 += dy * dz
        c22 += dz * dz
    inv_n = 1.0 / n
    cov = [
        [c00 * inv_n, c01 * inv_n, c02 * inv_n],
        [c01 * inv_n, c11 * inv_n, c12 * inv_n],
        [c02 * inv_n, c12 * inv_n, c22 * inv_n],
    ]
    _vals, axes = _jacobi_eigh_3x3(cov)
    return axes


def _detect_dominant_rotational_axis(
    aag: BRepAAG,
    classification: Mapping[str, Any] | None = None,
) -> tuple[Vec3 | None, float, float, float]:
    """Detect dominant area-weighted rotational axis from cylindrical/conical/toroidal faces.

    Returns ``(axis_unit_or_None, axis_share_of_rot_area, rot_area_ratio_of_total, max_cyl_diam)``.
    """
    total_area = sum(max(float(f.area), 0.0) for f in aag.faces.values())
    rot_faces = [
        f for f in aag.faces.values()
        if f.surface_type in ("CYLINDER", "CONE", "TORUS") and f.axis_dir is not None and f.area > 1e-6
    ]
    if not rot_faces:
        p_ax = (classification or {}).get("primary_axis")
        if p_ax and len(p_ax) == 3 and _norm(p_ax) > 1e-6:
            ax_s, _ = _snap_to_world_axis(_canonical_positive(p_ax))
            return _canonical_positive(ax_s), 1.0, 0.0, 0.0
        return None, 0.0, 0.0, 0.0

    # Cluster axis directions within 12°
    cos_12 = math.cos(math.radians(12.0))
    clusters: list[dict[str, Any]] = []
    for f in rot_faces:
        u = _canonical_positive(f.axis_dir)
        area = float(f.area)
        placed = False
        for cl in clusters:
            d = _dot(u, cl["axis"])
            if abs(d) >= cos_12:
                sgn = 1.0 if d >= 0.0 else -1.0
                cl["vec"] = (
                    cl["vec"][0] + sgn * u[0] * area,
                    cl["vec"][1] + sgn * u[1] * area,
                    cl["vec"][2] + sgn * u[2] * area,
                )
                cl["area"] += area
                cl["axis"] = _canonical_positive(cl["vec"])
                if f.surface_type == "CYLINDER" and f.radius is not None:
                    cl["max_d"] = max(cl["max_d"], 2.0 * float(f.radius))
                placed = True
                break
        if not placed:
            clusters.append({
                "vec": (u[0] * area, u[1] * area, u[2] * area),
                "axis": u,
                "area": area,
                "max_d": 2.0 * float(f.radius) if (f.surface_type == "CYLINDER" and f.radius) else 0.0,
            })

    total_rot_area = sum(cl["area"] for cl in clusters)
    winner = max(clusters, key=lambda cl: cl["area"])
    win_axis, _ = _snap_to_world_axis(winner["axis"], snap_deg=12.0)
    win_axis = _canonical_positive(win_axis)
    axis_share = winner["area"] / max(total_rot_area, 1e-9)
    rot_ratio = total_rot_area / max(total_area, 1e-9)

    # Also consult classification primary_axis if it agrees or if classification flags rotational family
    p_ax = (classification or {}).get("primary_axis")
    if p_ax and len(p_ax) == 3 and _norm(p_ax) > 1e-6:
        cls_ax, _ = _snap_to_world_axis(_canonical_positive(p_ax), snap_deg=12.0)
        cls_ax = _canonical_positive(cls_ax)
        if abs(_dot(cls_ax, win_axis)) < cos_12 and str((classification or {}).get("part_family") or "").upper() in ("SHAFT", "IMPELLER_BLADE", "CASING_RING"):
            # Re-measure max_d along classification axis
            cls_max_d = max(
                (2.0 * float(f.radius) for f in rot_faces if f.surface_type == "CYLINDER" and f.radius and abs(_dot(f.axis_dir, cls_ax)) >= cos_12),
                default=winner["max_d"],
            )
            return cls_ax, axis_share, rot_ratio, cls_max_d

    return win_axis, axis_share, rot_ratio, float(winner["max_d"])


# ---------------------------------------------------------------------------
# Task 1: Universal 3D Principal Canonical Frame + True ISO Third-Angle Bases
# ---------------------------------------------------------------------------


def compute_canonical_frame(
    shape: Any,
    aag: BRepAAG,
    classification: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute a universal right-handed 3D canonical frame ``(ex, ey, ez, origin)``.

    Orientation kinds:
      - ``ROTATIONAL_SHAFT``: dominant rotational axis & ``axial_len / max_diameter >= 2.2``
        -> ``ex = rot_axis`` (shaft lies HORIZONTALLY in FRONT view).
      - ``ROTATIONAL_DISK``: dominant rotational axis & ``axial_len / max_diameter < 2.2``
        -> ``ez = rot_axis`` (circular end face in FRONT/BACK views, profile in RIGHT/SECTION).
      - ``FLAT_SHEET_OR_HOUSING``: non-rotational thin sheet/cover/dish/housing
        (``min_extent / mid_extent <= 0.70``)
        -> ``ez = thinnest axis``, ``ex = longest axis``, ``ey = ez x ex``
        (wide main face in FRONT/BACK views).
      - ``PRISMATIC``: general 3D block/bracket fallback -> ``ex = longest``, ``ey = second``,
        ``ez = ex x ey`` (preserving clean world axes on near-ties).
    """
    cls = dict(classification or {})
    part_fam = str(cls.get("part_family") or "").upper()
    is_rot_cls = bool(cls.get("is_rotationally_symmetric"))

    origin = [float(aag.center[0]), float(aag.center[1]), float(aag.center[2])]
    pts = _sample_shape_points_3d(shape, aag)

    # Step 1: Detect dominant rotational axis (cylinders/cones/tori)
    dom_rot_axis, axis_share, rot_ratio, max_cyl_d = _detect_dominant_rotational_axis(aag, cls)

    # Step 2: Determine if part is truly rotational (shaft / disk / cup / impeller)
    is_rotational = False
    axial_len = 0.0
    max_diam_eff = 0.0
    axial_aspect: float | None = None

    if dom_rot_axis is not None:
        u_p1 = _pick_perpendicular_axis(dom_rot_axis)
        u_p2 = _unit(_cross(dom_rot_axis, u_p1))
        # Use exact world extents when dom_rot_axis is snapped to a world axis
        if abs(_dot(dom_rot_axis, (1.0, 0.0, 0.0))) > 0.999:
            axial_len = float(aag.size[0])
            ext_p1, ext_p2 = float(aag.size[1]), float(aag.size[2])
        elif abs(_dot(dom_rot_axis, (0.0, 1.0, 0.0))) > 0.999:
            axial_len = float(aag.size[1])
            ext_p1, ext_p2 = float(aag.size[0]), float(aag.size[2])
        elif abs(_dot(dom_rot_axis, (0.0, 0.0, 1.0))) > 0.999:
            axial_len = float(aag.size[2])
            ext_p1, ext_p2 = float(aag.size[0]), float(aag.size[1])
        else:
            axial_len = _extent_along(pts, dom_rot_axis)
            ext_p1 = _extent_along(pts, u_p1)
            ext_p2 = _extent_along(pts, u_p2)

        perp_max = max(ext_p1, ext_p2, 1e-6)
        perp_min = min(ext_p1, ext_p2)
        perp_roundness = abs(perp_max - perp_min) / perp_max
        max_diam_eff = max(max_cyl_d, perp_max) if part_fam == "IMPELLER_BLADE" else (max_cyl_d if max_cyl_d > 0.1 else perp_max)
        if max_diam_eff > 1e-6:
            axial_aspect = axial_len / max_diam_eff

        if part_fam in ("SHAFT", "IMPELLER_BLADE", "CASING_RING"):
            is_rotational = True
        elif is_rot_cls and axis_share >= 0.75:
            is_rotational = True
        elif (
            part_fam not in (
                "PLATE_HOUSING_BRACKET",
                "HEATPIPE_TUBE",
                "FIN_STACK",
                "ASSEMBLY_MODULE",
                "HOUSING_BLOWER",
                "COVER_SHELL",
                "COLDPLATE_PLATE",
                "BRACKET",
            )
            and axis_share >= 0.80
            and rot_ratio >= 0.40
            and perp_roundness <= 0.14
            and max_cyl_d >= 0.65 * perp_max
        ):
            is_rotational = True

    snapped_all = True
    orientation_kind = "PRISMATIC"

    if is_rotational and dom_rot_axis is not None and axial_aspect is not None:
        if axial_aspect >= 2.2 or part_fam == "SHAFT":
            orientation_kind = "ROTATIONAL_SHAFT"
            ex = _canonical_positive(dom_rot_axis)
            # Pick ez cleanly perpendicular to ex (prefer +Z so shaft profile faces standard +Z)
            ez = _pick_perpendicular_axis(ex, prefer_order=((0.0, 0.0, 1.0), (0.0, 1.0, 0.0), (1.0, 0.0, 0.0)))
            ey = _unit(_cross(ez, ex))
        else:
            orientation_kind = "ROTATIONAL_DISK"
            ez = _canonical_positive(dom_rot_axis)
            # Pick ex cleanly perpendicular to ez (prefer +X so Z-axis disks keep identity frame!)
            ex = _pick_perpendicular_axis(ez, prefer_order=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)))
            ey = _unit(_cross(ez, ex))
        snapped_all = all(
            _snap_to_world_axis(v, snap_deg=12.0)[1] for v in (ex, ey, ez)
        )
    else:
        # Non-rotational part: check face-normal / axis world-alignment FIRST!
        # Square housings, stamped covers, and asymmetric plates modeled on world XYZ often have
        # degenerate or cutout-skewed vertex PCA even though >=70% of their planar/cylindrical faces
        # are strictly world-axis-aligned. Only use PCA when the solid is genuinely tilted in 3D.
        cos_8 = math.cos(math.radians(8.0))
        aligned_area = 0.0
        ref_area = 0.0
        for f in aag.faces.values():
            area_f = max(float(f.area), 0.0)
            if area_f <= 1e-6:
                continue
            vec_f = None
            if f.surface_type == "PLANE" and f.outward_normal is not None:
                vec_f = f.outward_normal
            elif f.surface_type in ("CYLINDER", "CONE", "TORUS") and f.axis_dir is not None:
                vec_f = f.axis_dir
            if vec_f is not None and _norm(vec_f) > 1e-6:
                u_f = _unit(vec_f)
                ref_area += area_f
                if max(abs(_dot(u_f, w)) for w in _WORLD_AXES) >= cos_8:
                    aligned_area += area_f

        world_face_aligned = (ref_area > 1e-6 and (aligned_area / ref_area) >= 0.65)
        if world_face_aligned:
            cand_axes: list[tuple[float, int, Vec3]] = [
                (float(aag.size[0]), 0, (1.0, 0.0, 0.0)),
                (float(aag.size[1]), 1, (0.0, 1.0, 0.0)),
                (float(aag.size[2]), 2, (0.0, 0.0, 1.0)),
            ]
            snapped_all = True
        else:
            pca_axes = _pca_principal_axes(pts)
            snapped_axes: list[Vec3] = []
            all_world = True
            for ax in pca_axes:
                s_ax, was_snap = _snap_to_world_axis(ax, snap_deg=12.0)
                snapped_axes.append(_canonical_positive(s_ax))
                if not was_snap:
                    all_world = False
            if all_world and len({(round(a[0], 2), round(a[1], 2), round(a[2], 2)) for a in snapped_axes}) == 3:
                cand_axes = [
                    (float(aag.size[0]), 0, (1.0, 0.0, 0.0)),
                    (float(aag.size[1]), 1, (0.0, 1.0, 0.0)),
                    (float(aag.size[2]), 2, (0.0, 0.0, 1.0)),
                ]
                snapped_all = True
            else:
                a0, a1, a2 = _orthonormalize_frame(pca_axes[0], pca_axes[1], pca_axes[2])
                cand_axes = [
                    (_extent_along(pts, a0), 0, a0),
                    (_extent_along(pts, a1), 1, a1),
                    (_extent_along(pts, a2), 2, a2),
                ]
                snapped_all = False

        # Sort by extent ascending: [0]=thinnest, [1]=middle, [2]=longest
        sorted_asc = sorted(cand_axes, key=lambda item: (item[0], -item[1]))
        min_ext, _, min_ax = sorted_asc[0]
        mid_ext, _, mid_ax = sorted_asc[1]
        max_ext, _, max_ax = sorted_asc[2]

        if min_ext / max(mid_ext, 1e-6) <= 0.70:
            orientation_kind = "FLAT_SHEET_OR_HOUSING"
            ez = _canonical_positive(min_ax)
            # Between the two in-plane axes (max_ax, mid_ax), pick longest as ex.
            # If nearly square (within 3%), prefer the axis closest to world +X for stable drafting.
            if abs(max_ext - mid_ext) / max(max_ext, 1e-6) <= 0.03:
                if abs(_dot(mid_ax, (1.0, 0.0, 0.0))) > abs(_dot(max_ax, (1.0, 0.0, 0.0))):
                    ex = _canonical_positive(mid_ax)
                else:
                    ex = _canonical_positive(max_ax)
            else:
                ex = _canonical_positive(max_ax)
            # Re-orthogonalize ex against ez and set ey = ez x ex (strictly right-handed!)
            d_xe = _dot(ex, ez)
            ex = _unit((ex[0] - d_xe * ez[0], ex[1] - d_xe * ez[1], ex[2] - d_xe * ez[2]))
            ey = _unit(_cross(ez, ex))
        else:
            orientation_kind = "PRISMATIC"
            # Preserve clean world (X, Y, Z) when longest is already X and Y/Z are nearly tied (<= 15%)
            if (
                snapped_all
                and abs(_dot(max_ax, (1.0, 0.0, 0.0))) > 0.99
                and (mid_ext / max(min_ext, 1e-6)) <= 1.15
            ):
                ex, ey, ez = (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)
            else:
                ex = _canonical_positive(max_ax)
                ey_raw = _canonical_positive(mid_ax)
                d_yx = _dot(ey_raw, ex)
                ey = _unit((ey_raw[0] - d_yx * ex[0], ey_raw[1] - d_yx * ex[1], ey_raw[2] - d_yx * ex[2]))
                ez = _unit(_cross(ex, ey))

    # Final strict right-handedness check: det([ex, ey, ez]) == (ex x ey) . ez == +1.0
    ex, ey, ez = _orthonormalize_frame(ex, ey, ez)
    det = _dot(_cross(ex, ey), ez)
    if det < 0.0:
        ey = _neg(ey)
        ez = _unit(_cross(ex, ey))

    # Compute exact extents along the final canonical triad
    ext_x = _extent_along(pts, ex) if not snapped_all else _extent_along_world_or_pts(aag, pts, ex)
    ext_y = _extent_along(pts, ey) if not snapped_all else _extent_along_world_or_pts(aag, pts, ey)
    ext_z = _extent_along(pts, ez) if not snapped_all else _extent_along_world_or_pts(aag, pts, ez)

    return {
        "ex": [round(ex[0], 8), round(ex[1], 8), round(ex[2], 8)],
        "ey": [round(ey[0], 8), round(ey[1], 8), round(ey[2], 8)],
        "ez": [round(ez[0], 8), round(ez[1], 8), round(ez[2], 8)],
        "origin": [round(origin[0], 6), round(origin[1], 6), round(origin[2], 6)],
        "orientation_kind": orientation_kind,
        "extents": [round(ext_x, 4), round(ext_y, 4), round(ext_z, 4)],
        "rotational_axis": [round(dom_rot_axis[0], 8), round(dom_rot_axis[1], 8), round(dom_rot_axis[2], 8)] if dom_rot_axis else None,
        "axial_aspect": round(axial_aspect, 4) if axial_aspect is not None else None,
        "snapped_to_world": bool(snapped_all),
    }


def _extent_along_world_or_pts(aag: BRepAAG, pts: Sequence[Vec3], axis: Vec3) -> float:
    for idx, w in enumerate(_WORLD_AXES):
        if abs(_dot(axis, w)) > 0.9995:
            return float(aag.size[idx])
    return _extent_along(pts, axis)


def _frame_axes(frame: Mapping[str, Any] | None) -> tuple[Vec3, Vec3, Vec3, Vec3]:
    f = frame if isinstance(frame, Mapping) else DEFAULT_CANONICAL_FRAME
    # Also accept view_alignment_plan["canonical_axes"] transparently
    if "canonical_axes" in f and isinstance(f["canonical_axes"], Mapping):
        f = f["canonical_axes"]
    ex = _unit(f.get("ex") or (1.0, 0.0, 0.0))
    ey = _unit(f.get("ey") or (0.0, 1.0, 0.0))
    ez = _unit(f.get("ez") or (0.0, 0.0, 1.0))
    org_raw = f.get("origin") or (0.0, 0.0, 0.0)
    origin = (float(org_raw[0]), float(org_raw[1]), float(org_raw[2]))
    return ex, ey, ez, origin


def canonical_view_basis(
    frame: Mapping[str, Any] | None,
    view_name: str,
) -> tuple[Vec3, Vec3, Vec3]:
    """Return ``(view_dir, u_right, v_up)`` for any of the 6 ISO/CNS third-angle views.

    Strictly guarantees ``view_dir x u_right == v_up`` so OpenCASCADE
    ``gp_Ax2(origin, gp_Dir(*view_dir), gp_Dir(*u_right))`` matches
    ``(dot(p - origin, u_right), dot(p - origin, v_up))`` identically:
      - ``front``:  ``(+ez, +ex, +ey)``  (W x H)
      - ``back``:   ``(-ez, -ex, +ey)``  (W x H, upright)
      - ``top``:    ``(+ey, +ex, -ez)``  (W x D, width aligned with front)
      - ``bottom``: ``(-ey, +ex, +ez)``  (W x D, width aligned with front)
      - ``right``:  ``(+ex, -ez, +ey)``  (D x H, height aligned with front)
      - ``left``:   ``(-ex, +ez, +ey)``  (D x H, height aligned with front)
    """
    ex, ey, ez, _ = _frame_axes(frame)
    vn = str(view_name or "front").strip().lower()
    if vn == "front":
        return (ez, ex, ey)
    if vn == "back":
        return (_neg(ez), _neg(ex), ey)
    if vn == "top":
        return (ey, ex, _neg(ez))
    if vn == "bottom":
        return (_neg(ey), ex, ez)
    if vn == "right":
        return (ex, _neg(ez), ey)
    if vn == "left":
        return (_neg(ex), ez, ey)
    raise ValueError(f"Unsupported canonical orthographic view: {view_name!r}")


def canonical_view_basis_dict(
    frame: Mapping[str, Any] | None,
    view_name: str,
) -> dict[str, Vec3]:
    """Return ``{"normal": view_dir, "right": u_right, "up": v_up}`` convenience dict."""
    vdir, uright, vup = canonical_view_basis(frame, view_name)
    return {"normal": vdir, "right": uright, "up": vup}


def project_point_canonical(
    pt3d: Sequence[float],
    frame: Mapping[str, Any] | None,
    view_name: str,
) -> tuple[float, float]:
    """Project a 3D world point onto a canonical view's ``(u, v)`` plane."""
    _, _, _, origin = _frame_axes(frame)
    _vdir, uright, vup = canonical_view_basis(frame, view_name)
    dp = (float(pt3d[0]) - origin[0], float(pt3d[1]) - origin[1], float(pt3d[2]) - origin[2])
    return (_dot(dp, uright), _dot(dp, vup))


def apply_frame_rotation(
    frame: Mapping[str, Any],
    *,
    flip_front_back: bool = False,
    front_rot_deg: int = 0,
) -> dict[str, Any]:
    """Apply front/back flip and/or in-plane 90°-step rotation while keeping right-handedness.

    - ``flip_front_back=True``: rotates 180° around ``ey`` (``ex -> -ex``, ``ez -> -ez``,
      ``ey -> +ey``), cleanly swapping ``FRONT`` and ``BACK``.
    - ``front_rot_deg`` in ``{0, 90, 180, 270}``: rotates ``(ex, ey)`` around ``ez``
      by ``front_rot_deg`` degrees (after any front/back flip):
      ``ex' = cos(t)*ex + sin(t)*ey``, ``ey' = -sin(t)*ex + cos(t)*ey``.
    """
    rot_norm = int(round(front_rot_deg)) % 360
    if rot_norm not in (0, 90, 180, 270):
        raise ValueError(f"front_rot_deg must be a multiple of 90, got {front_rot_deg}")

    ex, ey, ez, origin = _frame_axes(frame)
    ext_in = list(frame.get("extents") or [1.0, 1.0, 1.0])

    if flip_front_back:
        ex = _neg(ex)
        ez = _neg(ez)

    ext_x, ext_y, ext_z = float(ext_in[0]), float(ext_in[1]), float(ext_in[2])
    if rot_norm == 90:
        ex, ey = ey, _neg(ex)
        ext_x, ext_y = ext_y, ext_x
    elif rot_norm == 180:
        ex, ey = _neg(ex), _neg(ey)
    elif rot_norm == 270:
        ex, ey = _neg(ey), ex
        ext_x, ext_y = ext_y, ext_x

    out = dict(frame)
    out["ex"] = [round(ex[0], 8), round(ex[1], 8), round(ex[2], 8)]
    out["ey"] = [round(ey[0], 8), round(ey[1], 8), round(ey[2], 8)]
    out["ez"] = [round(ez[0], 8), round(ez[1], 8), round(ez[2], 8)]
    out["origin"] = [round(origin[0], 6), round(origin[1], 6), round(origin[2], 6)]
    out["extents"] = [round(ext_x, 4), round(ext_y, 4), round(ext_z, 4)]
    return out


# ---------------------------------------------------------------------------
# Task 2: Fast Z-Buffered 3D Silhouette Extraction & 3D-to-2D View Matcher
# ---------------------------------------------------------------------------


def _extract_3d_projection_cache(shape: Any, aag: BRepAAG) -> dict[str, Any]:
    """Extract coarse 3D surface triangles (for Z-buffer occlusion) and sampled B-Rep edges ONCE."""
    tri_verts: list[tuple[Vec3, Vec3, Vec3]] = []
    edges_data: list[dict[str, Any]] = []

    if shape is None:
        return {"tri_verts": tri_verts, "edges": edges_data}

    diag = math.sqrt(sum(float(s) ** 2 for s in aag.size)) if aag.size else 50.0
    defl = max(diag * 0.015, 0.25)

    try:
        from OCC.Core.BRep import BRep_Tool
        from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
        from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
        from OCC.Core.GeomAbs import GeomAbs_Circle, GeomAbs_Line
        from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_FACE
        from OCC.Core.TopExp import TopExp_Explorer, topexp
        from OCC.Core.TopLoc import TopLoc_Location
        from OCC.Core.TopTools import TopTools_IndexedMapOfShape
        from OCC.Core.TopoDS import topods

        # Ensure triangulation exists (reuse if already tessellated)
        need_mesh = False
        exp_chk = TopExp_Explorer(shape, TopAbs_FACE)
        while exp_chk.More():
            loc_c = TopLoc_Location()
            tri_c = BRep_Tool.Triangulation(topods.Face(exp_chk.Current()), loc_c)
            if tri_c is None:
                need_mesh = True
                break
            exp_chk.Next()
        if need_mesh:
            BRepMesh_IncrementalMesh(shape, defl, False, 0.5, True)

        exp_f = TopExp_Explorer(shape, TopAbs_FACE)
        while exp_f.More():
            face = topods.Face(exp_f.Current())
            loc = TopLoc_Location()
            tri = BRep_Tool.Triangulation(face, loc)
            if tri is not None:
                trsf = loc.Transformation()
                n_nodes = tri.NbNodes()
                nodes: list[Vec3] = [(0.0, 0.0, 0.0)] * (n_nodes + 1)
                for ni in range(1, n_nodes + 1):
                    p = tri.Node(ni).Transformed(trsf)
                    nodes[ni] = (float(p.X()), float(p.Y()), float(p.Z()))
                n_tris = tri.NbTriangles()
                for ti in range(1, n_tris + 1):
                    i1, i2, i3 = tri.Triangle(ti).Get()
                    tri_verts.append((nodes[i1], nodes[i2], nodes[i3]))
            exp_f.Next()

        # Deduplicated B-Rep edges
        emap = TopTools_IndexedMapOfShape()
        topexp.MapShapes(shape, TopAbs_EDGE, emap)
        n_edges = emap.Size() if hasattr(emap, "Size") else emap.Extent()
        min_dim = max(min(float(s) for s in aag.size if s > 1e-6), 1.0)
        step_target = max(min_dim * 0.12, 0.15)

        for ei in range(1, n_edges + 1):
            edge = topods.Edge(emap.FindKey(ei))
            if BRep_Tool.Degenerated(edge):
                continue
            try:
                curv = BRepAdaptor_Curve(edge)
                u0 = float(curv.FirstParameter())
                u1 = float(curv.LastParameter())
                if not (math.isfinite(u0) and math.isfinite(u1)) or abs(u1 - u0) < 1e-9:
                    continue
                ctype = curv.GetType()
                if ctype == GeomAbs_Line:
                    p0 = curv.Value(u0)
                    p1 = curv.Value(u1)
                    v0 = (float(p0.X()), float(p0.Y()), float(p0.Z()))
                    v1 = (float(p1.X()), float(p1.Y()), float(p1.Z()))
                    length = math.dist(v0, v1)
                    if length < 1e-4:
                        continue
                    n_s = max(2, min(12, int(math.ceil(length / step_target))))
                    samples = [
                        (
                            v0[0] + (v1[0] - v0[0]) * (k / n_s),
                            v0[1] + (v1[1] - v0[1]) * (k / n_s),
                            v0[2] + (v1[2] - v0[2]) * (k / n_s),
                        )
                        for k in range(n_s + 1)
                    ]
                    edges_data.append({
                        "kind": "LINE",
                        "length": length,
                        "samples": samples,
                    })
                elif ctype == GeomAbs_Circle:
                    circ = curv.Circle()
                    r = float(circ.Radius())
                    if r < 1e-4:
                        continue
                    span_rad = abs(u1 - u0)
                    span_deg = math.degrees(span_rad)
                    is_full = span_deg >= 355.0
                    length = r * span_rad
                    ax = circ.Axis().Direction()
                    ax_v = (float(ax.X()), float(ax.Y()), float(ax.Z()))
                    loc_c = circ.Location()
                    c_v = (float(loc_c.X()), float(loc_c.Y()), float(loc_c.Z()))
                    n_s = 16 if is_full else max(3, min(12, int(math.ceil(max(span_deg, 15.0) / 25.0))))
                    samples = []
                    for k in range(n_s + 1):
                        t = u0 + (u1 - u0) * (k / n_s)
                        pt = curv.Value(t)
                        samples.append((float(pt.X()), float(pt.Y()), float(pt.Z())))
                    edges_data.append({
                        "kind": "CIRCLE" if is_full else "ARC",
                        "length": length,
                        "radius": r,
                        "span_deg": min(360.0, span_deg),
                        "axis_dir": ax_v,
                        "center": c_v,
                        "samples": samples,
                    })
                else:
                    n_s = 8
                    pts_c: list[Vec3] = []
                    for k in range(n_s + 1):
                        t = u0 + (u1 - u0) * (k / n_s)
                        pt = curv.Value(t)
                        pts_c.append((float(pt.X()), float(pt.Y()), float(pt.Z())))
                    length = sum(math.dist(pts_c[k], pts_c[k + 1]) for k in range(n_s))
                    if length < 1e-4:
                        continue
                    edges_data.append({
                        "kind": "CURVE",
                        "length": length,
                        "samples": pts_c,
                    })
            except Exception:
                continue
    except Exception as exc:
        logger.warning("3D projection cache extraction failed: %s", exc)

    return {"tri_verts": tri_verts, "edges": edges_data}


def _compute_silhouette_from_basis(
    proj_cache: Mapping[str, Any],
    origin: Vec3,
    view_dir: Vec3,
    u_right: Vec3,
    v_up: Vec3,
    *,
    grid_res: int = 72,
) -> dict[str, Any]:
    """Compute Phase-G1-identical 2D silhouette metrics using fast triangle Z-buffer occlusion."""
    tri_verts = proj_cache.get("tri_verts") or []
    edges_data = proj_cache.get("edges") or []

    if not edges_data:
        return {
            "aspect": 1.0,
            "geom_count": 0,
            "circle_count": 0,
            "has_outer_circle": False,
            "x_centroid_norm": 0.5,
            "y_centroid_norm": 0.5,
            "left_half_density_ratio": 0.5,
            "top_half_density_ratio": 0.5,
            "inner_core_density_ratio": 0.0,
            "grid_4x4": [0.0] * 16,
            "axial_profile_8": [0.0] * 8,
            "vertical_profile_8": [0.0] * 8,
        }

    # Build 3x3 projection matrix rows: [u_right, v_up, view_dir]
    ox, oy, oz = origin
    ux, uy, uz = u_right
    vx, vy, vz = v_up
    dx, dy, dz = view_dir

    # Compute 2D+depth bbox from all triangles & edge samples (pure elementwise numpy, zero BLAS!)
    if np is not None and tri_verts:
        t_arr = np.asarray(tri_verts, dtype=np.float64)  # (N_tri, 3, 3)
        rx = t_arr[:, :, 0] - ox
        ry = t_arr[:, :, 1] - oy
        rz = t_arr[:, :, 2] - oz
        tu = rx * ux + ry * uy + rz * uz
        tv = rx * vx + ry * vy + rz * vz
        td = rx * dx + ry * dy + rz * dz
        t_proj = np.stack((tu, tv, td), axis=-1)  # (N_tri, 3, 3) -> (u, v, d)
        u_min = float(tu.min())
        u_max = float(tu.max())
        v_min = float(tv.min())
        v_max = float(tv.max())
        d_min = float(td.min())
        d_max = float(td.max())
    else:
        t_proj = None
        all_u: list[float] = []
        all_v: list[float] = []
        all_d: list[float] = []
        for ed in edges_data:
            for p in ed["samples"]:
                rx, ry, rz = p[0] - ox, p[1] - oy, p[2] - oz
                all_u.append(rx * ux + ry * uy + rz * uz)
                all_v.append(rx * vx + ry * vy + rz * vz)
                all_d.append(rx * dx + ry * dy + rz * dz)
        u_min, u_max = min(all_u), max(all_u)
        v_min, v_max = min(all_v), max(all_v)
        d_min, d_max = min(all_d), max(all_d)

    vw = max(u_max - u_min, 1e-6)
    vh = max(v_max - v_min, 1e-6)
    d_span = max(d_max - d_min, 1e-6)
    max_wh = max(vw, vh)

    # Rasterize triangle Z-buffer (grid_res x grid_res)
    zbuf_min3 = None
    depth_eps = max(d_span * 0.03, 0.25)
    if np is not None and t_proj is not None and len(t_proj) > 0:
        zbuf = np.full((grid_res, grid_res), -1e18, dtype=np.float64)
        inv_vw = (grid_res - 1) / vw
        inv_vh = (grid_res - 1) / vh
        # Convert triangle coordinates to grid space
        gx_t = (t_proj[:, :, 0] - u_min) * inv_vw
        gy_t = (t_proj[:, :, 1] - v_min) * inv_vh
        gd_t = t_proj[:, :, 2]

        # Compute signed 2D area to skip edge-on degenerate triangles
        x0, y0, d0 = gx_t[:, 0], gy_t[:, 0], gd_t[:, 0]
        x1, y1, d1 = gx_t[:, 1], gy_t[:, 1], gd_t[:, 1]
        x2, y2, d2 = gx_t[:, 2], gy_t[:, 2], gd_t[:, 2]
        area2 = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
        valid_idx = np.nonzero(np.abs(area2) > 1e-6)[0]

        gx_lo = np.clip(np.floor(np.minimum(np.minimum(x0, x1), x2)).astype(np.int32), 0, grid_res - 1)
        gx_hi = np.clip(np.ceil(np.maximum(np.maximum(x0, x1), x2)).astype(np.int32), 0, grid_res - 1)
        gy_lo = np.clip(np.floor(np.minimum(np.minimum(y0, y1), y2)).astype(np.int32), 0, grid_res - 1)
        gy_hi = np.clip(np.ceil(np.maximum(np.maximum(y0, y1), y2)).astype(np.int32), 0, grid_res - 1)

        # Fast-path tiny triangles (covering <= 2x2 pixels): stamp max vertex depth on bbox
        span_x = gx_hi - gx_lo
        span_y = gy_hi - gy_lo
        for ti in valid_idx:
            sx_lo, sx_hi = int(gx_lo[ti]), int(gx_hi[ti])
            sy_lo, sy_hi = int(gy_lo[ti]), int(gy_hi[ti])
            ax0, ay0, ad0 = float(x0[ti]), float(y0[ti]), float(d0[ti])
            ax1, ay1, ad1 = float(x1[ti]), float(y1[ti]), float(d1[ti])
            ax2, ay2, ad2 = float(x2[ti]), float(y2[ti]), float(d2[ti])
            if sx_hi - sx_lo <= 1 and sy_hi - sy_lo <= 1:
                # Only update if triangle centroid falls cleanly inside pixel
                cx_i = int(round((ax0 + ax1 + ax2) / 3.0))
                cy_i = int(round((ay0 + ay1 + ay2) / 3.0))
                if 0 <= cx_i < grid_res and 0 <= cy_i < grid_res:
                    d_c = (ad0 + ad1 + ad2) / 3.0
                    if d_c > zbuf[cy_i, cx_i]:
                        zbuf[cy_i, cx_i] = d_c
                continue
            inv_a = 1.0 / float(area2[ti])
            xs = np.arange(sx_lo, sx_hi + 1, dtype=np.float64)[None, :]
            ys = np.arange(sy_lo, sy_hi + 1, dtype=np.float64)[:, None]
            w0 = ((ax1 - xs) * (ay2 - ys) - (ax2 - xs) * (ay1 - ys)) * inv_a
            w1 = ((ax2 - xs) * (ay0 - ys) - (ax0 - xs) * (ay2 - ys)) * inv_a
            w2 = 1.0 - w0 - w1
            mask = (w0 >= -0.02) & (w1 >= -0.02) & (w2 >= -0.02)
            if mask.any():
                d_interp = w0 * ad0 + w1 * ad1 + w2 * ad2
                sub = zbuf[sy_lo:sy_hi + 1, sx_lo:sx_hi + 1]
                sub[mask] = np.maximum(sub[mask], d_interp[mask])

        # Compute 3x3 local-minimum Z-buffer so silhouette edges on front rims aren't self-occluded
        padded = np.pad(zbuf, 1, mode="constant", constant_values=-1e18)
        zbuf_min3 = np.minimum.reduce([
            padded[0:grid_res, 0:grid_res],
            padded[0:grid_res, 1:grid_res + 1],
            padded[0:grid_res, 2:grid_res + 2],
            padded[1:grid_res + 1, 0:grid_res],
            padded[1:grid_res + 1, 1:grid_res + 1],
            padded[1:grid_res + 1, 2:grid_res + 2],
            padded[2:grid_res + 2, 0:grid_res],
            padded[2:grid_res + 2, 1:grid_res + 1],
            padded[2:grid_res + 2, 2:grid_res + 2],
        ])

    # Pass 1: Visibility test on consecutive 2D-projected edge segments weighted by TRUE 2D projected length!
    visible_samples_per_edge: list[tuple[dict[str, Any], list[tuple[float, float, float]]]] = []
    geom_count = 0
    circle_count = 0
    has_outer_circle = False

    for ed in edges_data:
        samples = ed["samples"]
        n_pts = len(samples)
        if n_pts < 2:
            continue
        proj_pts: list[tuple[float, float, float]] = []
        for p in samples:
            rx, ry, rz = p[0] - ox, p[1] - oy, p[2] - oz
            proj_pts.append((rx * ux + ry * uy + rz * uz, rx * vx + ry * vy + rz * vz, rx * dx + ry * dy + rz * dz))
        vis_segs: list[tuple[float, float, float]] = []
        total_2d_len = 0.0
        vis_2d_len = 0.0
        for k in range(n_pts - 1):
            u0_s, v0_s, d0_s = proj_pts[k]
            u1_s, v1_s, d1_s = proj_pts[k + 1]
            seg_len_2d = math.hypot(u1_s - u0_s, v1_s - v0_s)
            if seg_len_2d < 1e-5:
                continue
            total_2d_len += seg_len_2d
            pm_u = 0.5 * (u0_s + u1_s)
            pm_v = 0.5 * (v0_s + v1_s)
            pm_d = 0.5 * (d0_s + d1_s)
            is_vis = True
            if zbuf_min3 is not None:
                gx = min(grid_res - 1, max(0, int(round((pm_u - u_min) / vw * (grid_res - 1)))))
                gy = min(grid_res - 1, max(0, int(round((pm_v - v_min) / vh * (grid_res - 1)))))
                if pm_d < float(zbuf_min3[gy, gx]) - depth_eps:
                    is_vis = False
            if is_vis:
                vis_2d_len += seg_len_2d
                vis_segs.append((pm_u, pm_v, seg_len_2d))
        if total_2d_len > 1e-4 and vis_2d_len >= total_2d_len * 0.35:
            geom_count += 1
            visible_samples_per_edge.append((ed, vis_segs))
            if ed["kind"] in ("CIRCLE", "ARC"):
                ax_e = ed.get("axis_dir")
                if ax_e is not None and abs(_dot(ax_e, view_dir)) >= 0.88:
                    circle_count += 1
                    diam = 2.0 * float(ed.get("radius") or 0.0)
                    span_deg = float(ed.get("span_deg") or 0.0)
                    if diam >= 0.78 * max_wh and (ed["kind"] == "CIRCLE" or (span_deg >= 85.0 and diam <= 1.25 * max_wh)):
                        has_outer_circle = True

    # Pass 2: Accumulate exact Phase G1 silhouette profile statistics on visible samples
    total_w = 0.0
    sum_nx = 0.0
    sum_ny = 0.0
    left_w = 0.0
    top_w = 0.0
    inner_w = 0.0
    grid = [0.0] * 16
    ax_prof_8 = [0.0] * 8
    vert_prof_8 = [0.0] * 8

    for _ed, vis_pts in visible_samples_per_edge:
        for pu, pv, w in vis_pts:
            if w <= 0.0:
                continue
            nx = min(1.0, max(0.0, (pu - u_min) / vw))
            ny = min(1.0, max(0.0, (pv - v_min) / vh))
            total_w += w
            sum_nx += nx * w
            sum_ny += ny * w
            if nx < 0.5:
                left_w += w
            if ny > 0.5:
                top_w += w
            dx_c = abs(nx - 0.5) * 2.0
            dy_c = abs(ny - 0.5) * 2.0
            if has_outer_circle:
                if math.hypot(dx_c, dy_c) <= 0.55:
                    inner_w += w
            else:
                if max(dx_c, dy_c) <= 0.55:
                    inner_w += w
            col = min(3, int(nx * 4.0))
            row = min(3, int(ny * 4.0))
            grid[row * 4 + col] += w
            ax_prof_8[min(7, int(nx * 8.0))] += w
            vert_prof_8[min(7, int(ny * 8.0))] += w

    if total_w > 1e-9:
        x_cent = round(sum_nx / total_w, 4)
        y_cent = round(sum_ny / total_w, 4)
        left_ratio = round(left_w / total_w, 4)
        top_ratio = round(top_w / total_w, 4)
        inner_ratio = round(inner_w / total_w, 4)
        grid_norm = [round(c / total_w, 4) for c in grid]
        ax8_norm = [round(c / total_w, 4) for c in ax_prof_8]
        v8_norm = [round(c / total_w, 4) for c in vert_prof_8]
    else:
        x_cent = 0.5
        y_cent = 0.5
        left_ratio = 0.5
        top_ratio = 0.5
        inner_ratio = 0.0
        grid_norm = [0.0] * 16
        ax8_norm = [0.0] * 8
        v8_norm = [0.0] * 8

    return {
        "aspect": round(vw / vh, 4),
        "geom_count": int(geom_count),
        "circle_count": int(circle_count),
        "has_outer_circle": bool(has_outer_circle),
        "x_centroid_norm": x_cent,
        "y_centroid_norm": y_cent,
        "left_half_density_ratio": left_ratio,
        "top_half_density_ratio": top_ratio,
        "inner_core_density_ratio": inner_ratio,
        "grid_4x4": grid_norm,
        "axial_profile_8": ax8_norm,
        "vertical_profile_8": v8_norm,
    }


def _compute_hlr_view_silhouette(
    shape: Any,
    origin: Vec3,
    view_dir: Vec3,
    u_right: Vec3,
) -> dict[str, Any] | None:
    """Exact OpenCASCADE HLR 2D silhouette (includes true cylinder outline edges!).

    Used automatically for compact parts (<= 80 faces, e.g. stepped shafts & motor cups,
    taking ~15 ms) or whenever ``use_hlr=True`` is explicitly requested.
    """
    if shape is None:
        return None
    try:
        from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
        from OCC.Core.BRepLib import breplib
        from OCC.Core.GeomAbs import GeomAbs_Circle, GeomAbs_Line
        from OCC.Core.gp import gp_Ax2, gp_Dir, gp_Pnt
        from OCC.Core.HLRAlgo import HLRAlgo_Projector
        from OCC.Core.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
        from OCC.Core.TopAbs import TopAbs_EDGE
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopoDS import topods

        ax2 = gp_Ax2(gp_Pnt(*origin), gp_Dir(*view_dir), gp_Dir(*u_right))
        hlr = HLRBRep_Algo()
        hlr.Add(shape)
        hlr.Projector(HLRAlgo_Projector(ax2))
        hlr.Update()
        hlr.Hide()
        hlr_shapes = HLRBRep_HLRToShape(hlr)

        # Universal 3D-BBox HLR outlier guard for silhouette alignment probe
        xd_a, yd_a = ax2.XDirection(), ax2.YDirection()
        u_ax_v = (float(xd_a.X()), float(xd_a.Y()), float(xd_a.Z()))
        v_ax_v = (float(yd_a.X()), float(yd_a.Y()), float(yd_a.Z()))
        env_2d: tuple[float, float, float, float] | None = None
        try:
            from .v3_renderer import _project_shape_bbox_2d

            env_2d = _project_shape_bbox_2d(shape, u_ax_v, v_ax_v, origin)
        except Exception:
            try:
                from OCC.Core.Bnd import Bnd_Box
                from OCC.Core.BRepBndLib import brepbndlib

                box_a = Bnd_Box()
                try:
                    brepbndlib.AddOptimal(shape, box_a, False, False)
                except Exception:
                    brepbndlib.Add(shape, box_a)
                if not box_a.IsVoid():
                    bx0, by0, bz0, bx1, by1, bz1 = box_a.Get()
                    if all(math.isfinite(v) for v in (bx0, by0, bz0, bx1, by1, bz1)):
                        ox_a, oy_a, oz_a = float(origin[0]), float(origin[1]), float(origin[2])
                        us_a: list[float] = []
                        vs_a: list[float] = []
                        for cx_a in (bx0, bx1):
                            for cy_a in (by0, by1):
                                for cz_a in (bz0, bz1):
                                    dx_a, dy_a, dz_a = cx_a - ox_a, cy_a - oy_a, cz_a - oz_a
                                    us_a.append(dx_a * u_ax_v[0] + dy_a * u_ax_v[1] + dz_a * u_ax_v[2])
                                    vs_a.append(dx_a * v_ax_v[0] + dy_a * v_ax_v[1] + dz_a * v_ax_v[2])
                        env_2d = (min(us_a), min(vs_a), max(us_a), max(vs_a))
            except Exception:
                env_2d = None

        if env_2d is not None and all(math.isfinite(v) for v in env_2d):
            span_a = max(env_2d[2] - env_2d[0], env_2d[3] - env_2d[1], 1.0)
            pad_a = max(8.0, 0.08 * span_a)
            u_lo_a, u_hi_a = env_2d[0] - pad_a, env_2d[2] + pad_a
            v_lo_a, v_hi_a = env_2d[1] - pad_a, env_2d[3] + pad_a
            has_env_a = True
        else:
            u_lo_a = v_lo_a = -float("inf")
            u_hi_a = v_hi_a = float("inf")
            has_env_a = False

        def _pt_in_env(px_v: float, py_v: float) -> bool:
            if not (math.isfinite(px_v) and math.isfinite(py_v)):
                return False
            if not has_env_a:
                return True
            return (u_lo_a <= px_v <= u_hi_a) and (v_lo_a <= py_v <= v_hi_a)

        vis_edges: list[dict[str, Any]] = []
        all_x: list[float] = []
        all_y: list[float] = []
        for comp in (
            hlr_shapes.VCompound(),
            hlr_shapes.OutLineVCompound(),
            hlr_shapes.Rg1LineVCompound(),
        ):
            if comp is None or comp.IsNull():
                continue
            exp = TopExp_Explorer(comp, TopAbs_EDGE)
            while exp.More():
                edge = topods.Edge(exp.Current())
                exp.Next()
                try:
                    breplib.BuildCurve3d(edge)
                    curv = BRepAdaptor_Curve(edge)
                    u0, u1 = float(curv.FirstParameter()), float(curv.LastParameter())
                    if not (math.isfinite(u0) and math.isfinite(u1)) or abs(u1 - u0) < 1e-9:
                        continue
                    ctype = curv.GetType()
                    if ctype == GeomAbs_Line:
                        p0, p1 = curv.Value(u0), curv.Value(u1)
                        x0, y0, x1, y1 = float(p0.X()), float(p0.Y()), float(p1.X()), float(p1.Y())
                        if not (_pt_in_env(x0, y0) and _pt_in_env(x1, y1)):
                            continue
                        length = math.hypot(x1 - x0, y1 - y0)
                        if length < 1e-4:
                            continue
                        all_x.extend((x0, x1))
                        all_y.extend((y0, y1))
                        vis_edges.append({"kind": "LINE", "p1": (x0, y0), "p2": (x1, y1), "length": length})
                    elif ctype == GeomAbs_Circle:
                        circ = curv.Circle()
                        r = float(circ.Radius())
                        if not math.isfinite(r) or r < 1e-4:
                            continue
                        span_deg = min(360.0, math.degrees(abs(u1 - u0)))
                        is_full = span_deg >= 355.0
                        n_s = 16 if is_full else max(3, min(12, int(math.ceil(max(span_deg, 15.0) / 25.0))))
                        pts = []
                        pts_ok = True
                        for k in range(n_s + 1):
                            pt = curv.Value(u0 + (u1 - u0) * (k / n_s))
                            px_c, py_c = float(pt.X()), float(pt.Y())
                            if not _pt_in_env(px_c, py_c):
                                pts_ok = False
                                break
                            pts.append((px_c, py_c))
                        if not pts_ok or not pts:
                            continue
                        for px_c, py_c in pts:
                            all_x.append(px_c)
                            all_y.append(py_c)
                        vis_edges.append({
                            "kind": "CIRCLE" if is_full else "ARC",
                            "pts": pts,
                            "radius": r,
                            "span_deg": span_deg,
                            "length": r * abs(u1 - u0),
                        })
                    else:
                        n_s = 8
                        pts = []
                        pts_ok = True
                        for k in range(n_s + 1):
                            pt = curv.Value(u0 + (u1 - u0) * (k / n_s))
                            px_s, py_s = float(pt.X()), float(pt.Y())
                            if not _pt_in_env(px_s, py_s):
                                pts_ok = False
                                break
                            pts.append((px_s, py_s))
                        if not pts_ok or len(pts) < 2:
                            continue
                        length = sum(math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1]) for k in range(n_s))
                        if not math.isfinite(length) or length < 1e-4:
                            continue
                        for px_s, py_s in pts:
                            all_x.append(px_s)
                            all_y.append(py_s)
                        vis_edges.append({"kind": "CURVE", "pts": pts, "length": length})
                except Exception:
                    continue

        if not vis_edges or not all_x:
            return None

        u_min, u_max = min(all_x), max(all_x)
        v_min, v_max = min(all_y), max(all_y)
        vw = max(u_max - u_min, 1e-6)
        vh = max(v_max - v_min, 1e-6)
        max_wh = max(vw, vh)
        min_wh = min(vw, vh)
        step_target = max(min_wh * 0.12, 1e-3)

        circle_count = 0
        has_outer_circle = False
        for e in vis_edges:
            if e["kind"] in ("CIRCLE", "ARC"):
                circle_count += 1
                diam = 2.0 * float(e["radius"])
                if diam >= 0.78 * max_wh and (e["kind"] == "CIRCLE" or (float(e["span_deg"]) >= 85.0 and diam <= 1.25 * max_wh)):
                    has_outer_circle = True

        total_w = sum_nx = sum_ny = left_w = top_w = inner_w = 0.0
        grid = [0.0] * 16
        ax_prof_8 = [0.0] * 8
        vert_prof_8 = [0.0] * 8

        def _accum(px: float, py: float, w: float) -> None:
            nonlocal total_w, sum_nx, sum_ny, left_w, top_w, inner_w
            if w <= 0.0:
                return
            nx = min(1.0, max(0.0, (px - u_min) / vw))
            ny = min(1.0, max(0.0, (py - v_min) / vh))
            total_w += w
            sum_nx += nx * w
            sum_ny += ny * w
            if nx < 0.5:
                left_w += w
            if ny > 0.5:
                top_w += w
            dx_c = abs(nx - 0.5) * 2.0
            dy_c = abs(ny - 0.5) * 2.0
            if has_outer_circle:
                if math.hypot(dx_c, dy_c) <= 0.55:
                    inner_w += w
            else:
                if max(dx_c, dy_c) <= 0.55:
                    inner_w += w
            grid[min(3, int(ny * 4.0)) * 4 + min(3, int(nx * 4.0))] += w
            ax_prof_8[min(7, int(nx * 8.0))] += w
            vert_prof_8[min(7, int(ny * 8.0))] += w

        for e in vis_edges:
            if e["kind"] == "LINE":
                x0, y0 = e["p1"]
                x1, y1 = e["p2"]
                w_tot = float(e["length"])
                n = max(1, min(16, int(math.ceil(w_tot / step_target))))
                dw = w_tot / n
                for k in range(n):
                    t = (k + 0.5) / n
                    _accum(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, dw)
            else:
                pts = e["pts"]
                for k in range(len(pts) - 1):
                    x0, y0 = pts[k]
                    x1, y1 = pts[k + 1]
                    seg_l = math.hypot(x1 - x0, y1 - y0)
                    _accum(0.5 * (x0 + x1), 0.5 * (y0 + y1), seg_l)

        if total_w <= 1e-9:
            return None
        return {
            "aspect": round(vw / vh, 4),
            "geom_count": len(vis_edges),
            "circle_count": int(circle_count),
            "has_outer_circle": bool(has_outer_circle),
            "x_centroid_norm": round(sum_nx / total_w, 4),
            "y_centroid_norm": round(sum_ny / total_w, 4),
            "left_half_density_ratio": round(left_w / total_w, 4),
            "top_half_density_ratio": round(top_w / total_w, 4),
            "inner_core_density_ratio": round(inner_w / total_w, 4),
            "grid_4x4": [round(c / total_w, 4) for c in grid],
            "axial_profile_8": [round(c / total_w, 4) for c in ax_prof_8],
            "vertical_profile_8": [round(c / total_w, 4) for c in vert_prof_8],
        }
    except Exception as exc:
        logger.warning("HLR silhouette computation failed, falling back to Z-buffer: %s", exc)
        return None


def compute_3d_view_silhouette(
    shape: Any,
    aag: BRepAAG,
    frame: Mapping[str, Any],
    view_name: str,
    *,
    use_hlr: bool = False,
    _proj_cache: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute Phase-G1-compatible 2D silhouette fingerprint of a 3D shape along a canonical view."""
    _, _, _, origin = _frame_axes(frame)
    vdir, uright, vup = canonical_view_basis(frame, view_name)
    # Use exact OpenCASCADE HLR automatically for compact parts (<= 80 faces, e.g. shafts/cups, ~15ms)
    # so cylinder silhouette outline lines match 2D engineering drawings 100%!
    if use_hlr or (shape is not None and len(aag.faces) <= 80):
        hlr_sil = _compute_hlr_view_silhouette(shape, origin, vdir, uright)
        if hlr_sil is not None:
            return hlr_sil
    cache = _proj_cache if _proj_cache is not None else _extract_3d_projection_cache(shape, aag)
    return _compute_silhouette_from_basis(cache, origin, vdir, uright, vup)


def _rotate_silhouette_2d(sil: Mapping[str, Any], rot_deg: int) -> dict[str, Any]:
    """Exact O(1) 2D rotation of a silhouette fingerprint matching ``apply_frame_rotation(front_rot_deg)``."""
    r = int(rot_deg) % 360
    if r == 0:
        return dict(sil)
    g_in = list(sil.get("grid_4x4") or [0.0] * 16)
    if len(g_in) != 16:
        g_in = [0.0] * 16
    g_out = [0.0] * 16

    asp = float(sil.get("aspect") or 1.0)
    xc = float(sil.get("x_centroid_norm") or 0.5)
    yc = float(sil.get("y_centroid_norm") or 0.5)
    lh = float(sil.get("left_half_density_ratio") or 0.5)
    th = float(sil.get("top_half_density_ratio") or 0.5)
    ax8 = list(sil.get("axial_profile_8") or [0.0] * 8)
    v8 = list(sil.get("vertical_profile_8") or [0.0] * 8)

    if r == 90:
        # (nx', ny') = (ny, 1 - nx) -> col' = row, row' = 3 - col
        for row in range(4):
            for col in range(4):
                g_out[(3 - col) * 4 + row] = g_in[row * 4 + col]
        asp_o = 1.0 / max(asp, 1e-6)
        xc_o, yc_o = yc, 1.0 - xc
        lh_o, th_o = 1.0 - th, lh
        ax8_o, v8_o = v8, list(reversed(ax8))
    elif r == 180:
        # (nx', ny') = (1 - nx, 1 - ny) -> row' = 3 - row, col' = 3 - col
        for row in range(4):
            for col in range(4):
                g_out[(3 - row) * 4 + (3 - col)] = g_in[row * 4 + col]
        asp_o = asp
        xc_o, yc_o = 1.0 - xc, 1.0 - yc
        lh_o, th_o = 1.0 - lh, 1.0 - th
        ax8_o, v8_o = list(reversed(ax8)), list(reversed(v8))
    else:  # 270
        # (nx', ny') = (1 - ny, nx) -> col' = 3 - row, row' = col
        for row in range(4):
            for col in range(4):
                g_out[col * 4 + (3 - row)] = g_in[row * 4 + col]
        asp_o = 1.0 / max(asp, 1e-6)
        xc_o, yc_o = 1.0 - yc, xc
        lh_o, th_o = th, 1.0 - lh
        ax8_o, v8_o = list(reversed(v8)), ax8

    return {
        **sil,
        "aspect": round(asp_o, 4),
        "x_centroid_norm": round(xc_o, 4),
        "y_centroid_norm": round(yc_o, 4),
        "left_half_density_ratio": round(lh_o, 4),
        "top_half_density_ratio": round(th_o, 4),
        "grid_4x4": g_out,
        "axial_profile_8": ax8_o,
        "vertical_profile_8": v8_o,
    }


def _flip_silhouette_vertical_2d(sil: Mapping[str, Any]) -> dict[str, Any]:
    """Flip a 2D silhouette top-to-bottom ``(nx, ny) -> (nx, 1 - ny)``."""
    g_in = list(sil.get("grid_4x4") or [0.0] * 16)
    g_out = [0.0] * 16
    if len(g_in) == 16:
        for row in range(4):
            for col in range(4):
                g_out[(3 - row) * 4 + col] = g_in[row * 4 + col]
    return {
        **sil,
        "y_centroid_norm": round(1.0 - float(sil.get("y_centroid_norm") or 0.5), 4),
        "top_half_density_ratio": round(1.0 - float(sil.get("top_half_density_ratio") or 0.5), 4),
        "grid_4x4": g_out,
        "vertical_profile_8": list(reversed(sil.get("vertical_profile_8") or [0.0] * 8)),
    }


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot_v = sum(float(x) * float(y) for x, y in zip(a, b))
    na = math.sqrt(sum(float(x) ** 2 for x in a))
    nb = math.sqrt(sum(float(y) ** 2 for y in b))
    if na <= 1e-9 or nb <= 1e-9:
        return 0.0
    return dot_v / (na * nb)


def _score_single_view_match(
    sil_3d: Mapping[str, Any],
    ref_sp: Mapping[str, Any],
    *,
    is_shaft: bool = False,
) -> float:
    """Score similarity between a projected 3D view silhouette and a reference 2D silhouette."""
    asp3 = max(float(sil_3d.get("aspect") or 1.0), 1e-4)
    aspr = max(float(ref_sp.get("aspect") or 1.0), 1e-4)
    asp_err = abs(math.log(asp3 / aspr))

    g3 = sil_3d.get("grid_4x4") or []
    gr = ref_sp.get("grid_4x4") or []
    g_cos = _cosine_similarity(g3, gr) if (len(g3) == 16 and len(gr) == 16) else 0.0

    xc3 = float(sil_3d.get("x_centroid_norm") or 0.5)
    yc3 = float(sil_3d.get("y_centroid_norm") or 0.5)
    xcr = float(ref_sp.get("x_centroid_norm") or 0.5)
    ycr = float(ref_sp.get("y_centroid_norm") or 0.5)

    lh3 = float(sil_3d.get("left_half_density_ratio") or 0.5)
    th3 = float(sil_3d.get("top_half_density_ratio") or 0.5)
    lhr = float(ref_sp.get("left_half_density_ratio") or 0.5)
    thr = float(ref_sp.get("top_half_density_ratio") or 0.5)

    ic3 = float(sil_3d.get("inner_core_density_ratio") or 0.0)
    icr = float(ref_sp.get("inner_core_density_ratio") or 0.0)

    # Strong penalty for aspect mismatch (distinguishes horizontal vs vertical orientation)
    score = -2.8 * asp_err + 2.2 * g_cos
    score -= 1.6 * abs(xc3 - xcr) + 1.6 * abs(yc3 - ycr)
    score -= 1.4 * abs(lh3 - lhr) + 1.4 * abs(th3 - thr)
    score -= 0.7 * abs(ic3 - icr)

    # Polarity sign agreement when reference view has measurable left/right or top/bottom asymmetry
    pol_weight = 1.4 if is_shaft else 0.55
    if abs(xcr - 0.5) >= 0.008 and abs(xc3 - 0.5) >= 0.005:
        score += pol_weight if ((xc3 - 0.5) * (xcr - 0.5) > 0.0) else -pol_weight
    if abs(lhr - 0.5) >= 0.015 and abs(lh3 - 0.5) >= 0.008:
        score += pol_weight if ((lh3 - 0.5) * (lhr - 0.5) > 0.0) else -pol_weight
    if abs(ycr - 0.5) >= 0.010 and abs(yc3 - 0.5) >= 0.006:
        score += 0.45 if ((yc3 - 0.5) * (ycr - 0.5) > 0.0) else -0.45
    if abs(thr - 0.5) >= 0.015 and abs(th3 - 0.5) >= 0.008:
        score += 0.45 if ((th3 - 0.5) * (thr - 0.5) > 0.0) else -0.45

    # On slender shafts, compare 4 horizontal column sums AND inner-middle asymmetry (col2 - col1)
    # plus end-cap vs groove vertical wall density for razor-sharp left/right polarity!
    if is_shaft and len(g3) == 16 and len(gr) == 16:
        col3 = [sum(g3[r * 4 + c] for r in range(4)) for c in range(4)]
        colr = [sum(gr[r * 4 + c] for r in range(4)) for c in range(4)]
        score += 1.5 * _cosine_similarity(col3, colr)
        # Middle-body offset (col2 - col1) tracks which end has the longer stepped shoulder vs shorter tip
        mid3 = col3[2] - col3[1]
        midr = colr[2] - colr[1]
        if abs(midr) >= 0.005 and abs(mid3) >= 0.005:
            score += 1.0 if (mid3 * midr > 0.0) else -1.0
        # End-bin asymmetry (col3 - col0)
        end3 = col3[3] - col3[0]
        endr = colr[3] - colr[0]
        if abs(endr) >= 0.010 and abs(end3) >= 0.010:
            score += 0.9 if (end3 * endr > 0.0) else -0.9

    # Single-view edge/circle complexity closeness (distinguishes closed cup cap vs open cup cavity
    # even when the reference drawing only has a single FRONT view, e.g. 4 circles vs 7 circles)
    g3_cnt = int(sil_3d.get("geom_count") or 0)
    gr_cnt = int(ref_sp.get("geom_count") or 0)
    c3_cnt = int(sil_3d.get("circle_count") or 0)
    cr_cnt = int(ref_sp.get("circle_count") or 0)
    if g3_cnt > 0 and gr_cnt > 0:
        score -= 0.35 * abs(math.log((g3_cnt + 1.0) / (gr_cnt + 1.0)))
    if c3_cnt > 0 and cr_cnt > 0:
        score -= 0.35 * abs(math.log((c3_cnt + 1.0) / (cr_cnt + 1.0)))

    return score


def _extract_clean_recommended_views(ref_view_topology: Mapping[str, Any] | None) -> list[str]:
    """Derive clean non-empty canonical view list from reference view topology."""
    if not isinstance(ref_view_topology, Mapping) or not ref_view_topology:
        return ["front", "top", "right"]

    found: set[str] = set()
    views_list = ref_view_topology.get("views")
    if isinstance(views_list, Sequence) and not isinstance(views_list, (str, bytes)):
        for entry in views_list:
            if not isinstance(entry, Mapping):
                continue
            w = float(entry.get("width") or 0.0)
            h = float(entry.get("height") or 0.0)
            sp = entry.get("silhouette_profile")
            if isinstance(sp, Mapping) and "geom_count" in sp and int(sp.get("geom_count") or 0) <= 0:
                continue
            if ("width" in entry or "height" in entry) and (w <= 1e-3 or h <= 1e-3):
                continue
            if entry.get("is_section"):
                found.add("section")
                continue
            vt = str(entry.get("view_type") or "").strip().lower()
            if vt in CANONICAL_ALL_VIEWS:
                found.add(vt)
            elif "section" in vt or vt.startswith("sec"):
                found.add("section")

    # Fallback to boolean has_* flags ONLY if views list wasn't populated
    if not found:
        for cname in CANONICAL_ALL_VIEWS:
            if ref_view_topology.get(f"has_{cname}"):
                found.add(cname)

    if not found:
        return ["front", "top", "right"]
    found.add("front")

    ortho_found = found - {"section"}
    if ortho_found == {"front", "right", "back"}:
        ordered = ["front", "right", "back"]
    else:
        ordered = [v for v in CANONICAL_ORTHO_VIEWS if v in ortho_found]
    if "section" in found:
        ordered.append("section")
    return ordered


def align_3d_to_reference_views(
    shape: Any,
    aag: BRepAAG,
    ref_view_topology: Mapping[str, Any] | None,
    *,
    classification: Mapping[str, Any] | None = None,
    tube_spine: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Universally align a 3D model's canonical frame to a reference 2D drawing's view topology.

    Resolves:
      1. Canonical 3D frame: preserves proven rotational canonical frame bit-for-bit for
         ``IMPELLER_BLADE`` / ``SHAFT`` / ``CASING_RING`` (``ROTATIONAL_DISK`` / ``ROTATIONAL_SHAFT``),
         and uses V5 Dominant-Face & Straight-Leg Orthogonal Alignment (``compute_orthogonal_frame_v5``)
         for all non-rotational parts (``HEATPIPE_TUBE``, ``FIN_STACK``, ``COLDPLATE_PLATE``,
         ``ASSEMBLY_MODULE``, ``HOUSING_BLOWER``, ``COVER_SHELL``, ``BRACKET``, ``PLATE_HOUSING_BRACKET``).
      2. ``flip_front_back`` (front vs back polarity via Z-buffered visible geometry & inner core density),
      3. ``front_rot_deg`` in ``{0, 90, 180, 270}`` (in-plane rotation & left-right polarity),
      4. ``section_orientation`` (``"horizontal"`` vs ``"vertical"``) & ``section_flip_vertical``,
      5. Clean ``recommended_views`` (non-empty canonical views only).
    """
    raw_base_frame = compute_canonical_frame(shape, aag, classification)
    cls_d = dict(classification) if isinstance(classification, Mapping) else {}
    part_fam_u = str(cls_d.get("part_family") or "").upper()
    raw_kind_u = str(raw_base_frame.get("orientation_kind") or "").upper()
    is_rotational_part = (
        part_fam_u in ("IMPELLER_BLADE", "SHAFT", "CASING_RING")
        or raw_kind_u in ("ROTATIONAL_DISK", "ROTATIONAL_SHAFT")
        or bool(cls_d.get("is_rotationally_symmetric"))
    )
    if is_rotational_part:
        base_frame = raw_base_frame
        v5_method = "ROTATIONAL_PRESERVED"
    else:
        try:
            from .frame_alignment_v5 import compute_orthogonal_frame_v5

            base_frame = compute_orthogonal_frame_v5(
                shape,
                aag,
                cls_d or None,
                tube_spine=tube_spine,
                base_frame=raw_base_frame,
            )
            v5_method = str(base_frame.get("alignment_method_v5") or "V5_ORTHOGONAL")
        except Exception as exc:
            logger.warning("frame_alignment_v5 failed in align_3d_to_reference_views, falling back: %s", exc)
            base_frame = raw_base_frame
            v5_method = "CANONICAL_FALLBACK"

    orient_kind = str(base_frame["orientation_kind"])
    is_shaft = orient_kind == "ROTATIONAL_SHAFT"
    recommended_views = _extract_clean_recommended_views(ref_view_topology)

    # Extract reference view entries by canonical role
    ref_by_type: dict[str, Mapping[str, Any]] = {}
    if isinstance(ref_view_topology, Mapping):
        for entry in (ref_view_topology.get("views") or []):
            if not isinstance(entry, Mapping):
                continue
            vt = "section" if entry.get("is_section") else str(entry.get("view_type") or "").strip().lower()
            if vt in CANONICAL_ALL_VIEWS and vt not in ref_by_type:
                ref_by_type[vt] = entry

    ref_front = ref_by_type.get("front")
    ref_back = ref_by_type.get("back")
    ref_sec = ref_by_type.get("section")

    ref_front_sp = (ref_front.get("silhouette_profile") if isinstance(ref_front, Mapping) else None) or {}
    ref_back_sp = (ref_back.get("silhouette_profile") if isinstance(ref_back, Mapping) else None) or {}
    ref_sec_sp = (ref_sec.get("silhouette_profile") if isinstance(ref_sec, Mapping) else None) or {}

    # Default plan when no reference silhouette exists
    if not ref_front_sp and not ref_back_sp and not ref_sec:
        return {
            "canonical_axes": {
                "ex": base_frame["ex"],
                "ey": base_frame["ey"],
                "ez": base_frame["ez"],
                "origin": base_frame["origin"],
            },
            "orientation_kind": orient_kind,
            "flip_front_back": False,
            "front_rot_deg": 0,
            "section_orientation": "horizontal",
            "section_flip_vertical": False,
            "recommended_views": recommended_views,
            "alignment_confidence": 0.5,
            "alignment_method_v5": v5_method,
            "evidence": {
                "mode": "CANONICAL_ONLY_NO_REF_SILHOUETTE",
                "alignment_method_v5": v5_method,
            },
        }

    # Extract 3D triangles + edges ONCE
    proj_cache = _extract_3d_projection_cache(shape, aag)

    # V5.1 C1: Universal 24-Orientation SO(3) Multi-View Cube Solver for non-rotational, non-heatpipe parts!
    # Preserves proven 8-orientation path verbatim for rotational parts (IMPELLER/SHAFT/CASING) & HEATPIPE_TUBE.
    ref_ortho_sps: dict[str, Mapping[str, Any]] = {}
    for vn_k in CANONICAL_ORTHO_VIEWS:
        ent = ref_by_type.get(vn_k)
        sp_k = (ent.get("silhouette_profile") if isinstance(ent, Mapping) else None) or {}
        if sp_k and float(sp_k.get("aspect") or 0.0) > 1e-4:
            ref_ortho_sps[vn_k] = sp_k

    is_tube_part = part_fam_u in ("HEATPIPE_TUBE", "TUBE_PIPE") or orient_kind == "HEATPIPE_ORTHO"
    use_so3_24 = (not is_rotational_part) and (not is_tube_part) and len(ref_ortho_sps) >= 2

    cube_so3_solved = False
    cube_evidence: dict[str, Any] = {}
    sil_front_0 = compute_3d_view_silhouette(shape, aag, base_frame, "front", _proj_cache=proj_cache)
    sil_back_0 = compute_3d_view_silhouette(shape, aag, base_frame, "back", _proj_cache=proj_cache)

    if use_so3_24:
        from .frame_alignment_v5 import detect_keyhole_notch_direction, enumerate_24_so3_frames

        u0, u1, u2, origin_b = _frame_axes(base_frame)
        # Project the 6 faces of the orthogonal cube ONCE with deterministic right-handed reference bases
        # strictly obeying (vdir x r_ref == u_ref) matching canonical_view_basis!
        cube_face_defs: list[tuple[Vec3, Vec3, Vec3]] = [
            (u2, u0, u1),
            (_neg(u2), _neg(u0), u1),
            (u1, u0, _neg(u2)),
            (_neg(u1), u0, u2),
            (u0, _neg(u2), u1),
            (_neg(u0), u2, u1),
        ]
        face_sils: list[tuple[Vec3, Vec3, Vec3, dict[str, Any]]] = []
        for f_vdir, f_rref, f_uref in cube_face_defs:
            f_sil = _compute_silhouette_from_basis(proj_cache, origin_b, f_vdir, f_rref, f_uref)
            face_sils.append((f_vdir, f_rref, f_uref, f_sil))

        def _get_cube_view_sil(cand_frame: Mapping[str, Any], vn_q: str) -> dict[str, Any]:
            vdir, uright, _vup = canonical_view_basis(cand_frame, vn_q)
            for f_vdir, f_rref, f_uref, f_sil in face_sils:
                if _dot(vdir, f_vdir) > 0.95:
                    if _dot(uright, f_rref) > 0.9:
                        return f_sil
                    if _dot(uright, f_uref) > 0.9:
                        return _rotate_silhouette_2d(f_sil, 90)
                    if _dot(uright, f_rref) < -0.9:
                        return _rotate_silhouette_2d(f_sil, 180)
                    return _rotate_silhouette_2d(f_sil, 270)
            return compute_3d_view_silhouette(shape, aag, cand_frame, vn_q, _proj_cache=proj_cache)

        kh_info = detect_keyhole_notch_direction(aag)
        view_weights = {
            "front": 1.6,
            "back": 1.1,
            "top": 1.15,
            "bottom": 1.0,
            "left": 1.15,
            "right": 1.15,
        }
        cand_frames_24 = enumerate_24_so3_frames(base_frame)
        best_score = -1e18
        second_score = -1e18
        best_frame_24: dict[str, Any] = dict(base_frame)
        scored_24: list[dict[str, Any]] = []

        for cf in cand_frames_24:
            tot_sc = 0.0
            s_front_cf = _get_cube_view_sil(cf, "front")
            s_back_cf = _get_cube_view_sil(cf, "back")

            # Front-vs-back relative complexity differential
            if ref_front_sp and ref_back_sp:
                g_rf = max(int(ref_front_sp.get("geom_count") or 0), 1)
                g_rb = max(int(ref_back_sp.get("geom_count") or 0), 1)
                g_3f = max(int(s_front_cf.get("geom_count") or 0), 1)
                g_3b = max(int(s_back_cf.get("geom_count") or 0), 1)
                log_ref_g = math.log(g_rf / g_rb)
                log_3d_g = math.log(g_3f / g_3b)
                if abs(log_ref_g) >= 0.22 and abs(log_3d_g) >= 0.07:
                    tot_sc += 2.0 if (log_ref_g * log_3d_g > 0.0) else -2.0

            # Multi-view silhouette + aspect + visible-circle-contrast scoring across ALL GT ortho views
            for vn_q, ref_sp_q in ref_ortho_sps.items():
                sil_q = s_front_cf if vn_q == "front" else (s_back_cf if vn_q == "back" else _get_cube_view_sil(cf, vn_q))
                wv = view_weights.get(vn_q, 1.0)
                tot_sc += wv * _score_single_view_match(sil_q, ref_sp_q, is_shaft=False)

                # Extra multi-view aspect coherence (sharp separator for 90° Yaw / Pitch swaps!)
                asp3_q = max(float(sil_q.get("aspect") or 1.0), 1e-4)
                aspr_q = max(float(ref_sp_q.get("aspect") or 1.0), 1e-4)
                tot_sc -= wv * 1.6 * abs(math.log(asp3_q / aspr_q))

                # Visible circle-presence contrast (e.g. keyhole endplate circ>=4 vs fin side circ=0)
                c3_q = int(sil_q.get("circle_count") or 0)
                cr_q = int(ref_sp_q.get("circle_count") or 0)
                if cr_q == 0 and c3_q >= 4:
                    tot_sc -= 1.2 * wv
                elif cr_q >= 4 and c3_q == 0:
                    tot_sc -= 1.2 * wv
                elif cr_q >= 4 and c3_q >= 2:
                    tot_sc += 0.6 * wv

            # Keyhole upright prior (+ey aligns with teardrop notch direction)
            if kh_info is not None:
                u_notch_k = kh_info[0]
                d_ey = _dot(u_notch_k, _unit(cf["ey"]))
                if d_ey > 0.70:
                    tot_sc += 1.8
                elif d_ey < -0.70:
                    tot_sc -= 1.8

            # Tiny stability tie-breaker for symmetric geometries
            if _dot(_unit(cf["ez"]), u2) > 0.9:
                tot_sc += 0.05
            if _dot(_unit(cf["ex"]), u0) > 0.9:
                tot_sc += 0.02

            scored_24.append({"so3_tag": cf.get("so3_tag"), "score": round(tot_sc, 4)})
            if tot_sc > best_score:
                second_score = best_score
                best_score = tot_sc
                best_frame_24 = cf
            elif tot_sc > second_score:
                second_score = tot_sc

        aligned_frame = dict(best_frame_24)
        # Recompute canonical extents in the winning SO(3) frame
        bx, by, bz = _unit(aligned_frame["ex"]), _unit(aligned_frame["ey"]), _unit(aligned_frame["ez"])
        from .frame_alignment_v5 import _extent_along, _sample_shape_points_3d

        pts_so3 = _sample_shape_points_3d(shape, aag)
        aligned_frame["extents"] = [
            round(_extent_along(pts_so3, bx), 4),
            round(_extent_along(pts_so3, by), 4),
            round(_extent_along(pts_so3, bz), 4),
        ]
        flip_front_back = bool(_dot(bz, u2) < -0.9)
        front_rot_deg = 0
        cube_so3_solved = True
        v5_method = f"{v5_method}+SO3_24CUBE"
        scored_24.sort(key=lambda x: -x["score"])
        cube_evidence = {
            "ortho_views_scored": sorted(ref_ortho_sps.keys()),
            "winner_tag": aligned_frame.get("so3_tag"),
            "top3": scored_24[:3],
            "base_ez_preserved": bool(abs(_dot(bz, u2)) > 0.9),
        }
    else:
        # Evaluate all 8 combinations: flip_front_back in (False, True) x front_rot_deg in (0, 90, 180, 270)
        # Note: for ROTATIONAL_SHAFT with no back view, front/back flip isn't needed because 180° in-plane
        # rotation already flips left/right polarity cleanly (and shafts are axisymmetric around ex).
        flip_candidates = (False,) if (is_shaft and not ref_back_sp) else (False, True)

        best_score = -1e18
        second_score = -1e18
        best_cfg = (False, 0)
        candidate_scores: list[dict[str, Any]] = []

        for flip_fb in flip_candidates:
            s_front_base = sil_back_0 if flip_fb else sil_front_0
            s_back_base = sil_front_0 if flip_fb else sil_back_0

            # Front-vs-back complexity & inner-core differential bonus (invariant to in-plane rotation!)
            fb_diff_bonus = 0.0
            if ref_front_sp and ref_back_sp:
                g_rf = max(int(ref_front_sp.get("geom_count") or 0), 1)
                g_rb = max(int(ref_back_sp.get("geom_count") or 0), 1)
                g_3f = max(int(s_front_base.get("geom_count") or 0), 1)
                g_3b = max(int(s_back_base.get("geom_count") or 0), 1)
                log_ref_g = math.log(g_rf / g_rb)
                log_3d_g = math.log(g_3f / g_3b)
                if abs(log_ref_g) >= 0.22 and abs(log_3d_g) >= 0.07:
                    # Relative complexity ordering agreement (e.g. smooth dome vs open cavity!)
                    fb_diff_bonus += 2.2 if (log_ref_g * log_3d_g > 0.0) else -2.2

                c_rf = int(ref_front_sp.get("circle_count") or 0) + 1
                c_rb = int(ref_back_sp.get("circle_count") or 0) + 1
                c_3f = int(s_front_base.get("circle_count") or 0) + 1
                c_3b = int(s_back_base.get("circle_count") or 0) + 1
                log_ref_c = math.log(c_rf / c_rb)
                log_3d_c = math.log(c_3f / c_3b)
                if abs(log_ref_c) >= 0.30 and abs(log_3d_c) >= 0.09:
                    fb_diff_bonus += 1.2 if (log_ref_c * log_3d_c > 0.0) else -1.2

                ic_rf = float(ref_front_sp.get("inner_core_density_ratio") or 0.0)
                ic_rb = float(ref_back_sp.get("inner_core_density_ratio") or 0.0)
                ic_3f = float(s_front_base.get("inner_core_density_ratio") or 0.0)
                ic_3b = float(s_back_base.get("inner_core_density_ratio") or 0.0)
                if abs(ic_rf - ic_rb) >= 0.06 and abs(ic_3f - ic_3b) >= 0.04:
                    fb_diff_bonus += 1.4 if ((ic_rf - ic_rb) * (ic_3f - ic_3b) > 0.0) else -1.4

            for rot_deg in (0, 90, 180, 270):
                s_front_rot = _rotate_silhouette_2d(s_front_base, rot_deg)
                back_rot_deg = (-rot_deg) % 360
                s_back_rot = _rotate_silhouette_2d(s_back_base, back_rot_deg)

                total = fb_diff_bonus
                if ref_front_sp:
                    total += _score_single_view_match(s_front_rot, ref_front_sp, is_shaft=is_shaft)
                if ref_back_sp:
                    total += 0.65 * _score_single_view_match(s_back_rot, ref_back_sp, is_shaft=is_shaft)
                # Gentle stability prior preferring unflipped / unrotated when views are completely symmetric
                if not flip_fb:
                    total += 0.03
                if rot_deg == 0:
                    total += 0.02

                candidate_scores.append({
                    "flip_front_back": flip_fb,
                    "front_rot_deg": rot_deg,
                    "score": round(total, 4),
                })
                if total > best_score:
                    second_score = best_score
                    best_score = total
                    best_cfg = (flip_fb, rot_deg)
                elif total > second_score:
                    second_score = total

        flip_front_back, front_rot_deg = best_cfg
        aligned_frame = apply_frame_rotation(
            base_frame,
            flip_front_back=flip_front_back,
            front_rot_deg=front_rot_deg,
        )

    # Section view orientation & vertical polarity
    section_orientation = "horizontal"
    section_flip_vertical = False
    sec_evidence: dict[str, Any] = {}

    if isinstance(ref_sec, Mapping):
        sec_w = float(ref_sec.get("width") or 0.0)
        sec_h = float(ref_sec.get("height") or 0.0)
        sec_asp = float(ref_sec_sp.get("aspect") or (sec_w / max(sec_h, 1e-6) if sec_h > 1e-6 else 1.0))
        section_orientation = "vertical" if sec_asp < 0.75 else "horizontal"
        sec_evidence["ref_section_aspect"] = round(sec_asp, 4)

        if ref_sec_sp:
            # Horizontal section projects width x depth (matches top view); vertical section projects depth x height (matches right view)
            sec_probe_view = "right" if section_orientation == "vertical" else "top"
            sil_sec = compute_3d_view_silhouette(
                shape, aag, aligned_frame, sec_probe_view, _proj_cache=proj_cache
            )
            sil_sec_flip = _flip_silhouette_vertical_2d(sil_sec)
            sc_norm = _score_single_view_match(sil_sec, ref_sec_sp, is_shaft=False)
            sc_flip = _score_single_view_match(sil_sec_flip, ref_sec_sp, is_shaft=False)
            # Only flip vertical if the flipped silhouette is distinctly a better match
            if sc_flip > sc_norm + 0.08:
                section_flip_vertical = True
            sec_evidence["section_score_normal"] = round(sc_norm, 4)
            sec_evidence["section_score_flipped"] = round(sc_flip, 4)
            sec_evidence["sec_3d_yc"] = sil_sec.get("y_centroid_norm")
            sec_evidence["sec_ref_yc"] = ref_sec_sp.get("y_centroid_norm")

    margin = max(0.0, best_score - second_score) if second_score > -1e17 else 0.5
    confidence = round(min(0.99, 0.55 + 0.44 * (1.0 - math.exp(-margin * 1.2))), 3)

    return {
        "canonical_axes": {
            "ex": aligned_frame["ex"],
            "ey": aligned_frame["ey"],
            "ez": aligned_frame["ez"],
            "origin": aligned_frame["origin"],
        },
        "orientation_kind": orient_kind,
        "flip_front_back": bool(flip_front_back),
        "front_rot_deg": int(front_rot_deg),
        "cube_so3_solved": bool(cube_so3_solved),
        "section_orientation": section_orientation,
        "section_flip_vertical": bool(section_flip_vertical),
        "recommended_views": recommended_views,
        "alignment_confidence": confidence,
        "alignment_method_v5": v5_method,
        "evidence": {
            "alignment_method_v5": v5_method,
            "cube_so3": cube_evidence,
            "base_front_sil": {
                "geom_count": sil_front_0["geom_count"],
                "circle_count": sil_front_0["circle_count"],
                "inner_core_density_ratio": sil_front_0["inner_core_density_ratio"],
                "x_centroid_norm": sil_front_0["x_centroid_norm"],
                "left_half_density_ratio": sil_front_0["left_half_density_ratio"],
                "aspect": sil_front_0["aspect"],
            },
            "base_back_sil": {
                "geom_count": sil_back_0["geom_count"],
                "circle_count": sil_back_0["circle_count"],
                "inner_core_density_ratio": sil_back_0["inner_core_density_ratio"],
                "x_centroid_norm": sil_back_0["x_centroid_norm"],
                "left_half_density_ratio": sil_back_0["left_half_density_ratio"],
                "aspect": sil_back_0["aspect"],
            },
            "best_score": round(best_score, 4),
            "score_margin": round(margin, 4),
            "section": sec_evidence,
        },
    }
