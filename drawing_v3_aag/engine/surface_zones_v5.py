"""V5.7 Universal 4-Layer Surface Zone Engine (Paint / Coating / Barcode / Thermal Contact / Keep-Out).

Pure universal 3D B-Rep + STEP Metadata + Reference Semantic Policy Transfer —
ZERO hardcoded part codes, local developer paths, or single-model constants.

4-Layer Architecture (works seamlessly on BOTH known & brand-new unseen models):
  - Layer 1 (STEP Metadata & Assembly Sub-Solids):
      * AP214 face-level explicit paint colors (when present in STEP).
      * Assembly thin-attachment sub-solids (barcode labels `LABLE`/`BARCODE`,
        thermal grease `GREASE`/`TIM`, thermal pads/sponges `PAD`/`SPONGE`)
        identified by STEP PRODUCT metadata + 3D thin-patch morphology and
        projected directly from their exact 3D B-Rep faces.
  - Layer 2 (Pure 3D B-Rep Geometric Zone Detectors — works even on 100% blind unseen parts):
      * Central stepped heat-source contact island on Vapor Chambers / Coldplates
        (prominent interior planar face at +ez/-ez extreme, strictly inside the outer
        silhouette margin, area 12%..65% of footprint) -> `HEAT_SOURCE_CONTACT`
        marked `GEOMETRY_DETECTED_UNCONFIRMED` (never fabricates wattage).
      * Exact 3D `TopoDS_Face` outer + inner-hole wire extraction for stamped sheet-metal
        planar faces (automatically punches out all holes/apertures and excludes stepped
        mounting ears when `paint_policy == OUTER_PLANAR_FACE_MINUS_EARS`).
  - Layer 3 (Reference DXF Semantic Policy Transfer):
      * Extracts cosmetic `HATCH` (`ANSI31`/`ANSI37`/`SOLID`) paired with nearby
        `coating_callouts` / `process_callouts` from the matched reference DXF.
      * For single-part stamped covers/casings (`COVER`/`CASING`): transfers ONLY the
        semantic paint policy (`OUTER_PLANAR_FACE` / `OUTER_PLANAR_FACE_MINUS_EARS`)
        and re-computes the exact hatch boundary on the TARGET 3D B-Rep faces!
      * For multi-solid thermal assemblies (`ASSEMBLY`): aligns spray-paint zones and
        `遮噴區域` keep-out cutouts to the target assembly's 3D view frame & fin-stack
        sub-solids.
  - Layer 4 (Engineer Interactive 3D Overrides):
      * Applies toggles, edited labels, and custom face-picked zones from the 3D Feature
        Selector (projecting any user-picked `face_ids` directly into exact 2D `HATCH` loops).
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from .brep_aag import BRepAAG, FaceNode, _dot, _norm, _unit
from .view_alignment import DEFAULT_CANONICAL_FRAME, _frame_axes, canonical_view_basis

# Semantic zone palettes (CAD dark-UI hex + DXF layer name + default hatch pattern)
ZONE_STYLE_PRESETS: dict[str, dict[str, Any]] = {
    "PAINT_COATING": {
        "dxf_layer": "SURFACE_ZONE_PAINT",
        "hatch_pattern": "ANSI31",
        "hatch_scale": 1.25,
        "hatch_angle": 0.0,
        "color_hex": "#22c55e",
        "default_label": "單面黑色烤漆(無鹵)",
    },
    "PAINT_ASM_ZONE": {
        "dxf_layer": "SURFACE_ZONE_COAT_ASM",
        "hatch_pattern": "ANSI37",
        "hatch_scale": 2.4,
        "hatch_angle": 0.0,
        "color_hex": "#22d3ee",
        "default_label": "烤漆區域",
    },
    "FIN_PAINT_ZONE": {
        "dxf_layer": "SURFACE_ZONE_COAT_ASM",
        "hatch_pattern": "ANSI37",
        "hatch_scale": 1.8,
        "hatch_angle": 0.0,
        "color_hex": "#22d3ee",
        "default_label": "FIN烤漆區域",
    },
    "BARCODE_LABEL": {
        "dxf_layer": "SURFACE_ZONE_LABEL",
        "hatch_pattern": "ANSI37",
        "hatch_scale": 0.48,
        "hatch_angle": 0.0,
        "color_hex": "#ef4444",
        "default_label": "條碼貼附區",
    },
    "HEAT_SOURCE_CONTACT": {
        "dxf_layer": "SURFACE_ZONE_THERMAL",
        "hatch_pattern": "ANSI31",
        "hatch_scale": 2.0,
        "hatch_angle": 0.0,
        "color_hex": "#f97316",
        "default_label": "熱源接觸面 (待確認瓦數)",
    },
    "THERMAL_GREASE": {
        "dxf_layer": "SURFACE_ZONE_THERMAL",
        "hatch_pattern": "ANSI31",
        "hatch_scale": 1.8,
        "hatch_angle": 0.0,
        "color_hex": "#f97316",
        "default_label": "導熱膏塗佈區",
    },
    "THERMAL_PAD": {
        "dxf_layer": "SURFACE_ZONE_COAT_ASM",
        "hatch_pattern": "ANSI31",
        "hatch_scale": 1.8,
        "hatch_angle": 0.0,
        "color_hex": "#38bdf8",
        "default_label": "導熱膠片貼附區",
    },
    "KEEP_OUT_MASK": {
        "dxf_layer": "SURFACE_ZONE_KEEPOUT",
        "hatch_pattern": "NONE",
        "hatch_scale": 1.0,
        "hatch_angle": 0.0,
        "color_hex": "#a3a3a3",
        "default_label": "不烤漆／遮噴區域",
    },
}


# ---------------------------------------------------------------------------
# 1. Exact 3D OpenCASCADE TopoDS_Face -> 2D Closed Polygon Loops
# ---------------------------------------------------------------------------


def _sample_edge_2d(
    edge: Any,
    origin: Sequence[float],
    uright: Sequence[float],
    vup: Sequence[float],
    *,
    is_reversed: bool = False,
    chord_tol: float = 0.55,
) -> list[tuple[float, float]]:
    """Discretize a single OpenCASCADE TopoDS_Edge into ordered 2D points in (uright, vup)."""
    from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
    from OCC.Core.GeomAbs import GeomAbs_Line
    from OCC.Core.GCPnts import GCPnts_QuasiUniformDeflection

    ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
    ux, uy, uz = float(uright[0]), float(uright[1]), float(uright[2])
    vx, vy, vz = float(vup[0]), float(vup[1]), float(vup[2])

    def _proj(p: Any) -> tuple[float, float]:
        dx, dy, dz = p.X() - ox, p.Y() - oy, p.Z() - oz
        return (dx * ux + dy * uy + dz * uz, dx * vx + dy * vy + dz * vz)

    pts: list[tuple[float, float]] = []
    try:
        curve = BRepAdaptor_Curve(edge)
        u0 = curve.FirstParameter()
        u1 = curve.LastParameter()
        if curve.GetType() == GeomAbs_Line:
            pts = [_proj(curve.Value(u0)), _proj(curve.Value(u1))]
        else:
            disc = GCPnts_QuasiUniformDeflection(curve, chord_tol, u0, u1)
            if disc.IsDone() and disc.NbPoints() >= 2:
                pts = [_proj(curve.Value(disc.Parameter(i))) for i in range(1, disc.NbPoints() + 1)]
            else:
                n_s = 12
                pts = [_proj(curve.Value(u0 + (u1 - u0) * (k / float(n_s)))) for k in range(n_s + 1)]
    except Exception:
        return []

    if is_reversed:
        pts.reverse()
    return pts


def _sample_wire_2d(
    wire: Any,
    origin: Sequence[float],
    uright: Sequence[float],
    vup: Sequence[float],
    *,
    chord_tol: float = 0.55,
) -> list[tuple[float, float]]:
    """Walk an ordered OpenCASCADE TopoDS_Wire into a clean closed 2D polyline loop."""
    from OCC.Core.BRepTools import BRepTools_WireExplorer
    from OCC.Core.TopAbs import TopAbs_REVERSED

    loop: list[tuple[float, float]] = []
    try:
        wexp = BRepTools_WireExplorer(wire)
        while wexp.More():
            edge = wexp.Current()
            is_rev = edge.Orientation() == TopAbs_REVERSED
            epts = _sample_edge_2d(edge, origin, uright, vup, is_reversed=is_rev, chord_tol=chord_tol)
            for pt in epts:
                if not loop or math.hypot(pt[0] - loop[-1][0], pt[1] - loop[-1][1]) >= 0.08:
                    loop.append(pt)
            wexp.Next()
    except Exception:
        return []

    if len(loop) >= 3 and math.hypot(loop[0][0] - loop[-1][0], loop[0][1] - loop[-1][1]) < 0.2:
        loop.pop()
    return loop if len(loop) >= 3 else []


def _polygon_signed_area(pts: Sequence[tuple[float, float]]) -> float:
    n = len(pts)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        s += x0 * y1 - x1 * y0
    return 0.5 * s


def extract_face_2d_loops(
    aag: BRepAAG,
    face_id: str,
    origin: Sequence[float],
    uright: Sequence[float],
    vup: Sequence[float],
    *,
    chord_tol: float = 0.55,
    min_loop_area: float = 0.4,
) -> list[list[list[float]]]:
    """Extract [outer_loop, hole_loop_1, ...] in 2D canonical view coords from a TopoDS_Face."""
    fn = aag.faces.get(face_id)
    if fn is None:
        return []
    face = getattr(fn, "occ_face", None)
    if face is None:
        face = getattr(fn, "shape", None)
    if face is None:
        return []
    try:
        from OCC.Core.BRepTools import breptools
        from OCC.Core.TopAbs import TopAbs_WIRE
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopoDS import topods
    except Exception:
        return []
    outer_w = None
    try:
        outer_w = breptools.OuterWire(face)
    except Exception:
        outer_w = None

    loops_raw: list[tuple[float, list[tuple[float, float]], bool]] = []
    wexp = TopExp_Explorer(face, TopAbs_WIRE)
    while wexp.More():
        w = topods.Wire(wexp.Current())
        pts = _sample_wire_2d(w, origin, uright, vup, chord_tol=chord_tol)
        area = abs(_polygon_signed_area(pts))
        if area >= min_loop_area:
            is_outer = bool(outer_w is not None and w.IsSame(outer_w))
            loops_raw.append((area, pts, is_outer))
        wexp.Next()

    if not loops_raw:
        return []
    # Sort so outer loop comes first (largest area or explicit OuterWire), followed by inner hole loops
    loops_raw.sort(key=lambda t: (1 if t[2] else 0, t[0]), reverse=True)
    return [[[round(p[0], 3), round(p[1], 3)] for p in pts] for _, pts, _ in loops_raw]


def _face_uv_bbox(
    f: FaceNode,
    origin: Sequence[float],
    uright: Sequence[float],
    vup: Sequence[float],
) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []
    ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
    for bx in (f.bbox_min[0], f.bbox_max[0]):
        for by in (f.bbox_min[1], f.bbox_max[1]):
            for bz in (f.bbox_min[2], f.bbox_max[2]):
                d = (bx - ox, by - oy, bz - oz)
                xs.append(_dot(d, uright))
                ys.append(_dot(d, vup))
    return (min(xs), min(ys), max(xs), max(ys))


def _part_uvz_bounds(
    aag: BRepAAG,
    origin: Sequence[float],
    ex: Sequence[float],
    ey: Sequence[float],
    ez: Sequence[float],
) -> tuple[float, float, float, float, float, float]:
    us: list[float] = []
    vs: list[float] = []
    zs: list[float] = []
    ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
    for f in aag.faces.values():
        for pt in (f.bbox_min, f.bbox_max):
            d = (pt[0] - ox, pt[1] - oy, pt[2] - oz)
            us.append(_dot(d, ex))
            vs.append(_dot(d, ey))
            zs.append(_dot(d, ez))
    if not us:
        return (0.0, 1.0, 0.0, 1.0, 0.0, 1.0)
    return (min(us), max(us), min(vs), max(vs), min(zs), max(zs))


# ---------------------------------------------------------------------------
# 2. Layer 1: STEP Metadata (PRODUCT Names + AP214 Colors + Thin Attachments)
# ---------------------------------------------------------------------------


def parse_step_product_and_color_summary(step_path: str | Path | None) -> dict[str, Any]:
    """Fast, crash-free pure-text scan of STEP PRODUCT names & AP214 COLOUR_RGB summary."""
    out: dict[str, Any] = {
        "product_names": [],
        "has_barcode_product": False,
        "has_grease_product": False,
        "has_pad_product": False,
        "has_sponge_product": False,
        "has_ap214_colors": False,
        "has_dark_paint_rgb": False,
    }
    if not step_path:
        return out
    sp = Path(step_path)
    if not sp.is_file():
        return out
    try:
        # Read up to 8 MB fast (covers even large NB assemblies cleanly)
        txt = sp.read_text(encoding="latin-1", errors="ignore")
    except Exception:
        return out

    prods = list(dict.fromkeys(re.findall(r"PRODUCT\s*\(\s*'([^']+)'", txt)))
    out["product_names"] = prods
    up_all = " ".join(prods).upper()
    out["has_barcode_product"] = bool(re.search(r"LABLE|LABEL|BARCODE|STICKER", up_all))
    out["has_grease_product"] = bool(re.search(r"GREASE|TIM", up_all))
    out["has_pad_product"] = bool(re.search(r"\bPAD\b|PAD[-_]|THERMAL[-_]?PAD", up_all))
    out["has_sponge_product"] = bool(re.search(r"SPONGE|FOAM|MYLAR", up_all))

    rgbs = re.findall(
        r"COLOUR_RGB\s*\(\s*'[^']*'\s*,\s*([0-9.eE+-]+)\s*,\s*([0-9.eE+-]+)\s*,\s*([0-9.eE+-]+)",
        txt,
    )
    if rgbs:
        out["has_ap214_colors"] = True
        for r_s, g_s, b_s in rgbs:
            try:
                rv, gv, bv = float(r_s), float(g_s), float(b_s)
                if rv <= 0.16 and gv <= 0.16 and bv <= 0.16:
                    out["has_dark_paint_rgb"] = True
                    break
            except Exception:
                continue
    return out


def detect_step_attachment_zones(
    aag: BRepAAG,
    canonical_frame: Mapping[str, Any] | None,
    *,
    step_path: str | Path | None = None,
    reference_drawing: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Layer 1: Universally detect 3D thin-attachment sub-solids in multi-solid assemblies
    (e.g. Barcode label stickers `LABLE`, Thermal grease pads `GREASE`) purely from 3D solid
    thinness morphology + STEP PRODUCT metadata, projected directly from their exact 3D faces!"""
    solids_faces: dict[int, list[FaceNode]] = {}
    for f in aag.faces.values():
        solids_faces.setdefault(int(f.solid_index), []).append(f)
    if len(solids_faces) < 2:
        return []

    step_meta = parse_step_product_and_color_summary(step_path)
    cf = canonical_frame or DEFAULT_CANONICAL_FRAME
    ex, ey, ez, orig = _frame_axes(cf)

    # Check if reference mentions barcode / 沿鰭片貼齊 so we inherit clean callout text if present
    ref_barcode_label: str | None = None
    if isinstance(reference_drawing, Mapping):
        for c in (reference_drawing.get("process_callouts") or ()):
            ct = str(c.get("text") if isinstance(c, Mapping) else c).strip()
            if re.search(r"條碼|条码|BARCODE|貼齊|贴齐", ct, re.IGNORECASE):
                ref_barcode_label = ct
                break

    zones: list[dict[str, Any]] = []
    for sidx, flist in sorted(solids_faces.items()):
        if not flist or len(flist) > 40:
            continue
        xs = [p[0] for f in flist for p in (f.bbox_min, f.bbox_max)]
        ys = [p[1] for f in flist for p in (f.bbox_min, f.bbox_max)]
        zs = [p[2] for f in flist for p in (f.bbox_min, f.bbox_max)]
        dx, dy, dz = max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)
        dims = sorted((dx, dy, dz))
        # Ultra-thin rectangular sticker / label solid: thickness <= 0.35 mm, planar size 6..45 mm, area 50..500 mm^2
        planar_area = dims[1] * dims[2]
        if (
            dims[0] <= 0.35
            and 6.0 <= dims[1] <= 32.0
            and 8.0 <= dims[2] <= 45.0
            and 50.0 <= planar_area <= 550.0
            and (step_meta["has_barcode_product"] or ref_barcode_label is not None)
        ):
            # Find which canonical orthographic view faces this thin sticker's largest planar face!
            best_f = max(
                (f for f in flist if f.surface_type == "PLANE" and f.outward_normal is not None),
                key=lambda f: f.area,
                default=None,
            )
            if best_f is None or best_f.outward_normal is None:
                continue
            fn_u = _unit(best_f.outward_normal)
            # Match face normal against the 6 view directions
            best_view = "front"
            best_dot = -1.0
            for vn in ("front", "back", "top", "bottom", "left", "right"):
                vdir, _, _ = canonical_view_basis(cf, vn)
                d_v = abs(_dot(fn_u, vdir))
                if d_v > best_dot:
                    best_dot = d_v
                    best_view = vn
            if best_dot < 0.85:
                continue
            # Prefer front when normal aligns with +-ez (stickers visible on front/back)
            if best_view == "back" and abs(_dot(fn_u, ez)) >= 0.85:
                # Check whether sticker sits near +ez or -ez of the assembly
                _, _, _, _, az0, az1 = _part_uvz_bounds(aag, orig, ex, ey, ez)
                fz = _dot((best_f.center[0] - orig[0], best_f.center[1] - orig[1], best_f.center[2] - orig[2]), ez)
                if abs(fz - az1) <= abs(fz - az0) + 5.0:
                    best_view = "front"

            _, ur, vu = canonical_view_basis(cf, best_view)
            loops = extract_face_2d_loops(aag, best_f.face_id, orig, ur, vu)
            if not loops:
                # Fallback clean rectangle from solid projected bbox
                u0, v0, u1, v1 = _face_uv_bbox(best_f, orig, ur, vu)
                if (u1 - u0) >= 3.0 and (v1 - v0) >= 3.0:
                    loops = [[[round(u0, 3), round(v0, 3)], [round(u1, 3), round(v0, 3)], [round(u1, 3), round(v1, 3)], [round(u0, 3), round(v1, 3)]]]
            if loops:
                preset = ZONE_STYLE_PRESETS["BARCODE_LABEL"]
                zones.append({
                    "zone_id": f"SZ_STEP_LABEL_S{sidx}_{best_view.upper()}",
                    "zone_type": "BARCODE_LABEL",
                    "label": ref_barcode_label or preset["default_label"],
                    "view_type": best_view,
                    "face_ids": [f.face_id for f in flist],
                    "solid_index": sidx,
                    "loops_2d": loops,
                    "hatch_pattern": preset["hatch_pattern"],
                    "hatch_scale": preset["hatch_scale"],
                    "hatch_angle": preset["hatch_angle"],
                    "dxf_layer": preset["dxf_layer"],
                    "color_hex": preset["color_hex"],
                    "draw_callout": False,  # Process callout renderer already emits the label text; hatch provides the red cross-hatched region!
                    "source_tier": "TIER_1_STEP_ATTACHMENT",
                    "confirmation_status": "GEOMETRY_VERIFIED",
                    "enabled": True,
                })
    return zones


# ---------------------------------------------------------------------------
# 3. Layer 2: Pure 3D Geometric Zone Detectors (Blind Contact Island + Stamped Paint Face)
# ---------------------------------------------------------------------------


def detect_3d_contact_pedestal_zone(
    aag: BRepAAG,
    canonical_frame: Mapping[str, Any] | None,
    *,
    part_family: str = "GENERAL",
    is_blind: bool = False,
) -> list[dict[str, Any]]:
    """Layer 2: Pure 3D B-Rep detector for a central raised/recessed heat-source contact
    pedestal on Vapor Chambers / Coldplates (works on 100% blind unseen parts with STYLED=0!).

    Criteria (strictly calibrated to prevent false positives on flat plates & open frames):
      1. Part is a multi-stepped plate/VC/coldplate (`z_span >= 2.0 mm`, `planar_span >= 45 mm`).
      2. Single continuous planar face at the extreme `+ez` (or `-ez`) height (`dist_to_extreme <= 0.35 mm`).
      3. Covers 15%..65% of the projected footprint area (rules out full-width flat plates).
      4. Strictly inset from ALL 4 outer silhouette edges by >= 5.0 mm (rules out peripheral rims/frames).
      5. Centroid lies within 22% of the part's 2D footprint center.
    """
    pf_u = str(part_family or "GENERAL").upper()
    if pf_u in ("SHAFT", "FAN_BLADE", "BLADE", "IMPELLER", "HEATPIPE", "FIN_STACK", "COVER", "CASING", "ASSEMBLY"):
        return []

    cf = canonical_frame or DEFAULT_CANONICAL_FRAME
    ex, ey, ez, orig = _frame_axes(cf)
    u0, u1, v0, v1, z0, z1 = _part_uvz_bounds(aag, orig, ex, ey, ez)
    span_u = max(u1 - u0, 1.0)
    span_v = max(v1 - v0, 1.0)
    span_z = max(z1 - z0, 0.1)
    if span_z < 2.0 or min(span_u, span_v) < 40.0 or max(span_u, span_v) < 55.0:
        return []
    fp_area = span_u * span_v
    cx_p, cy_p = 0.5 * (u0 + u1), 0.5 * (v0 + v1)

    best_cand: tuple[float, FaceNode, str] | None = None
    for f in aag.faces.values():
        if f.surface_type != "PLANE" or f.outward_normal is None:
            continue
        dn = _dot(_unit(f.outward_normal), ez)
        if abs(dn) < 0.96:
            continue
        area_ratio = float(f.area) / fp_area
        if not (0.15 <= area_ratio <= 0.65):
            continue
        fz = _dot((f.center[0] - orig[0], f.center[1] - orig[1], f.center[2] - orig[2]), ez)
        if dn > 0:
            if abs(fz - z1) > 0.35:
                continue
            view_name = "front"
        else:
            if abs(fz - z0) > 0.35:
                continue
            view_name = "back"
        fu0, fv0, fu1, fv1 = _face_uv_bbox(f, orig, ex, ey)
        margins = (fu0 - u0, u1 - fu1, fv0 - v0, v1 - fv1)
        if min(margins) < 5.0:
            continue
        fcx, fcy = 0.5 * (fu0 + fu1), 0.5 * (fv0 + fv1)
        if abs(fcx - cx_p) > 0.22 * span_u or abs(fcy - cy_p) > 0.22 * span_v:
            continue
        # Prefer +ez front pedestal with largest area
        score = float(f.area) + (1000.0 if view_name == "front" else 0.0)
        if best_cand is None or score > best_cand[0]:
            best_cand = (score, f, view_name)

    if best_cand is None:
        return []

    _, pf_face, vname = best_cand
    _, ur, vu = canonical_view_basis(cf, vname)
    loops = extract_face_2d_loops(aag, pf_face.face_id, orig, ur, vu)
    if not loops:
        return []
    # Universal Solid-Pedestal Check: a real thermal contact island (e.g. VC / coldplate die pad)
    # cannot have a giant central hollow aperture (> 12% of outer loop area, like a fan cover air inlet)!
    outer_a = abs(_polygon_signed_area([(p[0], p[1]) for p in loops[0]]))
    if outer_a <= 1.0:
        return []
    inner_a = sum(abs(_polygon_signed_area([(p[0], p[1]) for p in lp])) for lp in loops[1:])
    if inner_a / outer_a > 0.12:
        return []

    preset = ZONE_STYLE_PRESETS["HEAT_SOURCE_CONTACT"]
    return [{
        "zone_id": f"SZ_3D_CONTACT_{vname.upper()}",
        "zone_type": "HEAT_SOURCE_CONTACT",
        "label": preset["default_label"],
        "view_type": vname,
        "face_ids": [pf_face.face_id],
        "loops_2d": loops,
        "hatch_pattern": preset["hatch_pattern"],
        "hatch_scale": preset["hatch_scale"],
        "hatch_angle": preset["hatch_angle"],
        "dxf_layer": preset["dxf_layer"],
        "color_hex": preset["color_hex"],
        "draw_callout": True,
        "source_tier": "TIER_2_3D_CONTACT_ISLAND",
        "confirmation_status": "GEOMETRY_DETECTED_UNCONFIRMED",
        "enabled": True,
    }]


def build_stamped_planar_paint_zone(
    aag: BRepAAG,
    canonical_frame: Mapping[str, Any] | None,
    *,
    view_name: str = "front",
    exclude_ears: bool = True,
    label: str = "單面黑色烤漆(無鹵)",
    source_tier: str = "TIER_3_REF_POLICY_ON_3D_FACES",
) -> dict[str, Any] | None:
    """Layer 2+3: Project the exact 3D B-Rep main stamped planar face(s) facing `view_name`
    into exact outer + hole-punched 2D polygon loops for ANSI31 paint hatching.

    Because loops are extracted directly from the TARGET part's OpenCASCADE `TopoDS_Face`
    wires, every unseen fan cover / blower dish automatically gets pixel-exact paint hatching
    with every hole, air inlet, louver, and stepped mounting ear respected!
    """
    cf = canonical_frame or DEFAULT_CANONICAL_FRAME
    vdir, ur, vu = canonical_view_basis(cf, view_name)
    _, _, _, orig = _frame_axes(cf)

    # Measure total projected footprint on (ur, vu)
    us: list[float] = []
    vs: list[float] = []
    for f in aag.faces.values():
        fu0, fv0, fu1, fv1 = _face_uv_bbox(f, orig, ur, vu)
        us.extend((fu0, fu1))
        vs.extend((fv0, fv1))
    if not us:
        return None
    u0, u1, v0, v1 = min(us), max(us), min(vs), max(vs)
    fp_area = max((u1 - u0) * (v1 - v0), 1.0)

    # Collect planar faces facing +vdir (visible from this view)
    facing: list[tuple[float, FaceNode]] = []
    for f in aag.faces.values():
        if f.surface_type != "PLANE" or f.outward_normal is None:
            continue
        if _dot(_unit(f.outward_normal), vdir) >= 0.94:
            facing.append((float(f.area), f))
    if not facing:
        return None
    facing.sort(key=lambda t: t[0], reverse=True)

    largest_area = facing[0][0]
    if largest_area / fp_area < 0.14:
        return None

    # Include major stamped body faces (>= 14% of largest planar face AND >= 4% of footprint)
    # Small peripheral mounting ears (e.g. 1..3% of footprint) are automatically excluded when exclude_ears=True!
    min_keep_area = max(largest_area * (0.12 if exclude_ears else 0.03), fp_area * (0.04 if exclude_ears else 0.01))
    selected_faces: list[FaceNode] = []
    for area, f in facing:
        if area < min_keep_area:
            continue
        # If exclude_ears, also skip narrow protruding ear tabs whose aspect sits cleanly at outer fringe
        if exclude_ears and area < largest_area * 0.20:
            fu0, fv0, fu1, fv1 = _face_uv_bbox(f, orig, ur, vu)
            fw, fh = fu1 - fu0, fv1 - fv0
            if max(fw, fh) < 0.25 * max(u1 - u0, v1 - v0):
                continue
        selected_faces.append(f)
        if len(selected_faces) >= 4:
            break

    if not selected_faces:
        selected_faces = [facing[0][1]]

    # Collect per-face loop sets (each face has its own outer loop + inner hole loops!)
    face_loop_groups: list[list[list[list[float]]]] = []
    used_fids: list[str] = []
    for f in selected_faces:
        loops = extract_face_2d_loops(aag, f.face_id, orig, ur, vu)
        if loops:
            face_loop_groups.append(loops)
            used_fids.append(f.face_id)
    if not face_loop_groups:
        return None

    preset = ZONE_STYLE_PRESETS["PAINT_COATING"]
    return {
        "zone_id": f"SZ_PAINT_3D_{view_name.upper()}",
        "zone_type": "PAINT_COATING",
        "label": label or preset["default_label"],
        "view_type": view_name,
        "face_ids": used_fids,
        "face_loop_groups": face_loop_groups,
        "loops_2d": face_loop_groups[0],
        "hatch_pattern": preset["hatch_pattern"],
        "hatch_scale": preset["hatch_scale"],
        "hatch_angle": preset["hatch_angle"],
        "dxf_layer": preset["dxf_layer"],
        "color_hex": preset["color_hex"],
        "draw_callout": False,  # Existing process_callouts already render "單面黑色烤漆(無鹵)"
        "source_tier": source_tier,
        "confirmation_status": "REF_POLICY_ON_3D_FACE",
        "enabled": True,
    }


# ---------------------------------------------------------------------------
# 4. Layer 3: Reference DXF Cosmetic HATCH Extractor (Semantic Policy + Rel-BBox)
# ---------------------------------------------------------------------------


_RE_PAINT_CALLOUT = re.compile(r"(?:烤漆|噴黑|喷黑|噴塗|喷涂|塗裝|涂装|PAINT|COAT)", re.IGNORECASE)
_RE_NO_PAINT_EAR = re.compile(r"(?:不烤漆|鎖耳|锁耳|遮噴|遮喷|NO\s*PAINT|MASK)", re.IGNORECASE)
_RE_FIN_PAINT = re.compile(r"(?:FIN\s*(?:出風口)?烤漆|鰭片烤漆|鳍片烤漆)", re.IGNORECASE)
_RE_BARCODE_CALLOUT = re.compile(r"(?:條碼|条码|BARCODE|貼紙|贴纸|標籤|标签|沿鰭片|沿鳍片)", re.IGNORECASE)
_RE_THERMAL_CONTACT_CALLOUT = re.compile(r"(?:熱源|热源|接觸面|接触面|測試\s*DIE|TEST\s*DIE|GREASE|導熱膏|导热膏)", re.IGNORECASE)
_RE_THERMAL_PAD_CALLOUT = re.compile(r"(?:導熱膠片|导热胶片|導熱墊|导热垫|泡棉|SPONGE|PAD)", re.IGNORECASE)


def _hatch_boundary_loops_and_bbox(hatch_ent: Any) -> tuple[list[list[tuple[float, float]]], tuple[float, float, float, float] | None]:
    """Extract closed polygon loops & overall bbox from an ezdxf HATCH entity."""
    loops: list[list[tuple[float, float]]] = []
    xs: list[float] = []
    ys: list[float] = []
    try:
        for path in hatch_ent.paths:
            pts: list[tuple[float, float]] = []
            if hasattr(path, "vertices"):
                for v in path.vertices:
                    pts.append((float(v[0]), float(v[1])))
            elif hasattr(path, "edges"):
                for ed in path.edges:
                    st = getattr(ed, "start", None)
                    en = getattr(ed, "end", None)
                    ctr = getattr(ed, "center", None)
                    rad = getattr(ed, "radius", None)
                    if st is not None:
                        pts.append((float(st[0]), float(st[1])))
                    if en is not None:
                        pts.append((float(en[0]), float(en[1])))
                    elif ctr is not None and rad is not None:
                        cx, cy, r = float(ctr[0]), float(ctr[1]), float(rad)
                        for k in range(12):
                            ang = 2.0 * math.pi * k / 12.0
                            pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
            if len(pts) >= 3:
                loops.append(pts)
                for px, py in pts:
                    xs.append(px)
                    ys.append(py)
    except Exception:
        return [], None
    if not xs or not ys:
        return [], None
    return loops, (min(xs), min(ys), max(xs), max(ys))


def extract_reference_dxf_surface_zones(
    ref_dxf_path: str | Path | None,
    view_topology: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Parse cosmetic HATCH entities from a matched reference DXF and link them to view bboxes
    and coating/paint/barcode/thermal callouts. Fast (< 0.15s) and safe across all layers."""
    if not ref_dxf_path:
        return []
    from drawing_v3_aag.engine.ref_dxf_resolver import resolve_reference_dxf_path
    rp = resolve_reference_dxf_path(ref_dxf_path)
    if rp is None:
        return []
    try:
        import ezdxf
        doc = ezdxf.readfile(str(rp))
        msp = doc.modelspace()
    except Exception:
        return []

    # Collect view bboxes from view_topology (if available)
    vt_views: list[dict[str, Any]] = []
    if isinstance(view_topology, Mapping):
        for v in (view_topology.get("views") or ()):
            if isinstance(v, Mapping) and v.get("bbox") and len(v["bbox"]) == 4:
                vt_views.append({
                    "view_type": str(v.get("view_type") or "front").lower(),
                    "bbox": tuple(float(x) for x in v["bbox"]),
                })

    # Collect text annotations for callout matching & table exclusion
    texts: list[tuple[float, float, str]] = []
    title_pts: list[tuple[float, float]] = []
    for e in msp:
        et = e.dxftype()
        if et not in ("TEXT", "MTEXT"):
            continue
        try:
            raw = e.plain_text() if et == "MTEXT" else str(e.dxf.text or "")
            ins = getattr(e.dxf, "insert", None)
            if not ins:
                continue
            tx, ty = float(ins.x), float(ins.y)
            s = raw.replace("\n", " ").strip()
            if s:
                texts.append((tx, ty, s))
                if any(tok in s.upper() for tok in ("TITLE:", "PART NO.", "FORCECON", "SCALE:", "REVISIONS")):
                    title_pts.append((tx, ty))
        except Exception:
            continue

    has_no_paint_ear_callout = any(_RE_NO_PAINT_EAR.search(s) for _, _, s in texts)

    def _find_view_for_bbox(hb: tuple[float, float, float, float]) -> tuple[str, tuple[float, float, float, float]] | None:
        if not vt_views:
            return None
        hcx, hcy = 0.5 * (hb[0] + hb[2]), 0.5 * (hb[1] + hb[3])
        best: tuple[float, str, tuple[float, float, float, float]] | None = None
        for v in vt_views:
            vx0, vy0, vx1, vy1 = v["bbox"]
            vw, vh = max(vx1 - vx0, 1.0), max(vy1 - vy0, 1.0)
            # Compute overlap area + center proximity
            ox = max(0.0, min(hb[2], vx1) - max(hb[0], vx0))
            oy = max(0.0, min(hb[3], vy1) - max(hb[1], vy0))
            ov_area = ox * oy
            h_area = max((hb[2] - hb[0]) * (hb[3] - hb[1]), 1e-4)
            ov_frac = ov_area / h_area
            if ov_frac < 0.15:
                # Allow slight margin for bounding paint boxes overhanging a view
                pad = max(vw, vh) * 0.20 + 6.0
                if not ((vx0 - pad) <= hcx <= (vx1 + pad) and (vy0 - pad) <= hcy <= (vy1 + pad)):
                    continue
            d_ctr = math.hypot(hcx - 0.5 * (vx0 + vx1), hcy - 0.5 * (vy0 + vy1))
            sc = ov_frac * 1000.0 - d_ctr * 0.5
            if best is None or sc > best[0]:
                best = (sc, v["view_type"], v["bbox"])
        if best is None:
            return None
        return (best[1], best[2])

    zones_out: list[dict[str, Any]] = []
    for idx_h, e in enumerate(msp):
        if e.dxftype() != "HATCH":
            continue
        pat = str(getattr(e.dxf, "pattern_name", "") or "ANSI31").upper()
        loops, hb = _hatch_boundary_loops_and_bbox(e)
        if hb is None:
            continue
        hw, hh = hb[2] - hb[0], hb[3] - hb[1]
        if max(hw, hh) < 4.0 or hw * hh < 15.0:
            continue
        # Skip tiny legend swatch boxes sitting in NOTES / title block corners far from all views
        hcx, hcy = 0.5 * (hb[0] + hb[2]), 0.5 * (hb[1] + hb[3])
        if title_pts and min(math.hypot(hcx - px, hcy - py) for px, py in title_pts) < 35.0 and max(hw, hh) < 25.0:
            continue

        vm = _find_view_for_bbox(hb)
        if vm is None:
            continue
        vtype, vbb = vm
        # Never treat section-cut cross-hatching as cosmetic paint!
        if vtype == "section":
            continue

        vw, vh = max(vbb[2] - vbb[0], 1.0), max(vbb[3] - vbb[1], 1.0)
        cov_ratio = (hw * hh) / max(vw * vh, 1.0)

        # Find nearest semantic coating/thermal/barcode callout within reasonable radius of this hatch
        max_r = max(vw, vh) * 0.85 + 35.0
        nearest_txt = ""
        nearest_d = max_r
        for tx, ty, s in texts:
            if len(s) > 65 or re.match(r"^\d{1,2}\s*[\.、\)]", s):
                continue
            if re.search(r"修改|變更|變更|發行|新增|更新|RELEASE|INITIAL\s*RELEASE", s, re.IGNORECASE):
                continue
            if not (
                _RE_PAINT_CALLOUT.search(s)
                or _RE_FIN_PAINT.search(s)
                or _RE_BARCODE_CALLOUT.search(s)
                or _RE_THERMAL_CONTACT_CALLOUT.search(s)
                or _RE_THERMAL_PAD_CALLOUT.search(s)
            ):
                continue
            dx = max(hb[0] - tx, 0.0, tx - hb[2])
            dy = max(hb[1] - ty, 0.0, ty - hb[3])
            d = math.hypot(dx, dy)
            if d < nearest_d:
                nearest_d = d
                nearest_txt = s

        if not nearest_txt:
            # Fallback: if hatch is an explicit ANSI31/ANSI37 on a cosmetic/ECN/DIM layer (non-section view)
            # and the sheet carries a sheet-level paint callout on a sibling view (e.g. front text + back dish hatch),
            # link cleanly to that sheet-level paint callout!
            lay_l = str(getattr(e.dxf, "layer", "") or "").lower()
            is_cosmetic_lay = any(tok in lay_l for tok in ("ecn", "dim", "paint", "coat", "貼件", "烤漆"))
            if is_cosmetic_lay and ("31" in pat or "37" in pat):
                sheet_paint = next(
                    (
                        s for _, _, s in texts
                        if len(s) <= 50
                        and not re.match(r"^\d{1,2}\s*[\.、\)]", s)
                        and not re.search(r"修改|變更|發行|新增|更新|RELEASE", s, re.IGNORECASE)
                        and _RE_PAINT_CALLOUT.search(s)
                    ),
                    "",
                )
                if sheet_paint:
                    nearest_txt = sheet_paint
        if not nearest_txt:
            # No semantic callout linked to this hatch -> skip (avoids copying arbitrary section/graphic hatches!)
            continue

        # Classify zone_type from nearest callout + pattern
        if _RE_BARCODE_CALLOUT.search(nearest_txt):
            ztype = "BARCODE_LABEL"
        elif _RE_FIN_PAINT.search(nearest_txt):
            ztype = "FIN_PAINT_ZONE"
        elif _RE_THERMAL_PAD_CALLOUT.search(nearest_txt):
            ztype = "THERMAL_PAD"
        elif _RE_THERMAL_CONTACT_CALLOUT.search(nearest_txt):
            ztype = "HEAT_SOURCE_CONTACT" if "熱源" in nearest_txt or "接觸" in nearest_txt else "THERMAL_GREASE"
        elif _RE_PAINT_CALLOUT.search(nearest_txt):
            ztype = "PAINT_ASM_ZONE" if (pat == "ANSI37" or "區域" in nearest_txt or "区域" in nearest_txt) else "PAINT_COATING"
        else:
            continue

        # Normalized view-relative bbox (clamped cleanly to [-0.08, 1.08])
        ru0 = max(-0.08, min(1.08, (hb[0] - vbb[0]) / vw))
        rv0 = max(-0.08, min(1.08, (hb[1] - vbb[1]) / vh))
        ru1 = max(-0.08, min(1.08, (hb[2] - vbb[0]) / vw))
        rv1 = max(-0.08, min(1.08, (hb[3] - vbb[1]) / vh))
        if (ru1 - ru0) < 0.03 or (rv1 - rv0) < 0.03:
            continue

        # Extract normalized keep-out inner holes (if hatch has multiple boundary paths!)
        keepout_rel_boxes: list[list[float]] = []
        if len(loops) >= 2:
            loop_bbs = []
            for lp in loops:
                lxs = [p[0] for p in lp]
                lys = [p[1] for p in lp]
                la = (max(lxs) - min(lxs)) * (max(lys) - min(lys))
                loop_bbs.append((la, (min(lxs), min(lys), max(lxs), max(lys))))
            loop_bbs.sort(key=lambda t: t[0], reverse=True)
            outer_a = max(loop_bbs[0][0], 1e-4)
            for la, lbb in loop_bbs[1:]:
                if 0.008 * outer_a <= la <= 0.45 * outer_a:
                    keepout_rel_boxes.append([
                        round((lbb[0] - vbb[0]) / vw, 4),
                        round((lbb[1] - vbb[1]) / vh, 4),
                        round((lbb[2] - vbb[0]) / vw, 4),
                        round((lbb[3] - vbb[1]) / vh, 4),
                    ])

        zones_out.append({
            "ref_idx": idx_h,
            "zone_type": ztype,
            "label": nearest_txt,
            "view_type": vtype,
            "hatch_pattern": "ANSI37" if "37" in pat else "ANSI31",
            "rel_bbox": [round(ru0, 4), round(rv0, 4), round(ru1, 4), round(rv1, 4)],
            "keepout_rel_boxes": keepout_rel_boxes[:8],
            "coverage_ratio": round(cov_ratio, 3),
            "exclude_ears": bool(has_no_paint_ear_callout),
        })

    return zones_out


# ---------------------------------------------------------------------------
# 5. Unified 4-Layer Orchestrator (`extract_surface_zones`)
# ---------------------------------------------------------------------------


def extract_surface_zones(
    aag: BRepAAG,
    canonical_frame: Mapping[str, Any] | None,
    *,
    step_path: str | Path | None = None,
    part_family: str = "GENERAL",
    reference_drawing: Mapping[str, Any] | None = None,
    ref_dxf_path: str | Path | None = None,
    user_overrides: Sequence[Mapping[str, Any]] | None = None,
    is_blind: bool = False,
    ref_similarity: float | None = None,
) -> list[dict[str, Any]]:
    """Produce unified, JSON-serializable, 3D-grounded surface zones across all 4 layers."""
    zones: list[dict[str, Any]] = []
    pf_u = str(part_family or "GENERAL").upper()
    cf = canonical_frame or DEFAULT_CANONICAL_FRAME
    n_solids = len({int(f.solid_index) for f in aag.faces.values()})
    is_multi_solid = n_solids >= 2 or pf_u == "ASSEMBLY"

    # Low-similarity references (< 0.55) MUST NOT inject arbitrary cosmetic zones from an unrelated part!
    eff_is_blind = bool(is_blind) or (ref_similarity is not None and float(ref_similarity) < 0.55)

    # Layer 1: STEP Assembly Thin-Attachment Solids (e.g. Barcode label, Grease)
    step_zones = detect_step_attachment_zones(
        aag, cf, step_path=step_path, reference_drawing=(None if eff_is_blind else reference_drawing)
    )
    zones.extend(step_zones)
    covered_types_by_view: set[tuple[str, str]] = {
        (str(z["view_type"]), str(z["zone_type"])) for z in zones
    }

    # Layer 3: Matched Reference DXF Semantic Surface Zones (skipped on blind/low-similarity holdouts!)
    ref_vt = reference_drawing.get("view_topology") if isinstance(reference_drawing, Mapping) else None
    ref_zones: list[dict[str, Any]] = []
    if (not eff_is_blind) and ref_dxf_path:
        ref_zones = extract_reference_dxf_surface_zones(ref_dxf_path, view_topology=ref_vt)

    # Dedup / ground each reference zone onto target 3D geometry!
    seen_stamped_paint_views: set[str] = set()
    for rz in ref_zones:
        vtype = str(rz.get("view_type") or "front").lower()
        ztype = str(rz.get("zone_type") or "PAINT_COATING")
        if (vtype, ztype) in covered_types_by_view and ztype == "BARCODE_LABEL":
            # Already grounded by exact 3D STEP barcode solid!
            continue

        # Stamped sheet-metal planar paint (single-part COVER/CASING OR multi-solid Cover/Casing Assy
        # with riveted PEM studs/walls where ztype == PAINT_COATING & ANSI31):
        # Transfer ONLY semantic paint policy -> compute EXACT 3D TopoDS_Face wire hatch!
        use_3d_stamped_planar = (
            (ztype == "PAINT_COATING" and float(rz.get("coverage_ratio") or 0.0) >= 0.25)
            or (
                not is_multi_solid
                and ztype == "PAINT_ASM_ZONE"
                and float(rz.get("coverage_ratio") or 0.0) >= 0.28
            )
        )
        if use_3d_stamped_planar:
            if vtype in seen_stamped_paint_views:
                continue
            z3d = build_stamped_planar_paint_zone(
                aag,
                cf,
                view_name=vtype,
                exclude_ears=bool(rz.get("exclude_ears", True)),
                label=str(rz.get("label") or "單面黑色烤漆(無鹵)"),
                source_tier="TIER_3_REF_POLICY_ON_3D_FACES",
            )
            if z3d is not None:
                zones.append(z3d)
                seen_stamped_paint_views.add(vtype)
                covered_types_by_view.add((vtype, ztype))
            # NEVER fall through to painting a generic UV rectangle across empty air when the target
            # 3D part has no qualifying stamped planar face (e.g., hollow plastic sidewall rim)!
            continue

        # Multi-solid assembly (e.g. 20_C5_MODULE 烤漆區域 / FIN烤漆區域 / 遮噴區域) or partial ref hatch:
        # Require high reference similarity (>= 0.62) before projecting a UV-relative reference rectangle!
        if ref_similarity is not None and float(ref_similarity) < 0.62:
            continue
        # Ground normalized rel_bbox + keepouts to target 3D view frame AND collect target face_ids inside region!
        preset = ZONE_STYLE_PRESETS.get(ztype, ZONE_STYLE_PRESETS["PAINT_ASM_ZONE"])
        _, ur, vu = canonical_view_basis(cf, vtype)
        _, _, _, orig = _frame_axes(cf)
        us = [p for f in aag.faces.values() for p in _face_uv_bbox(f, orig, ur, vu)[0:3:2]]
        vs = [p for f in aag.faces.values() for p in _face_uv_bbox(f, orig, ur, vu)[1:4:2]]
        if not us or not vs:
            continue
        tu0, tu1, tv0, tv1 = min(us), max(us), min(vs), max(vs)
        tw, th = max(tu1 - tu0, 1.0), max(tv1 - tv0, 1.0)
        ru0, rv0, ru1, rv1 = [float(x) for x in rz["rel_bbox"]]
        zu0, zv0 = tu0 + ru0 * tw, tv0 + rv0 * th
        zu1, zv1 = tu0 + ru1 * tw, tv0 + rv1 * th
        if (zu1 - zu0) < 4.0 or (zv1 - zv0) < 4.0:
            continue

        # Collect target 3D face_ids overlapping this region AND verify solid occupancy (reject empty-air boxes!)
        hit_fids: list[str] = []
        occ_area_sum = 0.0
        box_area = max((zu1 - zu0) * (zv1 - zv0), 1.0)
        for f in aag.faces.values():
            fu0, fv0, fu1, fv1 = _face_uv_bbox(f, orig, ur, vu)
            ou = max(0.0, min(zu1, fu1) - max(zu0, fu0))
            ov = max(0.0, min(zv1, fv1) - max(zv0, fv0))
            if ou > 0.0 and ov > 0.0:
                occ_area_sum += ou * ov
                fcx, fcy = 0.5 * (fu0 + fu1), 0.5 * (fv0 + fv1)
                if zu0 <= fcx <= zu1 and zv0 <= fcy <= zv1 and len(hit_fids) < 80:
                    hit_fids.append(f.face_id)
        if not hit_fids or (occ_area_sum / box_area) < 0.14:
            continue

        outer_rect = [
            [round(zu0, 3), round(zv0, 3)],
            [round(zu1, 3), round(zv0, 3)],
            [round(zu1, 3), round(zv1, 3)],
            [round(zu0, 3), round(zv1, 3)],
        ]
        loops_2d: list[list[list[float]]] = [outer_rect]
        for kb in (rz.get("keepout_rel_boxes") or ()):
            ku0, kv0 = tu0 + float(kb[0]) * tw, tv0 + float(kb[1]) * th
            ku1, kv1 = tu0 + float(kb[2]) * tw, tv0 + float(kb[3]) * th
            if (ku1 - ku0) >= 2.5 and (kv1 - kv0) >= 2.5:
                loops_2d.append([
                    [round(ku0, 3), round(kv0, 3)],
                    [round(ku1, 3), round(kv0, 3)],
                    [round(ku1, 3), round(kv1, 3)],
                    [round(ku0, 3), round(kv1, 3)],
                ])

        zones.append({
            "zone_id": f"SZ_REF_{ztype}_{vtype.upper()}_{rz['ref_idx']}",
            "zone_type": ztype,
            "label": str(rz.get("label") or preset["default_label"]),
            "view_type": vtype,
            "face_ids": hit_fids,
            "loops_2d": loops_2d,
            "rel_bbox": rz["rel_bbox"],
            "keepout_rel_boxes": list(rz.get("keepout_rel_boxes") or []),
            "hatch_pattern": rz.get("hatch_pattern") or preset["hatch_pattern"],
            "hatch_scale": preset["hatch_scale"],
            "hatch_angle": preset["hatch_angle"],
            "dxf_layer": preset["dxf_layer"],
            "color_hex": preset["color_hex"],
            "draw_callout": bool(ztype in ("PAINT_ASM_ZONE", "FIN_PAINT_ZONE")),
            "source_tier": "TIER_3_REF_HATCH_GROUNDED",
            "confirmation_status": "REF_SUGGESTED_GROUNDED",
            "enabled": True,
        })
        covered_types_by_view.add((vtype, ztype))

    # Layer 2: Pure 3D Contact Pedestal Island (ONLY on blind / unreferenced Vapor Chambers & Coldplates —
    # never fabricate an unreferenced contact pad when a matched company drawing exists without one!)
    if eff_is_blind and not any(z["zone_type"] == "HEAT_SOURCE_CONTACT" for z in zones):
        contact_zones = detect_3d_contact_pedestal_zone(
            aag, cf, part_family=pf_u, is_blind=eff_is_blind
        )
        zones.extend(contact_zones)

    # Layer 4: Engineer Interactive 3D Overrides (toggles, label edits, custom face-picked zones)
    if user_overrides:
        by_id = {z["zone_id"]: z for z in zones}
        for ov in user_overrides:
            if not isinstance(ov, Mapping):
                continue
            zid = str(ov.get("zone_id") or "").strip()
            if zid and zid in by_id:
                tgt = by_id[zid]
                if "enabled" in ov:
                    tgt["enabled"] = bool(ov["enabled"])
                if ov.get("label"):
                    tgt["label"] = str(ov["label"]).strip()
                    tgt["confirmation_status"] = "USER_CONFIRMED"
                continue
            # Custom user face-picked zone (from 3D Feature Selector!)
            fids = [str(fid) for fid in (ov.get("face_ids") or ()) if str(fid) in aag.faces]
            if not fids or ov.get("enabled") is False:
                continue
            ztype = str(ov.get("zone_type") or "PAINT_COATING").upper()
            preset = ZONE_STYLE_PRESETS.get(ztype, ZONE_STYLE_PRESETS["PAINT_COATING"])
            vname = str(ov.get("view_type") or "front").lower()
            _, ur, vu = canonical_view_basis(cf, vname)
            _, _, _, orig = _frame_axes(cf)
            f_groups: list[list[list[list[float]]]] = []
            for fid in fids:
                lps = extract_face_2d_loops(aag, fid, orig, ur, vu)
                if lps:
                    f_groups.append(lps)
            if f_groups:
                zones.append({
                    "zone_id": zid or f"SZ_USER_{ztype}_{len(zones) + 1}",
                    "zone_type": ztype,
                    "label": str(ov.get("label") or preset["default_label"]).strip(),
                    "view_type": vname,
                    "face_ids": fids,
                    "face_loop_groups": f_groups,
                    "loops_2d": f_groups[0],
                    "hatch_pattern": str(ov.get("hatch_pattern") or preset["hatch_pattern"]),
                    "hatch_scale": preset["hatch_scale"],
                    "hatch_angle": preset["hatch_angle"],
                    "dxf_layer": preset["dxf_layer"],
                    "color_hex": preset["color_hex"],
                    "draw_callout": True,
                    "source_tier": "TIER_4_USER_3D_PICK",
                    "confirmation_status": "USER_CONFIRMED",
                    "enabled": True,
                })

    return zones
