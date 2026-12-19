"""Unit and diversity regression tests for cross-platform CJK DXF rendering."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ezdxf
from ezdxf.addons.drawing import RenderContext
from ezdxf.fonts import fonts as ez_fonts
from ezdxf.tools.text import MTextContext, MTextParser

from drawing_v3_aag.engine.cjk_dxf_font_fix import (
    _ROLE_CANDIDATE_FILENAMES,
    _font_is_render_safe,
    _font_supports_cjk,
    _get_font_cmap,
    _iter_all_layouts_and_blocks,
    decode_autocad_mif,
    discover_cjk_fonts,
    ensure_cjk_note_style,
    normalize_dxf_doc_for_cjk_render,
    register_cjk_fonts,
    render_dxf_to_cjk_png,
    render_dxf_to_cjk_svg,
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _count_missing_cjk_glyphs(doc: ezdxf.document.Drawing) -> Tuple[int, List[str]]:
    """Audit rendered CJK text segments against the resolved TTF cmap."""
    ctx = RenderContext(doc)
    missing = 0
    samples: List[str] = []

    def check_str(text: str, ff: Optional[ez_fonts.FontFace]) -> None:
        nonlocal missing
        if not text:
            return
        ttf = ez_fonts.find_font_file_name(ff or ez_fonts.FontFace())
        cmap = _get_font_cmap(ttf)
        if not cmap:
            return
        cleaned = (
            text.replace("%%c", "Ø")
            .replace("%%C", "Ø")
            .replace("%%d", "°")
            .replace("%%D", "°")
            .replace("%%p", "±")
            .replace("%%P", "±")
        )
        for ch in cleaned:
            cp = ord(ch)
            if cp <= 0x20 or cp == 0xA0:
                continue
            if cp not in cmap:
                missing += 1
                if len(samples) < 8:
                    samples.append(f"{ch}(U+{cp:04X})@{ttf}")

    def check_mtext(raw: str, base_ff: Optional[ez_fonts.FontFace]) -> None:
        if not raw:
            return
        ic = MTextContext()
        ic.font_face = base_ff or ez_fonts.FontFace()
        for tok in MTextParser(raw, ic):
            tname = getattr(tok.type, "name", "")
            if tname == "WORD":
                check_str(str(tok.data or ""), tok.ctx.font_face)
            elif tname == "STACK" and isinstance(tok.data, tuple):
                for part in tok.data[:2]:
                    check_str(str(part or ""), tok.ctx.font_face)

    for container in _iter_all_layouts_and_blocks(doc):
        for e in container:
            dt = e.dxftype()
            if dt == "MTEXT":
                check_mtext(e.text or "", ctx.resolve_font(e))
            elif dt in ("TEXT", "ATTRIB", "ATTDEF"):
                check_str(e.dxf.get("text", "") or "", ctx.resolve_font(e))
            elif dt == "INSERT":
                for a in getattr(e, "attribs", ()):
                    check_str(a.dxf.get("text", "") or "", ctx.resolve_font(a))
            elif dt in ("MULTILEADER", "MLEADER"):
                c = getattr(e, "context", None)
                mt = getattr(c, "mtext", None) if c else None
                if mt:
                    st_name = "Standard"
                    sh = getattr(mt, "style_handle", None)
                    if sh and sh in doc.entitydb:
                        se = doc.entitydb.get(sh)
                        if se is not None:
                            st_name = se.dxf.get("name", "Standard")
                    check_mtext(getattr(mt, "default_content", "") or "", ctx.fonts.get(st_name.lower()))
    return missing, samples


class TestCjkDxfFontFix(unittest.TestCase):
    def test_zero_experimental_lab_imports(self):
        leaked = [m for m in sys.modules if "experimental_lab" in m]
        self.assertEqual(leaked, [], f"cjk_dxf_font_fix must never import experimental_lab: {leaked}")

    def test_cross_platform_font_discovery_and_registration(self):
        roles = register_cjk_fonts()
        self.assertIn("primary", roles, "Expected at least one CJK font registered on host")
        primary = roles["primary"]
        self.assertTrue(primary["filename"])
        self.assertTrue(primary["family"])
        self.assertTrue(_font_supports_cjk(primary["filename"]))
        self.assertTrue(_font_is_render_safe(primary["filename"]))

        # Verify MTextParser family lookup resolves to a real render-safe CJK font (not Arial, not Light)
        resolved = ez_fonts.find_font_file_name(
            ez_fonts.FontFace(family=primary["family"], style="Regular", weight=400)
        )
        self.assertTrue(_font_supports_cjk(resolved), f"Family {primary['family']!r} resolved to non-CJK {resolved!r}")
        self.assertTrue(_font_is_render_safe(resolved), f"Family {primary['family']!r} resolved to unsafe {resolved!r}")
        self.assertNotEqual(resolved.lower(), "msjhl.ttc", "Should resolve to Regular msjh.ttc, not Light msjhl.ttc")

        # Verify Linux font candidates are configured and legacy unsafe fonts excluded from role lists
        primary_cands = [c.lower() for c in _ROLE_CANDIDATE_FILENAMES["primary"]]
        kaiti_cands = [c.lower() for c in _ROLE_CANDIDATE_FILENAMES["kaiti"]]
        self.assertIn("notosanscjk-regular.ttc", primary_cands)
        self.assertIn("wqy-zenhei.ttc", primary_cands)
        self.assertIn("msjh.ttc", primary_cands)
        self.assertNotIn("kaiu.ttf", primary_cands)
        self.assertNotIn("kaiu.ttf", kaiti_cands)

        # Idempotent discovery
        roles2 = discover_cjk_fonts()
        self.assertEqual(roles2["primary"]["filename"], primary["filename"])

    def test_decode_autocad_mif_and_preserve_engineering_codes(self):
        # Big5 (\M+2), GBK (\M+5), Shift-JIS (\M+1), Korean (\M+3), Unicode (\U+)
        # Big5: 中=A4A4, 文=A4E5 ; GBK: 轴=D6E1, 心=D0C4 ; Shift-JIS: 図=907D ; Korean: 한=C7D1
        self.assertEqual(decode_autocad_mif(r"\M+2A4A4\M+2A4E5"), "中文")
        self.assertEqual(decode_autocad_mif(r"\M+5D6E1\M+5D0C4"), "轴心")
        self.assertEqual(decode_autocad_mif(r"\M+1907D"), "図")
        self.assertEqual(decode_autocad_mif(r"\M+3C7D1"), "한")
        # Cross-codepage GBK->Big5 fallback (\M+2BC9A -> GBK '細')
        self.assertEqual(decode_autocad_mif(r"\M+2BC9A"), "細")
        # Unicode escapes
        self.assertEqual(decode_autocad_mif(r"\U+4E2D\U+00B1\U+00D8\U+00B0"), "中±Ø°")

        # Engineering codes & MTEXT controls MUST remain 100% intact
        eng = r"{\A1;\H0.8x;\L%%C10.5 %%P0.05 45%%D\S+0.02^-0.01;\P\M+2A4A4\M+2A4E5}"
        decoded = decode_autocad_mif(eng)
        self.assertEqual(decoded, r"{\A1;\H0.8x;\L%%C10.5 %%P0.05 45%%D\S+0.02^-0.01;\P中文}")

        # Escaped double-backslash literal \\M+2A4A4 must NOT be decoded
        self.assertEqual(decode_autocad_mif(r"\\M+2A4A4"), r"\\M+2A4A4")
        # MTEXT syntax-breaking ASCII \U+007B ({) must NOT be injected raw
        self.assertEqual(decode_autocad_mif(r"\U+007B"), r"\U+007B")

    def test_minimal_invasive_style_preservation_and_gdt_protection(self):
        doc = ezdxf.new("R2018")
        # 1. SHX + BigFont style with custom width & oblique
        doc.styles.add(
            "CHINESE_SHX",
            font="romans.shx",
            dxfattribs={"bigfont": "chineset.shx", "width": 0.75, "oblique": 12.0},
        )
        # 2. Missing localized TTF style
        doc.styles.add("標楷體", font="標楷體.ttf", dxfattribs={"width": 0.85})
        # 3. Protected GD&T style (must NEVER be touched!)
        doc.styles.add("GDT_SYM", font="gdt.shx", dxfattribs={"width": 1.0})
        # 4. Pure Latin style with only ASCII text (must NEVER be touched!)
        doc.styles.add("PURE_ASCII", font="arial.ttf", dxfattribs={"width": 0.9})
        # 5. Latin style wrongly used for bare Chinese TEXT (MUST be upgraded!)
        doc.styles.add("LATIN_WITH_CJK", font="arial.ttf", dxfattribs={"width": 0.8})

        msp = doc.modelspace()
        msp.add_text("葉輪直徑 %%C30.0", dxfattribs={"style": "CHINESE_SHX", "height": 3.5})
        msp.add_text("底座組合", dxfattribs={"style": "標楷體", "height": 3.5})
        msp.add_text("n0.02A", dxfattribs={"style": "GDT_SYM", "height": 3.5})
        msp.add_text("REV A01 10.5mm", dxfattribs={"style": "PURE_ASCII", "height": 3.5})
        msp.add_text("表面粗糙度 Ra0.8", dxfattribs={"style": "LATIN_WITH_CJK", "height": 3.5})

        tel = normalize_dxf_doc_for_cjk_render(doc)

        # SHX + bigfont upgraded, bigfont cleared, width & oblique preserved
        st_shx = doc.styles.get("CHINESE_SHX")
        self.assertTrue(_font_supports_cjk(st_shx.dxf.font))
        self.assertTrue(_font_is_render_safe(st_shx.dxf.font))
        self.assertEqual(st_shx.dxf.bigfont, "")
        self.assertAlmostEqual(st_shx.dxf.width, 0.75, places=4)
        self.assertAlmostEqual(st_shx.dxf.oblique, 12.0, places=4)

        # Missing localized 標楷體.ttf mapped to render-safe non-composite CJK, width preserved
        st_kai = doc.styles.get("標楷體")
        self.assertTrue(_font_supports_cjk(st_kai.dxf.font))
        self.assertTrue(_font_is_render_safe(st_kai.dxf.font))
        self.assertNotEqual(st_kai.dxf.font.lower(), "kaiu.ttf")
        self.assertAlmostEqual(st_kai.dxf.width, 0.85, places=4)

        # GD&T and pure-ASCII styles 100% untouched
        self.assertEqual(doc.styles.get("GDT_SYM").dxf.font, "gdt.shx")
        self.assertEqual(doc.styles.get("PURE_ASCII").dxf.font, "arial.ttf")

        # Latin style used on bare CJK text upgraded, width preserved
        st_lwc = doc.styles.get("LATIN_WITH_CJK")
        self.assertTrue(_font_supports_cjk(st_lwc.dxf.font))
        self.assertTrue(_font_is_render_safe(st_lwc.dxf.font))
        self.assertAlmostEqual(st_lwc.dxf.width, 0.8, places=4)
        self.assertGreater(tel["cjk_chars_found"], 10)

        missing, samples = _count_missing_cjk_glyphs(doc)
        self.assertEqual(missing, 0, f"Unexpected missing glyphs: {samples}")

    def test_kaiu_composite_glyph_font_rejected_and_upgraded(self):
        """Windows kaiu.ttf uses hinted TrueType composite CJK glyphs that corrupt in ezdxf; verify rejection."""
        fm = ez_fonts.font_manager
        if fm.has_font("kaiu.ttf"):
            self.assertFalse(
                _font_is_render_safe("kaiu.ttf"),
                "kaiu.ttf relies on hinted composite CJK glyphs and must be rejected as render-unsafe",
            )

        doc = ezdxf.new("R2018")
        st = doc.styles.add("標楷體", font="KAIU.TTF", dxfattribs={"width": 0.9})
        st.set_extended_font_data("DFKai-SB")
        msp = doc.modelspace()
        msp.add_text("力可用月日面寸土", dxfattribs={"style": "標楷體", "height": 3.5})
        mt = msp.add_mtext(r"{\fDFKai-SB|b0|i0|c136|p65;力可用月日面寸土 客戶料號}")

        normalize_dxf_doc_for_cjk_render(doc)

        # Both the Textstyle and inline MTEXT override must be upgraded to a render-safe non-composite font
        new_font = doc.styles.get("標楷體").dxf.font
        self.assertNotEqual(new_font.lower(), "kaiu.ttf")
        self.assertTrue(_font_supports_cjk(new_font))
        self.assertTrue(_font_is_render_safe(new_font))
        self.assertAlmostEqual(doc.styles.get("標楷體").dxf.width, 0.9, places=4)
        self.assertNotIn("DFKai-SB", mt.text)

        missing, samples = _count_missing_cjk_glyphs(doc)
        self.assertEqual(missing, 0, f"Unexpected missing glyphs: {samples}")

    def test_mtext_inline_font_brace_stack_and_symbols(self):
        doc = ezdxf.new("R2018")
        msp = doc.modelspace()
        # Mixed ASCII (\fArial) + CJK (\fPMingLiU) + engineering symbols
        mt1 = msp.add_mtext(
            r"{\fArial|b0|i0|c0|p34;Notes:\P1.\fPMingLiU|b0|i0|c136|p18;表面硬度\fArial|b0|i0|c0|p34;HRC52%%D\S+0.2^-0.1;}"
        )
        # Composite SHX+bigfont inline override
        mt2 = msp.add_mtext(r"{\Fromans.shx,chineset.shx|c136;15%%D~30%%D 斜壓花 %%C10 %%P0.05}")
        # Nested brace inheriting Latin \fArial into Chinese text + ∅ + ≦
        mt3 = msp.add_mtext(r"{\fArial|b0|i0;外圈{\C1;直徑}∅8.00 平面度≦0.15}")
        # Pure ASCII MTEXT must remain untouched
        raw_ascii = r"{\fArial|b0|i0;REV A03 %%C12.0 \S+0.05^-0.02;}"
        mt4 = msp.add_mtext(raw_ascii)

        tel = normalize_dxf_doc_for_cjk_render(doc)
        self.assertGreaterEqual(tel["mtexts_updated"], 3)
        self.assertEqual(tel["symbols_normalized"], 1)  # ∅ -> Ø

        # Engineering codes preserved
        self.assertIn(r"\P", mt1.text)
        self.assertIn(r"%%D", mt1.text)
        self.assertIn(r"\S+0.2^-0.1;", mt1.text)
        # Pure ASCII \fArial runs inside mt1 preserved untouched!
        self.assertIn(r"\fArial|b0|i0|c0|p34;Notes:", mt1.text)
        self.assertNotIn("PMingLiU", mt1.text)

        self.assertIn("15%%D~30%%D 斜壓花 %%C10 %%P0.05", mt2.text)
        self.assertNotIn("chineset.shx", mt2.text)

        self.assertIn("Ø8.00", mt3.text)
        self.assertNotIn("∅", mt3.text)
        self.assertNotIn(r"\fArial", mt3.text)

        # Pure ASCII untouched
        self.assertEqual(mt4.text, raw_ascii)

        missing, samples = _count_missing_cjk_glyphs(doc)
        self.assertEqual(missing, 0, f"Unexpected missing glyphs: {samples}")

    def test_mingliu_right_paren_fonttools_safety_guard(self):
        """Windows mingliu.ttc ')' U+0029 crashes fontTools; verify normalizer swaps to render-safe font."""
        doc = ezdxf.new("R2018")
        doc.styles.add("MING_STYLE", font="mingliu.ttc")
        msp = doc.modelspace()
        msp.add_text("備註(1) 磁鐵組合", dxfattribs={"style": "MING_STYLE", "height": 3.0})
        msp.add_mtext(r"{\fMingLiU|b0|i0;註(1) 鋁鰭片}")
        msp.add_mtext(r"{\fMingLiU|b0|i0;(ASCII-only paren)}")

        normalize_dxf_doc_for_cjk_render(doc)
        with tempfile.TemporaryDirectory(prefix="cjk_ming_safe_") as td:
            dxf_p = Path(td) / "ming_paren.dxf"
            doc.saveas(str(dxf_p))
            svg, _ = render_dxf_to_cjk_svg(dxf_p)
            self.assertIn("<svg", svg)
            self.assertIn("</svg>", svg)

    def test_multi_version_and_block_attrib_dimension_entities(self):
        for dxf_ver in ("R12", "R2000", "R2010", "R2013", "R2018"):
            doc = ezdxf.new(dxf_ver)
            msp = doc.modelspace()
            msp.add_text("圖名：散熱模組 %%C25", dxfattribs={"height": 3.0})

            # Block with ATTRIB + CJK text
            blk = doc.blocks.new("TITLE_BLK")
            blk.add_text("審核：測試員", dxfattribs={"height": 2.5})
            blk.add_attdef("PART_NAME", insert=(0, 0), dxfattribs={"height": 2.5})
            ins = msp.add_blockref("TITLE_BLK", (10, 10))
            ins.add_attrib("PART_NAME", "葉片組合", insert=(10, 10), dxfattribs={"height": 2.5})

            if dxf_ver != "R12":
                # Anonymous dimension-like block with \Ftxt.shx; CJK + stacked tol
                dblk = doc.blocks.new("*D99")
                dblk.add_mtext(r"\A1;{\Ftxt.shx;0.85\S+0.2^-0.0;(基準面到FIN面)}")

            tel = normalize_dxf_doc_for_cjk_render(doc)
            self.assertGreater(tel["cjk_chars_found"], 5, f"Failed on {dxf_ver}")
            missing, samples = _count_missing_cjk_glyphs(doc)
            self.assertEqual(missing, 0, f"Missing glyphs on {dxf_ver}: {samples}")

    def test_ensure_cjk_note_style_passes_ezdxf_audit_zero_errors(self):
        for ver in ("R2010", "R2018"):
            doc = ezdxf.new(ver)
            st_name = ensure_cjk_note_style(doc, "CJK_NOTE", width=0.95)
            self.assertEqual(st_name, "CJK_NOTE")
            msp = doc.modelspace()
            msp.add_mtext(
                "備註：1. 未註明公差依一般公差 %%P0.10\\P2. 外徑 %%C45.0 倒角 45%%D",
                dxfattribs={"style": st_name, "char_height": 3.5},
            )
            msp.add_text("範例工程圖面", dxfattribs={"style": st_name, "height": 4.0})
            auditor = doc.audit()
            self.assertEqual(len(auditor.errors), 0, f"{ver} audit errors: {auditor.errors}")
            self.assertEqual(len(auditor.fixes), 0, f"{ver} audit fixes: {auditor.fixes}")

            with tempfile.TemporaryDirectory(prefix="cjk_audit_") as td:
                dxf_p = Path(td) / f"gen_{ver}.dxf"
                doc.saveas(str(dxf_p))
                svg, _ = render_dxf_to_cjk_svg(dxf_p)
                self.assertIn("<svg", svg)
                self.assertIn("</svg>", svg)

    def test_real_diverse_dxfs_from_env_dir_zero_tofu_and_immutable_on_disk(self):
        env_dir = os.environ.get("V4_REAL_DXF_TEST_DIR", "").strip()
        if not env_dir or not Path(env_dir).is_dir():
            self.skipTest("V4_REAL_DXF_TEST_DIR not set or directory missing")

        all_dxfs = sorted(Path(env_dir).glob("*.dxf"))
        if not all_dxfs:
            self.skipTest(f"No .dxf files found in V4_REAL_DXF_TEST_DIR={env_dir}")

        # Dynamically sample up to 10 evenly spaced DXFs across the mounted corpus
        max_samples = 10
        if len(all_dxfs) <= max_samples:
            selected = all_dxfs
        else:
            step = max(1, len(all_dxfs) // max_samples)
            selected = all_dxfs[::step][:max_samples]

        with tempfile.TemporaryDirectory(prefix="cjk_real_png_") as td:
            for idx, dxf_p in enumerate(selected):
                sha_before = _sha256(dxf_p)
                svg, _tel = render_dxf_to_cjk_svg(dxf_p)
                self.assertIn("<svg", svg)
                self.assertIn("</svg>", svg)
                self.assertGreater(len(svg), 1000)

                # Verify zero remaining CJK tofu glyphs after normalization
                doc = ezdxf.readfile(str(dxf_p))
                normalize_dxf_doc_for_cjk_render(doc)
                missing, samples = _count_missing_cjk_glyphs(doc)
                self.assertEqual(
                    missing,
                    0,
                    f"{dxf_p.name} still had {missing} missing glyphs after normalization: {samples}",
                )

                # Render PNG for first 2 files to verify svglib + pypdfium2 pipeline
                if idx < 2:
                    png_p = Path(td) / f"sample_{idx}.png"
                    ptel = render_dxf_to_cjk_png(dxf_p, png_p, dpi_scale=1.0)
                    self.assertTrue(png_p.is_file())
                    self.assertGreater(png_p.stat().st_size, 5000)
                    self.assertEqual(len(ptel["png_size"]), 2)

                # Original DXF on disk MUST remain bit-for-bit identical!
                self.assertEqual(
                    _sha256(dxf_p),
                    sha_before,
                    f"CRITICAL: original DXF modified on disk: {dxf_p}",
                )

    def test_inequality_symbols_fallback_and_mleader_proxy_graphic_cleared(self):
        """Regression test (M5 visual audit):
        1. U+2264 (≤) / U+2265 (≥) normalize to U+2266 (≦) / U+2267 (≧) when primary CJK
           font lacks U+2264/U+2265, avoiding tofu boxes inside CJK notes.
        2. MULTILEADER containing CJK text clears stale AutoCAD binary proxy_graphic and
           binds style_handle to a CJK style so virtual_entities() resolve to CJK TTF.
        """
        doc = ezdxf.new("R2018")
        msp = doc.modelspace()
        mt = msp.add_mtext("參考阻值：Rc\u22640.91，Rv\u22650.50")
        mt.dxf.char_height = 3.0

        from ezdxf.render import mleader as ezdxf_mleader

        ml_builder = msp.add_multileader_mtext("Standard")
        ml_builder.set_content(r"{\fDFKai-SB|b0|i0|c136|p65;基準軸\Ftxt|c0;A}", char_height=3.0)
        ml_builder.add_leader_line(
            ezdxf_mleader.ConnectionSide.left,
            [ezdxf.math.Vec2(0, 0), ezdxf.math.Vec2(10, 10)],
        )
        ml_builder.build(insert=ezdxf.math.Vec2(15, 15))
        mleader = ml_builder.multileader
        # Simulate AutoCAD cached binary proxy_graphic blob that would otherwise replay tofu TEXT
        mleader.proxy_graphic = b"\x00\x01\x02\x03" * 8

        tel = normalize_dxf_doc_for_cjk_render(doc)
        self.assertGreaterEqual(tel["cjk_chars_found"], 5)
        self.assertIsNone(mleader.proxy_graphic)

        # Verify zero missing CJK or comparison-symbol glyphs after normalization
        missing, samples = _count_missing_cjk_glyphs(doc)
        self.assertEqual(missing, 0, f"Unexpected missing glyphs: {samples}")

        # Verify MULTILEADER virtual entities resolve to a CJK-capable font (not None/txt.shx)
        from ezdxf.addons.drawing.properties import RenderContext

        ctx = RenderContext(doc)
        ml_text_entities = [
            ve for ve in mleader.virtual_entities() if ve.dxftype() in ("MTEXT", "TEXT")
        ]
        self.assertTrue(ml_text_entities, "MULTILEADER produced no virtual text entities")
        for ve in ml_text_entities:
            props = ctx.resolve_all(ve)
            self.assertIsNotNone(props.font, "MULTILEADER virtual text resolved to None font")


if __name__ == "__main__":
    unittest.main()
