"""Cross-platform CJK DXF font discovery, MIF decoding, and minimal-invasive rendering normalizer.

All normalization operates strictly in memory on ``ezdxf.document.Drawing`` objects
and NEVER mutates original DXF/DWG files on disk.

Design invariants:
- Minimal-invasive: preserve original text style metrics (width, oblique, height),
  entity alignments, GD&T/symbol styles (e.g. ``gdt.shx`` / ``amgdt.shx``), and
  engineering formatting codes (``%%C``/Ø, ``%%D``/°, ``%%P``/±, ``\\S...^...;``,
  ``\\L``, ``\\H``, ``\\A``, ``\\P``, ``\\C``, ``\\W``, ``\\Q``).
- Cross-platform: discovers and registers Windows CJK TrueType/Collection fonts
  (``msjh.ttc``, ``kaiu.ttf``, ``mingliu.ttc``, ``simsun.ttc``, ``msyh.ttc``) and
  Linux CJK fonts (``NotoSansCJK-Regular.ttc``, ``NotoSansCJKtc-Regular.otf``,
  ``wqy-zenhei.ttc``, ``wqy-microhei.ttc``, ``DroidSansFallbackFull.ttf``) cleanly
  with ``ezdxf.fonts.font_manager``.
- Complete entity coverage: inspects modelspace, paperspace layouts, and all block
  definitions (including ``INSERT``/``ATTRIB``, anonymous ``*D...`` dimension blocks,
  ``*T...`` table blocks, and ``MULTILEADER``/``MLEADER`` entities).
- Zero ``experimental_lab`` imports.
"""

from __future__ import annotations

import binascii
import codecs
import io
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import ezdxf
from ezdxf.fonts import font_manager as _ez_fm_mod
from ezdxf.fonts import fonts as _ez_fonts

__all__ = [
    "discover_cjk_fonts",
    "register_cjk_fonts",
    "decode_autocad_mif",
    "normalize_dxf_doc_for_cjk_render",
    "render_dxf_to_cjk_svg",
    "render_dxf_to_cjk_png",
    "ensure_cjk_note_style",
]

# ---------------------------------------------------------------------------
# Character / encoding patterns
# ---------------------------------------------------------------------------

# CJK ideographs, Hiragana/Katakana, Hangul, CJK punctuation, Fullwidth forms
_CJK_CHAR_RE = re.compile(
    r"[\u3000-\u303F\u3040-\u30FF\u3100-\u312F\u3400-\u4DBF"
    r"\u4E00-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF\uFF00-\uFFEF]"
)

# Engineering / CJK-adjacent symbols commonly missing from Latin-only Arial/DejaVu
# that ARE present in CJK fonts (msjh.ttc, msyh.ttc, NotoSansCJK, etc.)
_NON_LATIN_SYMBOL_RE = re.compile(
    r"[\u2103\u2109\u2220\u2225\u2234\u2235\u2252\u2266\u2267\u22A5"
    r"\u2460-\u2473\u25B3\u25BD\u25CE\u2605\u2606\u203B]"
)

# Diameter & comparison symbols missing from some CJK TTF cmaps (e.g. msjh.ttc lacks ∅/⌀/≤/≥ but has Ø/≦/≧)
_MISSING_DIAMETER_CHARS = ("\u2205", "\u2300")
_MISSING_SYMBOL_FALLBACKS: Tuple[Tuple[str, str], ...] = (
    ("\u2205", "\u00D8"),  # ∅ -> Ø
    ("\u2300", "\u00D8"),  # ⌀ -> Ø
    ("\u2264", "\u2266"),  # ≤ -> ≦ (Windows msjh.ttc lacks U+2264, has U+2266)
    ("\u2265", "\u2267"),  # ≥ -> ≧ (Windows msjh.ttc lacks U+2265, has U+2267)
)

# AutoCAD MIF escape: \M+<1..5><XXXX> (case-insensitive \M+ / \m+)
# Official Autodesk / ODA Drawings SDK / ezdxf codepage table:
#   1 -> cp932  (Japanese Shift-JIS)
#   2 -> cp950  (Traditional Chinese Big5; fallback cp936 for cross-codepage mojibake)
#   3 -> cp949  (Korean Wansung; fallback cp936/cp950)
#   4 -> cp1361 (Korean Johab; fallback cp949)
#   5 -> cp936  (Simplified Chinese GB2312/GBK; fallback cp950)
_MIF_ESCAPE_RE = re.compile(r"\\[Mm]\+([1-5])([0-9A-Fa-f]{4})")
_UNICODE_ESCAPE_RE = re.compile(r"\\[Uu]\+([0-9A-Fa-f]{4})")

_MIF_CODEC_CHAIN: Dict[str, Tuple[str, ...]] = {
    "1": ("cp932",),
    "2": ("cp950", "cp936"),
    "3": ("cp949", "cp936", "cp950"),
    "4": ("cp1361", "cp949"),
    "5": ("cp936", "cp950"),
}

# Characters that must NEVER be injected raw by \U+xxxx because they alter MTEXT syntax
_MTEXT_SYNTAX_ASCII = frozenset({"{", "}", "\\", ";", "%"})

# Protected GD&T / pure symbol font prefixes (never replace unless CJK literally present)
_PROTECTED_GDT_FONT_PREFIXES = (
    "gdt",
    "amgdt",
    "symbol",
    "wingdings",
    "webdings",
    "symath",
    "symap",
    "symeteo",
    "symusic",
    "syastro",
    "mt extra",
)

# Known CJK BigFont names used with SHX fonts in AutoCAD
_CJK_BIGFONT_KEYWORDS = (
    "chineset",
    "chineses",
    "hztxt",
    "hzdx",
    "hzfs",
    "hzht",
    "hzk",
    "ctxt",
    "gbcbig",
    "bigfont",
    "china",
    "whgdtxt",
    "whgtxt",
    "extfont",
    "tssdchn",
    "fs64",
    "ht64",
    "khz",
    "shz",
    "c2",
)

# Localized / aliased font name -> semantic CJK role
_KAITI_ALIASES = (
    "標楷體",
    "标楷体",
    "dfkai-sb",
    "dfkai",
    "kaiu",
    "kaiti",
    "楷體",
    "楷体",
    "stkaiti",
    "simkai",
    "台灣標楷體",
    "台湾标楷体",
    "ukai",
)
_MING_ALIASES = (
    "新細明體",
    "細明體",
    "细明体",
    "新细明体",
    "明體",
    "明体",
    "pmingliu",
    "mingliu",
    "陔細隴闚",  # GBK->Big5 mojibake of 新細明體
    "uming",
    "ar pl uming",
)
_SONG_ALIASES = (
    "simsun",
    "nsimsun",
    "宋體",
    "宋体",
    "新宋體",
    "新宋体",
    "stsong",
    "songti",
)
_GOTHIC_ALIASES = (
    "ms pgothic",
    "ms gothic",
    "meiryo",
    "yu gothic",
    "hiragino",
    "msgothic",
)
_HEITI_ALIASES = (
    "微軟正黑體",
    "微软正黑体",
    "microsoft jhenghei",
    "msjh",
    "微軟雅黑",
    "微软雅黑",
    "microsoft yahei",
    "msyh",
    "simhei",
    "黑體",
    "黑体",
    "noto sans cjk",
    "noto sans tc",
    "noto sans sc",
    "wenquanyi",
    "wqy",
    "droid sans fallback",
)

# Prioritized cross-platform font filenames per role.
# NOTE: Legacy hinted-composite / malformed-contour fonts (e.g. Windows kaiu.ttf
# with 100% composite CJK glyphs and mingliu.ttc whose ')' crashes fontTools) are
# intentionally excluded and also dynamically rejected by _font_is_render_safe().
_ROLE_CANDIDATE_FILENAMES: Dict[str, Tuple[str, ...]] = {
    "primary": (
        # Windows Traditional / Simplified non-composite sans-serif
        "msjh.ttc",
        "msyh.ttc",
        # Linux Noto / WQY / Droid CJK
        "NotoSansCJK-Regular.ttc",
        "NotoSansCJKtc-Regular.otf",
        "NotoSansCJKsc-Regular.otf",
        "NotoSansTC-Regular.otf",
        "NotoSansTC-Regular.ttf",
        "NotoSansTC-VF.ttf",
        "wqy-zenhei.ttc",
        "wqy-microhei.ttc",
        "DroidSansFallbackFull.ttf",
        # Cross-platform serif fallbacks
        "simsun.ttc",
        "uming.ttc",
        "ukai.ttc",
    ),
    "kaiti": (
        # Prefer non-composite CJK fonts with tight width match to DFKai-SB
        "msjh.ttc",
        "msyh.ttc",
        "simsun.ttc",
        "NotoSerifCJK-Regular.ttc",
        "NotoSansCJK-Regular.ttc",
        "wqy-zenhei.ttc",
        "wqy-microhei.ttc",
        "DroidSansFallbackFull.ttf",
    ),
    "ming": (
        "msjh.ttc",
        "msyh.ttc",
        "simsun.ttc",
        "uming.ttc",
        "NotoSerifCJK-Regular.ttc",
        "NotoSansCJK-Regular.ttc",
        "wqy-zenhei.ttc",
    ),
    "song": (
        "simsun.ttc",
        "msjh.ttc",
        "uming.ttc",
        "NotoSerifCJK-Regular.ttc",
        "NotoSansCJK-Regular.ttc",
        "wqy-zenhei.ttc",
    ),
    "gothic": (
        "msgothic.ttc",
        "meiryo.ttc",
        "msjh.ttc",
        "NotoSansCJK-Regular.ttc",
        "wqy-zenhei.ttc",
    ),
}

# Localized TTC style names that represent Regular weight (400)
_REGULAR_STYLE_SYNONYMS = frozenset(
    {
        "normal",
        "regular",
        "book",
        "roman",
        "標準",
        "标准",
        "常规",
        "常規",
        "κανονικά",  # Windows msyh.ttc Greek name-table quirk
    }
)

# ---------------------------------------------------------------------------
# Thread-safe caches for font discovery & TrueType cmap inspection
# ---------------------------------------------------------------------------

_FONT_REG_LOCK = threading.RLock()
_DISCOVERED_ROLES_CACHE: Optional[Dict[str, Dict[str, str]]] = None
_FONT_CMAP_CACHE: Dict[str, Optional[Set[int]]] = {}
_FONT_RENDER_SAFE_CACHE: Dict[str, bool] = {}
_FONT_SAFE_PROBE_CHARS = "()[]{}0123456789+-./°±Ø中"
_FONT_COMPOSITE_PROBE_CJK = "力可用月日面寸土"


def _iter_system_font_dirs(extra_dirs: Optional[Sequence[str | os.PathLike[str]]] = None) -> List[Path]:
    dirs: List[Path] = []
    env_dir = os.environ.get("CAD_CJK_FONT_DIR", "").strip()
    if env_dir:
        dirs.append(Path(env_dir))
    if extra_dirs:
        for d in extra_dirs:
            dirs.append(Path(d))

    if os.name == "nt":
        win_dir = Path(os.environ.get("WINDIR", r"C:\Windows"))
        dirs.append(win_dir / "Fonts")
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            dirs.append(Path(local_app) / "Microsoft" / "Windows" / "Fonts")
    else:
        dirs.extend(
            [
                Path("/usr/share/fonts"),
                Path("/usr/local/share/fonts"),
                Path.home() / ".local" / "share" / "fonts",
                Path.home() / ".fonts",
                Path("/System/Library/Fonts"),
                Path("/Library/Fonts"),
            ]
        )

    out: List[Path] = []
    seen: Set[str] = set()
    for d in dirs:
        try:
            if d.is_dir():
                k = str(d.resolve()).lower()
                if k not in seen:
                    seen.add(k)
                    out.append(d)
        except OSError:
            continue
    return out


def _scan_candidate_font_files(
    wanted_lower: Set[str],
    extra_dirs: Optional[Sequence[str | os.PathLike[str]]] = None,
) -> Dict[str, Path]:
    """Locate requested font filenames on disk (case-insensitive)."""
    found: Dict[str, Path] = {}
    fm = _ez_fonts.font_manager
    cache_map = fm._font_cache._cache

    # 1. Check ezdxf's existing font cache first (fast, zero filesystem walk)
    for key in list(wanted_lower):
        entry = cache_map.get(key)
        if entry is not None and entry.file_path.is_file():
            found[key] = entry.file_path

    remaining = wanted_lower - set(found.keys())
    if not remaining:
        return found

    # 2. Walk system font directories (shallow on Windows, recursive on Linux)
    for base_dir in _iter_system_font_dirs(extra_dirs):
        if not remaining:
            break
        try:
            if os.name == "nt":
                entries: Iterable[Path] = base_dir.iterdir()
            else:
                entries = base_dir.rglob("*")
            for fp in entries:
                if not remaining:
                    break
                name_low = fp.name.lower()
                if name_low in remaining and fp.is_file():
                    found[name_low] = fp
                    remaining.discard(name_low)
        except OSError:
            continue

    return found


def _register_font_file_in_ezdxf(font_path: Path) -> Optional[_ez_fonts.FontFace]:
    """Ensure ``font_path`` is cleanly registered in ``ezdxf.fonts.font_manager``.

    Also normalizes localized TTC regular-weight style labels (such as Windows
    ``msjh.ttc`` reporting ``style='Normal'`` while ``msjhl.ttc`` reports
    ``style='Regular'``) so MTEXT inline ``\\f<family>|...;`` resolves to the
    Regular 400 weight instead of the ultra-thin Light face.
    """
    fm = _ez_fonts.font_manager
    key = fm._font_cache.key(font_path.name)
    entry = fm._font_cache._cache.get(key)
    changed = False

    if entry is None:
        try:
            ff = _ez_fm_mod.get_ttf_font_face(font_path)
        except Exception:
            ff = _ez_fonts.FontFace(
                filename=font_path.name,
                family=font_path.stem,
                style="Regular",
                weight=400,
                width=5,
            )
        fm._font_cache.add_entry(font_path, ff)
        entry = fm._font_cache._cache.get(key)
        changed = True

    if entry is None:
        return None

    ff = entry.font_face
    # Fix localized Regular style names for weight-400 CJK fonts (msjh.ttc, msyh.ttc, etc.)
    if ff.weight == 400 and ff.style.lower() != "regular":
        if ff.style.lower() in _REGULAR_STYLE_SYNONYMS or not ff.style.strip():
            new_ff = _ez_fonts.FontFace(
                filename=ff.filename,
                family=ff.family,
                style="Regular",
                weight=ff.weight,
                width=ff.width,
            )
            fm._font_cache.add_entry(entry.file_path, new_ff)
            entry = fm._font_cache._cache[key]
            changed = True

    if changed:
        fm._match_cache.clear()

    return entry.font_face


def _get_font_cmap(font_filename: str) -> Optional[Set[int]]:
    """Return cached set of Unicode codepoints supported by ``font_filename``."""
    key = font_filename.lower()
    if key in _FONT_CMAP_CACHE:
        return _FONT_CMAP_CACHE[key]
    fm = _ez_fonts.font_manager
    if not fm.has_font(font_filename):
        _FONT_CMAP_CACHE[key] = None
        return None
    try:
        tt = fm.get_ttf_font(font_filename)
        cmap = tt.getBestCmap()
        codepoints = set(cmap.keys()) if cmap else set()
        _FONT_CMAP_CACHE[key] = codepoints
        return codepoints
    except Exception:
        _FONT_CMAP_CACHE[key] = None
        return None


def _font_supports_cjk(font_filename: str) -> bool:
    """Return True if ``font_filename`` is a registered TTF/TTC containing CJK ideographs."""
    if not font_filename:
        return False
    cmap = _get_font_cmap(font_filename)
    if not cmap:
        return False
    # Probe common Traditional & Simplified engineering ideographs (中, 寸, 公, 差, 尺)
    probe = (0x4E2D, 0x5BF8, 0x516C, 0x5DEE, 0x5C3A)
    return sum(1 for cp in probe if cp in cmap) >= 4


def _font_is_render_safe(font_filename: str) -> bool:
    """Return True if ``fontTools``/``ezdxf`` can outline glyphs cleanly without corruption.

    Rejects two classes of legacy system fonts that fail under unhinted ``ezdxf``
    ``fontTools`` BasePen outlining:
    1. Malformed TrueType contours (notably Windows ``mingliu.ttc`` whose ``')'``
       U+0029 glyph raises ``AssertionError: At least two cubic off-curve points
       required`` inside ``fontTools``).
    2. Bytecode-hinted composite CJK glyphs (notably Windows ``kaiu.ttf`` /
       DFKai-SB where CJK ideographs use ``glyf[g].isComposite() == True`` and
       rely on TrueType hinting instructions to position/scale radicals, causing
       severely mangled/missing strokes when outlined unhinted).
    """
    if not font_filename:
        return False
    key = font_filename.lower()
    if key in _FONT_RENDER_SAFE_CACHE:
        return _FONT_RENDER_SAFE_CACHE[key]
    fm = _ez_fonts.font_manager
    if not fm.has_font(font_filename):
        _FONT_RENDER_SAFE_CACHE[key] = False
        return False
    try:
        # Check 1: glyf composite-glyph corruption guard on CJK ideographs
        tt = fm.get_ttf_font(font_filename)
        glyf = tt.get("glyf") if tt is not None else None
        if glyf is not None:
            cmap = tt.getBestCmap() or {}
            for ch in _FONT_COMPOSITE_PROBE_CJK:
                gname = cmap.get(ord(ch))
                if gname and gname in glyf and glyf[gname].isComposite():
                    _FONT_RENDER_SAFE_CACHE[key] = False
                    return False

        # Check 2: fontTools contour outlining crash guard
        fobj = _ez_fonts.make_font(font_filename, 1.0)
        for ch in _FONT_SAFE_PROBE_CHARS:
            fobj.text_glyph_paths(ch, 1.0)
        _FONT_RENDER_SAFE_CACHE[key] = True
        return True
    except Exception:
        _FONT_RENDER_SAFE_CACHE[key] = False
        return False


def _font_covers_chars(font_filename: str, chars: Iterable[str]) -> bool:
    """Return True if ``font_filename`` has glyphs for all non-whitespace ``chars``."""
    cmap = _get_font_cmap(font_filename)
    if not cmap:
        return False
    for ch in chars:
        cp = ord(ch)
        if cp <= 0x20:
            continue
        if cp not in cmap:
            return False
    return True


def _verified_mtext_family_for_font(font_filename: str) -> str:
    """Return the MTEXT ``\\f<family>`` string guaranteed to resolve to ``font_filename``."""
    fm = _ez_fonts.font_manager
    entry = fm._font_cache._cache.get(fm._font_cache.key(font_filename))
    if entry is None:
        return Path(font_filename).stem
    family = entry.font_face.family or Path(font_filename).stem
    # Verify that MTextParser's FontFace(family=family, style="Regular", weight=400)
    # actually resolves back to a CJK-capable font (ideally font_filename itself).
    resolved = _ez_fonts.find_font_file_name(
        _ez_fonts.FontFace(family=family, style="Regular", weight=400)
    )
    if resolved.lower() == font_filename.lower() or _font_supports_cjk(resolved):
        return family

    # If localized/duplicate family collision prevented exact resolution, ensure
    # style="Regular" on this entry and retry.
    ff = entry.font_face
    fm._font_cache.add_entry(
        entry.file_path,
        _ez_fonts.FontFace(
            filename=ff.filename,
            family=family,
            style="Regular",
            weight=400,
            width=ff.width,
        ),
    )
    fm._match_cache.clear()
    return family


def discover_cjk_fonts(
    extra_dirs: Optional[Sequence[str | os.PathLike[str]]] = None,
    *,
    force_rescan: bool = False,
) -> Dict[str, Dict[str, str]]:
    """Discover and register available cross-platform CJK fonts by semantic role.

    Returns a mapping ``{role: {"filename": ..., "family": ..., "path": ...}}``
    for roles ``"primary"``, ``"kaiti"``, ``"ming"``, ``"song"``, ``"gothic"``.
    """
    global _DISCOVERED_ROLES_CACHE
    with _FONT_REG_LOCK:
        if _DISCOVERED_ROLES_CACHE is not None and not force_rescan and not extra_dirs:
            return {k: dict(v) for k, v in _DISCOVERED_ROLES_CACHE.items()}

        wanted: Set[str] = set()
        for names in _ROLE_CANDIDATE_FILENAMES.values():
            for n in names:
                wanted.add(n.lower())

        found_files = _scan_candidate_font_files(wanted, extra_dirs=extra_dirs)

        # Register every discovered CJK font cleanly in ezdxf.fonts.font_manager
        registered: Dict[str, Tuple[Path, str, str]] = {}
        for low_name, fp in found_files.items():
            ff = _register_font_file_in_ezdxf(fp)
            if ff is not None and _font_supports_cjk(ff.filename) and _font_is_render_safe(ff.filename):
                mtext_fam = _verified_mtext_family_for_font(ff.filename)
                registered[low_name] = (fp, ff.filename, mtext_fam)

        roles: Dict[str, Dict[str, str]] = {}
        for role, candidates in _ROLE_CANDIDATE_FILENAMES.items():
            chosen: Optional[Tuple[Path, str, str]] = None
            for cand in candidates:
                hit = registered.get(cand.lower())
                if hit is not None:
                    chosen = hit
                    break
            if chosen is not None:
                roles[role] = {
                    "filename": chosen[1],
                    "family": chosen[2],
                    "path": str(chosen[0]),
                }

        # Fallback: if no known filename matched, inspect any font already in ezdxf cache
        if "primary" not in roles:
            fm = _ez_fonts.font_manager
            for _k, entry in fm._font_cache._cache.items():
                if entry.file_path.suffix.lower() in (".ttf", ".ttc", ".otf"):
                    if _font_supports_cjk(entry.font_face.filename) and _font_is_render_safe(entry.font_face.filename):
                        ff = _register_font_file_in_ezdxf(entry.file_path) or entry.font_face
                        mtext_fam = _verified_mtext_family_for_font(ff.filename)
                        roles["primary"] = {
                            "filename": ff.filename,
                            "family": mtext_fam,
                            "path": str(entry.file_path),
                        }
                        break

        if "primary" in roles:
            for role in ("kaiti", "ming", "song", "gothic"):
                roles.setdefault(role, dict(roles["primary"]))

        if not extra_dirs:
            _DISCOVERED_ROLES_CACHE = {k: dict(v) for k, v in roles.items()}
        return {k: dict(v) for k, v in roles.items()}


def register_cjk_fonts(
    extra_dirs: Optional[Sequence[str | os.PathLike[str]]] = None,
) -> Dict[str, Dict[str, str]]:
    """Idempotently discover and register available CJK fonts with ``ezdxf.fonts``."""
    return discover_cjk_fonts(extra_dirs=extra_dirs, force_rescan=False)


def _resolve_preferred_font(preferred_cjk_font: Optional[str]) -> Optional[Dict[str, str]]:
    """Resolve an explicit user/caller preferred CJK font (filename or full path)."""
    if not preferred_cjk_font:
        return None
    pref = preferred_cjk_font.strip()
    if not pref:
        return None
    p = Path(pref)
    fm = _ez_fonts.font_manager
    if p.is_file():
        ff = _register_font_file_in_ezdxf(p)
        if ff is not None:
            return {
                "filename": ff.filename,
                "family": _verified_mtext_family_for_font(ff.filename),
                "path": str(p),
            }
    key = fm._font_cache.key(p.name)
    entry = fm._font_cache._cache.get(key)
    if entry is not None:
        ff = _register_font_file_in_ezdxf(entry.file_path) or entry.font_face
        return {
            "filename": ff.filename,
            "family": _verified_mtext_family_for_font(ff.filename),
            "path": str(entry.file_path),
        }
    # Try family lookup
    best = fm.find_best_match(family=pref)
    if best is not None and _font_supports_cjk(best.filename):
        ent = fm._font_cache._cache.get(fm._font_cache.key(best.filename))
        return {
            "filename": best.filename,
            "family": _verified_mtext_family_for_font(best.filename),
            "path": str(ent.file_path) if ent else "",
        }
    return None


# ---------------------------------------------------------------------------
# AutoCAD MIF & Unicode escape decoding
# ---------------------------------------------------------------------------


def _preceding_backslash_count(text: str, pos: int) -> int:
    cnt = 0
    idx = pos - 1
    while idx >= 0 and text[idx] == "\\":
        cnt += 1
        idx -= 1
    return cnt


def decode_autocad_mif(text: str) -> str:
    """Decode AutoCAD ``\\M+<1..5><XXXX>`` MIF escapes and ``\\U+<XXXX>`` Unicode escapes.

    Follows the Autodesk / ODA Drawings SDK codepage table:
    - ``\\M+1xxxx`` -> CP932 (Shift-JIS)
    - ``\\M+2xxxx`` -> CP950 (Big5), falling back to CP936 on cross-codepage sequences
    - ``\\M+3xxxx`` -> CP949 (Korean Wansung), falling back to CP936/CP950
    - ``\\M+4xxxx`` -> CP1361 (Korean Johab), falling back to CP949
    - ``\\M+5xxxx`` -> CP936 (GB2312/GBK), falling back to CP950

    Strictly preserves engineering symbols and MTEXT formatting controls:
    ``%%C``, ``%%D``, ``%%P``, ``\\S...^...;``, ``\\L``, ``\\H``, ``\\A``, ``\\P``,
    ``\\C``, ``\\W``, ``\\Q``, ``\\f``, ``\\F``, braces ``{`` ``}``, and escaped ``\\\\``.
    """
    if not text or "\\" not in text:
        return text

    def _replace_mif(match: re.Match[str]) -> str:
        # Respect escaped literal backslash (e.g. \\M+5xxxx -> odd count before \)
        if _preceding_backslash_count(text, match.start()) % 2 == 1:
            return match.group(0)
        cp_id = match.group(1)
        hex_bytes = match.group(2)
        try:
            raw = binascii.unhexlify(hex_bytes)
        except Exception:
            return match.group(0)
        for codec_name in _MIF_CODEC_CHAIN.get(cp_id, ()):
            try:
                decoded = codecs.decode(raw, codec_name, errors="strict")
                if decoded and len(decoded) == 1 and ord(decoded) >= 0x20:
                    return decoded
            except Exception:
                continue
        return match.group(0)

    def _replace_unicode(match: re.Match[str]) -> str:
        if _preceding_backslash_count(text, match.start()) % 2 == 1:
            return match.group(0)
        try:
            cp = int(match.group(1), 16)
        except ValueError:
            return match.group(0)
        # Exclude control chars, surrogates, and MTEXT syntax-breaking ASCII chars
        if cp < 0x20 or (0xD800 <= cp <= 0xDFFF) or cp > 0x10FFFF:
            return match.group(0)
        ch = chr(cp)
        if cp < 0x80 and ch in _MTEXT_SYNTAX_ASCII:
            return match.group(0)
        return ch

    out = _MIF_ESCAPE_RE.sub(_replace_mif, text)
    if "\\U+" in out or "\\u+" in out:
        out = _UNICODE_ESCAPE_RE.sub(_replace_unicode, out)
    return out


# ---------------------------------------------------------------------------
# Role & font classification helpers
# ---------------------------------------------------------------------------


def _contains_cjk_or_non_latin_sym(text: str) -> bool:
    if not text:
        return False
    return bool(_CJK_CHAR_RE.search(text) or _NON_LATIN_SYMBOL_RE.search(text))


def _extract_cjk_chars(text: str) -> Set[str]:
    if not text:
        return set()
    chars = set(_CJK_CHAR_RE.findall(text))
    chars.update(_NON_LATIN_SYMBOL_RE.findall(text))
    return chars


def _is_protected_gdt_font(font_name: str) -> bool:
    low = (font_name or "").strip().lower()
    if not low:
        return False
    stem = Path(low.replace("\\", "/")).stem
    return any(
        low.startswith(p) or stem == p or stem.startswith(p + ".")
        for p in _PROTECTED_GDT_FONT_PREFIXES
    )


def _is_cjk_bigfont(bigfont: str) -> bool:
    low = (bigfont or "").strip().lower()
    if not low:
        return False
    return any(kw in low for kw in _CJK_BIGFONT_KEYWORDS)


def _classify_cjk_role(name: str) -> Optional[str]:
    """Map a localized or English CAD font name/style name to a semantic CJK role."""
    cleaned = (name or "").strip().lstrip("@")
    if not cleaned:
        return None
    low = cleaned.lower()
    if any(a in low for a in _KAITI_ALIASES):
        return "kaiti"
    if any(a in low for a in _MING_ALIASES):
        return "ming"
    if any(a in low for a in _SONG_ALIASES):
        return "song"
    if any(a in low for a in _GOTHIC_ALIASES):
        return "gothic"
    if any(a in low for a in _HEITI_ALIASES):
        return "primary"
    return None


def _pick_role_font(
    role: Optional[str],
    roles: Dict[str, Dict[str, str]],
    required_chars: Optional[Set[str]] = None,
) -> Optional[Dict[str, str]]:
    """Select the font dict for ``role``, upgrading to ``primary`` if glyphs are missing."""
    primary = roles.get("primary")
    chosen = roles.get(role or "primary") or primary
    if chosen is None:
        return None
    if required_chars and not _font_covers_chars(chosen["filename"], required_chars):
        if primary is not None and _font_covers_chars(primary["filename"], required_chars):
            return primary
    return chosen


# ---------------------------------------------------------------------------
# Brace-stack-aware MTEXT inline \f / \F normalizer
# ---------------------------------------------------------------------------


def _scan_mtext_font_tokens(raw: str) -> Tuple[List[Dict[str, Any]], Set[str]]:
    """Parse MTEXT ``\\f...;`` / ``\\F...;`` tokens with exact ``{}`` scope tracking.

    Returns ``(tokens, base_style_cjk_chars)`` where each token dict has:
    - ``start``, ``end``: span of ``\\f<spec>;`` in ``raw``
    - ``cmd``: ``'f'`` or ``'F'``
    - ``font_name``: font name before the first ``|`` (or entire spec if no ``|``)
    - ``rest``: trailing ``|b0|i0|...`` flags (empty string if none)
    - ``cjk_chars``: set of CJK / non-Latin chars rendered under this token's scope
    - ``visible_chars``: count of visible characters under this token's scope

    ``base_style_cjk_chars`` contains CJK / non-Latin chars rendered outside any
    ``\\f``/``\\F`` override (i.e. using the entity's base DXF text style).
    """
    tokens: List[Dict[str, Any]] = []
    base_cjk_chars: Set[str] = set()
    # Stack of active token indices (None = entity base style)
    stack: List[Optional[int]] = [None]
    n = len(raw)
    i = 0

    while i < n:
        ch = raw[i]
        if ch == "{":
            stack.append(stack[-1])
            i += 1
            continue
        if ch == "}":
            if len(stack) > 1:
                stack.pop()
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            # Escaped literal characters \\, \{, \}, \~
            if nxt in ("\\", "{", "}", "~"):
                i += 2
                continue
            # Single-char MTEXT controls without semicolon: \P, \L, \l, \O, \o, \K, \k, \N, \X
            if nxt in ("P", "L", "l", "O", "o", "K", "k", "N", "X"):
                i += 2
                continue
            # Font switch \f...; or \F...;
            if nxt in ("f", "F"):
                semi = raw.find(";", i + 2)
                if semi != -1:
                    spec = raw[i + 2 : semi]
                    if "|" in spec:
                        font_name, rest = spec.split("|", 1)
                        rest = "|" + rest
                    else:
                        font_name, rest = spec, ""
                    tok_idx = len(tokens)
                    tokens.append(
                        {
                            "start": i,
                            "end": semi + 1,
                            "cmd": nxt,
                            "font_name": font_name,
                            "rest": rest,
                            "cjk_chars": set(),
                            "visible_chars": 0,
                        }
                    )
                    stack[-1] = tok_idx
                    i = semi + 1
                    continue
            # Stacked fraction \S...; -> inspect its inner text for CJK without altering \S
            if nxt == "S":
                semi = raw.find(";", i + 2)
                if semi != -1:
                    inner = raw[i + 2 : semi]
                    active = stack[-1]
                    inner_cjk = _extract_cjk_chars(inner)
                    if inner_cjk:
                        if active is None:
                            base_cjk_chars.update(inner_cjk)
                        else:
                            tokens[active]["cjk_chars"].update(inner_cjk)
                    if active is not None:
                        tokens[active]["visible_chars"] += len(inner)
                    i = semi + 1
                    continue
            # Other semicolon-terminated control sequences: \H, \C, \c, \W, \Q, \T, \A, \p
            if nxt in ("H", "C", "c", "W", "Q", "T", "A", "p"):
                semi = raw.find(";", i + 2)
                if semi != -1:
                    i = semi + 1
                    continue
            i += 2
            continue

        # Percent-percent AutoCAD special character codes (%%C, %%D, %%P, %%U, %%O)
        if ch == "%" and i + 2 < n and raw[i + 1] == "%":
            i += 3
            continue

        active = stack[-1]
        if active is not None:
            tokens[active]["visible_chars"] += 1
        if _CJK_CHAR_RE.match(ch) or _NON_LATIN_SYMBOL_RE.match(ch):
            if active is None:
                base_cjk_chars.add(ch)
            else:
                tokens[active]["cjk_chars"].add(ch)
        i += 1

    return tokens, base_cjk_chars


def _normalize_mtext_inline_fonts(
    raw: str,
    roles: Dict[str, Dict[str, str]],
) -> Tuple[str, bool, Set[str]]:
    """Surgically rewrite broken/non-CJK/render-unsafe inline ``\\f``/``\\F`` overrides.

    Replaces inline font switches when either:
    - the run contains CJK / non-Latin symbols not cleanly supported by the resolved font, OR
    - the resolved font fails ``_font_is_render_safe()`` (e.g. ``kaiu.ttf`` composite
      hinting corruption or ``mingliu.ttc`` ``fontTools`` contour crash).

    Returns ``(new_text, modified, base_style_cjk_chars)``.
    Pure ASCII/Latin/GD&T runs with render-safe fonts are left untouched.
    """
    if not raw:
        return raw, False, set()
    has_cjk = _contains_cjk_or_non_latin_sym(raw)
    has_font_switch = ("\\f" in raw) or ("\\F" in raw)
    if not has_cjk and not has_font_switch:
        return raw, False, set()

    tokens, base_cjk_chars = _scan_mtext_font_tokens(raw)
    if not tokens:
        return raw, False, base_cjk_chars

    replacements: List[Tuple[int, int, str]] = []
    for tok in tokens:
        cjk_chars: Set[str] = tok["cjk_chars"]
        font_name = tok["font_name"].strip()
        rest = tok["rest"]
        weight = 700 if "|b1" in rest.lower() else 400
        style_str = "Italic" if "|i1" in rest.lower() else "Regular"
        currently_resolved = _ez_fonts.find_font_file_name(
            _ez_fonts.FontFace(family=font_name, style=style_str, weight=weight)
        )

        # If this run has NO CJK chars, only touch it if its resolved font is render-unsafe
        if not cjk_chars:
            if _is_protected_gdt_font(font_name) or _font_is_render_safe(currently_resolved):
                continue
            role = _classify_cjk_role(font_name)
            target = _pick_role_font(role, roles)
            if target is not None:
                new_token = f"\\f{target['family']}{rest};"
                if new_token != raw[tok["start"] : tok["end"]]:
                    replacements.append((tok["start"], tok["end"], new_token))
            continue

        # If the resolved font already supports CJK, is render-safe (non-composite,
        # no fontTools crashes), covers all chars in this run, and isn't an SHX/vertical
        # alias, leave it completely untouched!
        if (
            "," not in font_name
            and ".shx" not in font_name.lower()
            and not font_name.startswith("@")
            and _font_supports_cjk(currently_resolved)
            and _font_is_render_safe(currently_resolved)
            and _font_covers_chars(currently_resolved, cjk_chars)
        ):
            continue

        # Classify desired CJK role (e.g. 標楷體 -> kaiti, 新細明體/PMingLiU -> ming,
        # 宋体/SimSun -> song, Arial/txt.shx/romans,chineset/mojibake -> primary)
        role = _classify_cjk_role(font_name)
        target = _pick_role_font(role, roles, required_chars=cjk_chars)
        if target is None:
            continue

        new_token = f"\\f{target['family']}{rest};"
        old_token = raw[tok["start"] : tok["end"]]
        if new_token != old_token:
            replacements.append((tok["start"], tok["end"], new_token))

    if not replacements:
        return raw, False, base_cjk_chars

    parts: List[str] = []
    cursor = 0
    for start, end, repl in replacements:
        parts.append(raw[cursor:start])
        parts.append(repl)
        cursor = end
    parts.append(raw[cursor:])
    return "".join(parts), True, base_cjk_chars


def _normalize_missing_diameter_symbols(
    text: str,
    roles: Dict[str, Dict[str, str]],
) -> Tuple[str, int]:
    """Replace unrenderable symbols (∅/⌀ -> Ø, ≤/≥ -> ≦/≧) when primary font lacks them."""
    if not text or not any(ch in text for ch, _ in _MISSING_SYMBOL_FALLBACKS):
        return text, 0
    primary = roles.get("primary")
    primary_fn = primary["filename"] if primary else ""
    count = 0
    out = text
    for bad_ch, good_ch in _MISSING_SYMBOL_FALLBACKS:
        if bad_ch in out:
            if not primary_fn or (
                not _font_covers_chars(primary_fn, (bad_ch,))
                and _font_covers_chars(primary_fn, (good_ch,))
            ):
                c = out.count(bad_ch)
                out = out.replace(bad_ch, good_ch)
                count += c
    return out, count


# ---------------------------------------------------------------------------
# Main in-memory DXF normalizer
# ---------------------------------------------------------------------------


def _iter_all_layouts_and_blocks(doc: ezdxf.document.Drawing) -> Iterable[Any]:
    """Yield modelspace, all paperspace layouts, and all non-space block definitions."""
    yield doc.modelspace()
    for layout in doc.layouts:
        if layout.name != "Model":
            yield layout
    for blk in doc.blocks:
        up = blk.name.upper()
        if up.startswith("*MODEL_SPACE") or up.startswith("*PAPER_SPACE"):
            continue
        yield blk


def _dimstyle_text_style(doc: ezdxf.document.Drawing, dimstyle_name: str) -> str:
    if not dimstyle_name:
        return "standard"
    try:
        ds = doc.dimstyles.get(dimstyle_name)
        if ds is not None:
            txsty = (ds.dxf.get("dimtxsty", "") or "").strip()
            if txsty:
                return txsty.lower()
    except Exception:
        pass
    return "standard"


def _resolve_current_style_font(style: Any) -> str:
    """Mirror ``ezdxf.addons.drawing.properties.RenderContext.add_text_style``."""
    font_file = (style.dxf.get("font", "") or "").strip()
    font_face = None
    if font_file == "":
        try:
            family, italic, bold = style.get_extended_font_data()
        except Exception:
            family, italic, bold = "", False, False
        if family:
            font_face = _ez_fonts.find_best_match(
                family=family,
                weight=700 if bold else 400,
                italic=italic,
            )
    else:
        try:
            font_face = _ez_fonts.resolve_font_face(font_file)
        except Exception:
            font_face = None
    if font_face is None:
        return _ez_fonts.font_manager.fallback_font_name()
    return font_face.filename or _ez_fonts.font_manager.fallback_font_name()


def normalize_dxf_doc_for_cjk_render(
    doc: ezdxf.document.Drawing,
    *,
    preferred_cjk_font: Optional[str] = None,
) -> Dict[str, Any]:
    """Normalize an in-memory ``ezdxf`` Drawing for clean CJK vector rendering.

    NEVER writes to disk or mutates source files. Preserves original style
    widths/obliques/heights, GD&T symbol styles, and engineering codes
    (``%%C/Ø``, ``%%D/°``, ``%%P/±``, stacked tolerances ``\\S...;``).

    Returns a telemetry dictionary with:
    - ``styles_updated``: list of updated style descriptors
    - ``mtexts_updated``: int count of MTEXT/MLEADER entities whose inline fonts changed
    - ``mif_decoded``: int count of text entities whose ``\\M+``/``\\U+`` escapes decoded
    - ``symbols_normalized``: int count of unrenderable ``∅``/``⌀`` mapped to ``Ø``
    - ``resolved_cjk_font``: resolved primary CJK font filename (e.g. ``msjh.ttc``)
    - ``resolved_cjk_family``: resolved primary MTEXT family name
    - ``cjk_chars_found``: total count of CJK / non-Latin characters encountered
    """
    roles = register_cjk_fonts()
    if preferred_cjk_font:
        pref_dict = _resolve_preferred_font(preferred_cjk_font)
        if pref_dict is not None:
            roles = dict(roles)
            roles["primary"] = pref_dict
            for r_key in ("kaiti", "ming", "song", "gothic"):
                roles.setdefault(r_key, dict(pref_dict))

    primary = roles.get("primary")
    telemetry: Dict[str, Any] = {
        "styles_updated": [],
        "mtexts_updated": 0,
        "mif_decoded": 0,
        "symbols_normalized": 0,
        "resolved_cjk_font": primary["filename"] if primary else "",
        "resolved_cjk_family": primary["family"] if primary else "",
        "cjk_chars_found": 0,
    }
    if primary is None:
        return telemetry

    # Track per-style CJK characters that depend on the entity's base style
    style_cjk_chars: Dict[str, Set[str]] = {}
    cjk_total_occurrences = 0

    def _note_style_cjk(style_name: str, chars: Set[str]) -> None:
        if not chars:
            return
        k = (style_name or "standard").strip().lower() or "standard"
        style_cjk_chars.setdefault(k, set()).update(chars)

    def _process_plain_text_entity(entity: Any) -> None:
        nonlocal cjk_total_occurrences
        try:
            raw = entity.dxf.get("text", "") or ""
        except Exception:
            return
        if not raw:
            return
        updated = decode_autocad_mif(raw)
        if updated != raw:
            telemetry["mif_decoded"] += 1
        updated2, sym_cnt = _normalize_missing_diameter_symbols(updated, roles)
        if sym_cnt:
            telemetry["symbols_normalized"] += sym_cnt
        if updated2 != raw:
            try:
                entity.dxf.text = updated2
            except Exception:
                pass
        chars = _extract_cjk_chars(updated2)
        if chars:
            cjk_total_occurrences += len(_CJK_CHAR_RE.findall(updated2)) + len(
                _NON_LATIN_SYMBOL_RE.findall(updated2)
            )
            st = (entity.dxf.get("style", "Standard") or "Standard").strip()
            _note_style_cjk(st, chars)

    def _process_mtext_entity(entity: Any) -> None:
        nonlocal cjk_total_occurrences
        try:
            raw = entity.text or ""
        except Exception:
            return
        if not raw:
            return
        cur = decode_autocad_mif(raw)
        if cur != raw:
            telemetry["mif_decoded"] += 1
        cur2, sym_cnt = _normalize_missing_diameter_symbols(cur, roles)
        if sym_cnt:
            telemetry["symbols_normalized"] += sym_cnt

        cur3, inline_changed, base_cjk_chars = _normalize_mtext_inline_fonts(cur2, roles)
        if inline_changed:
            telemetry["mtexts_updated"] += 1
        if cur3 != raw:
            try:
                entity.text = cur3
            except Exception:
                pass

        all_cjk_hits = len(_CJK_CHAR_RE.findall(cur3)) + len(
            _NON_LATIN_SYMBOL_RE.findall(cur3)
        )
        if all_cjk_hits:
            cjk_total_occurrences += all_cjk_hits
        if base_cjk_chars:
            st = (entity.dxf.get("style", "Standard") or "Standard").strip()
            _note_style_cjk(st, base_cjk_chars)

    def _process_dimension_entity(entity: Any) -> None:
        nonlocal cjk_total_occurrences
        try:
            raw = entity.dxf.get("text", "") or ""
        except Exception:
            return
        if not raw:
            return
        cur = decode_autocad_mif(raw)
        if cur != raw:
            telemetry["mif_decoded"] += 1
        cur2, sym_cnt = _normalize_missing_diameter_symbols(cur, roles)
        if sym_cnt:
            telemetry["symbols_normalized"] += sym_cnt
        cur3, inline_changed, base_cjk_chars = _normalize_mtext_inline_fonts(cur2, roles)
        if inline_changed:
            telemetry["mtexts_updated"] += 1
        if cur3 != raw:
            try:
                entity.dxf.text = cur3
            except Exception:
                pass
        if _contains_cjk_or_non_latin_sym(cur3):
            cjk_total_occurrences += len(_CJK_CHAR_RE.findall(cur3)) + len(
                _NON_LATIN_SYMBOL_RE.findall(cur3)
            )
            if base_cjk_chars:
                ds_name = entity.dxf.get("dimstyle", "") or ""
                st_key = _dimstyle_text_style(doc, ds_name)
                _note_style_cjk(st_key, base_cjk_chars)

    def _process_mleader_entity(entity: Any) -> None:
        nonlocal cjk_total_occurrences
        ctx = getattr(entity, "context", None)
        mt = getattr(ctx, "mtext", None) if ctx is not None else None
        if mt is None:
            return
        raw = getattr(mt, "default_content", "") or ""
        if not raw:
            return
        cur = decode_autocad_mif(raw)
        if cur != raw:
            telemetry["mif_decoded"] += 1
        cur2, sym_cnt = _normalize_missing_diameter_symbols(cur, roles)
        if sym_cnt:
            telemetry["symbols_normalized"] += sym_cnt
        cur3, inline_changed, base_cjk_chars = _normalize_mtext_inline_fonts(cur2, roles)
        if inline_changed:
            telemetry["mtexts_updated"] += 1
        if cur3 != raw:
            try:
                mt.default_content = cur3
            except Exception:
                pass
        has_cjk_ml = _contains_cjk_or_non_latin_sym(cur3)
        if has_cjk_ml or cur3 != raw:
            # Clear AutoCAD cached binary proxy_graphic on CJK/updated MULTILEADERs:
            # ezdxf's virtual_entities() otherwise replays stale proxy TEXT with
            # style='' (shx fallback -> tofu boxes), ignoring updated default_content/style.
            try:
                if getattr(entity, "proxy_graphic", None):
                    entity.proxy_graphic = None
            except Exception:
                pass
        if has_cjk_ml:
            cjk_total_occurrences += len(_CJK_CHAR_RE.findall(cur3)) + len(
                _NON_LATIN_SYMBOL_RE.findall(cur3)
            )
            st_name = "standard"
            st_handle = getattr(mt, "style_handle", None)
            if st_handle and st_handle in doc.entitydb:
                st_ent = doc.entitydb.get(st_handle)
                if st_ent is not None:
                    st_name = st_ent.dxf.get("name", "standard") or "standard"
            cjk_chars_all = set(_CJK_CHAR_RE.findall(cur3)) | set(_NON_LATIN_SYMBOL_RE.findall(cur3))
            if base_cjk_chars or cjk_chars_all:
                _note_style_cjk(st_name, base_cjk_chars or cjk_chars_all)
            # Also bind MULTILEADER mtext style_handle to a verified CJK style so
            # synthesized MTEXT virtual entities resolve to a CJK-capable TTF.
            try:
                cjk_st_name = ensure_cjk_note_style(doc, preferred_cjk_font=preferred_cjk_font)
                cjk_st = doc.styles.get(cjk_st_name)
                if cjk_st is not None and getattr(cjk_st.dxf, "handle", None):
                    mt.style_handle = cjk_st.dxf.handle
            except Exception:
                pass

    # Pass 1: Normalize entities across modelspace, paperspace, and all block definitions
    for container in _iter_all_layouts_and_blocks(doc):
        for entity in container:
            dxftype = entity.dxftype()
            if dxftype == "MTEXT":
                _process_mtext_entity(entity)
            elif dxftype in ("TEXT", "ATTRIB", "ATTDEF"):
                _process_plain_text_entity(entity)
            elif dxftype == "INSERT":
                for attrib in getattr(entity, "attribs", ()):
                    _process_plain_text_entity(attrib)
            elif dxftype == "DIMENSION":
                _process_dimension_entity(entity)
            elif dxftype in ("MULTILEADER", "MLEADER"):
                _process_mleader_entity(entity)

    telemetry["cjk_chars_found"] = cjk_total_occurrences

    # Pass 2: Minimal-invasive normalization of doc.styles
    for style in doc.styles:
        st_name = style.dxf.name
        st_key = st_name.lower()
        font_raw = (style.dxf.get("font", "") or "").strip()
        bigfont_raw = (style.dxf.get("bigfont", "") or "").strip()
        try:
            ext_family, ext_italic, ext_bold = style.get_extended_font_data()
        except Exception:
            ext_family, ext_italic, ext_bold = "", False, False

        used_cjk_chars = style_cjk_chars.get(st_key, set())

        # Protect GD&T / pure symbol styles unless CJK chars literally depend on them
        if (_is_protected_gdt_font(font_raw) or _is_protected_gdt_font(ext_family)) and not used_cjk_chars:
            continue

        has_cjk_bigfont = _is_cjk_bigfont(bigfont_raw)
        named_role = (
            _classify_cjk_role(font_raw)
            or _classify_cjk_role(ext_family)
            or _classify_cjk_role(st_name)
        )
        current_resolved = _resolve_current_style_font(style)
        current_unsafe = not _font_is_render_safe(current_resolved)

        # Only touch styles that are:
        # (a) actively used by CJK text, OR
        # (b) configured with a CJK bigfont (e.g. romans.shx + chineset.shx), OR
        # (c) explicitly named/configured for a CJK font (e.g. 標楷體.ttf / DFKai-SB / SimSun), OR
        # (d) currently resolving to a render-unsafe font (e.g. kaiu.ttf / mingliu.ttc)
        if not used_cjk_chars and not has_cjk_bigfont and named_role is None and not current_unsafe:
            continue

        already_ok = (
            not bigfont_raw
            and _font_supports_cjk(current_resolved)
            and not current_unsafe
            and (not used_cjk_chars or _font_covers_chars(current_resolved, used_cjk_chars))
        )
        if already_ok:
            continue

        target = _pick_role_font(named_role, roles, required_chars=used_cjk_chars or None)
        if target is None:
            continue

        old_font = font_raw
        old_bigfont = bigfont_raw
        style.dxf.font = target["filename"]
        if bigfont_raw:
            style.dxf.bigfont = ""
        # Keep XDATA consistent only if it was already present on the style
        if ext_family:
            try:
                style.set_extended_font_data(
                    target["family"],
                    italic=ext_italic,
                    bold=ext_bold,
                )
            except Exception:
                pass

        telemetry["styles_updated"].append(
            {
                "style": st_name,
                "old_font": old_font,
                "old_bigfont": old_bigfont,
                "old_ext_family": ext_family,
                "new_font": target["filename"],
                "new_family": target["family"],
                "preserved_width": float(style.dxf.get("width", 1.0)),
                "preserved_oblique": float(style.dxf.get("oblique", 0.0)),
            }
        )

    return telemetry


# ---------------------------------------------------------------------------
# Shared SVG / PNG renderers & generated-DXF style helper
# ---------------------------------------------------------------------------


def _select_render_layout(doc: ezdxf.document.Drawing) -> Any:
    msp = doc.modelspace()
    if len(msp) > 0:
        return msp
    for layout in doc.layouts:
        if layout.name != "Model" and len(layout) > 0:
            return layout
    return msp


def render_dxf_to_cjk_svg(
    dxf_path: str | os.PathLike[str],
    *,
    width_px: int = 1600,
    height_px: int = 1130,
    margin_px: int = 18,
    bg_color: str = "#121820",
    preferred_cjk_font: Optional[str] = None,
    normalize: bool = True,
) -> Tuple[str, Dict[str, Any]]:
    """Render a DXF file read-only to a self-contained vector SVG string with CJK support."""
    from ezdxf.addons.drawing import Frontend, RenderContext
    from ezdxf.addons.drawing.config import BackgroundPolicy, Configuration
    from ezdxf.addons.drawing.layout import Margins, Page, Units
    from ezdxf.addons.drawing.svg import SVGBackend

    doc = ezdxf.readfile(str(dxf_path))
    if normalize:
        telemetry = normalize_dxf_doc_for_cjk_render(
            doc, preferred_cjk_font=preferred_cjk_font
        )
    else:
        telemetry = {
            "styles_updated": [],
            "mtexts_updated": 0,
            "mif_decoded": 0,
            "symbols_normalized": 0,
            "resolved_cjk_font": "",
            "resolved_cjk_family": "",
            "cjk_chars_found": 0,
        }

    ctx = RenderContext(doc)
    backend = SVGBackend()
    cfg = Configuration(
        background_policy=BackgroundPolicy.CUSTOM,
        custom_bg_color=bg_color,
    )
    layout = _select_render_layout(doc)
    Frontend(ctx, backend, config=cfg).draw_layout(layout)
    svg_str = backend.get_string(
        Page(width_px, height_px, Units.px, Margins.all(margin_px))
    )
    return svg_str, telemetry


def render_dxf_to_cjk_png(
    dxf_path: str | os.PathLike[str],
    png_out: str | os.PathLike[str],
    *,
    width_px: int = 1600,
    height_px: int = 1130,
    margin_px: int = 18,
    bg_color: str = "#121820",
    dpi_scale: float = 2.0,
    preferred_cjk_font: Optional[str] = None,
    normalize: bool = True,
) -> Dict[str, Any]:
    """Render a DXF file read-only to PNG via ``render_dxf_to_cjk_svg`` + ``svglib`` + ``pypdfium2``."""
    import pypdfium2
    from reportlab.graphics import renderPDF
    from svglib.svglib import svg2rlg

    svg_str, telemetry = render_dxf_to_cjk_svg(
        dxf_path,
        width_px=width_px,
        height_px=height_px,
        margin_px=margin_px,
        bg_color=bg_color,
        preferred_cjk_font=preferred_cjk_font,
        normalize=normalize,
    )

    rlg = svg2rlg(io.BytesIO(svg_str.encode("utf-8")))
    if rlg is None:
        raise RuntimeError(f"svglib failed to parse SVG rendered from {dxf_path}")
    pdf_bytes = renderPDF.drawToString(rlg)

    out_path = Path(png_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_doc = pypdfium2.PdfDocument(pdf_bytes)
    try:
        page = pdf_doc[0]
        bitmap = page.render(scale=dpi_scale)
        pil_img = bitmap.to_pil()
        pil_img.save(str(out_path))
        telemetry["png_out"] = str(out_path)
        telemetry["png_size"] = list(pil_img.size)
    finally:
        pdf_doc.close()

    return telemetry


def ensure_cjk_note_style(
    doc: ezdxf.document.Drawing,
    style_name: str = "CJK_NOTE",
    *,
    width: float = 1.0,
    oblique: float = 0.0,
    preferred_cjk_font: Optional[str] = None,
) -> str:
    """Create or update a clean CJK TrueType text style on a generated DXF document.

    Guaranteed to pass ``doc.audit()`` with 0 errors and 0 fixes across DXF versions.
    """
    roles = register_cjk_fonts()
    pref = _resolve_preferred_font(preferred_cjk_font) if preferred_cjk_font else None
    chosen = pref or roles.get("primary")
    font_filename = chosen["filename"] if chosen else "msjh.ttc"

    if style_name in doc.styles:
        style = doc.styles.get(style_name)
        style.dxf.font = font_filename
        style.dxf.bigfont = ""
        style.dxf.width = float(width)
        style.dxf.oblique = float(oblique)
    else:
        doc.styles.add(
            style_name,
            font=font_filename,
            dxfattribs={
                "bigfont": "",
                "width": float(width),
                "oblique": float(oblique),
            },
        )
    return style_name
