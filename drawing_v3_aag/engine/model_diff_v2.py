"""Industrial CAD-grade OpenCASCADE 3D Version Diff Engine (M4 / model_diff_v2).

Provides:
1. Assembly part-level diff via XDE hierarchy + canonical part-name normalization
   and geometric fallback matching (ADDED / REMOVED / MODIFIED / MOVED / UNCHANGED).
2. O(N) spatial-grid-hashed B-Rep face-level geometric diff with split-seam cylinder
   reconciliation, outputting clean non-overlapping binary STL buckets:
   `unchanged.stl`, `added_faces.stl`, `removed_faces.stl`, `old_full.stl`, `new_full.stl`.
3. Spatial diff-region clustering with coplanar host-face de-bridging and automatic
   Traditional Chinese engineering descriptions (hole diameter deltas, planar shifts,
   added/removed cylinders, local geometry edits).
4. ECN diff report export: formatted 3-sheet Excel `.xlsx` (formula-injection safe),
   Windows-Excel-friendly UTF-8-SIG `.csv`, and structured `.json`.
"""

from __future__ import annotations

import csv
import datetime as _dt
import json
import math
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from OCC.Core.Bnd import Bnd_Box
from OCC.Core.BRep import BRep_Builder
from OCC.Core.BRepAdaptor import BRepAdaptor_Surface
from OCC.Core.BRepBndLib import brepbndlib
from OCC.Core.BRepBuilderAPI import BRepBuilderAPI_Transform
from OCC.Core.BRepGProp import brepgprop
from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
from OCC.Core.GeomAbs import (
    GeomAbs_BSplineSurface,
    GeomAbs_Cone,
    GeomAbs_Cylinder,
    GeomAbs_Plane,
    GeomAbs_Sphere,
    GeomAbs_Torus,
)
from OCC.Core.gp import gp_Trsf, gp_Vec
from OCC.Core.GProp import GProp_GProps
from OCC.Core.STEPCAFControl import STEPCAFControl_Reader
from OCC.Core.StlAPI import StlAPI_Writer
from OCC.Core.TDF import TDF_Label, TDF_LabelSequence
from OCC.Core.TDocStd import TDocStd_Document
from OCC.Core.TopAbs import TopAbs_FACE, TopAbs_REVERSED, TopAbs_SHELL, TopAbs_SOLID
from OCC.Core.TopExp import TopExp_Explorer, topexp
from OCC.Core.TopLoc import TopLoc_Location
from OCC.Core.TopoDS import TopoDS_Compound, TopoDS_Face, TopoDS_Shape, topods
from OCC.Core.TopTools import TopTools_IndexedMapOfShape
from OCC.Core.XCAFApp import XCAFApp_Application
from OCC.Core.XCAFDoc import XCAFDoc_DocumentTool

from auto_2d_drawing.step_reader import (
    extract_tree_only,
    get_label_id,
    get_label_name,
    load_step,
)

ENGINE_VERSION = "model_diff_v2"
DEFAULT_STL_DEFLECTION = 0.15
FACE_GRID_CELL_MM = 0.50
MAX_DIFF_REGIONS = 40
DEFAULT_PRECISION_MODE = "precision"
DEFAULT_DECIMAL_PLACES = 3


@dataclass(frozen=True)
class _DiffThresholds:
    mode: str
    label: str
    face_centroid_mm: float
    cylinder_radius_mm: float
    plane_offset_mm: float
    part_displacement_mm: float
    bbox_span_mm: float
    bbox_bound_mm: float
    area_abs_mm2: float
    area_rel: float
    part_vol_rel: float
    part_area_rel: float
    part_bbox_abs_mm: float
    part_bbox_rel: float
    min_part_changed_area_mm2: float
    stl_deflection: float


PRECISION_PROFILES: Dict[str, _DiffThresholds] = {
    "precision": _DiffThresholds(
        mode="precision",
        label="精密模式 (0.005 mm)",
        face_centroid_mm=0.005,
        cylinder_radius_mm=0.005,
        plane_offset_mm=0.005,
        part_displacement_mm=0.005,
        bbox_span_mm=0.008,
        bbox_bound_mm=0.010,
        area_abs_mm2=0.005,
        area_rel=0.002,
        part_vol_rel=0.0005,
        part_area_rel=0.0005,
        part_bbox_abs_mm=0.005,
        part_bbox_rel=0.0,
        min_part_changed_area_mm2=0.01,
        stl_deflection=0.12,
    ),
    "standard": _DiffThresholds(
        mode="standard",
        label="標準模式 (0.050 mm)",
        face_centroid_mm=0.12,
        cylinder_radius_mm=0.05,
        plane_offset_mm=0.05,
        part_displacement_mm=0.05,
        bbox_span_mm=0.15,
        bbox_bound_mm=0.25,
        area_abs_mm2=0.05,
        area_rel=0.01,
        part_vol_rel=0.005,
        part_area_rel=0.005,
        part_bbox_abs_mm=0.05,
        part_bbox_rel=0.005,
        min_part_changed_area_mm2=0.10,
        stl_deflection=DEFAULT_STL_DEFLECTION,
    ),
}


def normalize_precision_mode(precision_mode: Optional[str]) -> str:
    val = (precision_mode or DEFAULT_PRECISION_MODE).strip().lower()
    if val in PRECISION_PROFILES:
        return val
    return DEFAULT_PRECISION_MODE


def normalize_decimal_places(decimal_places: Optional[int]) -> int:
    try:
        dp = int(decimal_places) if decimal_places is not None else DEFAULT_DECIMAL_PLACES
    except (TypeError, ValueError):
        dp = DEFAULT_DECIMAL_PLACES
    return 4 if dp >= 4 else 3


def get_precision_thresholds(precision_mode: Optional[str]) -> _DiffThresholds:
    return PRECISION_PROFILES[normalize_precision_mode(precision_mode)]


def _fmt_num(val: float, dp: int, signed: bool = False) -> str:
    # Avoid "-0.000" / "-0.0000" artifacts from tiny negative floats
    eps = 0.5 * (10.0 ** (-dp))
    cleaned = 0.0 if abs(val) < eps else float(val)
    if signed:
        return f"{cleaned:+.{dp}f}"
    return f"{cleaned:.{dp}f}"


def _build_comparison_basis(
    thresholds: _DiffThresholds,
    decimal_places: int,
    align_centroids: bool,
    alignment_translation_mm: Tuple[float, float, float],
) -> Dict[str, Any]:
    dp = normalize_decimal_places(decimal_places)
    tx, ty, tz = alignment_translation_mm
    coord_frame = "CENTROID_ALIGNED" if align_centroids else "WORLD_ORIGIN"
    coord_label = (
        "自動質心對齊（忽略整體平移）"
        if align_centroids
        else "世界座標原點基準 (World Origin)"
    )
    if align_centroids:
        align_clause = (
            f"已套用質心對齊平移（ΔX={_fmt_num(tx, dp, True)}, "
            f"ΔY={_fmt_num(ty, dp, True)}, ΔZ={_fmt_num(tz, dp, True)} mm）以忽略整體剛體平移"
        )
    else:
        align_clause = "採用原始 STEP 世界座標原點直接疊合比對（保留真實裝配位置偏移）"

    criteria_summary_zh = (
        f"本比對採【{thresholds.label}｜小數 {dp} 位】與【{coord_label}】，依三大準則判定："
        f"(1) 零件層級依體積／表面積／外包絡與位移門檻（{_fmt_num(thresholds.part_displacement_mm, dp)} mm）"
        f"區分位移（MOVED）、幾何尺寸變更（MODIFIED）與新增／移除（ADDED/REMOVED）；"
        f"(2) B-Rep 曲面拓撲依質心（{_fmt_num(thresholds.face_centroid_mm, dp)} mm）、"
        f"孔徑半徑（{_fmt_num(thresholds.cylinder_radius_mm, dp)} mm）"
        f"與平面偏移（{_fmt_num(thresholds.plane_offset_mm, dp)} mm）進行精準配對；"
        f"(3) {align_clause}。"
    )

    return {
        "precision_mode": thresholds.mode,
        "precision_label": thresholds.label,
        "decimal_places": dp,
        "coordinate_frame": coord_frame,
        "coordinate_frame_label": coord_label,
        "align_centroids": bool(align_centroids),
        "alignment_translation_mm": [round(tx, 5), round(ty, 5), round(tz, 5)],
        "thresholds_mm": {
            "face_centroid_mm": thresholds.face_centroid_mm,
            "cylinder_radius_mm": thresholds.cylinder_radius_mm,
            "plane_offset_mm": thresholds.plane_offset_mm,
            "part_displacement_mm": thresholds.part_displacement_mm,
            "bbox_span_mm": thresholds.bbox_span_mm,
            "bbox_bound_mm": thresholds.bbox_bound_mm,
        },
        "criteria_summary_zh": criteria_summary_zh,
    }

_GENERIC_XCAF_NAMES = frozenset(
    {
        "",
        "SOLID",
        "SHELL",
        "OPEN_SHELL",
        "CLOSED_SHELL",
        "COMPOUND",
        "COMPSOLID",
        "MANIFOLD_SOLID_BREP",
        "BREP",
        "BODY",
        "NONE",
        "SHAPE",
        "PART",
        "ROOT",
        "DEFAULT",
        "UNNAMED",
    }
)

_REV_SUFFIX_PATTERNS = (
    # e.g. -3D-A00, _3D_R01, -R00, _R01, -A00, _A12, -REV02, _V03
    re.compile(r"(?:[-_\s]+3D)?[-_\s]+(?:REV|R|A|B|C|V)\d{1,3}(?:[-_\s]+(?:ASM|PRT|3D))?$", re.IGNORECASE),
    re.compile(r"[-_\s]+(?:ASM|PRT|3D)$", re.IGNORECASE),
)

_STATUS_SORT_ORDER = {
    "MODIFIED": 0,
    "MOVED": 1,
    "ADDED": 2,
    "REMOVED": 3,
    "UNCHANGED": 4,
}

_SEVERITY_SORT_ORDER = {
    "HIGH": 0,
    "MEDIUM": 1,
    "LOW": 2,
}


# ---------------------------------------------------------------------------
# Internal data structures
# ---------------------------------------------------------------------------


@dataclass
class _PartEntry:
    index: int
    raw_name: str
    display_name: str
    canonical_name: str
    shape: TopoDS_Shape
    volume: float
    area: float
    centroid: Tuple[float, float, float]
    bbox: Tuple[float, float, float, float, float, float]
    bbox_size: Tuple[float, float, float]
    face_count: int


@dataclass
class _FaceDesc:
    index: int
    face: TopoDS_Face
    surf_type: str
    area: float
    centroid: Tuple[float, float, float]
    bbox: Tuple[float, float, float, float, float, float]
    bbox_size: Tuple[float, float, float]
    normal: Optional[Tuple[float, float, float]] = None
    axis_origin: Optional[Tuple[float, float, float]] = None
    axis_dir: Optional[Tuple[float, float, float]] = None
    radius: Optional[float] = None
    minor_radius: Optional[float] = None
    is_internal: bool = False
    plane_d: Optional[float] = None


# ---------------------------------------------------------------------------
# Pure geometry & string utilities
# ---------------------------------------------------------------------------


def _vec_sub(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> Tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vec_dot(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vec_cross(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> Tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vec_norm(v: Tuple[float, float, float]) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _vec_dist(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _unit_vec(v: Tuple[float, float, float]) -> Tuple[float, float, float]:
    n = _vec_norm(v)
    if n < 1e-12:
        return (0.0, 0.0, 1.0)
    return (v[0] / n, v[1] / n, v[2] / n)


def _point_to_line_dist(
    p: Tuple[float, float, float],
    origin: Tuple[float, float, float],
    axis_dir: Tuple[float, float, float],
) -> float:
    diff = _vec_sub(p, origin)
    return _vec_norm(_vec_cross(diff, axis_dir))


def _bboxes_overlap(
    b1: Tuple[float, float, float, float, float, float],
    b2: Tuple[float, float, float, float, float, float],
    pad: float = 0.0,
) -> bool:
    return (
        b1[0] - pad <= b2[3]
        and b1[3] + pad >= b2[0]
        and b1[1] - pad <= b2[4]
        and b1[4] + pad >= b2[1]
        and b1[2] - pad <= b2[5]
        and b1[5] + pad >= b2[2]
    )


def _bbox_iou(
    b1: Tuple[float, float, float, float, float, float],
    b2: Tuple[float, float, float, float, float, float],
) -> float:
    ix = max(0.0, min(b1[3], b2[3]) - max(b1[0], b2[0]))
    iy = max(0.0, min(b1[4], b2[4]) - max(b1[1], b2[1]))
    iz = max(0.0, min(b1[5], b2[5]) - max(b1[2], b2[2]))
    inter = ix * iy * iz
    if inter <= 0.0:
        return 0.0
    v1 = max(0.0, b1[3] - b1[0]) * max(0.0, b1[4] - b1[1]) * max(0.0, b1[5] - b1[2])
    v2 = max(0.0, b2[3] - b2[0]) * max(0.0, b2[4] - b2[1]) * max(0.0, b2[5] - b2[2])
    union = v1 + v2 - inter
    return inter / union if union > 1e-12 else 0.0


def _merge_bboxes(
    boxes: Iterable[Tuple[float, float, float, float, float, float]],
) -> Tuple[float, float, float, float, float, float]:
    xmin = ymin = zmin = float("inf")
    xmax = ymax = zmax = float("-inf")
    any_box = False
    for b in boxes:
        any_box = True
        if b[0] < xmin:
            xmin = b[0]
        if b[1] < ymin:
            ymin = b[1]
        if b[2] < zmin:
            zmin = b[2]
        if b[3] > xmax:
            xmax = b[3]
        if b[4] > ymax:
            ymax = b[4]
        if b[5] > zmax:
            zmax = b[5]
    if not any_box:
        return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    return (xmin, ymin, zmin, xmax, ymax, zmax)


def _is_generic_xcaf_name(name: str) -> bool:
    s = (name or "").strip()
    if not s:
        return True
    if s.startswith("=>[") or s.startswith("Node_0_"):
        return True
    if s.upper() in _GENERIC_XCAF_NAMES:
        return True
    return False


def normalize_part_name(name: str) -> str:
    """Normalize a CAD part name by stripping revision suffixes like -R00/-R01/-A00."""
    raw = (name or "").strip()
    raw = re.sub(r"^\[[^\]]+\]\s*", "", raw)
    raw = re.sub(r"\.(?:stp|step)$", "", raw, flags=re.IGNORECASE)
    cleaned = raw.strip(" _-")
    if not cleaned:
        return ""

    # Iteratively strip revision/type suffixes (e.g. "M24005-3D-A01_ASM" -> "M24005")
    for _ in range(3):
        prev = cleaned
        for pat in _REV_SUFFIX_PATTERNS:
            candidate = pat.sub("", cleaned).strip(" _-")
            if candidate:
                cleaned = candidate
        if cleaned == prev:
            break

    # Collapse separators and normalize case
    cleaned = re.sub(r"[\s\-]+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_").upper()
    return cleaned or raw.upper()


# ---------------------------------------------------------------------------
# Shape geometry & STL utilities
# ---------------------------------------------------------------------------


def _shape_has_faces(shape: Optional[TopoDS_Shape]) -> bool:
    if shape is None or shape.IsNull():
        return False
    exp = TopExp_Explorer(shape, TopAbs_FACE)
    return exp.More()


def _count_subshapes(shape: TopoDS_Shape, shape_type: Any) -> int:
    fmap = TopTools_IndexedMapOfShape()
    topexp.MapShapes(shape, shape_type, fmap)
    return fmap.Size()


def _compute_bbox(shape: TopoDS_Shape, exact: bool = True) -> Tuple[float, float, float, float, float, float]:
    box = Bnd_Box()
    if exact:
        try:
            brepbndlib.AddOptimal(shape, box, False, False)
        except Exception:
            brepbndlib.Add(shape, box, False)
    else:
        brepbndlib.Add(shape, box, False)
    if box.IsVoid():
        return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    xmin, ymin, zmin, xmax, ymax, zmax = box.Get()
    return (float(xmin), float(ymin), float(zmin), float(xmax), float(ymax), float(zmax))


def _translate_shape_exact(shape: TopoDS_Shape, dx: float, dy: float, dz: float) -> TopoDS_Shape:
    if abs(dx) < 1e-12 and abs(dy) < 1e-12 and abs(dz) < 1e-12:
        return shape
    trsf = gp_Trsf()
    trsf.SetTranslation(gp_Vec(float(dx), float(dy), float(dz)))
    return BRepBuilderAPI_Transform(shape, trsf, True).Shape()


def _compute_shape_props(
    shape: Optional[TopoDS_Shape],
) -> Dict[str, Any]:
    if shape is None or shape.IsNull():
        return {
            "volume": 0.0,
            "area": 0.0,
            "bbox": [0.0, 0.0, 0.0],
            "bbox_bounds": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "centroid": [0.0, 0.0, 0.0],
        }

    vol_props = GProp_GProps()
    try:
        brepgprop.VolumeProperties(shape, vol_props)
        volume = abs(float(vol_props.Mass()))
    except Exception:
        volume = 0.0

    surf_props = GProp_GProps()
    try:
        brepgprop.SurfaceProperties(shape, surf_props)
        area = abs(float(surf_props.Mass()))
    except Exception:
        area = 0.0

    bbox_bounds = _compute_bbox(shape)
    dx = max(0.0, bbox_bounds[3] - bbox_bounds[0])
    dy = max(0.0, bbox_bounds[4] - bbox_bounds[1])
    dz = max(0.0, bbox_bounds[5] - bbox_bounds[2])

    centroid = (
        0.5 * (bbox_bounds[0] + bbox_bounds[3]),
        0.5 * (bbox_bounds[1] + bbox_bounds[4]),
        0.5 * (bbox_bounds[2] + bbox_bounds[5]),
    )
    try:
        if volume > 1e-6:
            c = vol_props.CentreOfMass()
            centroid = (float(c.X()), float(c.Y()), float(c.Z()))
        elif area > 1e-6:
            c = surf_props.CentreOfMass()
            centroid = (float(c.X()), float(c.Y()), float(c.Z()))
    except Exception:
        pass

    return {
        "volume": round(volume, 5),
        "area": round(area, 5),
        "bbox": [round(dx, 5), round(dy, 5), round(dz, 5)],
        "bbox_bounds": [round(v, 5) for v in bbox_bounds],
        "centroid": [round(v, 5) for v in centroid],
    }


def _tessellate_shape(shape: TopoDS_Shape, deflection: float = DEFAULT_STL_DEFLECTION) -> None:
    if shape is None or shape.IsNull():
        return
    try:
        BRepMesh_IncrementalMesh(shape, float(deflection), False, 0.5, True)
    except TypeError:
        BRepMesh_IncrementalMesh(shape, float(deflection))


def _write_binary_stl(
    shape: Optional[TopoDS_Shape],
    stl_path: str,
    deflection: float = DEFAULT_STL_DEFLECTION,
) -> Optional[str]:
    if not _shape_has_faces(shape):
        if os.path.exists(stl_path):
            try:
                os.remove(stl_path)
            except OSError:
                pass
        return None

    _tessellate_shape(shape, deflection)
    writer = StlAPI_Writer()
    writer.SetASCIIMode(False)
    ok = writer.Write(shape, stl_path)
    if ok and os.path.isfile(stl_path) and os.path.getsize(stl_path) > 84:
        return stl_path
    if os.path.exists(stl_path) and os.path.getsize(stl_path) <= 84:
        try:
            os.remove(stl_path)
        except OSError:
            pass
    return None


def _build_face_compound(faces: Sequence[TopoDS_Face]) -> Optional[TopoDS_Compound]:
    if not faces:
        return None
    builder = BRep_Builder()
    comp = TopoDS_Compound()
    builder.MakeCompound(comp)
    for face in faces:
        builder.Add(comp, face)
    return comp


# ---------------------------------------------------------------------------
# Step 1: XDE Assembly Tree & Part Extraction
# ---------------------------------------------------------------------------


def _resolve_meaningful_name(chain: Sequence[str], fallback: str) -> str:
    for candidate in reversed(chain):
        cleaned = (candidate or "").strip()
        if not _is_generic_xcaf_name(cleaned):
            return cleaned
    return fallback


def _build_part_entry(
    idx: int,
    raw_name: str,
    display_name: str,
    shape: TopoDS_Shape,
) -> _PartEntry:
    props = _compute_shape_props(shape)
    b = tuple(props["bbox_bounds"])
    bs = tuple(props["bbox"])
    c = tuple(props["centroid"])
    return _PartEntry(
        index=idx,
        raw_name=raw_name,
        display_name=display_name,
        canonical_name=normalize_part_name(raw_name),
        shape=shape,
        volume=float(props["volume"]),
        area=float(props["area"]),
        centroid=(c[0], c[1], c[2]),
        bbox=(b[0], b[1], b[2], b[3], b[4], b[5]),
        bbox_size=(bs[0], bs[1], bs[2]),
        face_count=_count_subshapes(shape, TopAbs_FACE),
    )


def _extract_parts_and_tree(
    step_filepath: str,
    full_shape: TopoDS_Shape,
    translation: Tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> Tuple[List[_PartEntry], Dict[str, Any]]:
    """Extract world-placed part entries and assembly tree in a single XCAF pass."""
    stem = os.path.splitext(os.path.basename(step_filepath))[0]
    raw_leaves: List[Tuple[str, TopoDS_Shape]] = []
    tree_root: Optional[Dict[str, Any]] = None

    try:
        app = XCAFApp_Application.GetApplication()
        doc = TDocStd_Document("MDTV-XCAF")
        app.NewDocument("MDTV-XCAF", doc)

        reader = STEPCAFControl_Reader()
        reader.SetColorMode(False)
        reader.SetNameMode(True)
        if reader.ReadFile(step_filepath) == 1:
            reader.Transfer(doc)
            shape_tool = XCAFDoc_DocumentTool.ShapeTool(doc.Main())
            free_shapes = TDF_LabelSequence()
            shape_tool.GetFreeShapes(free_shapes)

            count_dict: Dict[str, int] = {}
            prefix_cache: Dict[str, str] = {}

            def _alloc_prefix(lbl: TDF_Label) -> str:
                base = get_label_name(lbl) or "Part"
                count_dict[base] = count_dict.get(base, 0) + 1
                return f"{base}_{count_dict[base]}"

            def _walk(
                lbl: TDF_Label,
                parent_loc: TopLoc_Location,
                name_chain: List[str],
            ) -> Dict[str, Any]:
                loc = shape_tool.GetLocation(lbl)
                cur_loc = parent_loc.Multiplied(loc)
                lbl_name = get_label_name(lbl)
                try:
                    direct_raw = str(lbl.GetLabelName() or "").strip()
                except Exception:
                    direct_raw = ""
                effective_label_text = direct_raw or lbl_name
                next_chain = name_chain + ([effective_label_text] if effective_label_text else [])
                node_id = get_label_id(lbl)
                info: Dict[str, Any] = {"name": lbl_name, "children": []}

                if shape_tool.IsReference(lbl):
                    ref_lbl = TDF_Label()
                    try:
                        shape_tool.GetReferredShape(lbl, ref_lbl)
                    except TypeError:
                        res = shape_tool.GetReferredShape(lbl)
                        ref_lbl = res[1] if isinstance(res, tuple) else res
                    info["name"] = f"[實例] {lbl_name}"
                    child = _walk(ref_lbl, cur_loc, next_chain)
                    info["children"].append(child)
                    info["file_prefix"] = child.get("file_prefix")
                elif shape_tool.IsAssembly(lbl):
                    info["name"] = f"[組件] {lbl_name}"
                    comps = TDF_LabelSequence()
                    shape_tool.GetComponents(lbl, comps)
                    for i in range(1, comps.Length() + 1):
                        info["children"].append(_walk(comps.Value(i), cur_loc, next_chain))
                else:
                    info["name"] = f"[零件] {lbl_name}"
                    if node_id in prefix_cache:
                        info["file_prefix"] = prefix_cache[node_id]
                    else:
                        fp = _alloc_prefix(lbl)
                        info["file_prefix"] = fp
                        prefix_cache[node_id] = fp

                    raw_shape = shape_tool.GetShape(lbl)
                    if _shape_has_faces(raw_shape):
                        placed = raw_shape.Moved(cur_loc) if not cur_loc.IsIdentity() else raw_shape
                        resolved = _resolve_meaningful_name(next_chain, stem)
                        raw_leaves.append((resolved, placed))
                return info

            tree_root = {"name": "Root", "children": []}
            for i in range(1, free_shapes.Length() + 1):
                tree_root["children"].append(_walk(free_shapes.Value(i), TopLoc_Location(), []))
    except Exception:
        tree_root = None

    if tree_root is None:
        try:
            tree_root = extract_tree_only(step_filepath)
        except Exception:
            tree_root = {"name": "Root", "children": [{"name": f"[零件] {stem}"}]}

    # Handle flat multi-solid STEP files (exported as a single compound without XDE hierarchy)
    expanded: List[Tuple[str, TopoDS_Shape]] = []
    if len(raw_leaves) == 0:
        solids = _extract_solids_or_shells(full_shape)
        if len(solids) <= 1:
            if _shape_has_faces(full_shape):
                expanded.append((stem, full_shape))
        else:
            for idx, sol in enumerate(solids, start=1):
                expanded.append((f"{stem}_Solid_{idx}", sol))
    elif len(raw_leaves) == 1:
        leaf_name, leaf_shape = raw_leaves[0]
        solids = _extract_solids_or_shells(leaf_shape)
        if len(solids) > 1:
            base = leaf_name if not _is_generic_xcaf_name(leaf_name) else stem
            for idx, sol in enumerate(solids, start=1):
                expanded.append((f"{base}_Solid_{idx}", sol))
        else:
            expanded.append((leaf_name, leaf_shape))
    else:
        expanded = raw_leaves

    # Disambiguate duplicate display names while preserving raw_name & canonical_name
    seen_counts: Dict[str, int] = defaultdict(int)
    totals: Dict[str, int] = defaultdict(int)
    for nm, _ in expanded:
        totals[nm] += 1

    tx, ty, tz = translation
    has_translation = abs(tx) > 1e-12 or abs(ty) > 1e-12 or abs(tz) > 1e-12

    parts: List[_PartEntry] = []
    for idx, (nm, sh) in enumerate(expanded):
        seen_counts[nm] += 1
        disp = f"{nm} #{seen_counts[nm]}" if totals[nm] > 1 else nm
        placed_sh = _translate_shape_exact(sh, tx, ty, tz) if has_translation else sh
        parts.append(_build_part_entry(idx, nm, disp, placed_sh))

    return parts, tree_root


def _extract_solids_or_shells(shape: TopoDS_Shape) -> List[TopoDS_Shape]:
    solids_map = TopTools_IndexedMapOfShape()
    topexp.MapShapes(shape, TopAbs_SOLID, solids_map)
    if solids_map.Size() > 0:
        return [solids_map.FindKey(i) for i in range(1, solids_map.Size() + 1)]
    shells_map = TopTools_IndexedMapOfShape()
    topexp.MapShapes(shape, TopAbs_SHELL, shells_map)
    if shells_map.Size() > 0:
        return [shells_map.FindKey(i) for i in range(1, shells_map.Size() + 1)]
    return [shape] if _shape_has_faces(shape) else []


def _format_part_summary(part: Dict[str, Any], decimal_places: int) -> str:
    dp = normalize_decimal_places(decimal_places)
    status = part["status"]
    if status == "REMOVED":
        fc = int(part.get("face_count", 0) or 0)
        return f"移除零件（體積 {_fmt_num(part['old_volume'], dp)} mm³，{fc} 個面）"
    if status == "ADDED":
        fc = int(part.get("face_count", 0) or 0)
        return f"新增零件（體積 {_fmt_num(part['new_volume'], dp)} mm³，{fc} 個面）"
    if status == "UNCHANGED":
        return "無幾何與位置變更"
    if status == "MOVED":
        return (
            f"零件平移位移 {_fmt_num(part['shift_mm'], dp)} mm"
            f"（ΔX={_fmt_num(part['dx'], dp, True)}, "
            f"ΔY={_fmt_num(part['dy'], dp, True)}, "
            f"ΔZ={_fmt_num(part['dz'], dp, True)} mm）"
        )
    mod_kind = part.get("_mod_kind", "GENERAL")
    delta_vol = float(part.get("delta_volume", 0.0) or 0.0)
    delta_area = float(part.get("delta_area", 0.0) or 0.0)
    delta_vol_pct = float(part.get("delta_volume_pct", 0.0) or 0.0)
    shift_mm = float(part.get("shift_mm", 0.0) or 0.0)
    shift_tol = float(part.get("_shift_tol_mm", 0.05) or 0.05)
    if mod_kind == "ROTATED":
        return "零件原地旋轉或姿態變更"
    if mod_kind == "LOCAL_FACES":
        return (
            f"局部幾何變更（體積 {_fmt_num(delta_vol, dp, True)} mm³，"
            f"表面積 {_fmt_num(delta_area, dp, True)} mm²）"
        )
    parts_msg: List[str] = []
    if abs(delta_vol) >= 0.001:
        parts_msg.append(f"體積 {_fmt_num(delta_vol, dp, True)} mm³ ({delta_vol_pct:+.2f}%)")
    if abs(delta_area) >= 0.005:
        parts_msg.append(f"表面積 {_fmt_num(delta_area, dp, True)} mm²")
    if shift_mm > shift_tol:
        parts_msg.append(f"質心偏移 {_fmt_num(shift_mm, dp)} mm")
    return "幾何修改：" + "、".join(parts_msg) if parts_msg else "幾何拓撲變更"


def _compare_parts(
    old_parts: Sequence[_PartEntry],
    new_parts: Sequence[_PartEntry],
    model_diag: float,
    unmatched_old_faces: Sequence[_FaceDesc],
    unmatched_new_faces: Sequence[_FaceDesc],
    thresholds: _DiffThresholds,
    decimal_places: int = DEFAULT_DECIMAL_PLACES,
) -> List[Dict[str, Any]]:
    """Match old & new assembly parts by canonical name and geometric similarity."""
    matched_pairs: List[Tuple[_PartEntry, _PartEntry]] = []
    used_old: set[int] = set()
    used_new: set[int] = set()
    diag = max(model_diag, 1.0)

    def _pair_metrics(op: _PartEntry, np_: _PartEntry) -> Tuple[float, float, float, float, float]:
        vol_ref = max(op.volume, np_.volume, 1e-6)
        vol_rel = abs(np_.volume - op.volume) / vol_ref
        area_ref = max(op.area, np_.area, 1e-6)
        area_rel = abs(np_.area - op.area) / area_ref
        bbox_rel = max(
            abs(n_dim - o_dim) / max(n_dim, o_dim, 1.0)
            for n_dim, o_dim in zip(np_.bbox_size, op.bbox_size)
        )
        sorted_bbox_rel = max(
            abs(n_dim - o_dim) / max(n_dim, o_dim, 1.0)
            for n_dim, o_dim in zip(sorted(np_.bbox_size), sorted(op.bbox_size))
        )
        shift = _vec_dist(op.centroid, np_.centroid)
        return vol_rel, area_rel, min(bbox_rel, sorted_bbox_rel), bbox_rel, shift

    # Stage 1: Exact canonical part-name buckets
    old_by_canon: Dict[str, List[_PartEntry]] = defaultdict(list)
    new_by_canon: Dict[str, List[_PartEntry]] = defaultdict(list)
    for op in old_parts:
        if op.canonical_name and not _is_generic_xcaf_name(op.canonical_name):
            old_by_canon[op.canonical_name].append(op)
    for np_ in new_parts:
        if np_.canonical_name and not _is_generic_xcaf_name(np_.canonical_name):
            new_by_canon[np_.canonical_name].append(np_)

    for canon, o_list in old_by_canon.items():
        n_list = new_by_canon.get(canon)
        if not n_list:
            continue
        if len(o_list) == 1 and len(n_list) == 1:
            op, np_ = o_list[0], n_list[0]
            matched_pairs.append((op, np_))
            used_old.add(op.index)
            used_new.add(np_.index)
            continue

        # Multi-instance bucket (e.g., array of cooling fins): greedy lowest-cost assignment
        candidates: List[Tuple[float, int, int, _PartEntry, _PartEntry]] = []
        for op in o_list:
            for np_ in n_list:
                vol_rel, area_rel, _, bbox_rel, shift = _pair_metrics(op, np_)
                cost = (shift / diag) + 2.5 * vol_rel + 2.0 * bbox_rel + 0.5 * area_rel
                candidates.append((cost, op.index, np_.index, op, np_))
        candidates.sort(key=lambda t: t[0])
        for _, oi, ni, op, np_ in candidates:
            if oi in used_old or ni in used_new:
                continue
            matched_pairs.append((op, np_))
            used_old.add(oi)
            used_new.add(ni)

    # Stage 2: Geometric fallback matching for renamed / flat multi-solid parts
    rem_old = [op for op in old_parts if op.index not in used_old]
    rem_new = [np_ for np_ in new_parts if np_.index not in used_new]
    if rem_old and rem_new:
        geo_candidates: List[Tuple[float, int, int, _PartEntry, _PartEntry]] = []
        for op in rem_old:
            op_diag = max(_vec_norm(op.bbox_size), 1.0)
            for np_ in rem_new:
                vol_rel, area_rel, s_bbox_rel, bbox_rel, shift = _pair_metrics(op, np_)
                np_diag = max(_vec_norm(np_.bbox_size), 1.0)
                part_diag = max(op_diag, np_diag)
                iou = _bbox_iou(op.bbox, np_.bbox)

                is_same_body_moved = vol_rel <= 0.015 and area_rel <= 0.02 and s_bbox_rel <= 0.02
                is_inplace_modified = (
                    (iou >= 0.25 and vol_rel <= 0.45 and (s_bbox_rel <= 0.50 or iou >= 0.50))
                    or (shift <= max(2.0, 0.20 * part_diag) and vol_rel <= 0.35 and s_bbox_rel <= 0.40)
                )
                if not (is_same_body_moved or is_inplace_modified):
                    continue

                # Favor moved identical bodies cleanly over distant modified ones
                if is_same_body_moved:
                    cost = 0.25 * (shift / diag) + 4.0 * vol_rel + 3.0 * bbox_rel + area_rel
                else:
                    cost = 1.0 + (shift / part_diag) + 2.0 * vol_rel + 1.5 * bbox_rel + 0.5 * area_rel
                geo_candidates.append((cost, op.index, np_.index, op, np_))

        geo_candidates.sort(key=lambda t: t[0])
        for _, oi, ni, op, np_ in geo_candidates:
            if oi in used_old or ni in used_new:
                continue
            matched_pairs.append((op, np_))
            used_old.add(oi)
            used_new.add(ni)

    # Verify per-part B-Rep face changes directly on the part's own faces (no neighbor bbox bleed-through)
    def _part_has_local_face_changes(op: _PartEntry, np_: _PartEntry) -> bool:
        if not unmatched_old_faces and not unmatched_new_faces:
            return False
        pad = max(0.05, thresholds.face_centroid_mm * 2.0)
        bbox_hit = any(_bboxes_overlap(op.bbox, f.bbox, pad=pad) for f in unmatched_old_faces) or any(
            _bboxes_overlap(np_.bbox, f.bbox, pad=pad) for f in unmatched_new_faces
        )
        if not bbox_hit:
            return False
        part_old_faces = _extract_face_descriptors(op.shape)
        part_new_faces = _extract_face_descriptors(np_.shape)
        _, part_unm_old, part_unm_new = _match_faces_spatial_hash(
            part_old_faces, part_new_faces, thresholds=thresholds
        )
        changed_area = sum(part_old_faces[i].area for i in part_unm_old) + sum(
            part_new_faces[i].area for i in part_unm_new
        )
        return changed_area > thresholds.min_part_changed_area_mm2

    dp = normalize_decimal_places(decimal_places)
    parts_diff: List[Dict[str, Any]] = []

    for op, np_ in matched_pairs:
        dx = np_.centroid[0] - op.centroid[0]
        dy = np_.centroid[1] - op.centroid[1]
        dz = np_.centroid[2] - op.centroid[2]
        shift_mm = math.sqrt(dx * dx + dy * dy + dz * dz)
        delta_vol = np_.volume - op.volume
        delta_area = np_.area - op.area
        vol_ref = max(op.volume, np_.volume, 1e-6)
        area_ref = max(op.area, np_.area, 1e-6)
        vol_rel = abs(delta_vol) / vol_ref
        area_rel = abs(delta_area) / area_ref
        delta_vol_pct = (100.0 * delta_vol / op.volume) if op.volume > 1e-6 else (100.0 if np_.volume > 1e-6 else 0.0)

        vol_same = vol_rel <= thresholds.part_vol_rel or (op.volume <= 1e-4 and np_.volume <= 1e-4)
        area_same = area_rel <= thresholds.part_area_rel
        bbox_same = all(
            abs(n_dim - o_dim) <= max(thresholds.part_bbox_abs_mm, thresholds.part_bbox_rel * max(n_dim, o_dim, 1.0))
            for n_dim, o_dim in zip(np_.bbox_size, op.bbox_size)
        )
        sorted_bbox_same = all(
            abs(n_dim - o_dim) <= max(thresholds.part_bbox_abs_mm, thresholds.part_bbox_rel * max(n_dim, o_dim, 1.0))
            for n_dim, o_dim in zip(sorted(np_.bbox_size), sorted(op.bbox_size))
        )

        mod_kind = "GENERAL"
        if vol_same and (bbox_same or sorted_bbox_same) and area_same:
            if shift_mm > thresholds.part_displacement_mm:
                status = "MOVED"
            elif not bbox_same:
                status = "MODIFIED"
                mod_kind = "ROTATED"
            elif _part_has_local_face_changes(op, np_):
                status = "MODIFIED"
                mod_kind = "LOCAL_FACES"
            else:
                status = "UNCHANGED"
        else:
            status = "MODIFIED"

        part_record: Dict[str, Any] = {
            "name": np_.display_name,
            "part_name": np_.display_name,
            "canonical_name": np_.canonical_name or op.canonical_name,
            "canonical_key": np_.canonical_name or op.canonical_name,
            "old_name": op.display_name,
            "new_name": np_.display_name,
            "status": status,
            "old_volume": round(op.volume, 5),
            "new_volume": round(np_.volume, 5),
            "delta_volume": round(delta_vol, 5),
            "delta_volume_pct": round(delta_vol_pct, 3),
            "old_area": round(op.area, 5),
            "new_area": round(np_.area, 5),
            "delta_area": round(delta_area, 5),
            "old_bbox": [round(v, 5) for v in op.bbox],
            "new_bbox": [round(v, 5) for v in np_.bbox],
            "old_bbox_size": [round(v, 5) for v in op.bbox_size],
            "new_bbox_size": [round(v, 5) for v in np_.bbox_size],
            "old_centroid": [round(v, 5) for v in op.centroid],
            "new_centroid": [round(v, 5) for v in np_.centroid],
            "dx": round(dx, 5),
            "dy": round(dy, 5),
            "dz": round(dz, 5),
            "shift_mm": round(shift_mm, 5),
            "shift_vec": [round(dx, 5), round(dy, 5), round(dz, 5)],
            "face_count": np_.face_count,
            "_mod_kind": mod_kind,
            "_shift_tol_mm": thresholds.part_displacement_mm,
        }
        part_record["summary"] = _format_part_summary(part_record, dp)
        part_record.pop("_mod_kind", None)
        part_record.pop("_shift_tol_mm", None)
        parts_diff.append(part_record)

    for op in old_parts:
        if op.index in used_old:
            continue
        rem_record: Dict[str, Any] = {
            "name": op.display_name,
            "part_name": op.display_name,
            "canonical_name": op.canonical_name,
            "canonical_key": op.canonical_name,
            "old_name": op.display_name,
            "new_name": None,
            "status": "REMOVED",
            "old_volume": round(op.volume, 5),
            "new_volume": 0.0,
            "delta_volume": round(-op.volume, 5),
            "delta_volume_pct": -100.0 if op.volume > 1e-6 else 0.0,
            "old_area": round(op.area, 5),
            "new_area": 0.0,
            "delta_area": round(-op.area, 5),
            "old_bbox": [round(v, 5) for v in op.bbox],
            "new_bbox": None,
            "old_bbox_size": [round(v, 5) for v in op.bbox_size],
            "new_bbox_size": None,
            "old_centroid": [round(v, 5) for v in op.centroid],
            "new_centroid": None,
            "dx": 0.0,
            "dy": 0.0,
            "dz": 0.0,
            "shift_mm": 0.0,
            "shift_vec": [0.0, 0.0, 0.0],
            "face_count": op.face_count,
        }
        rem_record["summary"] = _format_part_summary(rem_record, dp)
        parts_diff.append(rem_record)

    for np_ in new_parts:
        if np_.index in used_new:
            continue
        add_record: Dict[str, Any] = {
            "name": np_.display_name,
            "part_name": np_.display_name,
            "canonical_name": np_.canonical_name,
            "canonical_key": np_.canonical_name,
            "old_name": None,
            "new_name": np_.display_name,
            "status": "ADDED",
            "old_volume": 0.0,
            "new_volume": round(np_.volume, 5),
            "delta_volume": round(np_.volume, 5),
            "delta_volume_pct": 100.0 if np_.volume > 1e-6 else 0.0,
            "old_area": 0.0,
            "new_area": round(np_.area, 5),
            "delta_area": round(np_.area, 5),
            "old_bbox": None,
            "new_bbox": [round(v, 5) for v in np_.bbox],
            "old_bbox_size": None,
            "new_bbox_size": [round(v, 5) for v in np_.bbox_size],
            "old_centroid": None,
            "new_centroid": [round(v, 5) for v in np_.centroid],
            "dx": 0.0,
            "dy": 0.0,
            "dz": 0.0,
            "shift_mm": 0.0,
            "shift_vec": [0.0, 0.0, 0.0],
            "face_count": np_.face_count,
        }
        add_record["summary"] = _format_part_summary(add_record, dp)
        parts_diff.append(add_record)

    parts_diff.sort(
        key=lambda p: (
            _STATUS_SORT_ORDER.get(p["status"], 9),
            -(abs(p["delta_volume"]) + p["shift_mm"] * 10.0),
            p["name"],
        )
    )
    return parts_diff


# ---------------------------------------------------------------------------
# Step 2: B-Rep Face-Level Descriptor & O(N) Spatial Grid Matching
# ---------------------------------------------------------------------------


def _extract_face_descriptors(shape: TopoDS_Shape) -> List[_FaceDesc]:
    """Traverse all unique B-Rep faces and build fast geometric descriptors."""
    face_map = TopTools_IndexedMapOfShape()
    topexp.MapShapes(shape, TopAbs_FACE, face_map)
    n_faces = face_map.Size()
    descriptors: List[_FaceDesc] = []

    for i in range(1, n_faces + 1):
        face = topods.Face(face_map.FindKey(i))
        bbox = _compute_bbox(face)
        dx = max(0.0, bbox[3] - bbox[0])
        dy = max(0.0, bbox[4] - bbox[1])
        dz = max(0.0, bbox[5] - bbox[2])

        props = GProp_GProps()
        try:
            brepgprop.SurfaceProperties(face, props)
            area = abs(float(props.Mass()))
            c = props.CentreOfMass()
            centroid = (float(c.X()), float(c.Y()), float(c.Z()))
        except Exception:
            area = 0.0
            centroid = (
                0.5 * (bbox[0] + bbox[3]),
                0.5 * (bbox[1] + bbox[4]),
                0.5 * (bbox[2] + bbox[5]),
            )

        surf_type = "OTHER"
        normal: Optional[Tuple[float, float, float]] = None
        axis_origin: Optional[Tuple[float, float, float]] = None
        axis_dir: Optional[Tuple[float, float, float]] = None
        radius: Optional[float] = None
        minor_radius: Optional[float] = None
        is_internal = face.Orientation() == TopAbs_REVERSED
        plane_d: Optional[float] = None

        try:
            adaptor = BRepAdaptor_Surface(face, False)
            st = adaptor.GetType()
            if st == GeomAbs_Plane:
                surf_type = "PLANE"
                pln = adaptor.Plane()
                d = pln.Axis().Direction()
                n_vec = _unit_vec((float(d.X()), float(d.Y()), float(d.Z())))
                if is_internal:
                    n_vec = (-n_vec[0], -n_vec[1], -n_vec[2])
                normal = n_vec
                plane_d = _vec_dot(n_vec, centroid)
            elif st == GeomAbs_Cylinder:
                surf_type = "CYLINDER"
                cyl = adaptor.Cylinder()
                ax = cyl.Axis()
                loc = ax.Location()
                d = ax.Direction()
                axis_origin = (float(loc.X()), float(loc.Y()), float(loc.Z()))
                axis_dir = _unit_vec((float(d.X()), float(d.Y()), float(d.Z())))
                radius = abs(float(cyl.Radius()))
            elif st == GeomAbs_Cone:
                surf_type = "CONE"
                cone = adaptor.Cone()
                ax = cone.Axis()
                loc = ax.Location()
                d = ax.Direction()
                axis_origin = (float(loc.X()), float(loc.Y()), float(loc.Z()))
                axis_dir = _unit_vec((float(d.X()), float(d.Y()), float(d.Z())))
                r_eff = _point_to_line_dist(centroid, axis_origin, axis_dir)
                radius = r_eff if r_eff > 1e-4 else abs(float(cone.RefRadius()))
            elif st == GeomAbs_Torus:
                surf_type = "TORUS"
                tor = adaptor.Torus()
                ax = tor.Axis()
                loc = ax.Location()
                d = ax.Direction()
                axis_origin = (float(loc.X()), float(loc.Y()), float(loc.Z()))
                axis_dir = _unit_vec((float(d.X()), float(d.Y()), float(d.Z())))
                radius = abs(float(tor.MajorRadius()))
                minor_radius = abs(float(tor.MinorRadius()))
            elif st == GeomAbs_Sphere:
                surf_type = "SPHERE"
                sph = adaptor.Sphere()
                loc = sph.Location()
                axis_origin = (float(loc.X()), float(loc.Y()), float(loc.Z()))
                radius = abs(float(sph.Radius()))
            elif st == GeomAbs_BSplineSurface:
                surf_type = "BSPLINE"
        except Exception:
            surf_type = "OTHER"

        descriptors.append(
            _FaceDesc(
                index=len(descriptors),
                face=face,
                surf_type=surf_type,
                area=area,
                centroid=centroid,
                bbox=bbox,
                bbox_size=(dx, dy, dz),
                normal=normal,
                axis_origin=axis_origin,
                axis_dir=axis_dir,
                radius=radius,
                minor_radius=minor_radius,
                is_internal=is_internal,
                plane_d=plane_d,
            )
        )

    return descriptors


def _match_faces_spatial_hash(
    old_faces: Sequence[_FaceDesc],
    new_faces: Sequence[_FaceDesc],
    thresholds: Optional[_DiffThresholds] = None,
) -> Tuple[List[Tuple[int, int]], List[int], List[int]]:
    """O(N) spatial-grid-hashed face matcher with split-seam cylinder reconciliation.

    Returns:
        (matched_pairs[(old_idx, new_idx)], unmatched_old_indices, unmatched_new_indices)
    """
    tol = thresholds or PRECISION_PROFILES[DEFAULT_PRECISION_MODE]
    cell = max(FACE_GRID_CELL_MM, tol.face_centroid_mm * 2.0)
    grid: Dict[Tuple[str, int, int, int], List[int]] = defaultdict(list)

    for f in old_faces:
        ix = math.floor(f.centroid[0] / cell)
        iy = math.floor(f.centroid[1] / cell)
        iz = math.floor(f.centroid[2] / cell)
        grid[(f.surf_type, ix, iy, iz)].append(f.index)

    matched_old: set[int] = set()
    matched_new: set[int] = set()
    matched_pairs: List[Tuple[int, int]] = []

    # Process larger faces first for deterministic best matching
    new_order = sorted(range(len(new_faces)), key=lambda idx: -new_faces[idx].area)

    for ni in new_order:
        nf = new_faces[ni]
        ix = math.floor(nf.centroid[0] / cell)
        iy = math.floor(nf.centroid[1] / cell)
        iz = math.floor(nf.centroid[2] / cell)

        best_oi: Optional[int] = None
        best_score = float("inf")

        for ox in (-1, 0, 1):
            for oy in (-1, 0, 1):
                for oz in (-1, 0, 1):
                    bucket = grid.get((nf.surf_type, ix + ox, iy + oy, iz + oz))
                    if not bucket:
                        continue
                    for oi in bucket:
                        if oi in matched_old:
                            continue
                        of = old_faces[oi]

                        # 1. Centroid distance <= face_centroid_mm
                        dist = _vec_dist(of.centroid, nf.centroid)
                        if dist > tol.face_centroid_mm:
                            continue

                        # 2. Area match <= max(area_abs_mm2, area_rel * max area)
                        max_a = max(of.area, nf.area)
                        area_diff = abs(of.area - nf.area)
                        if area_diff > max(tol.area_abs_mm2, tol.area_rel * max_a):
                            continue

                        # 3. BBox span & bounds match
                        s0 = abs(of.bbox_size[0] - nf.bbox_size[0])
                        s1 = abs(of.bbox_size[1] - nf.bbox_size[1])
                        s2 = abs(of.bbox_size[2] - nf.bbox_size[2])
                        if s0 > tol.bbox_span_mm or s1 > tol.bbox_span_mm or s2 > tol.bbox_span_mm:
                            continue
                        if (
                            abs(of.bbox[0] - nf.bbox[0]) > tol.bbox_bound_mm
                            or abs(of.bbox[1] - nf.bbox[1]) > tol.bbox_bound_mm
                            or abs(of.bbox[2] - nf.bbox[2]) > tol.bbox_bound_mm
                            or abs(of.bbox[3] - nf.bbox[3]) > tol.bbox_bound_mm
                            or abs(of.bbox[4] - nf.bbox[4]) > tol.bbox_bound_mm
                            or abs(of.bbox[5] - nf.bbox[5]) > tol.bbox_bound_mm
                        ):
                            continue

                        # 4. Analytical surface parameter checks
                        if nf.surf_type == "PLANE":
                            if of.normal is not None and nf.normal is not None:
                                if abs(_vec_dot(of.normal, nf.normal)) < 0.995:
                                    continue
                                plane_shift = abs(_vec_dot(of.normal, _vec_sub(nf.centroid, of.centroid)))
                                if plane_shift > tol.plane_offset_mm:
                                    continue
                        elif nf.surf_type in ("CYLINDER", "CONE"):
                            if of.radius is not None and nf.radius is not None:
                                if abs(of.radius - nf.radius) > tol.cylinder_radius_mm:
                                    continue
                            if of.axis_dir is not None and nf.axis_dir is not None:
                                if abs(_vec_dot(of.axis_dir, nf.axis_dir)) < 0.995:
                                    continue
                        elif nf.surf_type == "SPHERE":
                            if of.radius is not None and nf.radius is not None:
                                if abs(of.radius - nf.radius) > tol.cylinder_radius_mm:
                                    continue
                        elif nf.surf_type == "TORUS":
                            if of.radius is not None and nf.radius is not None:
                                if abs(of.radius - nf.radius) > tol.cylinder_radius_mm:
                                    continue
                            if of.minor_radius is not None and nf.minor_radius is not None:
                                if abs(of.minor_radius - nf.minor_radius) > tol.cylinder_radius_mm:
                                    continue

                        score = dist + 0.5 * (area_diff / max(max_a, 1.0)) + (s0 + s1 + s2)
                        if score < best_score:
                            best_score = score
                            best_oi = oi

        if best_oi is not None:
            matched_old.add(best_oi)
            matched_new.add(ni)
            matched_pairs.append((best_oi, ni))

    # Secondary reconciliation: split-seam cylinders (e.g. 1x360° cylinder vs 2x180° half-cylinders)
    rem_old_cyls = [i for i in range(len(old_faces)) if i not in matched_old and old_faces[i].surf_type == "CYLINDER"]
    rem_new_cyls = [i for i in range(len(new_faces)) if i not in matched_new and new_faces[i].surf_type == "CYLINDER"]
    if rem_old_cyls and rem_new_cyls:
        _reconcile_split_seam_cylinders(
            old_faces,
            new_faces,
            rem_old_cyls,
            rem_new_cyls,
            matched_old,
            matched_new,
            matched_pairs,
            thresholds=tol,
        )

    unmatched_old = [i for i in range(len(old_faces)) if i not in matched_old]
    unmatched_new = [i for i in range(len(new_faces)) if i not in matched_new]
    return matched_pairs, unmatched_old, unmatched_new


def _group_coaxial_same_radius_cyls(
    faces: Sequence[_FaceDesc],
    indices: Sequence[int],
    thresholds: _DiffThresholds,
) -> List[List[int]]:
    """Group cylinder faces sharing the exact same axis line, radius, and axial extent."""
    groups: List[List[int]] = []
    for idx in indices:
        f = faces[idx]
        if f.axis_origin is None or f.axis_dir is None or f.radius is None:
            continue
        placed = False
        for g in groups:
            ref = faces[g[0]]
            if abs(f.radius - ref.radius) > thresholds.cylinder_radius_mm:
                continue
            if abs(_vec_dot(f.axis_dir, ref.axis_dir)) < 0.998:
                continue
            if _point_to_line_dist(f.axis_origin, ref.axis_origin, ref.axis_dir) > thresholds.cylinder_radius_mm:
                continue
            # Check axial span overlap/alignment
            t_f = _vec_dot(_vec_sub(f.centroid, ref.axis_origin), ref.axis_dir)
            t_ref = _vec_dot(_vec_sub(ref.centroid, ref.axis_origin), ref.axis_dir)
            if abs(t_f - t_ref) > thresholds.bbox_span_mm:
                continue
            g.append(idx)
            placed = True
            break
        if not placed:
            groups.append([idx])
    return groups


def _reconcile_split_seam_cylinders(
    old_faces: Sequence[_FaceDesc],
    new_faces: Sequence[_FaceDesc],
    rem_old_cyls: Sequence[int],
    rem_new_cyls: Sequence[int],
    matched_old: set[int],
    matched_new: set[int],
    matched_pairs: List[Tuple[int, int]],
    thresholds: _DiffThresholds,
) -> None:
    """Match identical cylinders that were split at a different seam angle (e.g. 2x180° vs 1x360°)."""
    old_groups = _group_coaxial_same_radius_cyls(old_faces, rem_old_cyls, thresholds)
    new_groups = _group_coaxial_same_radius_cyls(new_faces, rem_new_cyls, thresholds)
    used_ng: set[int] = set()

    for og in old_groups:
        o_ref = old_faces[og[0]]
        o_area = sum(old_faces[i].area for i in og)
        o_bbox = _merge_bboxes(old_faces[i].bbox for i in og)
        for ng_idx, ng in enumerate(new_groups):
            if ng_idx in used_ng:
                continue
            if len(og) == 1 and len(ng) == 1:
                continue  # Already tested in primary exact match
            n_ref = new_faces[ng[0]]
            if abs(o_ref.radius - n_ref.radius) > thresholds.cylinder_radius_mm:
                continue
            if abs(_vec_dot(o_ref.axis_dir, n_ref.axis_dir)) < 0.998:
                continue
            if _point_to_line_dist(n_ref.axis_origin, o_ref.axis_origin, o_ref.axis_dir) > thresholds.cylinder_radius_mm:
                continue
            n_area = sum(new_faces[i].area for i in ng)
            if abs(o_area - n_area) > max(thresholds.area_abs_mm2, thresholds.area_rel * max(o_area, n_area)):
                continue
            n_bbox = _merge_bboxes(new_faces[i].bbox for i in ng)
            if any(abs(o_bbox[k] - n_bbox[k]) > thresholds.bbox_bound_mm for k in range(6)):
                continue

            # Exact seam-split match!
            used_ng.add(ng_idx)
            for oi in og:
                matched_old.add(oi)
            for ni in ng:
                matched_new.add(ni)
                matched_pairs.append((og[0], ni))
            break


# ---------------------------------------------------------------------------
# Step 3: Spatial Diff Region Clustering & Engineering Descriptions
# ---------------------------------------------------------------------------


@dataclass
class _TaggedFace:
    tag_id: int
    side: str  # "ADDED" | "REMOVED"
    desc: _FaceDesc
    is_coplanar_carrier: bool = False


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))
        self.rank = [0] * n

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1


def _mark_coplanar_carrier_planes(
    tagged: Sequence[_TaggedFace],
    thresholds: _DiffThresholds,
) -> None:
    """Identify opposite-side overlapping coplanar planes (host faces trimmed by a hole/boss/wall).

    Preventing these large coplanar host faces from acting as transitive clustering bridges
    keeps distinct features on the same host plane (e.g. an enlarged hole + an added boss +
    a shifted side wall) cleanly separated into individual actionable diff regions.
    """
    added_planes = [t for t in tagged if t.side == "ADDED" and t.desc.surf_type == "PLANE" and t.desc.normal is not None]
    removed_planes = [
        t for t in tagged if t.side == "REMOVED" and t.desc.surf_type == "PLANE" and t.desc.normal is not None
    ]
    if not added_planes or not removed_planes:
        return

    for ap in added_planes:
        an = ap.desc.normal
        assert an is not None
        for rp in removed_planes:
            rn = rp.desc.normal
            assert rn is not None
            if abs(_vec_dot(an, rn)) < 0.998:
                continue
            # Perpendicular distance between planes <= plane_offset_mm
            plane_gap = abs(_vec_dot(an, _vec_sub(ap.desc.centroid, rp.desc.centroid)))
            if plane_gap > thresholds.plane_offset_mm:
                continue
            if _bboxes_overlap(ap.desc.bbox, rp.desc.bbox, pad=0.1):
                ap.is_coplanar_carrier = True
                rp.is_coplanar_carrier = True


def _cluster_tagged_faces_uf(
    items: Sequence[_TaggedFace],
    prox: float,
    model_diag: float,
) -> List[List[_TaggedFace]]:
    """Spatial-grid-accelerated Union-Find clustering by expanded bbox overlap or centroid proximity."""
    n = len(items)
    if n == 0:
        return []
    if n == 1:
        return [[items[0]]]

    uf = _UnionFind(n)
    half_pad = 0.5 * prox
    grid_step = max(prox, model_diag / 25.0, 2.0)
    cell_map: Dict[Tuple[int, int, int], List[int]] = defaultdict(list)
    large_indices: List[int] = []

    for i, item in enumerate(items):
        b = item.desc.bbox
        ix0 = math.floor((b[0] - half_pad) / grid_step)
        iy0 = math.floor((b[1] - half_pad) / grid_step)
        iz0 = math.floor((b[2] - half_pad) / grid_step)
        ix1 = math.floor((b[3] + half_pad) / grid_step)
        iy1 = math.floor((b[4] + half_pad) / grid_step)
        iz1 = math.floor((b[5] + half_pad) / grid_step)
        span_cells = (ix1 - ix0 + 1) * (iy1 - iy0 + 1) * (iz1 - iz0 + 1)
        if span_cells > 64:
            large_indices.append(i)
            continue
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                for iz in range(iz0, iz1 + 1):
                    cell_map[(ix, iy, iz)].append(i)

    def _should_merge(i: int, j: int) -> bool:
        fi = items[i].desc
        fj = items[j].desc
        if _bboxes_overlap(fi.bbox, fj.bbox, pad=prox):
            return True
        if _vec_dist(fi.centroid, fj.centroid) <= prox:
            return True
        return False

    for idxs in cell_map.values():
        k = len(idxs)
        if k < 2:
            continue
        if k <= 40:
            for a in range(k):
                ia = idxs[a]
                for b in range(a + 1, k):
                    ib = idxs[b]
                    if uf.find(ia) != uf.find(ib) and _should_merge(ia, ib):
                        uf.union(ia, ib)
        else:
            # Dense cell: sort along X and sweep within prox window
            sorted_idxs = sorted(idxs, key=lambda idx: items[idx].desc.bbox[0])
            for a in range(k):
                ia = sorted_idxs[a]
                max_x = items[ia].desc.bbox[3] + prox
                for b in range(a + 1, k):
                    ib = sorted_idxs[b]
                    if items[ib].desc.bbox[0] > max_x:
                        break
                    if uf.find(ia) != uf.find(ib) and _should_merge(ia, ib):
                        uf.union(ia, ib)

    # Check large faces against all others
    for li in large_indices:
        for j in range(n):
            if li != j and uf.find(li) != uf.find(j) and _should_merge(li, j):
                uf.union(li, j)

    groups: Dict[int, List[_TaggedFace]] = defaultdict(list)
    for i, item in enumerate(items):
        groups[uf.find(i)].append(item)
    return list(groups.values())


def _axis_label_and_delta(
    vec: Tuple[float, float, float],
    normal: Tuple[float, float, float],
) -> Tuple[str, float]:
    nx, ny, nz = abs(normal[0]), abs(normal[1]), abs(normal[2])
    if nx >= 0.98:
        return "沿 X 軸", vec[0]
    if ny >= 0.98:
        return "沿 Y 軸", vec[1]
    if nz >= 0.98:
        return "沿 Z 軸", vec[2]
    return "沿法線方向", _vec_dot(vec, normal)


def _format_region_text(
    feature_type: str,
    raw_metrics: Dict[str, Any],
    decimal_places: int,
) -> Tuple[str, str]:
    dp = normalize_decimal_places(decimal_places)
    if feature_type == "HOLE_DIAMETER_CHANGE":
        d_old = float(raw_metrics["old_diameter_mm"])
        d_new = float(raw_metrics["new_diameter_mm"])
        delta_d = float(raw_metrics["delta_diameter_mm"])
        extra_pairs = raw_metrics.get("extra_diam_pairs") or []
        total_cnt = int(raw_metrics.get("pair_count", 1) or 1)
        title = f"孔徑／圓柱變更：Ø{_fmt_num(d_old, dp)} → Ø{_fmt_num(d_new, dp)} mm"
        if total_cnt <= 1:
            desc = (
                f"孔徑／圓柱變更：Ø{_fmt_num(d_old, dp)} → Ø{_fmt_num(d_new, dp)} mm "
                f"({_fmt_num(delta_d, dp, True)} mm)"
            )
        else:
            extra = "、".join(
                f"Ø{_fmt_num(float(a), dp)}→Ø{_fmt_num(float(b), dp)}" for a, b in extra_pairs[:2]
            )
            desc = (
                f"孔徑／圓柱變更：Ø{_fmt_num(d_old, dp)} → Ø{_fmt_num(d_new, dp)} mm "
                f"({_fmt_num(delta_d, dp, True)} mm)（另含 {extra} 等共 {total_cnt} 處）"
            )
        return title, desc

    if feature_type == "PLANAR_SHIFT":
        signed_delta = float(raw_metrics["plane_offset_mm"])
        axis_label = str(raw_metrics.get("axis_label") or "沿法線方向")
        area_ref = float(raw_metrics.get("affected_area_mm2", 0.0) or 0.0)
        title = f"平面位置偏移：{_fmt_num(signed_delta, dp, True)} mm（{axis_label}）"
        desc = (
            f"平面位置偏移：{_fmt_num(signed_delta, dp, True)} mm（{axis_label}），"
            f"受影響面積 {_fmt_num(area_ref, dp)} mm²"
        )
        return title, desc

    if feature_type == "CYLINDER_MOVED":
        diam = float(raw_metrics["diameter_mm"])
        shift = float(raw_metrics["shift_mm"])
        title = f"圓孔／圓柱位置偏移：Ø{_fmt_num(diam, dp)} mm"
        desc = f"圓孔／圓柱位置偏移：Ø{_fmt_num(diam, dp)} mm，軸心位移 {_fmt_num(shift, dp)} mm"
        return title, desc

    if feature_type == "ADDED_CYLINDER":
        diam = float(raw_metrics["diameter_mm"])
        n_add = int(raw_metrics.get("added_face_count", 0) or 0)
        add_a = float(raw_metrics.get("added_area_mm2", 0.0) or 0.0)
        title = f"新增圓柱／圓孔特徵（Ø{_fmt_num(diam, dp)} mm）"
        desc = f"新增圓柱／圓孔特徵（Ø{_fmt_num(diam, dp)} mm，共 {n_add} 面，面積 {_fmt_num(add_a, dp)} mm²）"
        return title, desc

    if feature_type == "REMOVED_CYLINDER":
        diam = float(raw_metrics["diameter_mm"])
        n_rem = int(raw_metrics.get("removed_face_count", 0) or 0)
        rem_a = float(raw_metrics.get("removed_area_mm2", 0.0) or 0.0)
        title = f"移除圓柱／圓孔特徵（Ø{_fmt_num(diam, dp)} mm）"
        desc = f"移除圓柱／圓孔特徵（Ø{_fmt_num(diam, dp)} mm，共 {n_rem} 面，面積 {_fmt_num(rem_a, dp)} mm²）"
        return title, desc

    if feature_type == "ADDED_GEOMETRY":
        n_add = int(raw_metrics.get("added_face_count", 0) or 0)
        add_a = float(raw_metrics.get("added_area_mm2", 0.0) or 0.0)
        return (
            f"新增幾何特徵（{n_add} 個曲面）",
            f"新增幾何特徵（{n_add} 個曲面，面積 {_fmt_num(add_a, dp)} mm²）",
        )

    if feature_type == "REMOVED_GEOMETRY":
        n_rem = int(raw_metrics.get("removed_face_count", 0) or 0)
        rem_a = float(raw_metrics.get("removed_area_mm2", 0.0) or 0.0)
        return (
            f"移除幾何特徵（{n_rem} 個曲面）",
            f"移除幾何特徵（{n_rem} 個曲面，面積 {_fmt_num(rem_a, dp)} mm²）",
        )

    if feature_type == "COPLANAR_BOUNDARY_UPDATE":
        n_add = int(raw_metrics.get("added_face_count", 0) or 0)
        n_rem = int(raw_metrics.get("removed_face_count", 0) or 0)
        net_a = float(raw_metrics.get("net_area_mm2", 0.0) or 0.0)
        return (
            f"相鄰共面邊界修剪（+{n_add} / -{n_rem} 面）",
            f"局部幾何修改：相鄰共面邊界修剪／延伸（新增 {n_add} 面 / 移除 {n_rem} 面，淨面積變化 {_fmt_num(net_a, dp, True)} mm²）",
        )

    n_add = int(raw_metrics.get("added_face_count", 0) or 0)
    n_rem = int(raw_metrics.get("removed_face_count", 0) or 0)
    tot_a = float(raw_metrics.get("total_area_mm2", 0.0) or 0.0)
    return (
        f"局部幾何修改（+{n_add} / -{n_rem} 面）",
        f"局部幾何修改（新增 {n_add} 面 / 移除 {n_rem} 面，變動面積 {_fmt_num(tot_a, dp)} mm²）",
    )


def _describe_cluster(
    cluster: Sequence[_TaggedFace],
    total_model_area: float,
    thresholds: _DiffThresholds,
    decimal_places: int = DEFAULT_DECIMAL_PLACES,
) -> Dict[str, Any]:
    """Inspect old & new faces in a cluster and synthesize Traditional Chinese engineering text."""
    dp = normalize_decimal_places(decimal_places)
    added_faces = [t.desc for t in cluster if t.side == "ADDED"]
    removed_faces = [t.desc for t in cluster if t.side == "REMOVED"]
    added_area = sum(f.area for f in added_faces)
    removed_area = sum(f.area for f in removed_faces)
    total_area = added_area + removed_area

    if added_faces and removed_faces:
        kind = "MODIFIED"
    elif added_faces:
        kind = "ADDED"
    else:
        kind = "REMOVED"

    # Prefer non-carrier faces for tight center/bbox if available
    primary_in_cluster = [t.desc for t in cluster if not t.is_coplanar_carrier]
    geom_faces = primary_in_cluster if primary_in_cluster else [t.desc for t in cluster]
    bbox = _merge_bboxes(f.bbox for f in geom_faces)
    size = (
        max(0.0, bbox[3] - bbox[0]),
        max(0.0, bbox[4] - bbox[1]),
        max(0.0, bbox[5] - bbox[2]),
    )
    center = (
        0.5 * (bbox[0] + bbox[3]),
        0.5 * (bbox[1] + bbox[4]),
        0.5 * (bbox[2] + bbox[5]),
    )

    title = ""
    description = ""
    feature_type = "GENERAL"
    detected_delta_mm: Optional[float] = None
    priority_boost = 0.0
    raw_metrics: Dict[str, Any] = {
        "added_face_count": len(added_faces),
        "removed_face_count": len(removed_faces),
        "added_area_mm2": round(added_area, 5),
        "removed_area_mm2": round(removed_area, 5),
        "net_area_mm2": round(added_area - removed_area, 5),
        "total_area_mm2": round(total_area, 5),
    }

    # --- 1. Coaxial Hole / Cylinder Diameter Change ---
    old_cyls = [f for f in removed_faces if f.surf_type == "CYLINDER" and f.radius is not None and f.axis_dir is not None]
    new_cyls = [f for f in added_faces if f.surf_type == "CYLINDER" and f.radius is not None and f.axis_dir is not None]

    diam_changes: List[Tuple[float, float, float, float]] = []  # (area, d_old, d_new, delta_d)
    moved_cyls: List[Tuple[float, float, float]] = []  # (area, d, shift)
    if old_cyls and new_cyls:
        seen_diam_pairs: set[Tuple[float, float]] = set()
        for oc in old_cyls:
            assert oc.axis_origin is not None and oc.axis_dir is not None and oc.radius is not None
            best_nc = None
            best_axis_dist = float("inf")
            for nc in new_cyls:
                assert nc.axis_origin is not None and nc.axis_dir is not None and nc.radius is not None
                if abs(_vec_dot(oc.axis_dir, nc.axis_dir)) < 0.99:
                    continue
                ax_dist = _point_to_line_dist(nc.axis_origin, oc.axis_origin, oc.axis_dir)
                if ax_dist < best_axis_dist:
                    best_axis_dist = ax_dist
                    best_nc = nc
            if best_nc is None:
                continue
            assert best_nc.radius is not None
            d_old = 2.0 * oc.radius
            d_new = 2.0 * best_nc.radius
            delta_d = d_new - d_old
            coax_tol = max(0.5, 0.25 * max(oc.radius, best_nc.radius))
            if best_axis_dist <= coax_tol and abs(delta_d) >= thresholds.cylinder_radius_mm:
                key = (round(d_old, 4), round(d_new, 4))
                if key not in seen_diam_pairs:
                    seen_diam_pairs.add(key)
                    diam_changes.append((oc.area + best_nc.area, d_old, d_new, delta_d))
            elif best_axis_dist > thresholds.face_centroid_mm and abs(delta_d) <= thresholds.cylinder_radius_mm:
                moved_cyls.append((oc.area + best_nc.area, d_old, best_axis_dist))

    if diam_changes:
        diam_changes.sort(key=lambda t: (-t[0], -abs(t[3])))
        _, d_old, d_new, delta_d = diam_changes[0]
        feature_type = "HOLE_DIAMETER_CHANGE"
        detected_delta_mm = round(delta_d, 5)
        priority_boost = 500.0
        raw_metrics.update(
            {
                "old_diameter_mm": round(d_old, 5),
                "new_diameter_mm": round(d_new, 5),
                "delta_diameter_mm": round(delta_d, 5),
                "pair_count": len(diam_changes),
                "extra_diam_pairs": [[round(a, 5), round(b, 5)] for _, a, b, _ in diam_changes[1:3]],
            }
        )
        title, description = _format_region_text(feature_type, raw_metrics, dp)

    # --- 2. Planar Face Shift (parallel non-coplanar planes) ---
    if not description and kind == "MODIFIED":
        old_planes = [
            t.desc for t in cluster if t.side == "REMOVED" and not t.is_coplanar_carrier and t.desc.surf_type == "PLANE" and t.desc.normal is not None
        ]
        new_planes = [
            t.desc for t in cluster if t.side == "ADDED" and not t.is_coplanar_carrier and t.desc.surf_type == "PLANE" and t.desc.normal is not None
        ]
        best_shift: Optional[Tuple[float, float, str, float]] = None  # (area, signed_delta, axis_label, abs_shift)
        for op in old_planes:
            assert op.normal is not None
            for np_ in new_planes:
                assert np_.normal is not None
                if abs(_vec_dot(op.normal, np_.normal)) < 0.99:
                    continue
                max_a = max(op.area, np_.area, 1e-6)
                if abs(op.area - np_.area) > max(2.0, 0.25 * max_a):
                    continue
                v = _vec_sub(np_.centroid, op.centroid)
                normal_shift = abs(_vec_dot(v, op.normal))
                if normal_shift < thresholds.plane_offset_mm:
                    continue
                # Check that the two planes overlap laterally (projected along plane normal)
                lateral_vec = _vec_sub(v, tuple(c * _vec_dot(v, op.normal) for c in op.normal))
                lateral_dist = _vec_norm(lateral_vec)
                plane_diag = max(_vec_norm(op.bbox_size), _vec_norm(np_.bbox_size), 1.0)
                if lateral_dist > 0.6 * plane_diag + 1.0:
                    continue
                axis_label, signed_delta = _axis_label_and_delta(v, op.normal)
                cand = (max_a, signed_delta, axis_label, normal_shift)
                if best_shift is None or cand[0] > best_shift[0]:
                    best_shift = cand

        if best_shift is not None:
            area_ref, signed_delta, axis_label, _ = best_shift
            feature_type = "PLANAR_SHIFT"
            detected_delta_mm = round(signed_delta, 5)
            priority_boost = 300.0
            raw_metrics.update(
                {
                    "plane_offset_mm": round(signed_delta, 5),
                    "axis_label": axis_label,
                    "affected_area_mm2": round(area_ref, 5),
                }
            )
            title, description = _format_region_text(feature_type, raw_metrics, dp)

    # --- 3. Moved Cylinder / Hole ---
    if not description and moved_cyls:
        moved_cyls.sort(key=lambda t: -t[0])
        _, diam, shift = moved_cyls[0]
        feature_type = "CYLINDER_MOVED"
        detected_delta_mm = round(shift, 5)
        priority_boost = 250.0
        raw_metrics.update({"diameter_mm": round(diam, 5), "shift_mm": round(shift, 5)})
        title, description = _format_region_text(feature_type, raw_metrics, dp)

    # --- 4. Added Cylinder / Hole ---
    if not description and kind == "ADDED" and new_cyls:
        dom = max(new_cyls, key=lambda c: c.area)
        assert dom.radius is not None
        diam = 2.0 * dom.radius
        feature_type = "ADDED_CYLINDER"
        priority_boost = 150.0
        raw_metrics.update({"diameter_mm": round(diam, 5)})
        title, description = _format_region_text(feature_type, raw_metrics, dp)

    # --- 5. Removed Cylinder / Hole ---
    if not description and kind == "REMOVED" and old_cyls:
        dom = max(old_cyls, key=lambda c: c.area)
        assert dom.radius is not None
        diam = 2.0 * dom.radius
        feature_type = "REMOVED_CYLINDER"
        priority_boost = 150.0
        raw_metrics.update({"diameter_mm": round(diam, 5)})
        title, description = _format_region_text(feature_type, raw_metrics, dp)

    # --- 6. General fallback ---
    if not description:
        if kind == "ADDED":
            feature_type = "ADDED_GEOMETRY"
        elif kind == "REMOVED":
            feature_type = "REMOVED_GEOMETRY"
        else:
            all_carriers = all(t.is_coplanar_carrier for t in cluster)
            feature_type = "COPLANAR_BOUNDARY_UPDATE" if all_carriers else "LOCAL_MODIFICATION"
        title, description = _format_region_text(feature_type, raw_metrics, dp)

    # Severity rating
    area_ratio = total_area / max(total_model_area, 1.0)
    n_faces = len(added_faces) + len(removed_faces)
    if (
        (feature_type == "HOLE_DIAMETER_CHANGE" and abs(detected_delta_mm or 0.0) >= 0.1)
        or (feature_type == "PLANAR_SHIFT" and abs(detected_delta_mm or 0.0) >= 1.0)
        or area_ratio >= 0.05
        or total_area >= 500.0
        or n_faces >= 15
    ):
        severity = "HIGH"
    elif (
        feature_type in ("HOLE_DIAMETER_CHANGE", "PLANAR_SHIFT", "CYLINDER_MOVED", "ADDED_CYLINDER", "REMOVED_CYLINDER")
        or area_ratio >= 0.01
        or total_area >= 50.0
        or n_faces >= 4
    ):
        severity = "MEDIUM"
    else:
        severity = "LOW"

    # Keep coplanar carrier summary clusters below direct feature changes
    if feature_type == "COPLANAR_BOUNDARY_UPDATE" and severity == "HIGH":
        severity = "MEDIUM"

    return {
        "kind": kind,
        "title": title,
        "description": description,
        "center": [round(center[0], 5), round(center[1], 5), round(center[2], 5)],
        "bbox": [round(v, 5) for v in bbox],
        "size": [round(size[0], 5), round(size[1], 5), round(size[2], 5)],
        "added_face_count": len(added_faces),
        "removed_face_count": len(removed_faces),
        "added_area_mm2": round(added_area, 5),
        "removed_area_mm2": round(removed_area, 5),
        "severity": severity,
        "feature_type": feature_type,
        "delta_mm": detected_delta_mm,
        "raw_metrics": raw_metrics,
        "_rank_score": total_area + priority_boost,
    }


def _build_diff_regions(
    old_faces: Sequence[_FaceDesc],
    new_faces: Sequence[_FaceDesc],
    unmatched_old_idx: Sequence[int],
    unmatched_new_idx: Sequence[int],
    model_diag: float,
    total_model_area: float,
    thresholds: _DiffThresholds,
    decimal_places: int = DEFAULT_DECIMAL_PLACES,
) -> List[Dict[str, Any]]:
    """Cluster spatially adjacent changed faces into numbered 3D diff regions."""
    tagged: List[_TaggedFace] = []
    for ni in unmatched_new_idx:
        tagged.append(_TaggedFace(tag_id=len(tagged), side="ADDED", desc=new_faces[ni]))
    for oi in unmatched_old_idx:
        tagged.append(_TaggedFace(tag_id=len(tagged), side="REMOVED", desc=old_faces[oi]))

    if not tagged:
        return []

    prox = max(3.0, 0.03 * model_diag)
    _mark_coplanar_carrier_planes(tagged, thresholds=thresholds)

    primary_faces = [t for t in tagged if not t.is_coplanar_carrier]
    carrier_faces = [t for t in tagged if t.is_coplanar_carrier]

    clusters: List[List[_TaggedFace]] = []
    if primary_faces:
        clusters = _cluster_tagged_faces_uf(primary_faces, prox=prox, model_diag=model_diag)
        cluster_bboxes = [_merge_bboxes(t.desc.bbox for t in c) for c in clusters]

        orphan_carriers: List[_TaggedFace] = []
        bridging_carriers: List[_TaggedFace] = []
        for cf in carrier_faces:
            touching = [
                ci for ci, cb in enumerate(cluster_bboxes) if _bboxes_overlap(cf.desc.bbox, cb, pad=0.5)
            ]
            if len(touching) == 1:
                clusters[touching[0]].append(cf)
            elif len(touching) == 0:
                orphan_carriers.append(cf)
            else:
                bridging_carriers.append(cf)

        if orphan_carriers:
            clusters.extend(_cluster_tagged_faces_uf(orphan_carriers, prox=prox, model_diag=model_diag))
        if bridging_carriers:
            # Group bridging coplanar host faces cleanly without gluing distinct primary features
            clusters.append(bridging_carriers)
    else:
        clusters = _cluster_tagged_faces_uf(tagged, prox=prox, model_diag=model_diag)

    # Cap to MAX_DIFF_REGIONS by merging least-significant tail clusters
    if len(clusters) > MAX_DIFF_REGIONS:
        clusters.sort(key=lambda c: -sum(t.desc.area for t in c))
        head = clusters[: MAX_DIFF_REGIONS - 1]
        tail = clusters[MAX_DIFF_REGIONS - 1 :]
        head_bboxes = [_merge_bboxes(t.desc.bbox for t in c) for c in head]
        leftover: List[_TaggedFace] = []
        merge_pad = 3.0 * prox
        for tc in tail:
            tb = _merge_bboxes(t.desc.bbox for t in tc)
            tc_center = (0.5 * (tb[0] + tb[3]), 0.5 * (tb[1] + tb[4]), 0.5 * (tb[2] + tb[5]))
            best_hi = None
            best_d = float("inf")
            for hi, hb in enumerate(head_bboxes):
                if _bboxes_overlap(tb, hb, pad=merge_pad):
                    hc = (0.5 * (hb[0] + hb[3]), 0.5 * (hb[1] + hb[4]), 0.5 * (hb[2] + hb[5]))
                    d = _vec_dist(tc_center, hc)
                    if d < best_d:
                        best_d = d
                        best_hi = hi
            if best_hi is not None:
                head[best_hi].extend(tc)
                head_bboxes[best_hi] = _merge_bboxes((head_bboxes[best_hi], tb))
            else:
                leftover.extend(tc)
        clusters = head
        if leftover:
            clusters.append(leftover)

    regions = [
        _describe_cluster(
            c,
            total_model_area=total_model_area,
            thresholds=thresholds,
            decimal_places=decimal_places,
        )
        for c in clusters
    ]
    regions.sort(
        key=lambda r: (
            _SEVERITY_SORT_ORDER.get(r["severity"], 9),
            -float(r.pop("_rank_score", 0.0)),
        )
    )

    for idx, reg in enumerate(regions, start=1):
        reg["index"] = idx
        reg["id"] = f"R{idx:02d}"

    return regions


# ---------------------------------------------------------------------------
# Step 4: ECN Diff Report Export (XLSX + CSV + JSON)
# ---------------------------------------------------------------------------


def _set_safe_string_cell(ws: Any, row: int, col: int, value: Any) -> Any:
    """Write a string cell with explicit data_type='s' to prevent Excel formula injection."""
    text = "" if value is None else str(value)
    cell = ws.cell(row=row, column=col)
    cell.value = text
    cell.data_type = "s"
    return cell


def _set_numeric_cell(ws: Any, row: int, col: int, value: Any, num_fmt: str = "0.00") -> Any:
    cell = ws.cell(row=row, column=col)
    if value is None:
        cell.value = ""
        cell.data_type = "s"
    else:
        cell.value = float(value) if not isinstance(value, int) else int(value)
        cell.number_format = num_fmt
    return cell


def _write_ecn_xlsx(
    xlsx_path: str,
    old_filename: str,
    new_filename: str,
    timestamp_iso: str,
    stats: Dict[str, Any],
    parts_diff: Sequence[Dict[str, Any]],
    diff_regions: Sequence[Dict[str, Any]],
    comparison_basis: Dict[str, Any],
    decimal_places: int = DEFAULT_DECIMAL_PLACES,
) -> str:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    dp = normalize_decimal_places(decimal_places)
    num_fmt = "0." + ("0" * dp)
    signed_fmt = f"+{num_fmt};-{num_fmt};{num_fmt}"

    wb = Workbook()

    header_fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
    section_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    basis_fill = PatternFill(start_color="EFF6FF", end_color="EFF6FF", fill_type="solid")
    zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    header_font = Font(name="Microsoft JhengHei", size=10, bold=True, color="FFFFFF")
    section_font = Font(name="Microsoft JhengHei", size=10, bold=True, color="0F172A")
    body_font = Font(name="Microsoft JhengHei", size=10, color="111827")
    bold_font = Font(name="Microsoft JhengHei", size=10, bold=True, color="111827")
    thin_side = Side(style="thin", color="CBD5E1")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    status_fills = {
        "ADDED": PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid"),
        "REMOVED": PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid"),
        "MODIFIED": PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid"),
        "MOVED": PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid"),
        "UNCHANGED": PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid"),
        "HIGH": PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid"),
        "MEDIUM": PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid"),
        "LOW": PatternFill(start_color="E0F2FE", end_color="E0F2FE", fill_type="solid"),
    }

    def _style_header_row(ws: Any, row_idx: int, headers: Sequence[str]) -> None:
        ws.row_dimensions[row_idx].height = 24
        for c_idx, title in enumerate(headers, start=1):
            cell = _set_safe_string_cell(ws, row_idx, c_idx, title)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = border

    def _autofit_columns(ws: Any, min_w: int = 10, max_w: int = 60) -> None:
        for col in ws.columns:
            col_idx = col[0].column
            best = min_w
            for cell in col:
                val = "" if cell.value is None else str(cell.value)
                # Count CJK chars as width ~2
                vis_len = sum(2 if ord(ch) > 127 else 1 for ch in val)
                if vis_len + 3 > best:
                    best = vis_len + 3
            ws.column_dimensions[get_column_letter(col_idx)].width = min(best, max_w)

    # ------------------------------------------------------------------
    # Sheet 1: 總覽與量化指標
    # ------------------------------------------------------------------
    ws1 = wb.active
    ws1.title = "總覽與量化指標"
    ws1.views.sheetView[0].showGridLines = True

    _style_header_row(ws1, 1, ["項目", "舊版 (Old)", "新版 (New)", "差異 / 指標值", "備註"])

    old_s = stats["old"]
    new_s = stats["new"]
    diff_s = stats["diff"]
    face_s = stats["face_stats"]

    vol_pct = (100.0 * diff_s["volume"] / old_s["volume"]) if old_s["volume"] > 1e-6 else 0.0
    area_pct = (100.0 * diff_s["area"] / old_s["area"]) if old_s["area"] > 1e-6 else 0.0

    part_counts = defaultdict(int)
    for p in parts_diff:
        part_counts[p["status"]] += 1

    region_counts = defaultdict(int)
    for r in diff_regions:
        region_counts[r["severity"]] += 1

    th_map = comparison_basis.get("thresholds_mm") or {}
    align_vec = comparison_basis.get("alignment_translation_mm") or [0.0, 0.0, 0.0]
    align_vec_str = (
        f"({_fmt_num(float(align_vec[0]), dp, True)}, "
        f"{_fmt_num(float(align_vec[1]), dp, True)}, "
        f"{_fmt_num(float(align_vec[2]), dp, True)}) mm"
    )
    thresholds_str = (
        f"質心 {_fmt_num(float(th_map.get('face_centroid_mm', 0.005)), dp)} / "
        f"孔徑半徑 {_fmt_num(float(th_map.get('cylinder_radius_mm', 0.005)), dp)} / "
        f"平面偏移 {_fmt_num(float(th_map.get('plane_offset_mm', 0.005)), dp)} / "
        f"零件位移 {_fmt_num(float(th_map.get('part_displacement_mm', 0.005)), dp)} mm"
    )

    overview_rows: List[Tuple[str, Any, Any, Any, str, Optional[str], bool]] = [
        ("比對檔案名稱", old_filename, new_filename, ENGINE_VERSION, f"產生時間：{timestamp_iso}", None, False),
        (
            "比對精度模式與小數位數",
            comparison_basis.get("precision_label", ""),
            f"小數 {dp} 位 ({10 ** (-dp):.{dp}f} mm)",
            comparison_basis.get("precision_mode", "precision"),
            thresholds_str,
            None,
            True,
        ),
        (
            "比對座標系基準",
            comparison_basis.get("coordinate_frame_label", ""),
            comparison_basis.get("coordinate_frame", "WORLD_ORIGIN"),
            align_vec_str,
            "套用於新版模型之質心對齊平移向量（世界座標基準時為 0）",
            None,
            True,
        ),
        (
            "比對判定依據說明",
            comparison_basis.get("criteria_summary_zh", ""),
            "",
            "",
            "供設計／品保／製造單位審核 ECN 依據",
            None,
            True,
        ),
        ("模型體積 (mm³)", old_s["volume"], new_s["volume"], diff_s["volume"], f"變化率 {vol_pct:+.{dp}f}%", num_fmt, False),
        ("模型表面積 (mm²)", old_s["area"], new_s["area"], diff_s["area"], f"變化率 {area_pct:+.{dp}f}%", num_fmt, False),
        ("外包絡寬度 dX (mm)", old_s["bbox"][0], new_s["bbox"][0], diff_s["bbox"][0], "", num_fmt, False),
        ("外包絡深度 dY (mm)", old_s["bbox"][1], new_s["bbox"][1], diff_s["bbox"][1], "", num_fmt, False),
        ("外包絡高度 dZ (mm)", old_s["bbox"][2], new_s["bbox"][2], diff_s["bbox"][2], "", num_fmt, False),
        ("B-Rep 總曲面數", face_s["total_old_faces"], face_s["total_new_faces"], face_s["total_new_faces"] - face_s["total_old_faces"], "", "0", False),
        ("未變更曲面數 / 面積相似度 (%)", face_s["unchanged_face_count"], f"{face_s['unchanged_area_pct']:.{dp}f}%", f"{face_s['unchanged_area_pct']:.{dp}f}%", "依 B-Rep 曲面精準配對計算", None, False),
        ("新增 / 移除曲面數", face_s["removed_face_count"], face_s["added_face_count"], face_s["added_face_count"] + face_s["removed_face_count"], "左欄為舊版移除面數，右欄為新版新增面數", "0", False),
        ("組件零件總數", len([p for p in parts_diff if p["status"] != "ADDED"]), len([p for p in parts_diff if p["status"] != "REMOVED"]), len(parts_diff), f"新增 {part_counts['ADDED']} / 移除 {part_counts['REMOVED']} / 修改 {part_counts['MODIFIED']} / 位移 {part_counts['MOVED']} / 無變更 {part_counts['UNCHANGED']}", "0", False),
        ("3D 幾何差異熱區總數", "", "", len(diff_regions), f"高風險(HIGH) {region_counts['HIGH']} / 中(MEDIUM) {region_counts['MEDIUM']} / 低(LOW) {region_counts['LOW']}", "0", False),
    ]

    for r_idx, (label, v_old, v_new, v_diff, note, fmt, is_basis_row) in enumerate(overview_rows, start=2):
        ws1.row_dimensions[r_idx].height = 36 if label == "比對判定依據說明" else 22
        c1 = _set_safe_string_cell(ws1, r_idx, 1, label)
        c1.font = bold_font
        if fmt and isinstance(v_old, (int, float)):
            c2 = _set_numeric_cell(ws1, r_idx, 2, v_old, fmt)
        else:
            c2 = _set_safe_string_cell(ws1, r_idx, 2, v_old)
        if fmt and isinstance(v_new, (int, float)):
            c3 = _set_numeric_cell(ws1, r_idx, 3, v_new, fmt)
        else:
            c3 = _set_safe_string_cell(ws1, r_idx, 3, v_new)
        if fmt and isinstance(v_diff, (int, float)):
            diff_fmt = signed_fmt if fmt == num_fmt else fmt
            c4 = _set_numeric_cell(ws1, r_idx, 4, v_diff, diff_fmt)
        else:
            c4 = _set_safe_string_cell(ws1, r_idx, 4, v_diff)
        c5 = _set_safe_string_cell(ws1, r_idx, 5, note)

        for ci, cell in enumerate((c1, c2, c3, c4, c5), start=1):
            if ci > 1:
                cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(
                horizontal="right" if (fmt and ci in (2, 3, 4) and isinstance(cell.value, (int, float))) else "left",
                vertical="center",
                wrap_text=is_basis_row,
            )
            if is_basis_row:
                cell.fill = basis_fill
            elif r_idx % 2 == 1:
                cell.fill = zebra_fill

    ws1.freeze_panes = "A2"
    _autofit_columns(ws1)

    # ------------------------------------------------------------------
    # Sheet 2: 組件零件變更清單
    # ------------------------------------------------------------------
    ws2 = wb.create_sheet(title="組件零件變更清單")
    ws2_headers = [
        "序號",
        "零件名稱",
        "正規化料號",
        "變更狀態",
        "舊版體積 (mm³)",
        "新版體積 (mm³)",
        "體積變化 (mm³)",
        "質心位移 (mm)",
        "ΔX (mm)",
        "ΔY (mm)",
        "ΔZ (mm)",
        "工程變更摘要",
    ]
    _style_header_row(ws2, 1, ws2_headers)

    for idx, p in enumerate(parts_diff, start=1):
        r_idx = idx + 1
        ws2.row_dimensions[r_idx].height = 20
        cells = [
            _set_numeric_cell(ws2, r_idx, 1, idx, "0"),
            _set_safe_string_cell(ws2, r_idx, 2, p["name"]),
            _set_safe_string_cell(ws2, r_idx, 3, p.get("canonical_name", "")),
            _set_safe_string_cell(ws2, r_idx, 4, p["status"]),
            _set_numeric_cell(ws2, r_idx, 5, p["old_volume"], num_fmt),
            _set_numeric_cell(ws2, r_idx, 6, p["new_volume"], num_fmt),
            _set_numeric_cell(ws2, r_idx, 7, p["delta_volume"], signed_fmt),
            _set_numeric_cell(ws2, r_idx, 8, p["shift_mm"], num_fmt),
            _set_numeric_cell(ws2, r_idx, 9, p["dx"], signed_fmt),
            _set_numeric_cell(ws2, r_idx, 10, p["dy"], signed_fmt),
            _set_numeric_cell(ws2, r_idx, 11, p["dz"], signed_fmt),
            _set_safe_string_cell(ws2, r_idx, 12, p["summary"]),
        ]
        for ci, cell in enumerate(cells, start=1):
            cell.font = bold_font if ci == 4 else body_font
            cell.border = border
            cell.alignment = Alignment(
                horizontal="center" if ci in (1, 4) else ("right" if 5 <= ci <= 11 else "left"),
                vertical="center",
            )
            if ci == 4 and p["status"] in status_fills:
                cell.fill = status_fills[p["status"]]
            elif r_idx % 2 == 1:
                cell.fill = zebra_fill

    ws2.freeze_panes = "A2"
    _autofit_columns(ws2)

    # ------------------------------------------------------------------
    # Sheet 3: 3D幾何差異熱區明細
    # ------------------------------------------------------------------
    ws3 = wb.create_sheet(title="3D幾何差異熱區明細")
    ws3_headers = [
        "編號",
        "變更類型",
        "嚴重度",
        "差異標題",
        "工程描述",
        "中心 X (mm)",
        "中心 Y (mm)",
        "中心 Z (mm)",
        "範圍 dX (mm)",
        "範圍 dY (mm)",
        "範圍 dZ (mm)",
        "新增面數",
        "移除面數",
        "新增面積 (mm²)",
        "移除面積 (mm²)",
    ]
    _style_header_row(ws3, 1, ws3_headers)

    for idx, reg in enumerate(diff_regions, start=1):
        r_idx = idx + 1
        ws3.row_dimensions[r_idx].height = 20
        cells = [
            _set_safe_string_cell(ws3, r_idx, 1, reg["id"]),
            _set_safe_string_cell(ws3, r_idx, 2, reg["kind"]),
            _set_safe_string_cell(ws3, r_idx, 3, reg["severity"]),
            _set_safe_string_cell(ws3, r_idx, 4, reg["title"]),
            _set_safe_string_cell(ws3, r_idx, 5, reg["description"]),
            _set_numeric_cell(ws3, r_idx, 6, reg["center"][0], num_fmt),
            _set_numeric_cell(ws3, r_idx, 7, reg["center"][1], num_fmt),
            _set_numeric_cell(ws3, r_idx, 8, reg["center"][2], num_fmt),
            _set_numeric_cell(ws3, r_idx, 9, reg["size"][0], num_fmt),
            _set_numeric_cell(ws3, r_idx, 10, reg["size"][1], num_fmt),
            _set_numeric_cell(ws3, r_idx, 11, reg["size"][2], num_fmt),
            _set_numeric_cell(ws3, r_idx, 12, reg["added_face_count"], "0"),
            _set_numeric_cell(ws3, r_idx, 13, reg["removed_face_count"], "0"),
            _set_numeric_cell(ws3, r_idx, 14, reg["added_area_mm2"], num_fmt),
            _set_numeric_cell(ws3, r_idx, 15, reg["removed_area_mm2"], num_fmt),
        ]
        for ci, cell in enumerate(cells, start=1):
            cell.font = bold_font if ci in (1, 2, 3) else body_font
            cell.border = border
            cell.alignment = Alignment(
                horizontal="center" if ci in (1, 2, 3) else ("right" if ci >= 6 else "left"),
                vertical="center",
            )
            if ci == 2 and reg["kind"] in status_fills:
                cell.fill = status_fills[reg["kind"]]
            elif ci == 3 and reg["severity"] in status_fills:
                cell.fill = status_fills[reg["severity"]]
            elif r_idx % 2 == 1:
                cell.fill = zebra_fill

    ws3.freeze_panes = "A2"
    _autofit_columns(ws3)

    # Note row if no regions exist (e.g., identical models)
    if not diff_regions:
        c = _set_safe_string_cell(ws3, 2, 1, "無幾何差異熱區（兩版本 B-Rep 曲面完全一致）")
        c.font = section_font
        c.fill = section_fill

    wb.save(xlsx_path)
    return xlsx_path


def _sanitize_csv_text(val: Any) -> str:
    text = "" if val is None else str(val)
    if text and text[0] in ("=", "@", "\t", "\r"):
        return "'" + text
    return text


def _write_ecn_csv(
    csv_path: str,
    parts_diff: Sequence[Dict[str, Any]],
    diff_regions: Sequence[Dict[str, Any]],
    comparison_basis: Dict[str, Any],
    decimal_places: int = DEFAULT_DECIMAL_PLACES,
) -> str:
    dp = normalize_decimal_places(decimal_places)
    fieldnames = [
        "記錄類型",
        "編號",
        "狀態",
        "嚴重度",
        "名稱或標題",
        "工程說明",
        "體積或面積變化",
        "中心X",
        "中心Y",
        "中心Z",
        "範圍或位移",
    ]
    th_map = comparison_basis.get("thresholds_mm") or {}
    align_vec = comparison_basis.get("alignment_translation_mm") or [0.0, 0.0, 0.0]
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerow(
            {
                "記錄類型": "BASIS",
                "編號": "B00",
                "狀態": str(comparison_basis.get("precision_mode", "precision")).upper(),
                "嚴重度": str(comparison_basis.get("coordinate_frame", "WORLD_ORIGIN")),
                "名稱或標題": _sanitize_csv_text(
                    f"{comparison_basis.get('precision_label', '')} | 小數 {dp} 位 | {comparison_basis.get('coordinate_frame_label', '')}"
                ),
                "工程說明": _sanitize_csv_text(comparison_basis.get("criteria_summary_zh", "")),
                "體積或面積變化": (
                    f"centroid={_fmt_num(float(th_map.get('face_centroid_mm', 0.005)), dp)}mm; "
                    f"radius={_fmt_num(float(th_map.get('cylinder_radius_mm', 0.005)), dp)}mm; "
                    f"plane={_fmt_num(float(th_map.get('plane_offset_mm', 0.005)), dp)}mm; "
                    f"disp={_fmt_num(float(th_map.get('part_displacement_mm', 0.005)), dp)}mm"
                ),
                "中心X": _fmt_num(float(align_vec[0]), dp),
                "中心Y": _fmt_num(float(align_vec[1]), dp),
                "中心Z": _fmt_num(float(align_vec[2]), dp),
                "範圍或位移": (
                    f"align=({_fmt_num(float(align_vec[0]), dp, True)}, "
                    f"{_fmt_num(float(align_vec[1]), dp, True)}, "
                    f"{_fmt_num(float(align_vec[2]), dp, True)}) mm"
                ),
            }
        )
        for idx, p in enumerate(parts_diff, start=1):
            c = p["new_centroid"] or p["old_centroid"] or [0.0, 0.0, 0.0]
            writer.writerow(
                {
                    "記錄類型": "PART",
                    "編號": f"P{idx:03d}",
                    "狀態": p["status"],
                    "嚴重度": "-" if p["status"] == "UNCHANGED" else "MEDIUM",
                    "名稱或標題": _sanitize_csv_text(p["name"]),
                    "工程說明": _sanitize_csv_text(p["summary"]),
                    "體積或面積變化": f"{_fmt_num(float(p['delta_volume']), dp, True)} mm³",
                    "中心X": _fmt_num(float(c[0]), dp),
                    "中心Y": _fmt_num(float(c[1]), dp),
                    "中心Z": _fmt_num(float(c[2]), dp),
                    "範圍或位移": f"shift={_fmt_num(float(p['shift_mm']), dp)} mm",
                }
            )
        for reg in diff_regions:
            writer.writerow(
                {
                    "記錄類型": "REGION",
                    "編號": reg["id"],
                    "狀態": reg["kind"],
                    "嚴重度": reg["severity"],
                    "名稱或標題": _sanitize_csv_text(reg["title"]),
                    "工程說明": _sanitize_csv_text(reg["description"]),
                    "體積或面積變化": f"+{_fmt_num(float(reg['added_area_mm2']), dp)}/-{_fmt_num(float(reg['removed_area_mm2']), dp)} mm²",
                    "中心X": _fmt_num(float(reg["center"][0]), dp),
                    "中心Y": _fmt_num(float(reg["center"][1]), dp),
                    "中心Z": _fmt_num(float(reg["center"][2]), dp),
                    "範圍或位移": f"{_fmt_num(float(reg['size'][0]), dp)}x{_fmt_num(float(reg['size'][1]), dp)}x{_fmt_num(float(reg['size'][2]), dp)} mm",
                }
            )
    return csv_path


def _write_ecn_json(
    json_path: str,
    old_filename: str,
    new_filename: str,
    timestamp_iso: str,
    stats: Dict[str, Any],
    parts_diff: Sequence[Dict[str, Any]],
    diff_regions: Sequence[Dict[str, Any]],
    tree_old: Dict[str, Any],
    tree_new: Dict[str, Any],
    mesh_files: Dict[str, Optional[str]],
    comparison_basis: Dict[str, Any],
) -> str:
    payload = {
        "engine_version": ENGINE_VERSION,
        "generated_at": timestamp_iso,
        "old_file": old_filename,
        "new_file": new_filename,
        "comparison_basis": comparison_basis,
        "stats": stats,
        "parts_diff": list(parts_diff),
        "diff_regions": list(diff_regions),
        "meshes": {k: (os.path.basename(v) if v else None) for k, v in mesh_files.items()},
        "tree_old": tree_old,
        "tree_new": tree_new,
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return json_path


def reformat_ecn_reports(
    output_dir: str,
    decimal_places: int = DEFAULT_DECIMAL_PLACES,
) -> Dict[str, str]:
    """Re-export XLSX/CSV/JSON from cached high-precision diff_report.json using new decimal_places."""
    dp = normalize_decimal_places(decimal_places)
    json_path = os.path.join(output_dir, "diff_report.json")
    if not os.path.isfile(json_path):
        raise FileNotFoundError(f"diff_report.json not found in {output_dir}")
    with open(json_path, "r", encoding="utf-8") as f:
        payload = json.load(f)

    old_basis = payload.get("comparison_basis") or (payload.get("stats") or {}).get("comparison_basis") or {}
    thresholds = get_precision_thresholds(old_basis.get("precision_mode"))
    align_centroids = bool(old_basis.get("align_centroids", False))
    raw_vec = old_basis.get("alignment_translation_mm") or [0.0, 0.0, 0.0]
    align_vec = (float(raw_vec[0]), float(raw_vec[1]), float(raw_vec[2]))
    new_basis = _build_comparison_basis(thresholds, dp, align_centroids, align_vec)

    stats = payload.get("stats") or {}
    stats["comparison_basis"] = new_basis

    parts_diff = list(payload.get("parts_diff") or [])
    for part in parts_diff:
        part["summary"] = _format_part_summary(part, dp)

    diff_regions = list(payload.get("diff_regions") or [])
    for reg in diff_regions:
        raw_metrics = reg.get("raw_metrics")
        ftype = reg.get("feature_type")
        if isinstance(raw_metrics, dict) and isinstance(ftype, str):
            title, desc = _format_region_text(ftype, raw_metrics, dp)
            reg["title"] = title
            reg["description"] = desc

    timestamp_iso = str(payload.get("generated_at") or _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    old_name = str(payload.get("old_file") or "old.step")
    new_name = str(payload.get("new_file") or "new.step")
    meshes = payload.get("meshes") or {}

    xlsx_path = _write_ecn_xlsx(
        os.path.join(output_dir, "diff_report.xlsx"),
        old_filename=old_name,
        new_filename=new_name,
        timestamp_iso=timestamp_iso,
        stats=stats,
        parts_diff=parts_diff,
        diff_regions=diff_regions,
        comparison_basis=new_basis,
        decimal_places=dp,
    )
    csv_path = _write_ecn_csv(
        os.path.join(output_dir, "diff_report.csv"),
        parts_diff=parts_diff,
        diff_regions=diff_regions,
        comparison_basis=new_basis,
        decimal_places=dp,
    )
    _write_ecn_json(
        json_path,
        old_filename=old_name,
        new_filename=new_name,
        timestamp_iso=timestamp_iso,
        stats=stats,
        parts_diff=parts_diff,
        diff_regions=diff_regions,
        tree_old=payload.get("tree_old") or {},
        tree_new=payload.get("tree_new") or {},
        mesh_files={k: (os.path.join(output_dir, v) if v else None) for k, v in meshes.items()},
        comparison_basis=new_basis,
    )
    return {"xlsx": xlsx_path, "csv": csv_path, "json": json_path}


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------


def compare_step_files_v2(
    old_step_path: str,
    new_step_path: str,
    output_dir: str,
    progress_callback: Optional[Callable[[str], None]] = None,
    precision_mode: str = DEFAULT_PRECISION_MODE,
    decimal_places: int = DEFAULT_DECIMAL_PLACES,
    align_centroids: bool = False,
) -> Dict[str, Any]:
    """Compare two STEP models (single parts or assemblies) using B-Rep face & part diff.

    Returns a dictionary 100% backwards-compatible with `server.py` `/api/compare`
    plus full V2 assembly part diff, 3D diff region hotspots, explicit `comparison_basis`,
    configurable `precision_mode` ("precision" 0.005mm / "standard" 0.050mm),
    3-4 decimal places formatting, optional centroid alignment, and ECN reports.
    """
    os.makedirs(output_dir, exist_ok=True)
    thresholds = get_precision_thresholds(precision_mode)
    dp = normalize_decimal_places(decimal_places)
    use_centroid_align = bool(align_centroids)

    def _log(msg: str) -> None:
        if progress_callback:
            progress_callback(msg)

    old_name = os.path.basename(old_step_path)
    new_name = os.path.basename(new_step_path)
    _log(f"[V2] 讀取並解析 STEP 模型：{old_name} vs {new_name}（{thresholds.label}｜小數 {dp} 位）")

    shape_old = load_step(old_step_path)
    shape_new_raw = load_step(new_step_path)
    if shape_old is None or shape_old.IsNull() or shape_new_raw is None or shape_new_raw.IsNull():
        raise ValueError("無法讀取 STEP 檔案中的有效 3D 幾何形狀")

    # Compute exact analytical volume, area, bbox, centroid BEFORE tessellation
    _log("[V2] 計算精準 B-Rep 體積、表面積、質心與包絡框...")
    old_stats_full = _compute_shape_props(shape_old)
    new_stats_raw = _compute_shape_props(shape_new_raw)

    alignment_vec: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    if use_centroid_align:
        oc = old_stats_full["centroid"]
        nc = new_stats_raw["centroid"]
        alignment_vec = (
            float(oc[0]) - float(nc[0]),
            float(oc[1]) - float(nc[1]),
            float(oc[2]) - float(nc[2]),
        )
        _log(
            f"[V2] 套用質心對齊平移：Δ=({_fmt_num(alignment_vec[0], dp, True)}, "
            f"{_fmt_num(alignment_vec[1], dp, True)}, {_fmt_num(alignment_vec[2], dp, True)}) mm"
        )
        shape_new = _translate_shape_exact(shape_new_raw, *alignment_vec)
        new_stats_full = _compute_shape_props(shape_new)
    else:
        shape_new = shape_new_raw
        new_stats_full = new_stats_raw

    comparison_basis = _build_comparison_basis(
        thresholds=thresholds,
        decimal_places=dp,
        align_centroids=use_centroid_align,
        alignment_translation_mm=alignment_vec,
    )

    combined_bbox = _merge_bboxes(
        (
            tuple(old_stats_full["bbox_bounds"]),
            tuple(new_stats_full["bbox_bounds"]),
        )
    )
    model_center = [
        round(0.5 * (combined_bbox[0] + combined_bbox[3]), 5),
        round(0.5 * (combined_bbox[1] + combined_bbox[4]), 5),
        round(0.5 * (combined_bbox[2] + combined_bbox[5]), 5),
    ]
    model_diag = math.sqrt(
        (combined_bbox[3] - combined_bbox[0]) ** 2
        + (combined_bbox[4] - combined_bbox[1]) ** 2
        + (combined_bbox[5] - combined_bbox[2]) ** 2
    )
    model_radius = round(max(0.5 * model_diag, 1.0), 5)

    # Tessellate both full shapes once so every face compound reuses cached triangulation
    _log("[V2] 產生高效能雙版完整三角網格...")
    _tessellate_shape(shape_old, thresholds.stl_deflection)
    _tessellate_shape(shape_new, thresholds.stl_deflection)

    old_full_path = _write_binary_stl(
        shape_old,
        os.path.join(output_dir, "old_full.stl"),
        deflection=thresholds.stl_deflection,
    )
    new_full_path = _write_binary_stl(
        shape_new,
        os.path.join(output_dir, "new_full.stl"),
        deflection=thresholds.stl_deflection,
    )

    # Step 2: B-Rep Face-Level Geometric Diff
    _log("[V2] 執行 B-Rep 曲面特徵提取與 O(N) 空間雜湊比對...")
    old_faces = _extract_face_descriptors(shape_old)
    new_faces = _extract_face_descriptors(shape_new)
    matched_pairs, unmatched_old_idx, unmatched_new_idx = _match_faces_spatial_hash(
        old_faces,
        new_faces,
        thresholds=thresholds,
    )

    unchanged_face_objs = [new_faces[ni].face for _, ni in matched_pairs]
    added_face_objs = [new_faces[ni].face for ni in unmatched_new_idx]
    removed_face_objs = [old_faces[oi].face for oi in unmatched_old_idx]

    _log("[V2] 輸出無重疊差分 STL（unchanged / added_faces / removed_faces）...")
    unchanged_path = _write_binary_stl(
        _build_face_compound(unchanged_face_objs),
        os.path.join(output_dir, "unchanged.stl"),
        deflection=thresholds.stl_deflection,
    )
    added_faces_path = _write_binary_stl(
        _build_face_compound(added_face_objs),
        os.path.join(output_dir, "added_faces.stl"),
        deflection=thresholds.stl_deflection,
    )
    removed_faces_path = _write_binary_stl(
        _build_face_compound(removed_face_objs),
        os.path.join(output_dir, "removed_faces.stl"),
        deflection=thresholds.stl_deflection,
    )

    total_old_area = sum(f.area for f in old_faces)
    total_new_area = sum(f.area for f in new_faces)
    unchanged_area = sum(new_faces[ni].area for _, ni in matched_pairs)
    added_area = sum(new_faces[ni].area for ni in unmatched_new_idx)
    removed_area = sum(old_faces[oi].area for oi in unmatched_old_idx)
    denom_area = 0.5 * (total_old_area + total_new_area)
    if len(unmatched_old_idx) == 0 and len(unmatched_new_idx) == 0:
        unchanged_area_pct = 100.0
    elif denom_area > 1e-6:
        unchanged_area_pct = round(max(0.0, min(100.0, 100.0 * unchanged_area / denom_area)), 4)
    else:
        unchanged_area_pct = 0.0

    face_stats = {
        "total_old_faces": len(old_faces),
        "total_new_faces": len(new_faces),
        "unchanged_face_count": len(matched_pairs),
        "added_face_count": len(unmatched_new_idx),
        "removed_face_count": len(unmatched_old_idx),
        "unchanged_area_pct": unchanged_area_pct,
        "unchanged_area_mm2": round(unchanged_area, 5),
        "added_area_mm2": round(added_area, 5),
        "removed_area_mm2": round(removed_area, 5),
        "has_added_faces": added_faces_path is not None,
        "has_removed_faces": removed_faces_path is not None,
    }

    # Step 1: Assembly Part-Level Diff & Trees
    _log("[V2] 解析組件樹與零件級變更比對...")
    old_parts, tree_old = _extract_parts_and_tree(old_step_path, shape_old)
    new_parts, tree_new = _extract_parts_and_tree(
        new_step_path,
        shape_new_raw,
        translation=alignment_vec,
    )
    unmatched_old_descs = [old_faces[i] for i in unmatched_old_idx]
    unmatched_new_descs = [new_faces[i] for i in unmatched_new_idx]
    parts_diff = _compare_parts(
        old_parts,
        new_parts,
        model_diag=model_diag,
        unmatched_old_faces=unmatched_old_descs,
        unmatched_new_faces=unmatched_new_descs,
        thresholds=thresholds,
        decimal_places=dp,
    )

    # Step 3: 3D Diff Region Clustering & Engineering Descriptions
    _log("[V2] 聚類 3D 幾何差異熱區與生成中文工程描述...")
    diff_regions = _build_diff_regions(
        old_faces,
        new_faces,
        unmatched_old_idx,
        unmatched_new_idx,
        model_diag=model_diag,
        total_model_area=max(total_old_area, total_new_area, 1.0),
        thresholds=thresholds,
        decimal_places=dp,
    )

    old_stats_compat = {
        "volume": old_stats_full["volume"],
        "area": old_stats_full["area"],
        "bbox": old_stats_full["bbox"],
    }
    new_stats_compat = {
        "volume": new_stats_full["volume"],
        "area": new_stats_full["area"],
        "bbox": new_stats_full["bbox"],
    }
    diff_stats_compat = {
        "volume": round(new_stats_compat["volume"] - old_stats_compat["volume"], 5),
        "area": round(new_stats_compat["area"] - old_stats_compat["area"], 5),
        "bbox": [
            round(new_stats_compat["bbox"][0] - old_stats_compat["bbox"][0], 5),
            round(new_stats_compat["bbox"][1] - old_stats_compat["bbox"][1], 5),
            round(new_stats_compat["bbox"][2] - old_stats_compat["bbox"][2], 5),
        ],
    }

    stats = {
        "old": old_stats_compat,
        "new": new_stats_compat,
        "diff": diff_stats_compat,
        "face_stats": face_stats,
        "model_center": model_center,
        "model_radius": model_radius,
        "comparison_basis": comparison_basis,
    }

    # Step 4: ECN Diff Reports (XLSX + CSV + JSON)
    _log("[V2] 匯出 ECN 工程變更報告 (XLSX / CSV / JSON)...")
    timestamp_iso = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    xlsx_path = _write_ecn_xlsx(
        os.path.join(output_dir, "diff_report.xlsx"),
        old_filename=old_name,
        new_filename=new_name,
        timestamp_iso=timestamp_iso,
        stats=stats,
        parts_diff=parts_diff,
        diff_regions=diff_regions,
        comparison_basis=comparison_basis,
        decimal_places=dp,
    )
    csv_path = _write_ecn_csv(
        os.path.join(output_dir, "diff_report.csv"),
        parts_diff=parts_diff,
        diff_regions=diff_regions,
        comparison_basis=comparison_basis,
        decimal_places=dp,
    )
    mesh_map = {
        "unchanged": unchanged_path,
        "added_faces": added_faces_path,
        "removed_faces": removed_faces_path,
        "old_full": old_full_path,
        "new_full": new_full_path,
    }
    json_path = _write_ecn_json(
        os.path.join(output_dir, "diff_report.json"),
        old_filename=old_name,
        new_filename=new_name,
        timestamp_iso=timestamp_iso,
        stats=stats,
        parts_diff=parts_diff,
        diff_regions=diff_regions,
        tree_old=tree_old,
        tree_new=tree_new,
        mesh_files=mesh_map,
        comparison_basis=comparison_basis,
    )

    _log(
        f"[V2] 比對完成（{thresholds.label}）：曲面相似度 {unchanged_area_pct:.2f}%，"
        f"差異熱區 {len(diff_regions)} 處，零件變更 {len([p for p in parts_diff if p['status'] != 'UNCHANGED'])} 項"
    )

    return {
        "added": added_faces_path or new_full_path,
        "removed": removed_faces_path or old_full_path,
        "unchanged": unchanged_path,
        "old_full": old_full_path,
        "new_full": new_full_path,
        "stats": stats,
        "comparison_basis": comparison_basis,
        "tree_old": tree_old,
        "tree_new": tree_new,
        "parts_diff": parts_diff,
        "diff_regions": diff_regions,
        "reports": {
            "xlsx": xlsx_path,
            "csv": csv_path,
            "json": json_path,
        },
        "engine_version": ENGINE_VERSION,
    }


__all__ = [
    "compare_step_files_v2",
    "reformat_ecn_reports",
    "normalize_part_name",
    "normalize_precision_mode",
    "normalize_decimal_places",
    "get_precision_thresholds",
    "PRECISION_PROFILES",
    "DEFAULT_PRECISION_MODE",
    "DEFAULT_DECIMAL_PLACES",
    "ENGINE_VERSION",
]
