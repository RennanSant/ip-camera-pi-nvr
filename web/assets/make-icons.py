#!/usr/bin/env python3
"""Gera os ícones da página (favicon .ico/.png, apple-touch-icon, ícones do manifest) a partir de formas simples.
Uso, dentro de web/assets/:  python3 make-icons.py     (precisa do Pillow: pip install pillow)
Os PNG/ICO ficam fora do git de propósito (*.png no .gitignore, binários no guardrail); favicon.svg e
manifest.webmanifest são texto e ficam versionados."""
from PIL import Image, ImageDraw

BG, RING, LENS, MID, HI, REC = (11, 107, 203), (255, 255, 255), (11, 26, 43), (30, 90, 160), (255, 255, 255), (255, 82, 82)


def draw(size, rounded=False):
    S = size * 4
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    if rounded:
        d.rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * .22), fill=BG)
    else:
        d.rectangle([0, 0, S, S], fill=BG)
    c = S / 2

    def circ(cx, cy, r, col):
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col)
    circ(c, c, S * .30, RING); circ(c, c, S * .20, LENS); circ(c, c, S * .11, MID)
    circ(c - S * .06, c - S * .06, S * .04, HI); circ(S * .76, S * .24, S * .065, REC)
    return im.resize((size, size), Image.LANCZOS)


draw(180).convert("RGB").save("apple-touch-icon.png", optimize=True)
draw(192).convert("RGB").save("icon-192.png", optimize=True)
draw(512).convert("RGB").save("icon-512.png", optimize=True)
draw(32, True).save("favicon-32.png", optimize=True)
draw(64, True).save("favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)])
