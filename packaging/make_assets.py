#!/usr/bin/env python3
"""make_assets.py - generate branded installer assets for Flip.

Produces (in --output-dir):
  wizard-image.bmp / wizard-image@2x.bmp   164x314 / 328x628
  wizard-small.bmp / wizard-small@2x.bmp   55x55 / 110x110
  Flip.ico                                 multi-size 16..256
If --icon points to a real image it is used as the source; otherwise a
simple accent-colour wordmark (block "F") is generated.
"""

import argparse
import os
import sys
from pathlib import Path

try:
    from PIL import Image, ImageDraw
except ImportError:
    print("ERROR: Pillow not installed. Run: python -m pip install Pillow", file=sys.stderr)
    sys.exit(1)


def parse_color(h: str):
    h = h.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 255)


def shade(c, f):
    """Multiply RGB by f (0..1) for a darker shade; alpha unchanged."""
    return (max(0, min(255, int(c[0] * f))), max(0, min(255, int(c[1] * f))),
            max(0, min(255, int(c[2] * f))), c[3])


def block_f(draw, size, cx, cy, color):
    """Draw block-letter F centered at (cx, cy); size = glyph height."""
    w = max(2, int(size * 0.55))
    stem = max(2, int(size * 0.20))
    top = cy - size // 2
    left = cx - w // 2
    draw.rectangle([left, top, left + stem, top + size], fill=color)                # stem
    draw.rectangle([left, top, left + w, top + stem], fill=color)                   # top bar
    bar = max(2, int(size * 0.16))
    mid = top + int(size * 0.42)
    draw.rectangle([left, mid, left + int(w * 0.75), mid + bar], fill=color)        # middle bar


def wordmark(size: int, accent) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = max(1, size // 16)
    r = max(2, size // 5)
    d.rounded_rectangle([pad, pad, size - pad - 1, size - pad - 1], radius=r, fill=accent)
    block_f(d, int(size * 0.52), size // 2, size // 2, (255, 255, 255, 255))
    return img


def load_source(icon_path: str, size: int, accent) -> Image.Image:
    if icon_path and os.path.exists(icon_path):
        im = Image.open(icon_path).convert("RGBA")
        return im.resize((size, size), Image.LANCZOS)
    return wordmark(size, accent)


def save_bmp(img: Image.Image, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    bg = Image.new("RGB", img.size, (255, 255, 255))
    bg.paste(img, mask=img.split()[3] if img.mode == "RGBA" else None)
    bg.save(path, "BMP")


def save_ico(img: Image.Image, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    img.save(path, format="ICO", sizes=sizes)


def wizard_side(w: int, h: int, accent, icon_path: str) -> Image.Image:
    """Tall wizard image: gradient-ish accent panel + centered wordmark."""
    img = Image.new("RGBA", (w, h), shade(accent, 0.55))
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        c = (int(accent[0] * (0.45 + 0.45 * t)), int(accent[1] * (0.45 + 0.45 * t)),
             int(accent[2] * (0.45 + 0.45 * t)), 255)
        d.line([(0, y), (w, y)], fill=c)
    glyph = load_source(icon_path, int(w * 0.62), accent)
    img.paste(glyph, ((w - glyph.width) // 2, int(h * 0.30)), glyph)
    return img


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--app-name", default="Flip")
    ap.add_argument("--icon", default="")
    ap.add_argument("--accent-color", default="#F59A23")
    ap.add_argument("--output-dir", required=True)
    a = ap.parse_args()

    accent = parse_color(a.accent_color)
    out = Path(a.output_dir)
    out.mkdir(parents=True, exist_ok=True)

    icon_src = a.icon
    if icon_src and not os.path.isabs(icon_src):
        icon_src = str(Path(__file__).resolve().parent / icon_src)

    save_bmp(wizard_side(164, 314, accent, icon_src), out / "wizard-image.bmp")
    save_bmp(wizard_side(328, 628, accent, icon_src), out / "wizard-image@2x.bmp")

    for sz, name in ((55, "wizard-small.bmp"), (110, "wizard-small@2x.bmp")):
        save_bmp(load_source(icon_src, sz, accent), out / name)

    save_ico(load_source(icon_src, 256, accent), out / f"{a.app_name}.ico")

    print("assets written to", out)
    for f in sorted(out.iterdir()):
        print("  ", f.name)


if __name__ == "__main__":
    main()
