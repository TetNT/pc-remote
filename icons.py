"""Draws the PC Remote icon: a minimal white arch bridge on a rounded square.

    python icons.py   -> writes icon.ico (used by the Start menu shortcut)
"""

import math
from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
BLUE = (76, 141, 255, 255)    # server running
GREY = (110, 114, 122, 255)   # server stopped
WHITE = (255, 255, 255, 255)


NIGHT = (31, 41, 55, 255)       # moon badge background
MOON = (249, 213, 110, 255)     # moon yellow


def bridge(color=BLUE, size=64, moon=False):
    """Draw at 256px and scale down, so small sizes stay smooth.
    moon=True adds a small crescent-moon badge (server stopped after inactivity)."""
    img = _bridge256(color)
    if moon:
        _add_moon(img)
    return img if size == 256 else img.resize((size, size), Image.LANCZOS)


def _add_moon(img):
    d = ImageDraw.Draw(img)
    cx, cy, r = 188, 188, 66
    # dark round badge with a transparent ring, so it stands out from the bridge
    ring = Image.new("L", img.size, 0)
    ImageDraw.Draw(ring).ellipse((cx - r - 12, cy - r - 12, cx + r + 12, cy + r + 12), fill=255)
    img.putalpha(Image.composite(Image.new("L", img.size, 0), img.getchannel("A"), ring))
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=NIGHT)
    # crescent: a yellow disc with an offset disc of badge colour cut out of it
    m = 42
    d.ellipse((cx - m, cy - m, cx + m, cy + m), fill=MOON)
    o = 22
    d.ellipse((cx - m + o, cy - m - o + 4, cx + m + o, cy + m - o + 4), fill=NIGHT)


def _bridge256(color):
    S = 256
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((6, 6, S - 7, S - 7), radius=56, fill=color)

    deck_y, deck_h = 150, 18              # road deck
    cx, rx, ry, arch_w = 128, 92, 62, 16  # low, wide arch over the deck
    # arch: top half of an ellipse whose ends sit on the deck
    d.arc((cx - rx, deck_y - ry, cx + rx, deck_y + ry), 180, 360, fill=WHITE, width=arch_w)
    # hangers from the arch down to the deck
    for x in (cx - 50, cx - 17, cx + 17, cx + 50):
        t = (x - cx) / (rx - arch_w / 2)
        y_top = deck_y - (ry - arch_w / 2) * math.sqrt(max(0.0, 1 - t * t))
        d.rectangle((x - 4, y_top, x + 4, deck_y), fill=WHITE)
    # deck, a bit wider than the arch
    d.rounded_rectangle((22, deck_y, S - 23, deck_y + deck_h), radius=6, fill=WHITE)
    # two piers under the arch ends
    for x in (cx - rx + 4, cx + rx - 4):
        d.rectangle((x - 9, deck_y + deck_h, x + 9, 204), fill=WHITE)
    return img


def write_ico(path=HERE / "icon.ico"):
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    bridge(BLUE, 256).save(path, sizes=[(s, s) for s in sizes])
    return path


if __name__ == "__main__":
    print(write_ico())
