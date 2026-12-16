"""Side-by-side V2 vs V3 comparison board generator on real Forcecon models."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

V3_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = V3_ROOT.parents[2]
for p in (REPO_ROOT, V3_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


def make_board(v2_png: Path, v3_png: Path, out_png: Path, title_left: str, title_right: str) -> None:
    board = Image.new("RGB", (2400, 960), "#e5e5e5")
    draw = ImageDraw.Draw(board)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 24)
    except Exception:
        font = ImageFont.load_default()
    panels = [(title_left, v2_png, (0, 0, 1190, 960)), (title_right, v3_png, (1210, 0, 1190, 960))]
    for label, path, (x, y, w, h) in panels:
        draw.text((x + 14, y + 10), label, font=font, fill="#171717")
        img = Image.open(path).convert("RGB")
        img.thumbnail((w - 24, h - 54), Image.Resampling.LANCZOS)
        board.paste(img, (x + (w - img.width) // 2, y + 46 + (h - 54 - img.height) // 2))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    board.save(out_png)


if __name__ == "__main__":
    v2_run = REPO_ROOT / "experimental_lab/tolerance_extraction_audit/DRAWING_V2_EXPERIMENT/runs/20261117_native_mm"
    v3_run = V3_ROOT / "runs/phase3_verify"
    out_dir = V3_ROOT / "runs/v2_vs_v3_boards"
    pairs = [
        ("casing_ac", v2_run / "casing_ac/v2/multiview/multiview.png", v3_run / "casing_ac_section/v3_multiview.png"),
        ("shaft_al", v2_run / "shaft_al/v2/multiview/multiview.png", v3_run / "shaft_al/v3_multiview.png"),
        ("blade_al", v2_run / "blade_al/v2/multiview/multiview.png", v3_run / "blade_al/v3_multiview.png"),
    ]
    for name, p_v2, p_v3 in pairs:
        if p_v2.is_file() and p_v3.is_file():
            out_png = out_dir / f"{name}_v2_vs_v3.png"
            make_board(p_v2, p_v3, out_png, f"V2 Experiment ({name})", f"V3 AAG Engine ({name})")
            print("Saved board:", out_png)
