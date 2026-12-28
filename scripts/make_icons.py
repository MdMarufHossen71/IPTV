#!/usr/bin/env python3
"""Generate PWA/OG icon assets with Pillow (no external assets needed).

Design: dark rounded background, white TV outline, red play triangle and a
small LIVE dot. Run: python scripts/make_icons.py
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
ICONS = ROOT / "assets" / "icons"
BG = (13, 13, 13, 255)
RED = (230, 57, 70, 255)
WHITE = (255, 255, 255, 255)

_fonts_cache = {}


def _font(size: int):
    if size not in _fonts_cache:
        loaded = None
        for candidate in (
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ):
            try:
                loaded = ImageFont.truetype(candidate, size)
                break
            except OSError:
                continue
        _fonts_cache[size] = loaded or ImageFont.load_default()
    return _fonts_cache[size]


def _rounded(draw, box, radius, **kwargs):
    try:
        draw.rounded_rectangle(box, radius=radius, **kwargs)
    except AttributeError:  # very old Pillow
        draw.rectangle(box, **kwargs)


def make_icon(size: int, maskable: bool = False) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    inset = int(size * (0.10 if maskable else 0.02))
    _rounded(draw, [inset, inset, size - inset, size - inset], int(size * 0.18), fill=BG)

    content = size - 2 * inset
    tv_x0 = inset + int(content * 0.16)
    tv_x1 = inset + int(content * 0.84)
    tv_y0 = inset + int(content * 0.26)
    tv_y1 = inset + int(content * 0.74)
    line = max(2, int(size * 0.035))
    _rounded(draw, [tv_x0, tv_y0, tv_x1, tv_y1], int(size * 0.06), outline=WHITE, width=line)

    # Antenna
    cx = (tv_x0 + tv_x1) // 2
    draw.line([(cx - int(content * 0.16), tv_y0), (cx, tv_y0 - int(content * 0.10))], fill=WHITE, width=line)
    draw.line([(cx, tv_y0 - int(content * 0.10)), (cx + int(content * 0.16), tv_y0)], fill=WHITE, width=line)

    # Play triangle
    px = cx - int(content * 0.07)
    py = (tv_y0 + tv_y1) // 2
    draw.polygon(
        [(px, py - int(content * 0.11)), (px, py + int(content * 0.11)), (px + int(content * 0.19), py)],
        fill=RED,
    )
    # LIVE dot
    dot_r = max(2, int(size * 0.045))
    dot_x = tv_x1 - int(content * 0.13)
    dot_y = tv_y0 + int(content * 0.13)
    draw.ellipse([dot_x - dot_r, dot_y - dot_r, dot_x + dot_r, dot_y + dot_r], fill=RED)
    return img


def make_og() -> Image.Image:
    width, height = 1200, 630
    img = Image.new("RGBA", (width, height), BG)
    draw = ImageDraw.Draw(img)
    icon = make_icon(420)
    img.alpha_composite(icon, (80, 105))
    title_font = _font(92)
    sub_font = _font(44)
    draw.text((560, 205), "IPTV", font=title_font, fill=WHITE)
    draw.text((562, 320), "Free Live TV Channels", font=sub_font, fill=(153, 153, 153, 255))
    draw.rectangle([562, 395, 1040, 403], fill=RED)
    draw.text((562, 425), "BD · News · Sports · Movies · Music", font=_font(34), fill=(200, 200, 200, 255))
    return img


def main() -> int:
    ICONS.mkdir(parents=True, exist_ok=True)
    make_icon(192).save(ICONS / "icon-192.png")
    make_icon(512).save(ICONS / "icon-512.png")
    make_icon(512, maskable=True).save(ICONS / "maskable-512.png")
    make_icon(180).save(ICONS / "apple-touch-icon.png")
    make_og().save(ICONS / "og-image.png")

    favicon = make_icon(48)
    favicon.save(
        ICONS / "favicon.ico",
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48)],
    )
    print(f"Icons written to {ICONS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
