#!/usr/bin/env python3
"""Gera os ícones da página (favicon .ico/.png, apple-touch-icon, ícones do manifest) a partir de formas simples.
Uso (na raiz do repo):  python3 tools/make-icons.py      (precisa do Pillow: pip install pillow)
Os PNG/ICO ficam fora do git de propósito (*.png no .gitignore, binários no guardrail); favicon.svg e
manifest.webmanifest são texto e ficam versionados. Este script mora em tools/ para NÃO ser servido em /assets."""
import os
from PIL import Image, ImageDraw

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web", "assets")
BG, RING, LENS, MID, HI, REC = (11, 107, 203), (255, 255, 255), (11, 26, 43), (30, 90, 160), (255, 255, 255), (255, 82, 82)


def draw(size, rounded=False, scale=1.0):
    """scale < 1 encolhe o desenho (ícone 'maskable': o sistema recorta as bordas, o conteúdo precisa caber no centro)."""
    S = size * 4
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    if rounded:
        d.rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * .22), fill=BG)
    else:
        d.rectangle([0, 0, S, S], fill=BG)
    c = S / 2

    def circ(dx, dy, r, col):
        cx, cy, r = c + dx * S * scale, c + dy * S * scale, r * S * scale
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col)
    circ(0, 0, .30, RING); circ(0, 0, .20, LENS); circ(0, 0, .11, MID)
    circ(-.06, -.06, .04, HI); circ(.26, -.26, .065, REC)
    return im.resize((size, size), Image.LANCZOS)


def save(img, name, **kw):
    img.save(os.path.join(OUT, name), **kw)


save(draw(180).convert("RGB"), "apple-touch-icon.png", optimize=True)
save(draw(192).convert("RGB"), "icon-192.png", optimize=True)
save(draw(512).convert("RGB"), "icon-512.png", optimize=True)
save(draw(512, scale=.68).convert("RGB"), "icon-maskable-512.png", optimize=True)
save(draw(32, True), "favicon-32.png", optimize=True)
save(draw(64, True), "favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)])
