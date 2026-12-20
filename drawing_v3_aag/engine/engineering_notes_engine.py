"""V4 Strict 4-Tier Evidence-Backed Engineering Notes Engine.

Generates auditable, governance-enforced engineering drawing notes separated into
4 explicit tiers so unverified legacy specs or process clauses can NEVER silently
contaminate a new engineering drawing:

- **L1 (`CONFIRMED_COMPANY_POLICY`)**: ONLY clauses empirically proven across
  families (`>= 80%` global coverage across `>= 4` distinct part families in
  corpus statistics, plus confirmed drawing-standard general tolerance table
  reference). Dynamic balancing, deburring, fillet, hardness, salt-spray, and
  CPK are STRICTLY FORBIDDEN from ever being classified as L1.
- **L2 (`FAMILY_VERIFIED_SUGGESTION`)**: Clauses statistically supported in the
  matching `(part_family, material_process)` bucket (`>= 25%` coverage and
  `>= 3` drawings) AND passing explicit geometric/process applicability
  predicates (e.g., ISO 1940 G6.3 dynamic balancing ONLY for rotational
  impellers; hardness/salt-spray ONLY for metal shafts/turned steel; sheet-metal
  burr `< 0.05 mm` ONLY for thin stamped sheet metal; CPK ONLY when explicit
  tight/critical tolerances exist). Marked `NEEDS_ENGINEER_CONFIRMATION` and
  excluded from the DXF until explicitly confirmed.
- **L3 (`AUTO_VERIFIED_3D`)**: Pure 3D B-Rep verifiable geometric facts
  computed directly via OpenCASCADE (`GProp_GProps` volume in cm³, `Bnd_Box`
  envelope L×W×H mm, detected hole pattern counts, radial blade/slot counts).
  **STRICT MASS GUARDRAIL**: Outputs an L3 estimated mass ONLY when
  `material_grade` explicitly matches `VERIFIED_MATERIAL_DENSITIES_G_CM3`.
  When material is unknown/unmapped, NEVER outputs a concrete weight and
  instead emits an L4 pending-review placeholder.
- **L4 (`PENDING_ENGINEER_REVIEW`)**: Reference-drawing clauses containing
  legacy part numbers, customer-specific resin grades, mold-cavity/lot/barcode/
  UL marking codes, unverified pull-out/RPM/warpage/hipot test targets, or
  unknown technical specs — sanitized with `[請確認...]` placeholders and full
  provenance so legacy data can NEVER silently leak onto a new drawing.

Zero runtime imports from `experimental_lab`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..historical_v3.bom_store import (
    BomAndNotesStoreV4,
    classify_note_category,
    redact_sensitive_note_text,
)
from ..historical_v3.schema_store import DEFAULT_V3_HIST_DB

__all__ = [
    "TIER_L1",
    "TIER_L2",
    "TIER_L3",
    "TIER_L4",
    "TIER_LABELS",
    "L1_FORBIDDEN_CATEGORIES",
    "VERIFIED_MATERIAL_DENSITIES_G_CM3",
    "resolve_verified_material_density",
    "load_notes_corpus_stats",
    "generate_structured_engineering_notes",
    "filter_confirmed_notes_for_drawing",
]

TIER_L1 = "L1"
TIER_L2 = "L2"
TIER_L3 = "L3"
TIER_L4 = "L4"

TIER_LABELS: Dict[str, str] = {
    TIER_L1: "CONFIRMED_COMPANY_POLICY",
    TIER_L2: "FAMILY_VERIFIED_SUGGESTION",
    TIER_L3: "AUTO_VERIFIED_3D",
    TIER_L4: "PENDING_ENGINEER_REVIEW",
}

# Categories that MUST NEVER be unconditionally promoted to L1
L1_FORBIDDEN_CATEGORIES: Set[str] = {
    "BALANCING_DYNAMIC",
    "DEBURR_SHARP_EDGE",
    "HEAT_TREATMENT_HARDNESS",
    "SURFACE_FINISH_TREATMENT",
    "CPK_FAI_CRITICAL",
    "DRAFT_MOLD_INJECTION",
    "PRESS_FIT_STRENGTH",
    "THERMAL_SOLDER_BRAZING",
    "INSULATION_HIPOT_ELECTRICAL",
    "MARKING_LOT_LABEL",
    "FLATNESS_WARPAGE_GDNT",
    "CLEANLINESS_PACKAGING",
    "MATERIAL_SPEC",
    "OTHER_ENGINEERING_NOTE",
}

# Only these canonical policy categories may qualify for L1
_L1_ELIGIBLE_CATEGORIES: Set[str] = {
    "ROHS_COMPLIANCE",
    "GENERAL_TOLERANCE",
}

# Empirical thresholds
L1_MIN_GLOBAL_COVERAGE = 0.80
L1_MIN_DISTINCT_FAMILIES = 4
L1_MIN_FAMILY_DRAWINGS = 5

L2_MIN_BUCKET_COVERAGE = 0.25
L2_MIN_BUCKET_DRAWINGS = 3

# Verified engineering material densities (g/cm^3).
# Mass calculation is STRICTLY restricted to grades explicitly confirmed in this table.
VERIFIED_MATERIAL_DENSITIES_G_CM3: Dict[str, float] = {
    # Engineering plastics
    "PBT+30%GF": 1.52,
    "PBT+20%GF": 1.45,
    "PBT+15%GF": 1.41,
    "PBT": 1.31,
    "LCP+30%GF": 1.62,
    "LCP+40%GF": 1.70,
    "LCP": 1.40,
    "PA66+30%GF": 1.36,
    "PA66": 1.14,
    "PPS+40%GF": 1.65,
    "PC+ABS": 1.15,
    "PC": 1.20,
    "ABS": 1.05,
    "POM": 1.41,
    # Steels & stainless steels
    "SUS420J2": 7.75,
    "SUS304": 7.93,
    "SUS301": 7.93,
    "SUS316": 7.98,
    "SUS430": 7.70,
    "SECC": 7.85,
    "SGCC": 7.85,
    "SPCC": 7.85,
    "S45C": 7.85,
    "SUM24L": 7.85,
    "SK5": 7.85,
    # Aluminum alloys
    "AL6061": 2.70,
    "AL6063": 2.70,
    "AL5052": 2.68,
    "AL1050": 2.71,
    "AL1100": 2.71,
    "ADC12": 2.74,
    # Copper & brass alloys
    "C1100": 8.94,
    "C1020": 8.94,
    "C3604": 8.50,
    "C2680": 8.47,
    "C5191": 8.80,
    # Sintered bearings
    "SINTERED_BRONZE": 6.40,
}

# Alias lookup -> canonical key in VERIFIED_MATERIAL_DENSITIES_G_CM3
_MATERIAL_GRADE_ALIASES: Dict[str, str] = {
    "PBTGF30": "PBT+30%GF",
    "PBT30GF": "PBT+30%GF",
    "PBT+GF30": "PBT+30%GF",
    "PBT+30GF": "PBT+30%GF",
    "PBTGF20": "PBT+20%GF",
    "PBTGF15": "PBT+15%GF",
    "LCPGF30": "LCP+30%GF",
    "LCP+GF30": "LCP+30%GF",
    "LCP+30GF": "LCP+30%GF",
    "LCPGF40": "LCP+40%GF",
    "PA66GF30": "PA66+30%GF",
    "PA66+GF30": "PA66+30%GF",
    "NYLON66+30%GF": "PA66+30%GF",
    "PPSGF40": "PPS+40%GF",
    "420J2": "SUS420J2",
    "AISI420": "SUS420J2",
    "SS304": "SUS304",
    "AISI304": "SUS304",
    "SS316": "SUS316",
    "A6061": "AL6061",
    "6061": "AL6061",
    "6061T6": "AL6061",
    "A5052": "AL5052",
    "5052": "AL5052",
    "A1050": "AL1050",
    "A1100": "AL1100",
    "ADC-12": "ADC12",
    "C11000": "C1100",
    "C10200": "C1020",
    "C36000": "C3604",
    "C3604B": "C3604",
}

_MATERIAL_GRADE_TO_PROCESS: Dict[str, str] = {
    "PBT+30%GF": "PLASTIC_INJECTION",
    "PBT+20%GF": "PLASTIC_INJECTION",
    "PBT+15%GF": "PLASTIC_INJECTION",
    "PBT": "PLASTIC_INJECTION",
    "LCP+30%GF": "PLASTIC_INJECTION",
    "LCP+40%GF": "PLASTIC_INJECTION",
    "LCP": "PLASTIC_INJECTION",
    "PA66+30%GF": "PLASTIC_INJECTION",
    "PA66": "PLASTIC_INJECTION",
    "PPS+40%GF": "PLASTIC_INJECTION",
    "PC+ABS": "PLASTIC_INJECTION",
    "PC": "PLASTIC_INJECTION",
    "ABS": "PLASTIC_INJECTION",
    "POM": "PLASTIC_INJECTION",
    "SUS420J2": "STEEL_TURNED",
    "S45C": "STEEL_TURNED",
    "SUM24L": "STEEL_TURNED",
    "SECC": "SHEET_METAL",
    "SGCC": "SHEET_METAL",
    "SPCC": "SHEET_METAL",
    "SUS304": "SHEET_METAL",
    "SUS301": "SHEET_METAL",
    "SUS316": "SHEET_METAL",
    "SUS430": "SHEET_METAL",
    "SK5": "SHEET_METAL",
    "AL6061": "ALUMINUM_CNC",
    "AL6063": "ALUMINUM_CNC",
    "AL5052": "SHEET_METAL",
    "AL1050": "SHEET_METAL",
    "AL1100": "SHEET_METAL",
    "ADC12": "DIE_CAST_AL",
    "C1100": "COPPER_FORMED",
    "C1020": "COPPER_FORMED",
    "C3604": "BRASS_TURNED",
    "C2680": "SHEET_METAL",
    "C5191": "SHEET_METAL",
    "SINTERED_BRONZE": "SINTERED_BEARING",
}

_AAG_FAMILY_MAP: Dict[str, str] = {
    "IMPELLER_BLADE": "BLADE_IMPELLER",
    "BLADE_IMPELLER": "BLADE_IMPELLER",
    "IMPELLER": "BLADE_IMPELLER",
    "SHAFT": "SHAFT",
    "CASING_RING": "CASING",
    "CASING": "CASING",
    "HOUSING_BLOWER": "CASING",
    "BUSHING": "BUSHING",
    "BEARING": "BEARING",
    "BRACKET": "BRACKET",
    "COVER": "COVER",
    "COVER_SHELL": "COVER",
    "COLDPLATE_PLATE": "HEATSINK",
    "HEATPIPE_TUBE": "HEATSINK",
    "FIN_STACK": "HEATSINK",
    "ASSEMBLY_MODULE": "ASSEMBLY",
    "PLATE_HOUSING_BRACKET": "BRACKET",
    "HEATSINK": "HEATSINK",
    "LAMINATION": "LAMINATION",
    "ASSEMBLY": "ASSEMBLY",
    "GENERAL": "GENERAL",
}

_PROCESS_MAP: Dict[str, str] = {
    "INJECTION_PLASTIC": "PLASTIC_INJECTION",
    "PLASTIC_INJECTION": "PLASTIC_INJECTION",
    "GRINDING_SHAFT": "STEEL_TURNED",
    "STEEL_TURNED": "STEEL_TURNED",
    "STAMPING_METAL": "SHEET_METAL",
    "SHEET_METAL": "SHEET_METAL",
    "COPPER_FORMED": "COPPER_FORMED",
    "CNC_MACHINING": "ALUMINUM_CNC",
    "ALUMINUM_CNC": "ALUMINUM_CNC",
    "BRASS_TURNED": "BRASS_TURNED",
    "DIE_CASTING": "DIE_CAST_AL",
    "DIE_CAST_AL": "DIE_CAST_AL",
    "SINTERED_BEARING": "SINTERED_BEARING",
    "UNSPECIFIED": "UNKNOWN",
    "UNKNOWN": "UNKNOWN",
    "": "UNKNOWN",
}

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_SANDBOX_DIR = _REPO_ROOT / "web_app" / "backend" / "data" / "exp_v4_sandbox"

_STATS_CACHE_LOCK = threading.RLock()
_STATS_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}

# Regexes for L4 quarantine & sanitization (strictly structural, zero private terms)
_RE_PART_NO = re.compile(r"(?<![A-Za-z0-9])[0-9][A-Z][A-Z0-9]{7,12}(?:-[A-Z]\d{2})?(?![A-Za-z0-9])")
_RE_INTERNAL_SPEC_DOC = re.compile(
    r"(?<![A-Za-z0-9])#?(?:[A-Z]{2,4}\d?-\d{2,3}-\d{2,4}|(?:QP|WI|GP|SOP|SPEC|STD)\d{0,2}-\d{2,4})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_FLAMMABILITY_UL94 = re.compile(
    r"(?<![A-Za-z0-9])(?:UL\s*)?94(?:V-[012]|HB)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_SAFETY_MARK_TOKEN = re.compile(
    r"(?<![A-Za-z0-9])(?:UL|cUL|CE|UKCA|TUV|TÜV|CCC|CSA|FCC|PSE)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_TEST_QUANT_NUM = re.compile(
    r"(?<![A-Za-z0-9])\d+(?:\.\d+)?\s*(?:kgf|gf|kg|N|rpm|RPM|kV|V|MΩ|Ω|mΩ|hrs?|小時|分鐘|sec|bar|kPa|MPa|Pa|cc/min|℃|°C)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_TEST_QUANT = re.compile(
    r"(?:(?<![A-Za-z0-9])\d+(?:\.\d+)?\s*(?:kgf|gf|kg|N|rpm|RPM|kV|V|MΩ|Ω|mΩ|hrs?|小時|分鐘|sec|bar|kPa|MPa|Pa|cc/min|℃|°C)(?![A-Za-z0-9])|"
    r"拔出強度|拔出力|推力|拉力|扭力|扭矩|耐壓|絕緣|漏率|氣密|MTBF|壽命測試|熱變形|翹曲測試)",
    re.IGNORECASE,
)
_RE_MARKING_LOT = re.compile(
    r"(?:模號|穴號|模穴|批號|日期碼|條碼|barcode|qr\s*code|雷雕|刻字|絲印|印刷|商標|logo|date\s*code|lot\s*no|"
    r"(?<![A-Za-z0-9])(?:UL|cUL|CE|UKCA|TUV|TÜV|CCC|CSA|FCC|PSE)(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])(?:UL\s*)?94(?:V-[012]|HB)(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_RE_WEIGHT_TEXT = re.compile(r"(?:實際重量|重量|weight|mass)\s*[:：]?\s*\d*(?:\.\d+)?\s*(?:g|kg|gram)?", re.IGNORECASE)
_RE_RESIN_GRADE_SPECIFIC = re.compile(
    r"(?:材料|材質|樹脂|resin|material)\s*[:：]\s*[A-Z0-9][A-Z0-9\-\+_/%]*(?:\s*[\+\-/]\s*[A-Z0-9][A-Z0-9\-\+_/%]*)*",
    re.IGNORECASE,
)
_RE_ISO_FIT_CODE = re.compile(r"\b[A-Za-z]{1,2}\d{1,2}\b")


def _default_hist_db_path() -> Path:
    env_v4 = os.environ.get("CAD_V4_HISTORICAL_DB", "").strip()
    if env_v4:
        return Path(env_v4)
    sandbox_db = _DEFAULT_SANDBOX_DIR / "v4_historical_tolerances.db"
    if sandbox_db.is_file():
        return sandbox_db
    env_v3 = os.environ.get("CAD_V3_HISTORICAL_DB", "").strip()
    if env_v3:
        return Path(env_v3)
    return DEFAULT_V3_HIST_DB


def _default_corpus_stats_path() -> Path:
    env_stats = os.environ.get("CAD_V4_NOTES_STATS", "").strip()
    if env_stats:
        return Path(env_stats)
    return _DEFAULT_SANDBOX_DIR / "notes_corpus_stats.json"


def _note_id(prefix: str, *parts: str) -> str:
    raw = "|".join(str(p or "") for p in parts)
    digest = hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:10].upper()
    return f"{prefix}_{digest}"


def resolve_verified_material_density(material_grade: Optional[str]) -> Optional[Tuple[str, float]]:
    """Resolve an explicitly confirmed material grade to `(canonical_grade, density_g_cm3)`.

    Returns `None` when material is unspecified, unknown, or absent from the
    verified engineering density table (preventing guessed mass calculations).
    """
    if not material_grade:
        return None
    raw = str(material_grade).strip().upper()
    if not raw or raw in {"UNKNOWN", "UNSPECIFIED", "NONE", "N/A", "TBD", "PENDING"}:
        return None

    # Direct normalized match (strip whitespace)
    compact = re.sub(r"\s+", "", raw)
    if compact in VERIFIED_MATERIAL_DENSITIES_G_CM3:
        return (compact, VERIFIED_MATERIAL_DENSITIES_G_CM3[compact])

    # Alias match (strip hyphens/spaces)
    alnum_plus = re.sub(r"[\s\-_]+", "", raw)
    if alnum_plus in VERIFIED_MATERIAL_DENSITIES_G_CM3:
        return (alnum_plus, VERIFIED_MATERIAL_DENSITIES_G_CM3[alnum_plus])
    if compact in _MATERIAL_GRADE_ALIASES:
        canon = _MATERIAL_GRADE_ALIASES[compact]
        return (canon, VERIFIED_MATERIAL_DENSITIES_G_CM3[canon])
    if alnum_plus in _MATERIAL_GRADE_ALIASES:
        canon = _MATERIAL_GRADE_ALIASES[alnum_plus]
        return (canon, VERIFIED_MATERIAL_DENSITIES_G_CM3[canon])

    # Check if a verified grade token appears as a clean standalone token inside a descriptive string
    # (e.g. "PBT+30%GF Black" or "Stainless Steel SUS420J2"), preferring longest exact match.
    for key in sorted(VERIFIED_MATERIAL_DENSITIES_G_CM3.keys(), key=len, reverse=True):
        if re.search(rf"(?<![A-Z0-9]){re.escape(key)}(?![A-Z0-9])", raw):
            return (key, VERIFIED_MATERIAL_DENSITIES_G_CM3[key])
    for alias, canon in sorted(_MATERIAL_GRADE_ALIASES.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"(?<![A-Z0-9]){re.escape(alias)}(?![A-Z0-9])", alnum_plus):
            return (canon, VERIFIED_MATERIAL_DENSITIES_G_CM3[canon])

    return None


def load_notes_corpus_stats(
    corpus_stats_path: Optional[str | Path] = None,
) -> Optional[Dict[str, Any]]:
    """Load and cache `notes_corpus_stats.json` cleanly."""
    path = Path(corpus_stats_path) if corpus_stats_path else _default_corpus_stats_path()
    if not path.is_file():
        return None
    key = str(path.resolve())
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    with _STATS_CACHE_LOCK:
        cached = _STATS_CACHE.get(key)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        data = json.loads(path.read_text(encoding="utf-8"))
        _STATS_CACHE[key] = (mtime, data)
        return data


def _make_note(
    *,
    note_id: str,
    tier: str,
    category: str,
    text: str,
    source_type: str,
    source_drawing: Optional[str],
    applicability_condition: str,
    historical_support_rate: Optional[float],
    support_drawing_count: Optional[int],
    family_total_drawings: Optional[int],
    confirmation_status: str,
    default_include_on_drawing: bool,
    editable: bool,
    review_reason: str = "",
) -> Dict[str, Any]:
    if tier == TIER_L1 and category in L1_FORBIDDEN_CATEGORIES:
        raise ValueError(f"Governance violation: category '{category}' cannot be classified as L1")
    return {
        "note_id": note_id,
        "tier": tier,
        "tier_label": TIER_LABELS[tier],
        "category": category,
        "text": text,
        "source_type": source_type,
        "source_drawing": source_drawing,
        "applicability_condition": applicability_condition,
        "historical_support_rate": (
            round(float(historical_support_rate), 4)
            if historical_support_rate is not None
            else None
        ),
        "support_drawing_count": (
            int(support_drawing_count) if support_drawing_count is not None else None
        ),
        "family_total_drawings": (
            int(family_total_drawings) if family_total_drawings is not None else None
        ),
        "confirmation_status": confirmation_status,
        "default_include_on_drawing": bool(default_include_on_drawing),
        "editable": bool(editable),
        "review_reason": review_reason,
    }


def _compute_3d_geometry_facts(
    shape: Any,
    aag: Any,
    analysis: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Compute verified 3D geometric properties from OpenCASCADE shape / AAG / analysis."""
    bbox_size: Optional[Tuple[float, float, float]] = None
    volume_mm3: Optional[float] = None

    # 1. Volume via OpenCASCADE GProp_GProps
    if shape is not None:
        try:
            from OCC.Core.BRepGProp import brepgprop
            from OCC.Core.GProp import GProp_GProps

            props = GProp_GProps()
            if hasattr(brepgprop, "VolumeProperties"):
                brepgprop.VolumeProperties(shape, props)
            else:
                from OCC.Core.BRepGProp import brepgprop_VolumeProperties

                brepgprop_VolumeProperties(shape, props)
            val = float(props.Mass())
            if math.isfinite(val) and val > 1e-6:
                volume_mm3 = val
        except Exception:
            volume_mm3 = None

        # 2. Bounding box via OpenCASCADE Bnd_Box
        try:
            from OCC.Core.Bnd import Bnd_Box
            from OCC.Core.BRepBndLib import brepbndlib

            box = Bnd_Box()
            if hasattr(brepbndlib, "AddOptimal"):
                brepbndlib.AddOptimal(shape, box, False, False)
                if hasattr(box, "SetGap"):
                    box.SetGap(0.0)
            elif hasattr(brepbndlib, "Add"):
                brepbndlib.Add(shape, box)
            else:
                from OCC.Core.BRepBndLib import brepbndlib_Add

                brepbndlib_Add(shape, box)
            if not box.IsVoid():
                xmin, ymin, zmin, xmax, ymax, zmax = box.Get()
                bbox_size = (
                    max(0.0, float(xmax - xmin)),
                    max(0.0, float(ymax - ymin)),
                    max(0.0, float(zmax - zmin)),
                )
        except Exception:
            bbox_size = None

    # Fallback to AAG / analysis summary when shape is not directly passed
    if bbox_size is None and aag is not None and getattr(aag, "size", None) is not None:
        sz = aag.size
        if len(sz) == 3:
            bbox_size = (float(sz[0]), float(sz[1]), float(sz[2]))

    if isinstance(analysis, dict):
        aag_sum = analysis.get("aag_summary") or {}
        if bbox_size is None:
            sz = aag_sum.get("bbox_size") or aag_sum.get("size") or analysis.get("bbox_size")
            if isinstance(sz, (list, tuple)) and len(sz) == 3:
                bbox_size = (float(sz[0]), float(sz[1]), float(sz[2]))
        if volume_mm3 is None:
            v_raw = aag_sum.get("volume_mm3") or analysis.get("volume_mm3")
            if v_raw is not None:
                try:
                    vf = float(v_raw)
                    if math.isfinite(vf) and vf > 1e-6:
                        volume_mm3 = vf
                except (TypeError, ValueError):
                    pass

    # Extract hole patterns and radial/blade features from analysis intents
    hole_patterns: List[Dict[str, Any]] = []
    radial_slot_counts: List[Dict[str, Any]] = []
    intents = (analysis or {}).get("intents") or [] if isinstance(analysis, dict) else []
    seen_hp: Set[str] = set()
    seen_rad: Set[str] = set()

    for it in intents:
        if not isinstance(it, dict):
            continue
        role = str(it.get("measurement_role") or "").upper()
        fam = str(it.get("feature_family") or "").upper()
        if role == "PATTERN_HOLE_DIAMETER" or (
            fam in {"CIRCULAR_PCD_PATTERN", "RECTANGULAR_HOLE_PATTERN", "LINEAR_HOLE_PATTERN"}
            and str(it.get("dim_type") or "").upper() == "DIAMETER"
        ):
            cnt = int(it.get("pattern_count") or 0)
            nom = float(it.get("nominal_value") or 0.0)
            if cnt >= 2 and nom > 0:
                key = f"{fam}:{cnt}:{nom:.2f}"
                if key not in seen_hp:
                    seen_hp.add(key)
                    hole_patterns.append(
                        {"pattern_kind": fam, "count": cnt, "diameter_mm": round(nom, 2)}
                    )
        elif role in {"RADIAL_SLOT_WIDTH_ANGLE", "RADIAL_SLOT_HALF_ANGLE", "RADIAL_PATTERN_ANGLE"}:
            cnt = int(it.get("pattern_count") or it.get("slot_count") or it.get("blade_count") or 0)
            nom = float(it.get("nominal_value") or 0.0)
            key = f"{role}:{cnt}:{nom:.2f}"
            if key not in seen_rad:
                seen_rad.add(key)
                radial_slot_counts.append(
                    {"role": role, "count": cnt, "angle_deg": round(nom, 2)}
                )

    blade_count: Optional[int] = None
    if isinstance(analysis, dict):
        cls = analysis.get("classification") or {}
        if cls.get("blade_count"):
            try:
                bc = int(cls["blade_count"])
                if bc >= 2:
                    blade_count = bc
            except (TypeError, ValueError):
                pass

    return {
        "bbox_size_mm": [round(v, 3) for v in bbox_size] if bbox_size else None,
        "volume_mm3": round(volume_mm3, 4) if volume_mm3 is not None else None,
        "volume_cm3": round(volume_mm3 / 1000.0, 4) if volume_mm3 is not None else None,
        "hole_patterns": hole_patterns,
        "radial_patterns": radial_slot_counts,
        "blade_count": blade_count,
    }


def _has_explicit_tight_or_critical_tolerances(
    analysis: Optional[Dict[str, Any]],
    selected_tolerances: Optional[Sequence[Dict[str, Any]]] = None,
) -> Tuple[bool, str]:
    """Return `(True, reason)` ONLY when explicit tight/critical tolerances exist."""
    candidates: List[Dict[str, Any]] = []
    if selected_tolerances:
        candidates.extend(t for t in selected_tolerances if isinstance(t, dict))
    if isinstance(analysis, dict):
        for it in analysis.get("intents") or []:
            if isinstance(it, dict):
                candidates.append(it)
        for it in analysis.get("selected_tolerances") or []:
            if isinstance(it, dict):
                candidates.append(it)

    tight_hits = 0
    critical_hits = 0
    iso_fit_hits = 0

    for item in candidates:
        if item.get("is_critical") or item.get("cpk_required") or item.get("is_key_dimension"):
            critical_hits += 1
        tc = item.get("tolerance_config") or item.get("inherited_tolerance_config") or item
        if not isinstance(tc, dict):
            continue
        mode = str(tc.get("mode") or "").upper()
        fit_code = str(tc.get("iso_fit") or tc.get("fit_class") or "").strip()
        if fit_code and _RE_ISO_FIT_CODE.fullmatch(fit_code):
            iso_fit_hits += 1
        if mode in {"ISO_FIT", "CRITICAL", "CPK"}:
            iso_fit_hits += 1

        up = tc.get("upper_dev")
        lo = tc.get("lower_dev")
        sym = tc.get("symmetric_tol") or tc.get("plus_minus")
        band: Optional[float] = None
        if up is not None and lo is not None:
            try:
                band = abs(float(up) - float(lo))
            except (TypeError, ValueError):
                band = None
        elif sym is not None:
            try:
                band = 2.0 * abs(float(sym))
            except (TypeError, ValueError):
                band = None

        # Tight tolerance band: <= 0.05 mm (e.g. +/-0.025 or H7/g6 precision fit)
        if band is not None and 1e-6 < band <= 0.0501:
            tight_hits += 1

    if critical_hits > 0 or tight_hits > 0 or iso_fit_hits > 0:
        parts = []
        if critical_hits:
            parts.append(f"{critical_hits} 項標記為關鍵/CPK 尺寸")
        if tight_hits:
            parts.append(f"{tight_hits} 項精密公差 (公差帶 ≤ 0.05 mm)")
        if iso_fit_hits:
            parts.append(f"{iso_fit_hits} 項 ISO 配合公差")
        return (True, "；".join(parts))

    return (False, "")


def _is_thin_sheet_geometry(
    hist_family: str,
    hist_process: str,
    geom_facts: Dict[str, Any],
) -> bool:
    """True when part is thin stamped sheet metal (eligible for <0.05mm burr suggestion)."""
    if hist_process not in {"SHEET_METAL", "COPPER_FORMED"}:
        return False
    bbox = geom_facts.get("bbox_size_mm")
    if bbox and len(bbox) == 3:
        dims = sorted(float(v) for v in bbox if v > 0)
        if len(dims) == 3:
            min_d, max_d = dims[0], dims[2]
            # Thin stamped sheet / formed cover / bracket / copper fin
            if min_d <= 6.0 or (max_d > 0 and (min_d / max_d) <= 0.25):
                return True
            # Still allow formed sheet-metal housings/brackets (e.g., bent flanges make bbox taller)
            if hist_family in {"BRACKET", "COVER", "CASING", "HEATSINK"}:
                return True
            return False
    return hist_family in {"BRACKET", "COVER", "CASING", "HEATSINK", "GENERAL"}


def _evaluate_l1_notes(
    corpus_stats: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Evaluate L1 (Confirmed Company Policy) strictly via cross-family empirical proof."""
    notes: List[Dict[str, Any]] = []
    if not corpus_stats:
        return notes

    global_sec = corpus_stats.get("global") or {}
    total_drawings = int(global_sec.get("total_drawings") or 0)
    global_cats = global_sec.get("categories") or {}
    by_family = corpus_stats.get("by_part_family") or {}

    def _cross_family_support(cat: str) -> Tuple[float, int, int]:
        info = global_cats.get(cat) or {}
        g_cov = float(info.get("coverage_over_all_drawings") or 0.0)
        g_cnt = int(info.get("drawing_count") or 0)
        qualifying_families = 0
        for fam_name, fdata in by_family.items():
            ftot = int(fdata.get("total_drawings") or 0)
            if ftot < L1_MIN_FAMILY_DRAWINGS:
                continue
            fcats = fdata.get("categories") or {}
            fcov = float((fcats.get(cat) or {}).get("coverage_over_all_drawings") or 0.0)
            if fcov >= L1_MIN_GLOBAL_COVERAGE:
                qualifying_families += 1
        return (g_cov, g_cnt, qualifying_families)

    # 1. RoHS / environmental compliance (empirically verified >=80% across >=4 distinct families)
    rohs_cov, rohs_cnt, rohs_fams = _cross_family_support("ROHS_COMPLIANCE")
    if (
        "ROHS_COMPLIANCE" in _L1_ELIGIBLE_CATEGORIES
        and rohs_cov >= L1_MIN_GLOBAL_COVERAGE
        and rohs_fams >= L1_MIN_DISTINCT_FAMILIES
    ):
        notes.append(
            _make_note(
                note_id=_note_id("L1", "ROHS_COMPLIANCE"),
                tier=TIER_L1,
                category="ROHS_COMPLIANCE",
                text="本工件使用材料及製程須符合 RoHS 2.0 及公司環保禁用物質規範。",
                source_type="EMPIRICAL_CORPUS_GLOBAL",
                source_drawing=None,
                applicability_condition=(
                    f"全圖庫實證：跨 {rohs_fams} 類零件覆蓋率達 {rohs_cov * 100:.1f}% "
                    f"({rohs_cnt}/{total_drawings} 張圖，門檻 ≥80% 且 ≥4 類零件)"
                ),
                historical_support_rate=rohs_cov,
                support_drawing_count=rohs_cnt,
                family_total_drawings=total_drawings,
                confirmation_status="CONFIRMED",
                default_include_on_drawing=True,
                editable=True,
                review_reason="",
            )
        )

    # 2. General tolerance table reference (ONLY L1 when empirically proven >=80% across >=4 families)
    gtol_cov, gtol_cnt, gtol_fams = _cross_family_support("GENERAL_TOLERANCE")
    if (
        "GENERAL_TOLERANCE" in _L1_ELIGIBLE_CATEGORIES
        and gtol_cov >= L1_MIN_GLOBAL_COVERAGE
        and gtol_fams >= L1_MIN_DISTINCT_FAMILIES
    ):
        notes.append(
            _make_note(
                note_id=_note_id("L1", "GENERAL_TOLERANCE"),
                tier=TIER_L1,
                category="GENERAL_TOLERANCE",
                text="未註明公差依圖面一般公差表 (ISO 2768-mK) 執行；圖面單位：mm。",
                source_type="EMPIRICAL_CORPUS_GLOBAL",
                source_drawing=None,
                applicability_condition=(
                    f"全圖庫實證：跨 {gtol_fams} 類零件覆蓋率達 {gtol_cov * 100:.1f}% "
                    f"({gtol_cnt}/{total_drawings} 張圖，門檻 ≥80% 且 ≥4 類零件)"
                ),
                historical_support_rate=gtol_cov,
                support_drawing_count=gtol_cnt,
                family_total_drawings=total_drawings,
                confirmation_status="CONFIRMED",
                default_include_on_drawing=True,
                editable=True,
                review_reason="",
            )
        )

    return notes


def _select_l2_bucket(
    corpus_stats: Optional[Dict[str, Any]],
    hist_family: str,
    hist_process: str,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Select the exact `(part_family, material_process)` corpus bucket without cross-process leakage."""
    if not corpus_stats:
        return ("", None)
    buckets = corpus_stats.get("by_part_family_x_material_process") or {}

    exact_key = f"{hist_family}|{hist_process}"
    if exact_key in buckets and int(buckets[exact_key].get("total_drawings") or 0) >= L2_MIN_BUCKET_DRAWINGS:
        return (exact_key, buckets[exact_key])

    # Compatible family aliases ONLY within the SAME confirmed material_process
    family_fallbacks: Dict[str, Tuple[str, ...]] = {
        "BRACKET": ("COVER", "CASING"),
        "COVER": ("BRACKET", "CASING"),
        "CASING": ("COVER", "BRACKET"),
    }
    if hist_process != "UNKNOWN":
        for alt_fam in family_fallbacks.get(hist_family, ()):
            alt_key = f"{alt_fam}|{hist_process}"
            if alt_key in buckets and int(buckets[alt_key].get("total_drawings") or 0) >= L2_MIN_BUCKET_DRAWINGS:
                return (alt_key, buckets[alt_key])
        # Never fall back from a known metal/plastic process to an incompatible UNKNOWN/mixed family bucket!
        return (exact_key, buckets.get(exact_key))

    # When process is UNKNOWN, fall back to by_part_family ONLY if large enough
    by_fam = corpus_stats.get("by_part_family") or {}
    if hist_family in by_fam and int(by_fam[hist_family].get("total_drawings") or 0) >= L2_MIN_BUCKET_DRAWINGS:
        return (f"{hist_family}|*", by_fam[hist_family])
    return (exact_key, None)


def _evaluate_l2_notes(
    corpus_stats: Optional[Dict[str, Any]],
    *,
    hist_family: str,
    hist_process: str,
    verified_grade: Optional[str],
    geom_facts: Dict[str, Any],
    analysis: Optional[Dict[str, Any]],
    selected_tolerances: Optional[Sequence[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Evaluate L2 (Statistically Verified Family/Process Policy) with strict applicability guards."""
    bucket_key, bucket = _select_l2_bucket(corpus_stats, hist_family, hist_process)
    if not bucket:
        return []

    total_dwgs = int(bucket.get("total_drawings") or 0)
    if total_dwgs < L2_MIN_BUCKET_DRAWINGS:
        return []

    cats = bucket.get("categories") or {}
    tpls = bucket.get("top_templates") or []
    notes: List[Dict[str, Any]] = []

    def _cat_support(cat: str) -> Tuple[float, int]:
        c = cats.get(cat) or {}
        return (float(c.get("coverage_over_all_drawings") or 0.0), int(c.get("drawing_count") or 0))

    def _tpl_support(keyword_substrings: Tuple[str, ...]) -> Tuple[float, int]:
        best_cov = 0.0
        best_cnt = 0
        for t in tpls:
            txt = str(t.get("canonical_text") or "").lower()
            if any(k in txt for k in keyword_substrings):
                cov = float(t.get("coverage_over_all_drawings") or 0.0)
                cnt = int(t.get("drawing_count") or 0)
                if cov > best_cov:
                    best_cov, best_cnt = cov, cnt
        return (best_cov, best_cnt)

    def _passes_stat_gate(cov: float, cnt: int) -> bool:
        return cov >= L2_MIN_BUCKET_COVERAGE and cnt >= L2_MIN_BUCKET_DRAWINGS

    # 1. Dynamic balancing (ISO 1940 G6.3): STRICTLY rotational impellers only!
    is_rotational_impeller = hist_family == "BLADE_IMPELLER"
    if is_rotational_impeller:
        cov, cnt = _cat_support("BALANCING_DYNAMIC")
        if _passes_stat_gate(cov, cnt):
            notes.append(
                _make_note(
                    note_id=_note_id("L2", bucket_key, "BALANCING_DYNAMIC"),
                    tier=TIER_L2,
                    category="BALANCING_DYNAMIC",
                    text="動平衡建議：須符合 ISO 1940 平衡質量等級 G6.3 之規範（平衡轉速請依設計規格確認）。",
                    source_type="EMPIRICAL_CORPUS_FAMILY",
                    source_drawing=None,
                    applicability_condition=(
                        f"條件：旋轉葉輪類 ({bucket_key}) 且歷史支持度 {cov * 100:.1f}% ({cnt}/{total_dwgs})"
                    ),
                    historical_support_rate=cov,
                    support_drawing_count=cnt,
                    family_total_drawings=total_dwgs,
                    confirmation_status="NEEDS_ENGINEER_CONFIRMATION",
                    default_include_on_drawing=False,
                    editable=True,
                    review_reason="動平衡等級與測試轉速屬族群製程建議，須由工程師確認後才可放行出圖。",
                )
            )

    # 2. Plastic injection molding process rules: STRICTLY PLASTIC_INJECTION only!
    if hist_process == "PLASTIC_INJECTION":
        cov, cnt = _cat_support("DRAFT_MOLD_INJECTION")
        if _passes_stat_gate(cov, cnt):
            notes.append(
                _make_note(
                    note_id=_note_id("L2", bucket_key, "DRAFT_MOLD_INJECTION"),
                    tier=TIER_L2,
                    category="DRAFT_MOLD_INJECTION",
                    text="射出成型建議：射出不得添加次料；開修模所有標註尺寸須執行每模穴首件尺寸量測 (FAI)。",
                    source_type="EMPIRICAL_CORPUS_FAMILY",
                    source_drawing=None,
                    applicability_condition=(
                        f"條件：塑膠射出製程 ({bucket_key}) 且歷史支持度 {cov * 100:.1f}% ({cnt}/{total_dwgs})"
                    ),
                    historical_support_rate=cov,
                    support_drawing_count=cnt,
                    family_total_drawings=total_dwgs,
                    confirmation_status="NEEDS_ENGINEER_CONFIRMATION",
                    default_include_on_drawing=False,
                    editable=True,
                    review_reason="射出次料與模穴首件要求須由工程師確認模具與客供規範。",
                )
            )

    # 3. Heat treatment / surface hardness: STRICTLY metal shafts / turned steel / steel brackets!
    is_steel_family = (
        hist_process == "STEEL_TURNED"
        or (hist_process == "SHEET_METAL" and hist_family in {"BRACKET", "COVER", "CASING"})
        or (verified_grade in {"SUS420J2", "S45C", "SK5", "SUM24L"})
    )
    if is_steel_family and hist_process != "PLASTIC_INJECTION":
        cov, cnt = _cat_support("HEAT_TREATMENT_HARDNESS")
        if _passes_stat_gate(cov, cnt):
            if hist_family == "SHAFT" and hist_process == "STEEL_TURNED":
                ht_text = "熱處理與硬度建議：軸心熱處理後表面硬度建議檢驗（歷史常見 HV550~650，請確認實際硬度規範）。"
            else:
                ht_text = "硬度檢驗建議：若本件指定熱處理或彈片鋼材，供應商須提供硬度檢驗報告（請確認硬度規範）。"
            notes.append(
                _make_note(
                    note_id=_note_id("L2", bucket_key, "HEAT_TREATMENT_HARDNESS"),
                    tier=TIER_L2,
                    category="HEAT_TREATMENT_HARDNESS",
                    text=ht_text,
                    source_type="EMPIRICAL_CORPUS_FAMILY",
                    source_drawing=None,
                    applicability_condition=(
                        f"條件：鋼材/軸心類金屬件 ({bucket_key}) 且歷史支持度 {cov * 100:.1f}% ({cnt}/{total_dwgs})"
                    ),
                    historical_support_rate=cov,
                    support_drawing_count=cnt,
                    family_total_drawings=total_dwgs,
                    confirmation_status="NEEDS_ENGINEER_CONFIRMATION",
                    default_include_on_drawing=False,
                    editable=True,
                    review_reason="硬度值與熱處理要求隨材質牌號而異，須由工程師確認。",
                )
            )

    # 4. Salt-spray corrosion test: STRICTLY turned steel shafts!
    if hist_family == "SHAFT" and (hist_process == "STEEL_TURNED" or verified_grade in {"SUS420J2", "S45C"}):
        ss_cov, ss_cnt = _tpl_support(("鹽水噴霧", "鹽霧", "salt spray"))
        if not _passes_stat_gate(ss_cov, ss_cnt):
            # Also check SURFACE_FINISH_TREATMENT if corpus recorded salt spray under that category
            sf_cov, sf_cnt = _cat_support("SURFACE_FINISH_TREATMENT")
            if _passes_stat_gate(sf_cov, sf_cnt) and ss_cnt > 0:
                ss_cov, ss_cnt = sf_cov, sf_cnt
        if _passes_stat_gate(ss_cov, ss_cnt):
            notes.append(
                _make_note(
                    note_id=_note_id("L2", bucket_key, "SALT_SPRAY"),
                    tier=TIER_L2,
                    category="SURFACE_FINISH_TREATMENT",
                    text="防鏽耐蝕建議：鹽水噴霧試驗建議 ≥ 8 小時無鏽蝕（請確認實際耐蝕標準與測試條件）。",
                    source_type="EMPIRICAL_CORPUS_FAMILY",
                    source_drawing=None,
                    applicability_condition=(
                        f"條件：金屬車削軸心 ({bucket_key}) 且歷史支持度 {ss_cov * 100:.1f}% ({ss_cnt}/{total_dwgs})"
                    ),
                    historical_support_rate=ss_cov,
                    support_drawing_count=ss_cnt,
                    family_total_drawings=total_dwgs,
                    confirmation_status="NEEDS_ENGINEER_CONFIRMATION",
                    default_include_on_drawing=False,
                    editable=True,
                    review_reason="鹽霧測試時數須依環境等級與客戶規格由工程師確認。",
                )
            )

    # 5. Sheet-metal burr < 0.05 mm vs turned-metal deburr/sharp-edge removal
    if _is_thin_sheet_geometry(hist_family, hist_process, geom_facts):
        cov, cnt = _cat_support("DEBURR_SHARP_EDGE")
        if _passes_stat_gate(cov, cnt):
            notes.append(
                _make_note(
                    note_id=_note_id("L2", bucket_key, "DEBURR_SHEET_METAL"),
                    tier=TIER_L2,
                    category="DEBURR_SHARP_EDGE",
                    text="沖壓去毛邊建議：外形毛邊須小於 0.05 mm，內部破孔不可有毛邊並去除所有銳角。",
                    source_type="EMPIRICAL_CORPUS_FAMILY",
                    source_drawing=None,
                    applicability_condition=(
                        f"條件：薄板沖壓金屬件 ({bucket_key}) 且歷史支持度 {cov * 100:.1f}% ({cnt}/{total_dwgs})"
                    ),
                    historical_support_rate=cov,
                    support_drawing_count=cnt,
                    family_total_drawings=total_dwgs,
                    confirmation_status="NEEDS_ENGINEER_CONFIRMATION",
                    default_include_on_drawing=False,
                    editable=True,
                    review_reason="沖壓毛邊上限與毛邊方向須由工程師確認。",
                )
            )
    elif hist_process in {"STEEL_TURNED", "BRASS_TURNED", "ALUMINUM_CNC", "DIE_CAST_AL"}:
        cov, cnt = _cat_support("DEBURR_SHARP_EDGE")
        if _passes_stat_gate(cov, cnt):
            notes.append(
                _make_note(
                    note_id=_note_id("L2", bucket_key, "DEBURR_MACHINED"),
                    tier=TIER_L2,
                    category="DEBURR_SHARP_EDGE",
                    text="機加工去毛刺建議：去除所有銳角與加工毛刺，外觀不得有刮傷或碰傷。",
                    source_type="EMPIRICAL_CORPUS_FAMILY",
                    source_drawing=None,
                    applicability_condition=(
                        f"條件：金屬切削/壓鑄件 ({bucket_key}) 且歷史支持度 {cov * 100:.1f}% ({cnt}/{total_dwgs})"
                    ),
                    historical_support_rate=cov,
                    support_drawing_count=cnt,
                    family_total_drawings=total_dwgs,
                    confirmation_status="NEEDS_ENGINEER_CONFIRMATION",
                    default_include_on_drawing=False,
                    editable=True,
                    review_reason="倒鈍與外觀檢驗條件須由工程師確認。",
                )
            )

    # 6. CPK / FAI critical dimension inspection: ONLY when explicit tight/critical tolerances exist!
    has_tight, tight_reason = _has_explicit_tight_or_critical_tolerances(analysis, selected_tolerances)
    if has_tight:
        cov, cnt = _cat_support("CPK_FAI_CRITICAL")
        if _passes_stat_gate(cov, cnt):
            notes.append(
                _make_note(
                    note_id=_note_id("L2", bucket_key, "CPK_FAI_CRITICAL"),
                    tier=TIER_L2,
                    category="CPK_FAI_CRITICAL",
                    text="關鍵尺寸管制建議：已標註之精密/關鍵尺寸建議依進料檢驗標準執行製程能力 (CP/CPK) 及首件量測 (FAI)。",
                    source_type="EMPIRICAL_CORPUS_FAMILY",
                    source_drawing=None,
                    applicability_condition=(
                        f"條件：偵測到明確緊公差/關鍵尺寸 ({tight_reason}) 且族群 ({bucket_key}) 支持度 "
                        f"{cov * 100:.1f}% ({cnt}/{total_dwgs})"
                    ),
                    historical_support_rate=cov,
                    support_drawing_count=cnt,
                    family_total_drawings=total_dwgs,
                    confirmation_status="NEEDS_ENGINEER_CONFIRMATION",
                    default_include_on_drawing=False,
                    editable=True,
                    review_reason="CPK 管制項目與基準面須由工程師確認指定尺寸編號。",
                )
            )

    # 7. Copper/thermal soldering & cleanliness: STRICTLY HEATSINK / ASSEMBLY thermal metal parts
    if hist_family in {"HEATSINK", "ASSEMBLY"} and hist_process in {"COPPER_FORMED", "ALUMINUM_CNC", "DIE_CAST_AL"}:
        cov, cnt = _cat_support("THERMAL_SOLDER_BRAZING")
        if _passes_stat_gate(cov, cnt):
            notes.append(
                _make_note(
                    note_id=_note_id("L2", bucket_key, "THERMAL_SOLDER_BRAZING"),
                    tier=TIER_L2,
                    category="THERMAL_SOLDER_BRAZING",
                    text="散熱焊接與防氧化建議：焊接後表面不得有錫珠或助焊劑殘留，包裝儲運須防氧化與防撞保護。",
                    source_type="EMPIRICAL_CORPUS_FAMILY",
                    source_drawing=None,
                    applicability_condition=(
                        f"條件：金屬散熱件 ({bucket_key}) 且歷史支持度 {cov * 100:.1f}% ({cnt}/{total_dwgs})"
                    ),
                    historical_support_rate=cov,
                    support_drawing_count=cnt,
                    family_total_drawings=total_dwgs,
                    confirmation_status="NEEDS_ENGINEER_CONFIRMATION",
                    default_include_on_drawing=False,
                    editable=True,
                    review_reason="焊接與防氧化包裝要求須依實際製程由工程師確認。",
                )
            )

    # 8. Brass turned cleaning / anti-oxidation packaging
    if hist_process == "BRASS_TURNED":
        cov, cnt = _cat_support("CLEANLINESS_PACKAGING")
        if _passes_stat_gate(cov, cnt):
            notes.append(
                _make_note(
                    note_id=_note_id("L2", bucket_key, "CLEANLINESS_BRASS"),
                    tier=TIER_L2,
                    category="CLEANLINESS_PACKAGING",
                    text="清潔防氧化建議：加工後建議以輕油清洗晾乾後包裝，防止銅件氧化變色。",
                    source_type="EMPIRICAL_CORPUS_FAMILY",
                    source_drawing=None,
                    applicability_condition=(
                        f"條件：車削黃銅件 ({bucket_key}) 且歷史支持度 {cov * 100:.1f}% ({cnt}/{total_dwgs})"
                    ),
                    historical_support_rate=cov,
                    support_drawing_count=cnt,
                    family_total_drawings=total_dwgs,
                    confirmation_status="NEEDS_ENGINEER_CONFIRMATION",
                    default_include_on_drawing=False,
                    editable=True,
                    review_reason="清洗方式與防氧化包裝規範須由工程師確認。",
                )
            )

    return notes


def _evaluate_l3_and_mass_notes(
    geom_facts: Dict[str, Any],
    *,
    material_grade: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Build L3 (3D-verified geometry) notes and enforce the STRICT mass/weight guardrail."""
    l3_notes: List[Dict[str, Any]] = []
    l4_notes: List[Dict[str, Any]] = []
    mass_info: Optional[Dict[str, Any]] = None

    bbox = geom_facts.get("bbox_size_mm")
    if bbox and len(bbox) == 3 and all(v > 0 for v in bbox):
        sx, sy, sz = float(bbox[0]), float(bbox[1]), float(bbox[2])
        l3_notes.append(
            _make_note(
                note_id=_note_id("L3", "BBOX", f"{sx:.2f}x{sy:.2f}x{sz:.2f}"),
                tier=TIER_L3,
                category="GEOMETRY_ENVELOPE_3D",
                text=f"3D 參考包絡尺寸: {sx:.2f} × {sy:.2f} × {sz:.2f} mm (X×Y×Z)。",
                source_type="BREP_3D_GEOMETRY",
                source_drawing=None,
                applicability_condition="由 OpenCASCADE 3D B-Rep Bnd_Box 直接量測驗證",
                historical_support_rate=None,
                support_drawing_count=None,
                family_total_drawings=None,
                confirmation_status="AUTO_VERIFIED",
                default_include_on_drawing=True,
                editable=False,
            )
        )

    vol_cm3 = geom_facts.get("volume_cm3")
    if vol_cm3 is not None and float(vol_cm3) > 0:
        v_cm3 = float(vol_cm3)
        l3_notes.append(
            _make_note(
                note_id=_note_id("L3", "VOLUME", f"{v_cm3:.4f}"),
                tier=TIER_L3,
                category="GEOMETRY_VOLUME_3D",
                text=f"3D 實體體積: {v_cm3:.3f} cm³。",
                source_type="BREP_3D_GEOMETRY",
                source_drawing=None,
                applicability_condition="由 OpenCASCADE GProp_GProps 實體體積積分直接計算",
                historical_support_rate=None,
                support_drawing_count=None,
                family_total_drawings=None,
                confirmation_status="AUTO_VERIFIED",
                default_include_on_drawing=True,
                editable=False,
            )
        )

        resolved_mat = resolve_verified_material_density(material_grade)
        if resolved_mat is not None:
            canon_grade, rho = resolved_mat
            mass_g = round(v_cm3 * rho, 2)
            mass_info = {
                "status": "ESTIMATED_3D_VERIFIED",
                "material_grade": canon_grade,
                "density_g_cm3": rho,
                "volume_cm3": round(v_cm3, 4),
                "estimated_mass_g": mass_g,
            }
            l3_notes.append(
                _make_note(
                    note_id=_note_id("L3", "MASS", canon_grade, f"{mass_g:.2f}"),
                    tier=TIER_L3,
                    category="MASS_ESTIMATE_3D",
                    text=(
                        f"參考重量: {mass_g:.2f} g "
                        f"[3D估算，依 {canon_grade} 密度 {rho:.2f} g/cm³]"
                    ),
                    source_type="BREP_3D_GEOMETRY",
                    source_drawing=None,
                    applicability_condition=(
                        f"已明確確認材質牌號 {canon_grade} 並對應經驗證工程密度表 ({rho:.2f} g/cm³)"
                    ),
                    historical_support_rate=None,
                    support_drawing_count=None,
                    family_total_drawings=None,
                    confirmation_status="AUTO_VERIFIED",
                    default_include_on_drawing=True,
                    editable=False,
                )
            )
        else:
            # STRICT GUARDRAIL: NEVER output a concrete weight when material is unconfirmed!
            mass_info = {
                "status": "PENDING_MATERIAL_CONFIRMATION",
                "material_grade": str(material_grade or "UNSPECIFIED"),
                "density_g_cm3": None,
                "volume_cm3": round(v_cm3, 4),
                "estimated_mass_g": None,
            }
            l4_notes.append(
                _make_note(
                    note_id=_note_id("L4", "MASS_UNVERIFIED", str(material_grade or "UNKNOWN")),
                    tier=TIER_L4,
                    category="MASS_UNVERIFIED_MATERIAL",
                    text="重量: [材質未確認，請確認材質密度後填入]",
                    source_type="MISSING_REQUIRED_SPEC",
                    source_drawing=None,
                    applicability_condition=(
                        f"3D 體積已測得 {v_cm3:.3f} cm³，但材質 ({material_grade or 'UNSPECIFIED'}) "
                        "未確認或不在驗證密度表中，禁止估算具體重量"
                    ),
                    historical_support_rate=None,
                    support_drawing_count=None,
                    family_total_drawings=None,
                    confirmation_status="PENDING_ENGINEER_REVIEW",
                    default_include_on_drawing=False,
                    editable=True,
                    review_reason="未指定經驗證之材質牌號與密度，嚴禁自動推估重量數值；請工程師確認材質後補填。",
                )
            )
    elif resolve_verified_material_density(material_grade) is None:
        # Even without volume, flag missing material weight confirmation cleanly as L4
        mass_info = {
            "status": "PENDING_MATERIAL_CONFIRMATION",
            "material_grade": str(material_grade or "UNSPECIFIED"),
            "density_g_cm3": None,
            "volume_cm3": None,
            "estimated_mass_g": None,
        }
        l4_notes.append(
            _make_note(
                note_id=_note_id("L4", "MASS_UNVERIFIED_NOVOL"),
                tier=TIER_L4,
                category="MASS_UNVERIFIED_MATERIAL",
                text="重量: [材質未確認，請確認材質密度後填入]",
                source_type="MISSING_REQUIRED_SPEC",
                source_drawing=None,
                applicability_condition="尚未確認材質牌號與密度，禁止輸出具體重量",
                historical_support_rate=None,
                support_drawing_count=None,
                family_total_drawings=None,
                confirmation_status="PENDING_ENGINEER_REVIEW",
                default_include_on_drawing=False,
                editable=True,
                review_reason="材質未確認，請工程師選定材質牌號後計算重量。",
            )
        )

    # Hole pattern counts
    for hole_pat in geom_facts.get("hole_patterns") or []:
        cnt = int(hole_pat["count"])
        dia = float(hole_pat["diameter_mm"])
        pkind = str(hole_pat["pattern_kind"])
        l3_notes.append(
            _make_note(
                note_id=_note_id("L3", "HOLE_PAT", pkind, str(cnt), f"{dia:.2f}"),
                tier=TIER_L3,
                category="GEOMETRY_HOLE_PATTERN_3D",
                text=f"3D 偵測孔群: {cnt}×Ø{dia:.2f} mm ({pkind})。",
                source_type="BREP_3D_GEOMETRY",
                source_drawing=None,
                applicability_condition="由 3D B-Rep AAG 孔群特徵直接驗證",
                historical_support_rate=None,
                support_drawing_count=None,
                family_total_drawings=None,
                confirmation_status="AUTO_VERIFIED",
                default_include_on_drawing=True,
                editable=False,
            )
        )

    # Blade / radial slot counts
    blade_count = geom_facts.get("blade_count")
    if blade_count is not None and int(blade_count) >= 2:
        l3_notes.append(
            _make_note(
                note_id=_note_id("L3", "BLADE_COUNT", str(blade_count)),
                tier=TIER_L3,
                category="GEOMETRY_RADIAL_PATTERN_3D",
                text=f"3D 偵測葉片/徑向陣列數: {int(blade_count)} 片。",
                source_type="BREP_3D_GEOMETRY",
                source_drawing=None,
                applicability_condition="由 3D 葉輪幾何分類直接驗證",
                historical_support_rate=None,
                support_drawing_count=None,
                family_total_drawings=None,
                confirmation_status="AUTO_VERIFIED",
                default_include_on_drawing=True,
                editable=False,
            )
        )
    else:
        for rp in geom_facts.get("radial_patterns") or []:
            cnt = int(rp.get("count") or 0)
            ang = float(rp.get("angle_deg") or 0.0)
            if cnt >= 2:
                l3_notes.append(
                    _make_note(
                        note_id=_note_id("L3", "RADIAL_PAT", str(cnt), f"{ang:.2f}"),
                        tier=TIER_L3,
                        category="GEOMETRY_RADIAL_PATTERN_3D",
                        text=f"3D 偵測徑向槽/陣列特徵: {cnt} 處（角度 {ang:.2f}°）。",
                        source_type="BREP_3D_GEOMETRY",
                        source_drawing=None,
                        applicability_condition="由 3D B-Rep 徑向槽角度特徵直接驗證",
                        historical_support_rate=None,
                        support_drawing_count=None,
                        family_total_drawings=None,
                        confirmation_status="AUTO_VERIFIED",
                        default_include_on_drawing=True,
                        editable=False,
                    )
                )

    return l3_notes, l4_notes, mass_info


def _sanitize_reference_note_for_l4(raw_text: str) -> Tuple[str, List[str]]:
    """Sanitize a reference drawing clause into a safe L4 pending-review template.

    Guarantees that NO legacy part numbers, internal spec doc IDs, raw company
    names, or unverified concrete weight/test specs slip through unmodified.
    """
    reasons: List[str] = []
    txt = str(raw_text or "").strip()
    if not txt:
        return ("", reasons)

    # 1. Legacy part numbers (embedded inserts, shafts, housings, fans)
    if _RE_PART_NO.search(txt):
        reasons.append("含歷史圖面舊料號，禁止未經確認沿用")
        txt = _RE_PART_NO.sub("[請確認對應料號]", txt)

    # 2. Internal spec doc IDs
    if _RE_INTERNAL_SPEC_DOC.search(txt):
        reasons.append("含歷史內部規範編號，須確認現行適用版本")
        txt = _RE_INTERNAL_SPEC_DOC.sub("[請確認適用規範編號]", txt)

    # 3. Company names / paths / emails via BomStore structural redactor
    redacted = redact_sensitive_note_text(txt)
    if redacted != txt or any(tok in redacted for tok in ("<COMPANY>", "<COMPANY_SPEC>", "<PART_NO>", "<EMAIL>", "<PATH>")):
        if "<PART_NO>" in redacted and "含歷史圖面舊料號，禁止未經確認沿用" not in reasons:
            reasons.append("含歷史圖面舊料號，禁止未經確認沿用")
        if "<COMPANY_SPEC>" in redacted and "含歷史內部規範編號，須確認現行適用版本" not in reasons:
            reasons.append("含歷史內部規範編號，須確認現行適用版本")
        if "<COMPANY>" in redacted:
            reasons.append("含歷史公司/客戶名稱，須確認適用性")
        if "<EMAIL>" in redacted:
            reasons.append("含聯絡 Email 資訊，已自動去敏")
        if "<PATH>" in redacted:
            reasons.append("含本機檔案路徑，已自動去敏")
        txt = (
            redacted.replace("<PART_NO>", "[請確認對應料號]")
            .replace("<COMPANY_SPEC>", "[請確認適用規範編號]")
            .replace("<COMPANY>", "[請確認公司/客戶名稱]")
            .replace("<EMAIL>", "[請確認聯絡資訊]")
            .replace("<PATH>", "[請確認檔案路徑]")
        )

    # 4. Concrete historical weight -> replace with safe placeholder
    if _RE_WEIGHT_TEXT.search(txt):
        reasons.append("含歷史圖面重量數值，不得直接複製至新件")
        txt = _RE_WEIGHT_TEXT.sub("重量: [請確認材質與實測重量]", txt)

    # 5. Customer-specific resin/material grades (includes % glass-fiber grades e.g. PBT+30%GF)
    if _RE_RESIN_GRADE_SPECIFIC.search(txt):
        reasons.append("含歷史指定材質/樹脂牌號，須由工程師確認新件材料規格")
        txt = _RE_RESIN_GRADE_SPECIFIC.sub("材料: [請確認新件指定材質牌號]", txt)

    # 6. Flammability ratings (UL94V-0 / 94V-0) & CJK-adjacent safety marks BEFORE numeric test parser
    if _RE_MARKING_LOT.search(txt) or _RE_FLAMMABILITY_UL94.search(txt) or _RE_SAFETY_MARK_TOKEN.search(txt):
        reasons.append("含模穴/批號/條碼/安規標誌要求，須由工程師確認核准內容")
        txt = _RE_FLAMMABILITY_UL94.sub("[請確認防火等級]", txt)
        txt = _RE_SAFETY_MARK_TOKEN.sub("[請確認安規標誌]", txt)

    # 7. Unverified pull-out / RPM / thermal warpage / hipot test targets
    if _RE_TEST_QUANT.search(txt):
        reasons.append("含未驗證之量化測試/拉力/轉速/耐壓指標，須由工程師確認")
        txt = _RE_TEST_QUANT_NUM.sub("[請確認測試規格值]", txt)

    txt = re.sub(r"\s+", " ", txt).strip()
    return (txt, reasons)


def _evaluate_reference_drawing_l4_notes(
    reference_drawing_file: Optional[str],
    *,
    historical_db_path: Optional[str | Path],
    reference_notes_override: Optional[Sequence[Dict[str, Any] | str]] = None,
) -> List[Dict[str, Any]]:
    """Extract & sanitize reference-drawing clauses requiring engineer review (L4)."""
    raw_items: List[Dict[str, Any]] = []
    if reference_notes_override is not None:
        for idx, it in enumerate(reference_notes_override, start=1):
            if isinstance(it, str):
                raw_items.append({"item_index": idx, "clean_text": it, "note_category": classify_note_category(it)})
            elif isinstance(it, dict):
                raw_items.append(it)
    elif reference_drawing_file:
        db_path = Path(historical_db_path) if historical_db_path else _default_hist_db_path()
        if db_path.is_file():
            try:
                store = BomAndNotesStoreV4(db_path)
                raw_items = store.get_drawing_notes(str(reference_drawing_file))
            except Exception:
                raw_items = []

    l4_notes: List[Dict[str, Any]] = []
    seen_texts: Set[str] = set()

    for idx, item in enumerate(raw_items, start=1):
        clean_text = str(item.get("clean_text") or item.get("text") or "").strip()
        if not clean_text or len(clean_text) < 3:
            continue
        cat = str(item.get("note_category") or classify_note_category(clean_text))
        # Skip boilerplate RoHS / generic tolerance clauses already governed by L1
        if cat in {"ROHS_COMPLIANCE", "GENERAL_TOLERANCE"} and not _RE_PART_NO.search(clean_text):
            continue

        sanitized_text, reasons = _sanitize_reference_note_for_l4(clean_text)
        # Only quarantine reference clauses with legacy/unverified risk signals OR unverified specific specs
        is_risk_category = cat in {
            "MARKING_LOT_LABEL",
            "PRESS_FIT_STRENGTH",
            "INSULATION_HIPOT_ELECTRICAL",
            "MATERIAL_SPEC",
            "OTHER_ENGINEERING_NOTE",
            "THERMAL_SOLDER_BRAZING",
            "FLATNESS_WARPAGE_GDNT",
        }
        if not reasons and not is_risk_category:
            continue
        if not reasons:
            reasons.append("來自參考歷史圖面之特定技術條款，須經工程師確認新件適用性")
            sanitized_text = f"[請確認適用性] {sanitized_text}"

        dedup_key = sanitized_text.lower()
        if dedup_key in seen_texts:
            continue
        seen_texts.add(dedup_key)

        l4_notes.append(
            _make_note(
                note_id=_note_id("L4", str(reference_drawing_file or "REF"), str(idx), sanitized_text),
                tier=TIER_L4,
                category=cat,
                text=sanitized_text,
                source_type="REFERENCE_DRAWING_SANITIZED",
                source_drawing=str(reference_drawing_file) if reference_drawing_file else None,
                applicability_condition=(
                    f"參考圖面 ({reference_drawing_file or 'supplied'}) 條款已自動去敏/隔離，未確認前禁止寫入新圖"
                ),
                historical_support_rate=None,
                support_drawing_count=None,
                family_total_drawings=None,
                confirmation_status="PENDING_ENGINEER_REVIEW",
                default_include_on_drawing=False,
                editable=True,
                review_reason="；".join(dict.fromkeys(reasons)),
            )
        )

    return l4_notes


def generate_structured_engineering_notes(
    shape: Any = None,
    aag: Any = None,
    analysis: Optional[Dict[str, Any]] = None,
    *,
    reference_drawing_file: Optional[str] = None,
    material_process: str = "UNSPECIFIED",
    material_grade: Optional[str] = None,
    part_family: Optional[str] = None,
    selected_tolerances: Optional[Sequence[Dict[str, Any]]] = None,
    historical_db_path: Optional[str | Path] = None,
    corpus_stats_path: Optional[str | Path] = None,
    corpus_stats_override: Optional[Dict[str, Any]] = None,
    reference_notes_override: Optional[Sequence[Dict[str, Any] | str]] = None,
) -> Dict[str, Any]:
    """Generate strict 4-tier evidence-backed engineering notes with full provenance."""
    corpus_stats = (
        corpus_stats_override
        if corpus_stats_override is not None
        else load_notes_corpus_stats(corpus_stats_path)
    )

    # Resolve part_family & material_process cleanly
    raw_fam = part_family
    if not raw_fam and isinstance(analysis, dict):
        raw_fam = str((analysis.get("classification") or {}).get("part_family") or "")
    hist_family = _AAG_FAMILY_MAP.get(str(raw_fam or "GENERAL").strip().upper(), "GENERAL")

    resolved_mat = resolve_verified_material_density(material_grade)
    verified_grade = resolved_mat[0] if resolved_mat else None

    raw_proc = str(material_process or "UNSPECIFIED").strip().upper()
    hist_process = _PROCESS_MAP.get(raw_proc, raw_proc if raw_proc else "UNKNOWN")
    if hist_process == "UNKNOWN" and verified_grade:
        hist_process = _MATERIAL_GRADE_TO_PROCESS.get(verified_grade, "UNKNOWN")

    geom_facts = _compute_3d_geometry_facts(shape, aag, analysis)

    l1_notes = _evaluate_l1_notes(corpus_stats)
    l2_notes = _evaluate_l2_notes(
        corpus_stats,
        hist_family=hist_family,
        hist_process=hist_process,
        verified_grade=verified_grade,
        geom_facts=geom_facts,
        analysis=analysis,
        selected_tolerances=selected_tolerances,
    )
    l3_notes, mass_l4_notes, mass_info = _evaluate_l3_and_mass_notes(
        geom_facts,
        material_grade=material_grade,
    )
    ref_l4_notes = _evaluate_reference_drawing_l4_notes(
        reference_drawing_file,
        historical_db_path=historical_db_path,
        reference_notes_override=reference_notes_override,
    )
    l4_notes = mass_l4_notes + ref_l4_notes

    all_notes = l1_notes + l3_notes + l2_notes + l4_notes
    tier_counts = {
        TIER_L1: len(l1_notes),
        TIER_L2: len(l2_notes),
        TIER_L3: len(l3_notes),
        TIER_L4: len(l4_notes),
    }

    return {
        "schema_version": "v4.engineering_notes.1.0",
        "context": {
            "part_family": hist_family,
            "material_process": hist_process,
            "material_grade_input": material_grade,
            "material_grade_verified": verified_grade,
            "reference_drawing_file": reference_drawing_file,
            "corpus_stats_loaded": corpus_stats is not None,
        },
        "geometry_facts_3d": geom_facts,
        "mass_estimate": mass_info,
        "tier_counts": tier_counts,
        "tiers": {
            TIER_L1: l1_notes,
            TIER_L2: l2_notes,
            TIER_L3: l3_notes,
            TIER_L4: l4_notes,
        },
        "notes": all_notes,
        "default_drawing_notes": filter_confirmed_notes_for_drawing(all_notes),
        "governance": {
            "l1_forbidden_categories": sorted(L1_FORBIDDEN_CATEGORIES),
            "requires_engineer_confirmation_tiers": [TIER_L2, TIER_L4],
            "unconfirmed_mass_blocked": bool(mass_info and mass_info.get("estimated_mass_g") is None),
        },
    }


def filter_confirmed_notes_for_drawing(
    structured_notes: Dict[str, Any] | Sequence[Dict[str, Any]],
    confirmed_ids: Optional[Iterable[str]] = None,
    *,
    excluded_ids: Optional[Iterable[str]] = None,
    edited_texts: Optional[Dict[str, str]] = None,
) -> List[str]:
    """Return ONLY drawing-approved note strings: L1, L3, and explicitly confirmed L2/L4.

    Unconfirmed L2 suggestions and unconfirmed L4 pending-review items are
    strictly excluded from final DXF rendering.
    """
    if isinstance(structured_notes, dict):
        items = list(structured_notes.get("notes") or [])
    else:
        items = list(structured_notes or [])

    confirmed_set = {str(x) for x in (confirmed_ids or ())}
    excluded_set = {str(x) for x in (excluded_ids or ())}
    edits = dict(edited_texts or {})

    out: List[str] = []
    seen: Set[str] = set()
    for n in items:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("note_id") or "")
        if nid and nid in excluded_set:
            continue
        tier = str(n.get("tier") or "").upper()
        status = str(n.get("confirmation_status") or "").upper()

        allowed = False
        if tier in {TIER_L1, TIER_L3}:
            allowed = True
        elif tier in {TIER_L2, TIER_L4}:
            allowed = (nid in confirmed_set) or (status == "CONFIRMED")

        if not allowed:
            continue

        text = str(edits.get(nid, n.get("text") or "")).strip()
        if not text:
            continue
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out
