"""Phase 1: Unified B-Rep Attributed Adjacency Graph (AAG) core for V3.

Builds a single topological + geometric graph per STEP shape using OpenCASCADE
``TopExp.MapShapesAndAncestors`` so downstream primitive extractors, semantic
subgraph recognizers, 3D face picking, native tolerance recommendation, and
V3 1:1 mm drawing rendering all share one stable ``face_id`` identity.
"""

from __future__ import annotations

import hashlib
import math
import threading
from dataclasses import dataclass, field
from typing import Any, Sequence

from OCC.Core.Bnd import Bnd_Box
from OCC.Core.BRep import BRep_Tool
from OCC.Core.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from OCC.Core.BRepBndLib import brepbndlib
from OCC.Core.BRepGProp import brepgprop
from OCC.Core.BRepLProp import BRepLProp_SLProps
from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
from OCC.Core.BRepTopAdaptor import BRepTopAdaptor_FClass2d
from OCC.Core.BRepTools import breptools
from OCC.Core.gp import gp_Pnt2d
from OCC.Core.TopAbs import TopAbs_IN, TopAbs_ON
from OCC.Core.GeomAbs import (
    GeomAbs_BSplineSurface,
    GeomAbs_Circle,
    GeomAbs_Cone,
    GeomAbs_Cylinder,
    GeomAbs_Line,
    GeomAbs_Plane,
    GeomAbs_Sphere,
    GeomAbs_Torus,
)
from OCC.Core.GProp import GProp_GProps
from OCC.Core.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_SOLID, TopAbs_VERTEX
from OCC.Core.TopExp import TopExp_Explorer, topexp
from OCC.Core.TopLoc import TopLoc_Location
from OCC.Core.TopoDS import topods
from OCC.Core.TopTools import (
    TopTools_IndexedDataMapOfShapeListOfShape,
    TopTools_IndexedMapOfShape,
)


Vec3 = tuple[float, float, float]


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return float(a[0]) * float(b[0]) + float(a[1]) * float(b[1]) + float(a[2]) * float(b[2])


def _sub(a: Sequence[float], b: Sequence[float]) -> Vec3:
    return (float(a[0]) - float(b[0]), float(a[1]) - float(b[1]), float(a[2]) - float(b[2]))


def _norm(v: Sequence[float]) -> float:
    return math.sqrt(_dot(v, v))


def _unit(v: Sequence[float]) -> Vec3:
    n = _norm(v)
    if n <= 1e-12:
        return (0.0, 0.0, 1.0)
    return (float(v[0]) / n, float(v[1]) / n, float(v[2]) / n)


def _canonical_axis(v: Sequence[float]) -> Vec3:
    u = _unit(v)
    for c in u:
        if abs(c) > 1e-9:
            return (-u[0], -u[1], -u[2]) if c < 0.0 else u
    return u


def _surface_area(face: Any) -> float:
    props = GProp_GProps()
    try:
        brepgprop.SurfaceProperties(face, props)
    except AttributeError:
        from OCC.Core.BRepGProp import brepgprop_SurfaceProperties
        brepgprop_SurfaceProperties(face, props)
    return max(0.0, float(props.Mass()))


def _shape_volume(shape: Any) -> float:
    props = GProp_GProps()
    try:
        brepgprop.VolumeProperties(shape, props)
    except AttributeError:
        from OCC.Core.BRepGProp import brepgprop_VolumeProperties
        brepgprop_VolumeProperties(shape, props)
    except Exception:
        return 0.0
    vol = abs(float(props.Mass()))
    return vol if math.isfinite(vol) else 0.0


def _shape_bbox(shape: Any) -> tuple[Vec3, Vec3]:
    box = Bnd_Box()
    box.SetGap(0.0)
    used_optimal = False
    try:
        # Compute exact analytical B-Rep optimal bounding box:
        # useTriangulation=False prevents coarse mesh deflection (~0.2-0.8 mm) from inflating
        # the envelope after triangulation; useShapeTolerance=False avoids vertex/edge tolerance padding.
        if hasattr(brepbndlib, "AddOptimal"):
            brepbndlib.AddOptimal(shape, box, False, False)
            used_optimal = True
        elif hasattr(brepbndlib, "AddOptimal_s"):
            brepbndlib.AddOptimal_s(shape, box, False, False)
            used_optimal = True
    except Exception:
        used_optimal = False
    if not used_optimal or box.IsVoid():
        box = Bnd_Box()
        box.SetGap(0.0)
        try:
            brepbndlib.Add(shape, box)
        except AttributeError:
            from OCC.Core.BRepBndLib import brepbndlib_Add
            brepbndlib_Add(shape, box)
    if box.IsVoid():
        return ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
    xmin, ymin, zmin, xmax, ymax, zmax = box.Get()
    return ((float(xmin), float(ymin), float(zmin)), (float(xmax), float(ymax), float(zmax)))


def _face_outward_normal_at_uv(face: Any, surf: BRepAdaptor_Surface, u: float, v: float) -> tuple[Vec3 | None, Vec3 | None]:
    try:
        props = BRepLProp_SLProps(surf, u, v, 1, 1e-7)
        pt = props.Value()
        point = (float(pt.X()), float(pt.Y()), float(pt.Z()))
        if not props.IsNormalDefined():
            return point, None
        n = props.Normal()
        normal = _unit((float(n.X()), float(n.Y()), float(n.Z())))
        if face.Orientation() == TopAbs_REVERSED:
            normal = (-normal[0], -normal[1], -normal[2])
        return point, normal
    except Exception:
        return None, None


def _face_axial_extents(face: Any, axis_origin: Vec3, axis_dir: Vec3) -> tuple[float, float]:
    values: list[float] = []
    exp = TopExp_Explorer(face, TopAbs_VERTEX)
    while exp.More():
        vtx = topods.Vertex(exp.Current())
        p = BRep_Tool.Pnt(vtx)
        values.append(_dot(_sub((p.X(), p.Y(), p.Z()), axis_origin), axis_dir))
        exp.Next()
    if not values:
        bmin, bmax = _shape_bbox(face)
        for x in (bmin[0], bmax[0]):
            for y in (bmin[1], bmax[1]):
                for z in (bmin[2], bmax[2]):
                    values.append(_dot(_sub((x, y, z), axis_origin), axis_dir))
    return (min(values), max(values))


def _surface_type_name(geom_type: int) -> str:
    return {
        GeomAbs_Plane: "PLANE",
        GeomAbs_Cylinder: "CYLINDER",
        GeomAbs_Cone: "CONE",
        GeomAbs_Torus: "TORUS",
        GeomAbs_Sphere: "SPHERE",
        GeomAbs_BSplineSurface: "BSPLINE",
    }.get(geom_type, "OTHER")


def _curve_type_name(geom_type: int) -> str:
    return {
        GeomAbs_Line: "LINE",
        GeomAbs_Circle: "CIRCLE",
    }.get(geom_type, "CURVE")


@dataclass
class FaceNode:
    """Single B-Rep face node in the Attributed Adjacency Graph."""

    face_id: str
    face_index: int
    solid_index: int
    surface_type: str
    area: float
    bbox_min: Vec3
    bbox_max: Vec3
    center: Vec3
    size: Vec3
    orientation_reversed: bool
    outward_normal: Vec3 | None = None
    sample_point: Vec3 | None = None
    # Analytic surface attributes
    plane_origin: Vec3 | None = None
    plane_d: float | None = None
    axis_origin: Vec3 | None = None
    axis_dir: Vec3 | None = None
    radius: float | None = None
    minor_radius: float | None = None
    semi_angle_deg: float | None = None
    min_radius: float | None = None
    max_radius: float | None = None
    axial_min: float | None = None
    axial_max: float | None = None
    axial_length: float | None = None
    angular_span_deg: float | None = None
    is_concave: bool | None = None  # True = inner hole / groove; False = outer shaft / boss
    # Raw OpenCASCADE handle (excluded from JSON serialization)
    occ_face: Any = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "face_id": self.face_id,
            "face_index": self.face_index,
            "solid_index": self.solid_index,
            "surface_type": self.surface_type,
            "area": round(self.area, 6),
            "bbox_min": [round(v, 5) for v in self.bbox_min],
            "bbox_max": [round(v, 5) for v in self.bbox_max],
            "center": [round(v, 5) for v in self.center],
            "size": [round(v, 5) for v in self.size],
            "outward_normal": [round(v, 6) for v in self.outward_normal] if self.outward_normal else None,
            "axis_origin": [round(v, 5) for v in self.axis_origin] if self.axis_origin else None,
            "axis_dir": [round(v, 6) for v in self.axis_dir] if self.axis_dir else None,
            "radius": round(self.radius, 6) if self.radius is not None else None,
            "minor_radius": round(self.minor_radius, 6) if self.minor_radius is not None else None,
            "semi_angle_deg": round(self.semi_angle_deg, 4) if self.semi_angle_deg is not None else None,
            "min_radius": round(self.min_radius, 6) if self.min_radius is not None else None,
            "max_radius": round(self.max_radius, 6) if self.max_radius is not None else None,
            "axial_min": round(self.axial_min, 5) if self.axial_min is not None else None,
            "axial_max": round(self.axial_max, 5) if self.axial_max is not None else None,
            "axial_length": round(self.axial_length, 5) if self.axial_length is not None else None,
            "angular_span_deg": round(self.angular_span_deg, 3) if self.angular_span_deg is not None else None,
            "is_concave": self.is_concave,
        }


@dataclass
class AdjacencyEdge:
    """Shared B-Rep edge connecting two adjacent FaceNodes."""

    edge_index: int
    face_a: str
    face_b: str
    curve_type: str
    length: float
    midpoint: Vec3
    dihedral_angle_deg: float
    concavity: str  # CONVEX | CONCAVE | SMOOTH | UNKNOWN
    circle_radius: float | None = None
    circle_center: Vec3 | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge_index": self.edge_index,
            "face_a": self.face_a,
            "face_b": self.face_b,
            "curve_type": self.curve_type,
            "length": round(self.length, 5),
            "midpoint": [round(v, 5) for v in self.midpoint],
            "dihedral_angle_deg": round(self.dihedral_angle_deg, 3),
            "concavity": self.concavity,
            "circle_radius": round(self.circle_radius, 5) if self.circle_radius is not None else None,
            "circle_center": [round(v, 5) for v in self.circle_center] if self.circle_center else None,
        }


class BRepAAG:
    """Unified Attributed Adjacency Graph built from an OpenCASCADE TopoDS_Shape."""

    def __init__(self, shape: Any):
        self.shape = shape
        self.bbox_min, self.bbox_max = _shape_bbox(shape)
        self.center: Vec3 = (
            0.5 * (self.bbox_min[0] + self.bbox_max[0]),
            0.5 * (self.bbox_min[1] + self.bbox_max[1]),
            0.5 * (self.bbox_min[2] + self.bbox_max[2]),
        )
        self.size: Vec3 = _sub(self.bbox_max, self.bbox_min)
        self.diagonal: float = max(_norm(self.size), 1e-6)
        self.solid_count: int = 0
        self.solid_volumes: dict[int, float] = {}
        self.volume: float = 0.0
        self.volume_fill_ratio: float = 0.0
        self.faces: dict[str, FaceNode] = {}
        self.face_order: list[str] = []
        self.edges: list[AdjacencyEdge] = []
        self.neighbors: dict[str, list[tuple[str, AdjacencyEdge]]] = {}
        self._index_to_face_id: dict[int, str] = {}
        self._mesh_lock = threading.RLock()
        self._meshed_deflection: float | None = None
        self._build()

    def _map_face_solids(self, face_map: TopTools_IndexedMapOfShape) -> dict[int, int]:
        face_to_solid: dict[int, int] = {}
        solid_exp = TopExp_Explorer(self.shape, TopAbs_SOLID)
        solid_idx = 0
        while solid_exp.More():
            solid_idx += 1
            solid = solid_exp.Current()
            self.solid_volumes[solid_idx] = _shape_volume(solid)
            fexp = TopExp_Explorer(solid, TopAbs_FACE)
            while fexp.More():
                idx = face_map.FindIndex(fexp.Current())
                if idx > 0 and idx not in face_to_solid:
                    face_to_solid[idx] = solid_idx
                fexp.Next()
            solid_exp.Next()
        self.solid_count = solid_idx
        self.volume = (
            sum(self.solid_volumes.values())
            if self.solid_volumes
            else _shape_volume(self.shape)
        )
        bbox_vol = float(self.size[0]) * float(self.size[1]) * float(self.size[2])
        self.volume_fill_ratio = (
            min(1.0, self.volume / bbox_vol) if bbox_vol > 1e-6 else 0.0
        )
        return face_to_solid

    def _build_face_node(self, face_idx: int, solid_idx: int, face: Any, used_ids: set[str]) -> FaceNode:
        surf = BRepAdaptor_Surface(face, True)
        stype = _surface_type_name(surf.GetType())
        area = _surface_area(face)
        bmin, bmax = _shape_bbox(face)
        center = (0.5 * (bmin[0] + bmax[0]), 0.5 * (bmin[1] + bmax[1]), 0.5 * (bmin[2] + bmax[2]))
        size = _sub(bmax, bmin)
        u1, u2, v1, v2 = breptools.UVBounds(face)
        u_mid = 0.5 * (float(u1) + float(u2))
        v_mid = 0.5 * (float(v1) + float(v2))
        sample_pt, outward_n = _face_outward_normal_at_uv(face, surf, u_mid, v_mid)

        plane_origin = None
        plane_d = None
        axis_origin = None
        axis_dir = None
        radius = None
        minor_radius = None
        semi_angle_deg = None
        min_radius = None
        max_radius = None
        axial_min = None
        axial_max = None
        axial_length = None
        angular_span_deg = None
        is_concave = None

        if stype == "PLANE":
            pln = surf.Plane()
            loc = pln.Location()
            plane_origin = (float(loc.X()), float(loc.Y()), float(loc.Z()))
            ax_dir = pln.Axis().Direction()
            n_vec = _unit((float(ax_dir.X()), float(ax_dir.Y()), float(ax_dir.Z())))
            if face.Orientation() == TopAbs_REVERSED:
                n_vec = (-n_vec[0], -n_vec[1], -n_vec[2])
            outward_n = n_vec
            plane_d = _dot(plane_origin, outward_n)
        elif stype == "CYLINDER":
            cyl = surf.Cylinder()
            radius = float(cyl.Radius())
            loc = cyl.Location()
            axis_origin = (float(loc.X()), float(loc.Y()), float(loc.Z()))
            d = cyl.Axis().Direction()
            axis_dir = _canonical_axis((float(d.X()), float(d.Y()), float(d.Z())))
            axial_min, axial_max = _face_axial_extents(face, axis_origin, axis_dir)
            axial_length = max(0.0, axial_max - axial_min)
            angular_span_deg = min(360.0, abs(float(u2) - float(u1)) * 180.0 / math.pi)
            if sample_pt is not None and outward_n is not None:
                rel = _sub(sample_pt, axis_origin)
                proj = _dot(rel, axis_dir)
                radial = (
                    rel[0] - proj * axis_dir[0],
                    rel[1] - proj * axis_dir[1],
                    rel[2] - proj * axis_dir[2],
                )
                if _norm(radial) > 1e-9:
                    is_concave = _dot(outward_n, radial) < 0.0
        elif stype == "CONE":
            cone = surf.Cone()
            semi_angle_deg = abs(math.degrees(float(cone.SemiAngle())))
            radius = abs(float(cone.RefRadius()))
            loc = cone.Location()
            axis_origin = (float(loc.X()), float(loc.Y()), float(loc.Z()))
            d = cone.Axis().Direction()
            axis_dir = _canonical_axis((float(d.X()), float(d.Y()), float(d.Z())))
            axial_min, axial_max = _face_axial_extents(face, axis_origin, axis_dir)
            axial_length = max(0.0, axial_max - axial_min)
            angular_span_deg = min(360.0, abs(float(u2) - float(u1)) * 180.0 / math.pi)
            # Measure actual min/max radius across face vertices
            radii: list[float] = []
            vexp = TopExp_Explorer(face, TopAbs_VERTEX)
            while vexp.More():
                p = BRep_Tool.Pnt(topods.Vertex(vexp.Current()))
                rel = _sub((p.X(), p.Y(), p.Z()), axis_origin)
                proj = _dot(rel, axis_dir)
                rad = _norm((rel[0] - proj * axis_dir[0], rel[1] - proj * axis_dir[1], rel[2] - proj * axis_dir[2]))
                radii.append(rad)
                vexp.Next()
            if radii:
                min_radius, max_radius = min(radii), max(radii)
                radius = 0.5 * (min_radius + max_radius)
            if sample_pt is not None and outward_n is not None:
                rel = _sub(sample_pt, axis_origin)
                proj = _dot(rel, axis_dir)
                radial = (
                    rel[0] - proj * axis_dir[0],
                    rel[1] - proj * axis_dir[1],
                    rel[2] - proj * axis_dir[2],
                )
                if _norm(radial) > 1e-9:
                    is_concave = _dot(outward_n, radial) < 0.0
        elif stype == "TORUS":
            tor = surf.Torus()
            radius = float(tor.MajorRadius())
            minor_radius = float(tor.MinorRadius())
            loc = tor.Location()
            axis_origin = (float(loc.X()), float(loc.Y()), float(loc.Z()))
            d = tor.Axis().Direction()
            axis_dir = _canonical_axis((float(d.X()), float(d.Y()), float(d.Z())))
            axial_min, axial_max = _face_axial_extents(face, axis_origin, axis_dir)
            axial_length = max(0.0, axial_max - axial_min)
            angular_span_deg = min(360.0, abs(float(u2) - float(u1)) * 180.0 / math.pi)
            if sample_pt is not None and outward_n is not None:
                # Vector from minor circle center to sample point
                rel = _sub(sample_pt, axis_origin)
                proj = _dot(rel, axis_dir)
                radial = (
                    rel[0] - proj * axis_dir[0],
                    rel[1] - proj * axis_dir[1],
                    rel[2] - proj * axis_dir[2],
                )
                r_unit = _unit(radial)
                ring_center = (
                    axis_origin[0] + radius * r_unit[0],
                    axis_origin[1] + radius * r_unit[1],
                    axis_origin[2] + radius * r_unit[2],
                )
                minor_vec = _sub(sample_pt, ring_center)
                if _norm(minor_vec) > 1e-9:
                    is_concave = _dot(outward_n, minor_vec) < 0.0
        elif stype == "SPHERE":
            sph = surf.Sphere()
            radius = float(sph.Radius())
            loc = sph.Location()
            axis_origin = (float(loc.X()), float(loc.Y()), float(loc.Z()))
            if sample_pt is not None and outward_n is not None:
                radial = _sub(sample_pt, axis_origin)
                if _norm(radial) > 1e-9:
                    is_concave = _dot(outward_n, radial) < 0.0

        # Deterministic content-based face_id
        sig_parts = [
            f"s{solid_idx}",
            stype,
            f"a{round(area, 3):.3f}",
            f"c{round(center[0], 3):.3f},{round(center[1], 3):.3f},{round(center[2], 3):.3f}",
            f"sz{round(size[0], 3):.3f},{round(size[1], 3):.3f},{round(size[2], 3):.3f}",
            f"r{round(radius, 4):.4f}" if radius is not None else "r-",
            f"k{int(bool(is_concave))}" if is_concave is not None else "k-",
        ]
        digest = hashlib.sha1("|".join(sig_parts).encode("utf-8")).hexdigest()[:8]
        short_type = {"PLANE": "PLN", "CYLINDER": "CYL", "CONE": "CON", "TORUS": "TOR", "SPHERE": "SPH", "BSPLINE": "BSP"}.get(stype, "OTH")
        base_id = f"F{solid_idx:02d}_{short_type}_{digest}"
        face_id = base_id
        suffix = 2
        while face_id in used_ids:
            face_id = f"{base_id}_{suffix}"
            suffix += 1
        used_ids.add(face_id)

        return FaceNode(
            face_id=face_id,
            face_index=face_idx,
            solid_index=solid_idx,
            surface_type=stype,
            area=area,
            bbox_min=bmin,
            bbox_max=bmax,
            center=center,
            size=size,
            orientation_reversed=(face.Orientation() == TopAbs_REVERSED),
            outward_normal=outward_n,
            sample_point=sample_pt,
            plane_origin=plane_origin,
            plane_d=plane_d,
            axis_origin=axis_origin,
            axis_dir=axis_dir,
            radius=radius,
            minor_radius=minor_radius,
            semi_angle_deg=semi_angle_deg,
            min_radius=min_radius,
            max_radius=max_radius,
            axial_min=axial_min,
            axial_max=axial_max,
            axial_length=axial_length,
            angular_span_deg=angular_span_deg,
            is_concave=is_concave,
            occ_face=face,
        )

    def _classify_edge_dihedral(
        self,
        edge: Any,
        node_a: FaceNode,
        node_b: FaceNode,
        t_mid: float,
        midpoint: Vec3,
    ) -> tuple[float, str]:
        """Compute dihedral angle & CONVEX / CONCAVE / SMOOTH concavity on a shared edge."""
        normals: list[Vec3 | None] = []
        inward_pts: list[Vec3 | None] = []
        for node in (node_a, node_b):
            face = node.occ_face
            surf = BRepAdaptor_Surface(face, True)
            pcurve_res = BRep_Tool.CurveOnSurface(edge, face)
            if not pcurve_res or pcurve_res[0] is None:
                normals.append(node.outward_normal)
                inward_pts.append(node.sample_point or node.center)
                continue
            curve2d, f_param, l_param = pcurve_res
            # Use edge parameter clamped inside [f_param, l_param]
            t_use = min(max(t_mid, float(f_param)), float(l_param))
            uv_mid = curve2d.Value(t_use)
            _, n_at_edge = _face_outward_normal_at_uv(face, surf, float(uv_mid.X()), float(uv_mid.Y()))
            normals.append(n_at_edge or node.outward_normal)

            # Step perpendicular to the edge in 2D UV space and verify interior with FClass2d
            p2d = gp_Pnt2d()
            from OCC.Core.gp import gp_Vec2d
            v2d = gp_Vec2d()
            curve2d.D1(t_use, p2d, v2d)
            du_e, dv_e = float(v2d.X()), float(v2d.Y())
            t_norm = math.hypot(du_e, dv_e)
            u1, u2, v1, v2 = breptools.UVBounds(face)
            u_span = max(abs(float(u2) - float(u1)), 1e-4)
            v_span = max(abs(float(v2) - float(v1)), 1e-4)
            chosen_pt = None
            if t_norm > 1e-12:
                # Two perpendicular directions in UV space
                perp_u, perp_v = -dv_e / t_norm, du_e / t_norm
                fclass = BRepTopAdaptor_FClass2d(face, 1e-6)
                for scale_frac in (0.01, 0.002, 0.04):
                    step_u = perp_u * u_span * scale_frac
                    step_v = perp_v * v_span * scale_frac
                    for sign in (1.0, -1.0):
                        tu = float(p2d.X()) + sign * step_u
                        tv = float(p2d.Y()) + sign * step_v
                        state = fclass.Perform(gp_Pnt2d(tu, tv))
                        if state == TopAbs_IN:
                            pt_in, _ = _face_outward_normal_at_uv(face, surf, tu, tv)
                            if pt_in is not None and _norm(_sub(pt_in, midpoint)) > 1e-8:
                                chosen_pt = pt_in
                                break
                    if chosen_pt is not None:
                        break
            inward_pts.append(chosen_pt or node.sample_point or node.center)

        na, nb = normals
        pa, pb = inward_pts
        if na is None or nb is None:
            return (0.0, "UNKNOWN")
        cos_theta = max(-1.0, min(1.0, _dot(na, nb)))
        angle_deg = math.degrees(math.acos(cos_theta))
        if angle_deg <= 6.0:
            return (angle_deg, "SMOOTH")

        if pa is None or pb is None:
            return (angle_deg, "UNKNOWN")

        va = _sub(pa, midpoint)
        vb = _sub(pb, midpoint)
        na_vb = _dot(na, _unit(vb)) if _norm(vb) > 1e-9 else 0.0
        nb_va = _dot(nb, _unit(va)) if _norm(va) > 1e-9 else 0.0
        score = na_vb + nb_va
        if score > 0.03:
            return (angle_deg, "CONCAVE")
        if score < -0.03:
            return (angle_deg, "CONVEX")
        return (angle_deg, "SMOOTH")

    def _build(self) -> None:
        face_map = TopTools_IndexedMapOfShape()
        topexp.MapShapes(self.shape, TopAbs_FACE, face_map)
        face_to_solid = self._map_face_solids(face_map)
        used_ids: set[str] = set()

        for idx in range(1, face_map.Size() + 1):
            face = topods.Face(face_map.FindKey(idx))
            solid_idx = face_to_solid.get(idx, 1)
            node = self._build_face_node(idx, solid_idx, face, used_ids)
            self.faces[node.face_id] = node
            self.face_order.append(node.face_id)
            self.neighbors[node.face_id] = []
            self._index_to_face_id[idx] = node.face_id

        edge_face_map = TopTools_IndexedDataMapOfShapeListOfShape()
        topexp.MapShapesAndAncestors(self.shape, TopAbs_EDGE, TopAbs_FACE, edge_face_map)

        for e_idx in range(1, edge_face_map.Size() + 1):
            edge = topods.Edge(edge_face_map.FindKey(e_idx))
            if BRep_Tool.Degenerated(edge):
                continue
            adj_list = edge_face_map.FindFromIndex(e_idx)
            adj_face_ids: list[str] = []
            for adj_shape in adj_list:
                f_idx = face_map.FindIndex(adj_shape)
                if f_idx > 0:
                    fid = self._index_to_face_id[f_idx]
                    if fid not in adj_face_ids:
                        adj_face_ids.append(fid)
            if len(adj_face_ids) < 2:
                continue

            # Compute edge curve properties once
            try:
                adaptor = BRepAdaptor_Curve(edge)
                t_first = float(adaptor.FirstParameter())
                t_last = float(adaptor.LastParameter())
                t_mid = 0.5 * (t_first + t_last)
                pm = adaptor.Value(t_mid)
                midpoint = (float(pm.X()), float(pm.Y()), float(pm.Z()))
                ctype = _curve_type_name(adaptor.GetType())
                circle_radius = None
                circle_center = None
                if ctype == "CIRCLE":
                    circ = adaptor.Circle()
                    circle_radius = float(circ.Radius())
                    cloc = circ.Location()
                    circle_center = (float(cloc.X()), float(cloc.Y()), float(cloc.Z()))
                gprops = GProp_GProps()
                try:
                    brepgprop.LinearProperties(edge, gprops)
                except AttributeError:
                    from OCC.Core.BRepGProp import brepgprop_LinearProperties
                    brepgprop_LinearProperties(edge, gprops)
                length = max(0.0, float(gprops.Mass()))
            except Exception:
                continue

            # Connect pairwise (usually exactly 2 faces on manifold B-Rep)
            for i in range(len(adj_face_ids)):
                for j in range(i + 1, len(adj_face_ids)):
                    fa_id, fb_id = adj_face_ids[i], adj_face_ids[j]
                    angle_deg, concavity = self._classify_edge_dihedral(
                        edge, self.faces[fa_id], self.faces[fb_id], t_mid, midpoint
                    )
                    adj_edge = AdjacencyEdge(
                        edge_index=e_idx,
                        face_a=fa_id,
                        face_b=fb_id,
                        curve_type=ctype,
                        length=length,
                        midpoint=midpoint,
                        dihedral_angle_deg=angle_deg,
                        concavity=concavity,
                        circle_radius=circle_radius,
                        circle_center=circle_center,
                    )
                    self.edges.append(adj_edge)
                    self.neighbors[fa_id].append((fb_id, adj_edge))
                    self.neighbors[fb_id].append((fa_id, adj_edge))

    def get_neighbors(self, face_id: str, *, concavity: str | None = None) -> list[tuple[FaceNode, AdjacencyEdge]]:
        result: list[tuple[FaceNode, AdjacencyEdge]] = []
        for other_id, edge in self.neighbors.get(face_id, []):
            if concavity is not None and edge.concavity != concavity:
                continue
            result.append((self.faces[other_id], edge))
        return result

    def faces_by_type(self, surface_type: str) -> list[FaceNode]:
        return [self.faces[fid] for fid in self.face_order if self.faces[fid].surface_type == surface_type]

    def summary(self) -> dict[str, Any]:
        type_counts: dict[str, int] = {}
        concave_cyl = 0
        convex_cyl = 0
        for fid in self.face_order:
            node = self.faces[fid]
            type_counts[node.surface_type] = type_counts.get(node.surface_type, 0) + 1
            if node.surface_type == "CYLINDER":
                if node.is_concave is True:
                    concave_cyl += 1
                elif node.is_concave is False:
                    convex_cyl += 1
        edge_counts: dict[str, int] = {}
        for e in self.edges:
            edge_counts[e.concavity] = edge_counts.get(e.concavity, 0) + 1
        return {
            "solid_count": self.solid_count,
            "face_count": len(self.faces),
            "edge_count": len(self.edges),
            "bbox_min": [round(v, 4) for v in self.bbox_min],
            "bbox_max": [round(v, 4) for v in self.bbox_max],
            "center": [round(v, 4) for v in self.center],
            "size": [round(v, 4) for v in self.size],
            "volume": round(self.volume, 4),
            "volume_fill_ratio": round(self.volume_fill_ratio, 5),
            "surface_types": type_counts,
            "cylinder_breakdown": {"concave_holes": concave_cyl, "convex_shafts": convex_cyl},
            "edge_concavity": edge_counts,
        }

    def default_mesh_deflection(self) -> float:
        """Compute deterministic default linear deflection from model diagonal."""
        return round(max(0.02, float(self.diagonal) * 0.0025), 4)

    def export_face_indexed_mesh(self, linear_deflection: float | None = None) -> dict[str, Any]:
        """Export triangulated 3D mesh with exact triangle-to-face_id mapping for 3D Face Picking."""
        defl = float(linear_deflection) if linear_deflection is not None else self.default_mesh_deflection()
        with self._mesh_lock:
            if self._meshed_deflection is None or defl < self._meshed_deflection - 1e-6:
                BRepMesh_IncrementalMesh(self.shape, defl, False, 0.35, True)
                self._meshed_deflection = defl

        positions: list[float] = []
        normals: list[float] = []
        face_ranges: list[dict[str, Any]] = []
        tri_cursor = 0
        pos_extend = positions.extend
        norm_extend = normals.extend
        round_fn = round

        for fid in self.face_order:
            node = self.faces[fid]
            loc = TopLoc_Location()
            tri = BRep_Tool.Triangulation(node.occ_face, loc)
            if tri is None:
                continue
            trsf = loc.Transformation()
            nb_tris = tri.NbTriangles()
            if nb_tris <= 0:
                continue
            is_rev = node.orientation_reversed
            start_tri = tri_cursor
            for t_idx in range(1, nb_tris + 1):
                triangle = tri.Triangle(t_idx)
                i1, i2, i3 = triangle.Get()
                if is_rev:
                    i2, i3 = i3, i2
                p1 = tri.Node(i1).Transformed(trsf)
                p2 = tri.Node(i2).Transformed(trsf)
                p3 = tri.Node(i3).Transformed(trsf)
                v1 = (p1.X(), p1.Y(), p1.Z())
                v2 = (p2.X(), p2.Y(), p2.Z())
                v3 = (p3.X(), p3.Y(), p3.Z())
                e1 = _sub(v2, v1)
                e2 = _sub(v3, v1)
                fn = _unit((
                    e1[1] * e2[2] - e1[2] * e2[1],
                    e1[2] * e2[0] - e1[0] * e2[2],
                    e1[0] * e2[1] - e1[1] * e2[0],
                ))
                fn0, fn1, fn2 = round_fn(fn[0], 4), round_fn(fn[1], 4), round_fn(fn[2], 4)
                pos_extend((
                    round_fn(v1[0], 4), round_fn(v1[1], 4), round_fn(v1[2], 4),
                    round_fn(v2[0], 4), round_fn(v2[1], 4), round_fn(v2[2], 4),
                    round_fn(v3[0], 4), round_fn(v3[1], 4), round_fn(v3[2], 4),
                ))
                norm_extend((fn0, fn1, fn2, fn0, fn1, fn2, fn0, fn1, fn2))
                tri_cursor += 1
            face_ranges.append({
                "face_id": fid,
                "surface_type": node.surface_type,
                "surf_type": str(node.surface_type),
                "area": round_fn(float(node.area), 3),
                "is_concave": node.is_concave,
                "radius": round_fn(float(node.radius), 3) if node.radius is not None else None,
                "center": [round_fn(v, 4) for v in node.center],
                "centroid": [round_fn(float(c), 3) for c in node.center],
                "start_tri": start_tri,
                "tri_count": tri_cursor - start_tri,
            })

        return {
            "center": [round_fn(v, 4) for v in self.center],
            "size": [round_fn(v, 4) for v in self.size],
            "diagonal": round_fn(self.diagonal, 4),
            "triangle_count": tri_cursor,
            "positions": positions,
            "normals": normals,
            "face_ranges": face_ranges,
        }
