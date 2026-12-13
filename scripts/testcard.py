#!/usr/bin/python3
"""The test card: a 12-second, very serious, slightly silly 2D animation for checking the TV.

    python3 scripts/testcard.py hdr -o hdr.mkv              # HDR10: PQ, BT.2020, 10-bit, 23.976 fps
    python3 scripts/testcard.py sdr --fps 25 -o sdr25.mkv   # SDR: BT.709, 8-bit
    python3 scripts/testcard.py hlg -o hlg.mkv              # HLG: BT.2020, 10-bit
    python3 scripts/testcard.py hdr --still 10.6 -o f.png   # one frame (HDR tone-mapped for viewing)
    python3 scripts/testcard.py --self-test                 # colour maths + one small frame per format

Runs on the system python3 (Fedora's python3-cairo and python3-gobject/Pango), not
the project venv. Needs ffmpeg with libx264, libx265 and zscale.

Every colour is given in display light (nits, in a named gamut) and encoded for the
format before drawing, so each format is used to its limits: SDR up to 100 % of
BT.709, HDR10 and HLG in BT.2020 up to their peak. HDR10 is a 1,000-nit P3 master
like most films (--peak 4000 or 10000 for brighter ones), and nothing on it is
brighter than its metadata says. Brighter content would make mpv, which tone-maps
to the peak KDE has for the TV, compress the whole picture.

What to look at (the checklist ticks them off in this order):
  Blacks      HOW DARK: the first patch is true black, the rest barely visible.
  Highlights  HOW BRIGHT: patches merge where the TV runs out of light.
  Colours     ramps from white to the format's primaries; past the 709/P3 marks
              only a wide-gamut picture mode keeps getting more saturated.
  Gradients   smooth ramps, no visible steps (10-bit) or only fine ones (8-bit).
  Frames      exactly one lit cell per frame; a photo shows drops or repeats.
  Sync        the circle flashes on every whole second exactly with a click.
  Also        the ticker moves a constant whole number of pixels per frame and
              must glide; the PIXEL PEEPING tile has 1-pixel patterns (Just Scan
              keeps them crisp); the arrows and corners touch the picture edges;
              the speakers say left, then right.
"""

from __future__ import annotations

import argparse
import array
import dataclasses
import itertools
import math
import multiprocessing
import random
import subprocess
import sys
import tempfile
import wave
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import cairo
import gi

gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Pango, PangoCairo  # noqa: E402

W, H = 1920, 1080  # Design units; drawing is scaled to the output size.
DURATION = 12.0
RATE = 48000

# --- Colour --------------------------------------------------------------------------

IDENTITY = ((1, 0, 0), (0, 1, 0), (0, 0, 1))
TO_2020 = {
    "709": ((0.6274, 0.3293, 0.0433), (0.0691, 0.9195, 0.0114), (0.0164, 0.0880, 0.8956)),
    "p3": ((0.7539, 0.1986, 0.0476), (0.0457, 0.9418, 0.0125), (-0.0012, 0.0176, 0.9836)),
    "2020": IDENTITY,
}
FROM_2020 = {
    "709": ((1.6605, -0.5876, -0.0728), (-0.1246, 1.1329, -0.0083), (-0.0182, -0.1006, 1.1187)),
    "p3": ((1.3436, -0.2822, -0.0614), (-0.0653, 1.0758, -0.0105), (0.0028, -0.0196, 1.0168)),
    "2020": IDENTITY,
}


def mul(m, v):
    return tuple(sum(a * b for a, b in zip(row, v, strict=True)) for row in m)


def pq(nits: float) -> float:
    y = min(max(nits, 0.0), 10000.0) / 10000
    m1, m2, c1, c2, c3 = 0.1593017578125, 78.84375, 0.8359375, 18.8515625, 18.6875
    p = y ** m1
    return ((c1 + c2 * p) / (1 + c3 * p)) ** m2


def hlg_oetf(e: float) -> float:
    a, b, c = 0.17883277, 0.28466892, 0.55991073
    e = min(max(e, 0.0), 1.0)
    return math.sqrt(3 * e) if e <= 1 / 12 else a * math.log(12 * e - b) + c


@dataclass(frozen=True)
class Format:
    key: str
    title: str
    gamut: str      # Native primaries: "709" or "2020".
    white: float    # Graphics white in nits (BT.2408 for HDR).
    peak: float     # Brightest encodable nits.
    bits: int

    def encode(self, rgb):
        """Display-light nits in the native gamut -> signal values (0-1)."""
        if self.key == "sdr":
            return tuple((min(max(c, 0.0), 100.0) / 100) ** (1 / 2.4) for c in rgb)
        if self.key == "hdr":
            return tuple(pq(c) for c in rgb)
        # HLG: undo the 1,000-nit display's OOTF (system gamma 1.2), then the OETF.
        rgb = tuple(min(max(c, 0.0), 1000.0) for c in rgb)
        yd = 0.2627 * rgb[0] + 0.6780 * rgb[1] + 0.0593 * rgb[2]
        if yd <= 0:
            return (0.0, 0.0, 0.0)
        ys = (yd / 1000) ** (1 / 1.2)
        return tuple(hlg_oetf(c / (1000 * ys ** 0.2)) for c in rgb)

    def c(self, r, g, b, nits=None, gamut="native"):
        """A colour: linear RGB (0-1, relative) in `gamut`, scaled to `nits` (default graphics white)."""
        scale = self.white if nits is None else nits
        rgb = (r * scale, g * scale, b * scale)
        if gamut != "native" and gamut != self.gamut:
            rgb = mul(FROM_2020[self.gamut], mul(TO_2020[gamut], rgb))
        return self.encode(rgb)

    def grey(self, nits):
        return self.c(1, 1, 1, nits)

    def bright(self, nits):
        """Specular highlights: as bright as asked, but never past the format's peak."""
        return min(nits, self.peak)


FORMATS = {
    "sdr": Format("sdr", "SDR · BT.709 · 8-bit", "709", 100, 100, 8),
    "hdr": Format("hdr", "HDR10 · PQ · BT.2020 · 10-bit", "2020", 203, 1000, 10),  # --peak changes the peak.
    "hlg": Format("hlg", "HLG · BT.2020 · 10-bit", "2020", 203, 1000, 10),
}
LADDER = (100, 203, 300, 400, 500, 600, 700, 800, 900, 1000, 1500, 2000, 3000, 4000, 6000, 10000)
SPICY = {"RED": (1, 0, 0), "GREEN": (0, 1, 0), "BLUE": (0, 0, 1),
         "CYAN": (0, 1, 1), "MAGENTA": (1, 0, 1), "YELLOW": (1, 1, 0)}


def gamut_exit(primary, gamut: str) -> float | None:
    """Where the ramp white -> primary (in BT.2020) leaves `gamut`, as 0-1 along the ramp."""
    def inside(t):
        mix = tuple((1 - t) + t * p for p in primary)
        return min(mul(FROM_2020[gamut], mix)) >= -1e-4
    if inside(1):
        return None
    lo, hi = 0.0, 1.0
    for _ in range(30):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if inside(mid) else (lo, mid)
    return lo


# --- Story ---------------------------------------------------------------------------

CHARTS = {  # Design-unit rectangles: x, y, w, h.
    "ladder": (740, 104, 1140, 180), "black": (740, 300, 1140, 120),
    "gamut": (740, 436, 1140, 224), "ramps": (740, 676, 1140, 124),
    "sync": (740, 816, 370, 128), "frames": (1125, 816, 370, 128), "sharp": (1510, 816, 370, 128),
}
ITEMS = [  # Tick time, item, quip, chart.
    (2.2, "Blacks", "suitably gloomy", "black"),
    (3.3, "Highlights", "ow, my eyes", "ladder"),
    (4.4, "Colours", "illegally vivid", "gamut"),
    (5.5, "Gradients", "no staircases", "ramps"),
    (6.6, "Frames", "none dropped", "frames"),
    (7.7, "Sync", "flash = click", "sync"),
    (10.2, "Bugs", "zero (now)", None),
]
SPEECH = [  # Start, end, words, mouth.
    (0.8, 1.95, "Left ear… right ear!", "grin"),
    (2.05, 3.2, "Blacks: suitably gloomy.", "smile"),
    (3.2, 4.3, "Highlights! Ow, my eyes.", "o"),
    (4.3, 5.4, "Colours this vivid should be illegal.", "grin"),
    (5.4, 6.5, "Gradients: smooth. No staircases.", "smile"),
    (6.5, 7.6, "Every frame present and correct.", "smile"),
    (7.6, 8.5, "Flash and click, together. Nice.", "grin"),
    (8.5, 9.4, "…wait. Is that a BUG?", "o"),
    (9.4, 10.0, "HYAAAA!", "yell"),
    (10.3, 12.1, "Zero bugs. Ship it!", "grin"),
]
LEFT_AT, RIGHT_AT = 1.0, 1.45
BLINKS = (2.9, 4.1, 6.0, 7.3, 11.6)
DROP_END, JUMP_START, JUMP_END = 0.7, 9.4, 9.9
HOME_X, STOMP_X, FLOOR, SPEAKER_Y = 200.0, 470.0, 944.0, 600.0
BUG_IN, BUG_STOP = 5.0, 9.0
CONFETTI_AT, BANNER_AT, SHADES_AT = 10.3, 10.45, 10.9
TICKER = ("★ THIS TICKER MOVES THE SAME WHOLE NUMBER OF PIXELS EVERY FRAME: IT SHOULD GLIDE, NOT STUTTER "
          "★ JUDDER? CHECK THE REFRESH RATE, NOT PIXEL ★ NO BUGS WERE HARMED IN THE MAKING OF THIS TEST CARD "
          "(ONE WAS) ★ BLACKS GLOOMY · WHITES DAZZLING · COLOURS SPICY ")


def clamp01(x):
    return min(max(x, 0.0), 1.0)


def smooth(x):
    x = clamp01(x)
    return x * x * (3 - 2 * x)


def back_out(x):
    x = clamp01(x)
    return 1 + 2.70158 * (x - 1) ** 3 + 1.70158 * (x - 1) ** 2


def bug_x(t):
    return 1960 - (1960 - (STOMP_X + 10)) * clamp01((t - BUG_IN) / (BUG_STOP - BUG_IN))


# --- Drawing -------------------------------------------------------------------------

def font_options():
    options = cairo.FontOptions()
    options.set_antialias(cairo.Antialias.GRAY)
    options.set_hint_style(cairo.HintStyle.NONE)
    options.set_hint_metrics(cairo.HintMetrics.OFF)
    return options


FONT_OPTIONS = font_options()


def text(ctx, s, x, y, size, colour, *, weight=Pango.Weight.BOLD, family="Noto Sans", align=0.0,
         valign=0.0, alpha=1.0, width=None, italic=False, measure=False):
    layout = PangoCairo.create_layout(ctx)
    PangoCairo.context_set_font_options(layout.get_context(), FONT_OPTIONS)
    desc = Pango.FontDescription.from_string(family)
    desc.set_weight(weight)
    desc.set_absolute_size(size * Pango.SCALE)
    if italic:
        desc.set_style(Pango.Style.ITALIC)
    layout.set_font_description(desc)
    if width:
        layout.set_width(int(width * Pango.SCALE))
        layout.set_wrap(Pango.WrapMode.WORD)
        layout.set_alignment(Pango.Alignment.CENTER)
    layout.set_text(s, -1)
    w, h = layout.get_pixel_size()
    if not measure:
        ctx.move_to(x - align * (width or w), y - valign * h)
        ctx.set_source_rgba(*colour, alpha)
        PangoCairo.show_layout(ctx, layout)
    return w, h


def rounded(ctx, x, y, w, h, r):
    r = min(r, w / 2, h / 2)
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    ctx.close_path()


def gradient(x0, y0, x1, y1, colour_at, steps=48):
    g = cairo.LinearGradient(x0, y0, x1, y1)
    for i in range(steps + 1):
        g.add_color_stop_rgb(i / steps, *colour_at(i / steps))
    return g


def star(ctx, x, y, r, points=4, inner=0.35, turn=0.0):
    for i in range(points * 2):
        a = turn + math.pi * i / points
        rr = r if i % 2 == 0 else r * inner
        (ctx.move_to if i == 0 else ctx.line_to)(x + rr * math.sin(a), y - rr * math.cos(a))
    ctx.close_path()


class Card:
    def __init__(self, fmt: Format, width: int, height: int, fps: Fraction):
        self.f, self.width, self.height, self.fps = fmt, width, height, fps
        self.scale = width / W
        self.frames = int(DURATION * fps)
        self.nominal = round(fps)
        f = fmt
        self.white = f.grey(f.white)
        self.dim = f.grey(f.white * 0.45)
        self.ink = f.c(0.55, 0.65, 1.0, 1.2)          # Outlines: very dark blue.
        self.backdrop = f.c(0.55, 0.7, 1.0, 2.0)
        self.panel = f.grey(0)
        self.card = f.c(0.85, 0.9, 1.0, 9.0)
        self.tick_green = f.c(0, 1, 0.25)
        self.highlight = f.c(1, 0.85, 0, f.bright(600))
        self.static = self._surface()
        self._draw_static(self._context(self.static))
        self.frame = self._surface()
        self._make_ticker()
        rng = random.Random(7)
        hues = list(SPICY.values())
        self.confetti = [
            (rng.uniform(-math.pi * 0.9, -math.pi * 0.1), rng.uniform(500, 1350), rng.uniform(0, 6.28),
             rng.uniform(4, 14), rng.choice(hues), rng.random() < 0.18, rng.uniform(0.85, 1.25))
            for _ in range(150)]

    # -- plumbing
    def _surface(self):
        return cairo.ImageSurface(cairo.Format.RGB96F, self.width, self.height)

    def _context(self, surface):
        ctx = cairo.Context(surface)
        ctx.scale(self.scale, self.scale)
        ctx.set_line_join(cairo.LineJoin.ROUND)
        ctx.set_line_cap(cairo.LineCap.ROUND)
        return ctx

    def device(self, v):
        return round(v * self.scale)

    def render(self, n: int) -> memoryview:
        ctx = cairo.Context(self.frame)
        ctx.set_operator(cairo.Operator.SOURCE)
        ctx.set_source_surface(self.static)
        ctx.paint()
        ctx = self._context(self.frame)
        self._draw_frame(ctx, n, n / self.fps)
        self.frame.flush()
        return self.frame.get_data()

    # -- static layer
    def _draw_static(self, ctx):
        f = self.f
        ctx.set_source_rgb(*self.backdrop)
        ctx.paint()
        # Faint graph paper, because science.
        ctx.set_source_rgb(*f.c(0.55, 0.7, 1.0, 4.5))
        ctx.set_line_width(1)
        for x in range(0, W + 1, 40):
            ctx.move_to(x, 0), ctx.line_to(x, H)
        for y in range(0, H + 1, 40):
            ctx.move_to(0, y), ctx.line_to(W, y)
        ctx.stroke()

        text(ctx, "TEST CARD", 40, 14, 46, self.white, weight=Pango.Weight.HEAVY)
        text(ctx, "a very serious test card for a very silly TV", 330, 36, 20, self.dim, italic=True)
        master = f" · {f.peak:,.0f}-nit master" if f.key == "hdr" else ""
        badge = f"{f.title}{master} · {float(self.fps):.3f} fps".replace(".000 fps", " fps")
        bw, _ = text(ctx, badge, 0, 0, 20, self.white, measure=True)
        rounded(ctx, 1880 - bw - 28, 16, bw + 28, 34, 17)
        ctx.set_source_rgb(*f.c(0.35, 0.2, 1.0, 25))
        ctx.fill()
        text(ctx, badge, 1880 - 14, 21, 20, self.white, align=1.0)

        self._board_static(ctx)
        for key, (x, y, w, h) in CHARTS.items():
            rounded(ctx, x, y, w, h, 14)
            ctx.set_source_rgb(*self.panel)
            ctx.fill_preserve()
            ctx.set_source_rgb(*f.grey(f.white * 0.12))
            ctx.set_line_width(2)
            ctx.stroke()
            getattr(self, f"_chart_{key}")(ctx, x, y, w, h)

        # Stage floor and ticker band.
        ctx.set_source_rgb(*f.grey(f.white * 0.25))
        ctx.rectangle(0, FLOOR, W, 3)
        ctx.fill()
        ctx.set_source_rgb(*f.c(0.6, 0.6, 1.0, 1.5))
        ctx.rectangle(0, 958, W, 80)
        ctx.fill()
        for i, (_name, p) in enumerate(SPICY.items()):
            ctx.set_source_rgb(*f.c(*p))
            ctx.rectangle(i * W / 6, 958, W / 6, 4)
            ctx.rectangle(i * W / 6, 1034, W / 6, 4)
            ctx.fill()
        self._overscan(ctx)

    def _title(self, ctx, x, y, w, title, hint):
        text(ctx, title, x + 16, y + 10, 19, self.white, weight=Pango.Weight.HEAVY)
        text(ctx, hint, x + w - 16, y + 12, 15, self.dim, align=1.0, italic=True)

    def _chart_ladder(self, ctx, x, y, w, h):
        f = self.f
        if f.key == "hdr":
            steps = [n for n in LADDER if n <= f.peak]
            levels, unit = tuple(steps[round(i * (len(steps) - 1) / 9)] for i in range(10)), "nits"
            hint = "patches merge where the TV runs out of light"
        elif f.key == "hlg":
            levels, unit = (50, 100, 203, 300, 400, 500, 600, 700, 800, 1000), "nits"
            hint = "every step distinct, up to HLG's 1,000 nits"
        else:
            levels, unit = (20, 40, 60, 70, 80, 90, 95, 100), "% white"
            hint = "every step distinct, up to 100 %"
        self._title(ctx, x, y, w, "HOW BRIGHT CAN YOU GO?", hint)
        self._patches(ctx, x, y + 44, w, 104, [f.grey(n) for n in levels], [f"{n:g}" for n in levels], unit)

    def _chart_black(self, ctx, x, y, w, h):
        f = self.f
        if f.key == "sdr":  # 8-bit limited-range codes: 16 is black.
            codes = (16, 17, 18, 19, 20, 22, 24, 28, 32)
            colours = [((c - 16) / 219,) * 3 for c in codes]
            labels, unit = [str(c) for c in codes], "code"
        else:
            levels = (0, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1)
            colours, labels, unit = [f.grey(n) for n in levels], [f"{n:g}" for n in levels], "nits"
        self._title(ctx, x, y, w, "HOW DARK CAN YOU GO?", "first patch is true black; the rest barely there")
        self._patches(ctx, x, y + 42, w, 50, colours, labels, unit)

    def _patches(self, ctx, x, y, w, h, colours, labels, unit):
        gap = 10
        pw = (w - 32 - gap * (len(colours) - 1)) / len(colours)
        for i, (colour, label) in enumerate(zip(colours, labels, strict=True)):
            px = x + 16 + i * (pw + gap)
            ctx.rectangle(px, y, pw, h)
            ctx.set_source_rgb(*colour)
            ctx.fill()
            text(ctx, label + (f" {unit}" if i == 0 else ""), px + pw / 2, y + h + 4, 15, self.dim, align=0.5)

    def _chart_gamut(self, ctx, x, y, w, h):
        f = self.f
        native = "BT.2020" if f.gamut == "2020" else "BT.709"
        self._title(ctx, x, y, w, "HOW SPICY ARE THE COLOURS?",
                    f"white → {native} primaries" + ("; marks: edge of 709 and P3" if f.gamut == "2020" else ""))
        x0, x1 = x + 130, x + w - 70
        for i, (name, p) in enumerate(SPICY.items()):
            ry = y + 44 + i * 29
            text(ctx, name, x + 16, ry + 2, 14, self.dim)
            def colour_at(u, p=p):
                return f.c(*((1 - u) + u * c for c in p))
            ctx.set_source(gradient(x0, 0, x1, 0, colour_at, 64))
            ctx.rectangle(x0, ry, x1 - x0, 22)
            ctx.fill()
            text(ctx, "2020" if f.gamut == "2020" else "709", x1 + 8, ry + 3, 13, self.dim)
            if f.gamut == "2020":
                for gamut in ("709", "p3"):
                    t = gamut_exit(p, gamut)
                    if t is None:
                        continue
                    gx = x0 + t * (x1 - x0)
                    ctx.set_source_rgb(*self.panel)
                    ctx.rectangle(gx - 1.5, ry - 2, 3, 26)
                    ctx.fill()
                    if i == 0:
                        text(ctx, gamut.upper(), gx, ry - 17, 12, self.dim, align=0.5)

    def _chart_ramps(self, ctx, x, y, w, h):
        f = self.f
        dark = 20  # nits: the shadow ramp's top (20 % of SDR white)
        self._title(ctx, x, y, w, "ANY STAIRCASES?", f"smooth, no steps ({f.bits}-bit)")
        x0, x1 = x + 130, x + w - 16
        top = f.grey(f.peak)[0]  # Up to the master's peak: brighter would make mpv compress everything.
        rows = [("FULL RANGE", lambda u: (u * top,) * 3),
                ("SHADOWS", lambda u: f.grey(dark * u ** 2.2)),
                ("HUES", lambda u: f.c(*hue(u)))]
        for i, (label, fn) in enumerate(rows):
            ry = y + 42 + i * 26
            text(ctx, label, x + 16, ry + 1, 14, self.dim)
            ctx.set_source(gradient(x0, 0, x1, 0, fn, 96))
            ctx.rectangle(x0, ry, x1 - x0, 20)
            ctx.fill()

    def _chart_sync(self, ctx, x, y, w, h):
        self._title(ctx, x, y, w, "CLAP-O-METER", "")
        text(ctx, "flash and click\nland together", x + 140, y + 52, 16, self.dim, italic=True)

    def _chart_frames(self, ctx, x, y, w, h):
        self._title(ctx, x, y, w, "FRAME STRIP", "")
        text(ctx, "one lit cell per frame", x + w - 16, y + 12, 15, self.dim, align=1.0, italic=True)

    def frame_cells(self):
        x, y, w, _h = CHARTS["frames"]
        per_row = math.ceil(self.nominal / 2)
        cw = (w - 32) / per_row
        for i in range(self.nominal):
            yield i, x + 16 + (i % per_row) * cw, y + 46 + (i // per_row) * 38, cw - 4, 32

    def _chart_sharp(self, ctx, x, y, w, h):
        self._title(ctx, x, y, w, "PIXEL PEEPING", "crisp, no moiré")
        white = self.white
        patterns = [  # Device-pixel tiles: vertical lines, horizontal lines, 1-px checker, 2-px checker.
            (2, 1, [(0, 0)]), (1, 2, [(0, 0)]), (2, 2, [(0, 0), (1, 1)]), (4, 4, [(0, 0), (1, 1), (0, 1), (1, 0),
                                                                                (2, 2), (3, 3), (2, 3), (3, 2)])]
        size = (w - 32 - 3 * 14) / 4
        for i, (tw, th, on) in enumerate(patterns):
            tile = cairo.ImageSurface(cairo.Format.RGB96F, tw, th)
            tctx = cairo.Context(tile)
            for px, py in on:
                tctx.rectangle(px, py, 1, 1)
            tctx.set_source_rgb(*white)
            tctx.fill()
            pattern = cairo.SurfacePattern(tile)
            pattern.set_extend(cairo.Extend.REPEAT)
            pattern.set_filter(cairo.Filter.NEAREST)
            ctx.save()
            ctx.identity_matrix()
            dx, dy = self.device(x + 16 + i * (size + 14)), self.device(y + 44)
            ctx.rectangle(dx, dy, self.device(size), self.device(72))
            ctx.set_source(pattern)
            ctx.fill()
            ctx.restore()

    def _overscan(self, ctx):
        ctx.save()
        ctx.identity_matrix()
        ctx.set_source_rgb(*self.f.grey(self.f.white * 0.7))
        w, h, s = self.width, self.height, self.device(60)
        for cx, cy, sx, sy in ((0, 0, 1, 1), (w, 0, -1, 1), (0, h, 1, -1), (w, h, -1, -1)):
            ctx.rectangle(min(cx, cx + sx * s), cy if sy > 0 else cy - 1, s, 1)
            ctx.rectangle(cx if sx > 0 else cx - 1, min(cy, cy + sy * s), 1, s)
        ctx.fill()
        a = self.device(18)
        for tip, base in (((w / 2, 0), (0, 1)), ((w / 2, h), (0, -1)), ((0, h / 2), (1, 0)), ((w, h / 2), (-1, 0))):
            (tx, ty), (bx, by) = tip, base
            ctx.move_to(tx, ty)
            ctx.line_to(tx + bx * a - by * a / 2, ty + by * a - bx * a / 2)
            ctx.line_to(tx + bx * a + by * a / 2, ty + by * a + bx * a / 2)
            ctx.close_path()
        ctx.fill()
        ctx.restore()

    def _board_static(self, ctx):
        rounded(ctx, 40, 104, 660, 436, 22)
        ctx.set_source_rgb(*self.card)
        ctx.fill_preserve()
        ctx.set_source_rgb(*self.f.grey(self.f.white * 0.2))
        ctx.set_line_width(3)
        ctx.stroke()
        text(ctx, "TODAY'S CHECKLIST", 70, 120, 30, self.white, weight=Pango.Weight.HEAVY)
        text(ctx, "(very scientific)", 670, 132, 17, self.dim, align=1.0, italic=True)
        for i, (_t, item, quip, _c) in enumerate(ITEMS):
            y = 178 + i * 50
            rounded(ctx, 70, y, 32, 32, 7)
            ctx.set_source_rgb(*self.dim)
            ctx.set_line_width(3)
            ctx.stroke()
            w, _ = text(ctx, item, 122, y - 1, 26, self.white)
            text(ctx, f"· {quip}", 122 + w + 12, y + 4, 20, self.dim, italic=True)

    def _make_ticker(self):
        f, size = self.f, 40
        probe = cairo.Context(cairo.ImageSurface(cairo.Format.RGB96F, 1, 1))
        probe.scale(self.scale, self.scale)
        tw, _ = text(probe, TICKER, 0, 0, size, self.white, weight=Pango.Weight.HEAVY, measure=True)
        self.ticker_w = self.device(tw)
        height = self.device(72)
        self.ticker = cairo.ImageSurface(cairo.Format.RGB96F, self.ticker_w, height)
        ctx = cairo.Context(self.ticker)
        ctx.scale(self.scale, self.scale)
        ctx.set_source_rgb(*f.c(0.6, 0.6, 1.0, 1.5))
        ctx.paint()
        x = 0.0
        stars = list(SPICY.values())
        for i, part in enumerate(TICKER.split("★")):
            if i:
                w, _ = text(ctx, "★", x, 10, size, f.c(*stars[i % 6]), weight=Pango.Weight.HEAVY)
                x += w
            w, _ = text(ctx, part, x, 10, size, self.white, weight=Pango.Weight.HEAVY)
            x += w
        self.ticker_speed = max(1, round(4 * self.scale))  # Device pixels per frame.

    # -- per frame
    def _draw_frame(self, ctx, n, t):
        f = self.f
        tc = f"{n // self.nominal // 3600:02}:{n // self.nominal // 60 % 60:02}:{n // self.nominal % 60:02}:" \
             f"{n % self.nominal:02}"
        text(ctx, f"TC {tc}   F {n:04}", 1880, 58, 22, self.white, family="Noto Sans Mono", align=1.0)
        self._sync(ctx, n, t)
        for i, cx, cy, cw, ch in self.frame_cells():
            lit = n % self.nominal == i
            rounded(ctx, cx, cy, cw, ch, 5)
            ctx.set_source_rgb(*(f.c(1, 0.85, 0, f.bright(400)) if lit else f.grey(f.white * 0.08)))
            ctx.fill()
            text(ctx, str(i), cx + cw / 2, cy + 7, 15, f.grey(0) if lit else self.dim, align=0.5)
        self._ticker(ctx, n)
        self._checklist(ctx, t)
        self._speakers(ctx, t)
        self._bug(ctx, t)
        self._pixel(ctx, t)
        self._speech(ctx, t)
        self._celebrate(ctx, t)

    def _sync(self, ctx, n, t):
        f = self.f
        x, y, _w, _h = CHARTS["sync"]
        cx, cy, r = x + 76, y + 76, 40
        flash = n > 0 and math.floor(n / self.fps) != math.floor((n - 2) / self.fps)
        ctx.arc(cx, cy, r, 0, 2 * math.pi)
        ctx.set_source_rgb(*(f.grey(f.bright(600)) if flash else f.grey(f.white * 0.1)))
        ctx.fill()
        a = 2 * math.pi * (t % 1)
        ctx.move_to(cx, cy)
        ctx.line_to(cx + r * 0.85 * math.sin(a), cy - r * 0.85 * math.cos(a))
        ctx.set_source_rgb(*(f.grey(0) if flash else self.white))
        ctx.set_line_width(5)
        ctx.stroke()
        if flash:
            text(ctx, "CLICK!", x + 300, y + 92, 26, f.c(1, 0.85, 0, f.bright(600)), weight=Pango.Weight.HEAVY,
                 align=0.5)

    def _ticker(self, ctx, n):
        ctx.save()
        ctx.identity_matrix()
        top = self.device(962)
        offset = (n * self.ticker_speed) % self.ticker_w
        ctx.rectangle(0, top, self.width, self.ticker.get_height())
        ctx.clip()
        x = -offset
        while x < self.width:
            ctx.set_source_surface(self.ticker, x, top)
            ctx.get_source().set_filter(cairo.Filter.NEAREST)
            ctx.paint()
            x += self.ticker_w
        ctx.restore()

    def _checklist(self, ctx, t):
        f = self.f
        for i, (at, _item, _quip, chart) in enumerate(ITEMS):
            p = clamp01((t - at) / 0.25)
            if p <= 0:
                continue
            y = 178 + i * 50
            pts = [(76, y + 16), (85, y + 26), (104, y - 4)]
            seg = [math.dist(pts[0], pts[1]), math.dist(pts[1], pts[2])]
            remaining = p * sum(seg)
            ctx.move_to(*pts[0])
            for (a, b), length in zip(itertools.pairwise(pts), seg, strict=True):
                u = min(1, remaining / length)
                ctx.line_to(a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u)
                remaining -= length
                if remaining <= 0:
                    break
            ctx.set_source_rgb(*self.tick_green)
            ctx.set_line_width(8)
            ctx.stroke()
            if chart is None:
                continue
            x, cy, w, h = CHARTS[chart]
            glow = 1 - clamp01((t - at) / 0.9)
            if glow > 0:
                grow = (1 - glow) * 10
                rounded(ctx, x - grow, cy - grow, w + 2 * grow, h + 2 * grow, 14 + grow)
                ctx.set_source_rgba(*self.highlight, glow)
                ctx.set_line_width(5)
                ctx.stroke()
            s = back_out((t - at) / 0.3)
            sx, sy = x + w - 4, cy + 4
            ctx.save()
            ctx.translate(sx, sy)
            ctx.scale(s, s)
            ctx.arc(0, 0, 15, 0, 2 * math.pi)
            ctx.set_source_rgb(*self.tick_green)
            ctx.fill()
            ctx.move_to(-7, 0), ctx.line_to(-2, 6), ctx.line_to(8, -6)
            ctx.set_source_rgb(*f.grey(0))
            ctx.set_line_width(4)
            ctx.stroke()
            ctx.restore()

    def _speakers(self, ctx, t):
        f = self.f
        for at, x, label, side in ((LEFT_AT, 80, "L", -1), (RIGHT_AT, 290, "R", 1)):
            on = clamp01(1 - (t - at) / 0.5) if t >= at else 0
            ctx.save()
            ctx.translate(x, SPEAKER_Y)
            ctx.scale(side * -1, 1)
            ctx.rectangle(-8, -12, 12, 24)
            ctx.move_to(4, -12), ctx.line_to(20, -26), ctx.line_to(20, 26), ctx.line_to(4, 12)
            ctx.close_path()
            ctx.set_source_rgb(*(self.white if on else self.dim))
            ctx.fill()
            if on:
                ctx.set_line_width(4)
                for k in range(3):
                    ctx.arc(20, 0, 14 + k * 12 + (1 - on) * 10, -0.7, 0.7)
                    ctx.set_source_rgba(*f.c(1, 0.85, 0, f.bright(400)), on)
                    ctx.stroke()
            ctx.restore()
            text(ctx, label, x, SPEAKER_Y + 30, 18, self.white if on else self.dim, align=0.5)

    def _bug(self, ctx, t):
        if t < BUG_IN:
            return
        f = self.f
        x = bug_x(t)
        squashed = t >= JUMP_END
        walking = t < BUG_STOP
        ctx.save()
        ctx.translate(x, FLOOR)
        if squashed:
            k = clamp01((t - JUMP_END) / 0.15)
            ctx.save()
            star(ctx, 0, -4, 70 * k, points=9, inner=0.45, turn=0.3)
            ctx.set_source_rgb(*f.c(0.6, 1, 0.1, f.white * 0.6))
            ctx.fill()
            ctx.restore()
            ctx.scale(1.5, 0.22)
        phase = t * 22 if walking else t * 6
        ctx.set_source_rgb(*f.grey(1))
        ctx.set_line_width(3)
        for i in range(3):
            for side in (-1, 1):
                lx = -10 + i * 10
                swing = 5 * math.sin(phase + i * 2 + (side > 0) * math.pi)
                ctx.move_to(lx, -12), ctx.line_to(lx + swing + side * 2, 0)
        ctx.stroke()
        ctx.save()
        ctx.translate(0, -18)
        ctx.scale(1.0, 0.62)
        ctx.arc(2, 0, 20, 0, 2 * math.pi)
        ctx.restore()
        ctx.set_source_rgb(*f.c(1, 0.02, 0.02, f.white * 0.8))
        ctx.fill()
        ctx.set_source_rgb(*f.grey(1))
        ctx.move_to(4, -30), ctx.line_to(4, -6)
        ctx.set_line_width(2)
        ctx.stroke()
        for sx, sy in ((-6, -22), (12, -20), (-2, -13), (13, -13)):
            ctx.arc(sx, sy, 3, 0, 2 * math.pi)
            ctx.fill()
        ctx.arc(-18, -16, 9, 0, 2 * math.pi)
        ctx.fill()
        ctx.move_to(-22, -22), ctx.curve_to(-28, -34, -34, -34, -38, -30)
        ctx.move_to(-17, -23), ctx.curve_to(-20, -36, -26, -38, -30, -36)
        ctx.stroke()
        eye_white = self.white
        for ex in (-22, -15):
            if squashed:
                ctx.set_source_rgb(*eye_white)
                ctx.move_to(ex - 2, -19), ctx.line_to(ex + 2, -15)
                ctx.move_to(ex + 2, -19), ctx.line_to(ex - 2, -15)
                ctx.set_line_width(1.5)
                ctx.stroke()
            else:
                ctx.arc(ex, -18, 2.8, 0, 2 * math.pi)
                ctx.set_source_rgb(*eye_white)
                ctx.fill()
                look = -1 if walking else 0.6  # Nervous glance up at Pixel once it stops.
                ctx.arc(ex + look, -18 - (0 if walking else 1.2), 1.3, 0, 2 * math.pi)
                ctx.set_source_rgb(*f.grey(0))
                ctx.fill()
        ctx.restore()

    def _pixel_state(self, t):
        x, lift, sx, sy, mouth = HOME_X, 0.0, 1.0, 1.0, "smile"
        sy += 0.02 * math.sin(2 * math.pi * 1.1 * t)
        if t < DROP_END:
            lift = 900 * (1 - (t / DROP_END) ** 2)
            sx, sy, mouth = 0.9, 1.12, "o"
        elif t < JUMP_START - 0.15:
            k = t - DROP_END
            if k < 0.8:
                q = 0.3 * math.exp(-k * 7) * math.cos(k * 26)
                sx, sy = 1 + q * 0.8, 1 - q
        elif t < JUMP_START:
            sx, sy = 1.1, 0.86
        elif t < JUMP_END:
            u = (t - JUMP_START) / (JUMP_END - JUMP_START)
            x = HOME_X + (STOMP_X - HOME_X) * u
            lift = 4 * 230 * u * (1 - u)
            sx, sy = 0.9, 1.12
        else:
            x = STOMP_X
            k = t - JUMP_END
            if k < 0.8:
                q = 0.3 * math.exp(-k * 7) * math.cos(k * 26)
                sx, sy = 1 + q * 0.8, 1 - q
        for start, end, _words, m in SPEECH:
            if start <= t < end:
                mouth = m
        # Where to look: camera, speakers, the chart being checked, or the bug.
        look = (0.0, 0.3)
        if LEFT_AT - 0.1 <= t < RIGHT_AT - 0.1:
            look = (-1.0, 0.2)
        elif RIGHT_AT - 0.1 <= t < 2.0:
            look = (1.0, 0.2)
        for at, _item, _quip, chart in ITEMS:
            if chart and at - 0.35 <= t < at + 0.75:
                cx, cy, cw, ch = CHARTS[chart]
                look = (cx + cw / 2, cy + ch / 2)
        if 8.4 <= t < JUMP_END + 0.2:
            look = (bug_x(t), FLOOR - 10)
        blink = max([1 - abs(t - b) / 0.07 for b in BLINKS] + [0.0])
        return x, lift, sx, sy, mouth, look, blink

    def _pixel(self, ctx, t):
        f = self.f
        x, lift, sx, sy, mouth, look, blink = self._pixel_state(t)
        size, feet = 170.0, 18.0
        bw, bh = size * sx, size * sy
        bottom = FLOOR - feet - lift
        top = bottom - bh
        cy = bottom - bh / 2
        # Shadow shrinks as Pixel rises.
        shadow = max(0.25, 1 - lift / 600)
        ctx.save()
        ctx.translate(x, FLOOR + 2)
        ctx.scale(shadow * 90, shadow * 12)
        ctx.arc(0, 0, 1, 0, 2 * math.pi)
        ctx.restore()
        ctx.set_source_rgba(*f.grey(0), 0.6)
        ctx.fill()
        # Feet.
        ctx.set_source_rgb(*self.ink)
        tuck = 6 if lift > 1 else 0
        for side in (-1, 1):
            ctx.save()
            ctx.translate(x + side * bw * 0.24, bottom + feet / 2 - tuck)
            ctx.scale(30, 11)
            ctx.arc(0, 0, 1, 0, 2 * math.pi)
            ctx.restore()
            ctx.fill()
        # Antenna with a properly HDR light bulb.
        wobble = 0.15 * math.sin(t * 9) + (0.4 if lift > 1 else 0) * math.sin(t * 20)
        ax, ay = x + 60 * math.sin(wobble), top - 60 * math.cos(wobble)
        ctx.move_to(x, top + 2), ctx.line_to(ax, ay)
        ctx.set_source_rgb(*self.ink)
        ctx.set_line_width(6)
        ctx.stroke()
        bulb = f.c(1, 0.3, 0.05, f.bright(150 + 850 * (0.5 + 0.5 * math.sin(t * 7))))
        glow = cairo.RadialGradient(ax, ay, 4, ax, ay, 46)
        glow.add_color_stop_rgba(0, *bulb, 0.65)
        glow.add_color_stop_rgba(1, *bulb, 0)
        ctx.set_source(glow)
        ctx.arc(ax, ay, 46, 0, 2 * math.pi)
        ctx.fill()
        ctx.arc(ax, ay, 12, 0, 2 * math.pi)
        ctx.set_source_rgb(*bulb)
        ctx.fill()
        # Arms: the left waves hello, the right points at whatever is being checked.
        lx, ly = x - bw / 2, cy + 10
        rx, ry = x + bw / 2, cy + 10
        wave = 0.8 <= t < 1.9
        left_angle = math.radians(-140 + 25 * math.sin(t * 18)) if wave else math.radians(120)
        if isinstance(look[0], float) and abs(look[0]) <= 1 and look[1] <= 1:
            right_angle = math.radians(60)
        else:
            right_angle = math.atan2(look[1] - ry, look[0] - rx)
        ctx.set_source_rgb(*self.ink)
        ctx.set_line_width(9)
        for (sx0, sy0), angle in (((lx, ly), left_angle), ((rx, ry), right_angle)):
            hx, hy = sx0 + 62 * math.cos(angle), sy0 + 62 * math.sin(angle)
            ctx.move_to(sx0, sy0), ctx.line_to(hx, hy)
            ctx.stroke()
            ctx.arc(hx, hy, 10, 0, 2 * math.pi)
            ctx.fill()
        # Body: a very wide-gamut teal.
        rounded(ctx, x - bw / 2, top, bw, bh, 46)
        ctx.set_source(gradient(0, top, 0, bottom, lambda u: f.c(0.25 - 0.23 * u, 1.0, 0.75 - 0.2 * u,
                                                                    f.white * (1.15 - 0.45 * u)), 8))
        ctx.fill_preserve()
        ctx.set_source_rgb(*self.ink)
        ctx.set_line_width(7)
        ctx.stroke()
        # Eyes follow `look`: a direction (camera/speakers) or a point on screen.
        if isinstance(look[0], float) and abs(look[0]) <= 1 and look[1] <= 1:
            dx, dy = look
        else:
            vx, vy = look[0] - x, look[1] - (top + bh * 0.38)
            d = math.hypot(vx, vy) or 1
            dx, dy = vx / d, vy / d
        shades = smooth((t - SHADES_AT) / 0.25) if t >= SHADES_AT else 0
        for side in (-1, 1):
            ex, ey = x + side * bw * 0.2, top + bh * 0.38
            ctx.save()
            ctx.translate(ex, ey)
            ctx.scale(1, max(0.08, 1 - blink))
            ctx.arc(0, 0, 24, 0, 2 * math.pi)
            ctx.set_source_rgb(*self.white)
            ctx.fill_preserve()
            ctx.set_source_rgb(*self.ink)
            ctx.set_line_width(4)
            ctx.stroke()
            ctx.arc(dx * 10, dy * 10, 11, 0, 2 * math.pi)
            ctx.set_source_rgb(*f.grey(0))
            ctx.fill()
            ctx.arc(dx * 10 + 4, dy * 10 - 4, 3.5, 0, 2 * math.pi)
            ctx.set_source_rgb(*f.grey(f.bright(1000)))  # Specular catchlight.
            ctx.fill()
            ctx.restore()
            ctx.save()
            ctx.translate(ex + side * 14, ey + 38)
            ctx.scale(15, 8)
            ctx.arc(0, 0, 1, 0, 2 * math.pi)
            ctx.restore()
            ctx.set_source_rgba(*f.c(1, 0.3, 0.5, f.white * 0.8), 0.55)
            ctx.fill()
        # Mouth.
        mx, my = x, top + bh * 0.7
        ctx.set_source_rgb(*self.ink)
        ctx.set_line_width(6)
        if mouth == "o":
            ctx.save()
            ctx.translate(mx, my + 4)
            ctx.scale(10, 13)
            ctx.arc(0, 0, 1, 0, 2 * math.pi)
            ctx.restore()
            ctx.fill()
        elif mouth == "yell":
            ctx.move_to(mx - 26, my - 4)
            ctx.curve_to(mx - 20, my + 34, mx + 20, my + 34, mx + 26, my - 4)
            ctx.close_path()
            ctx.fill()
        elif mouth == "grin":
            ctx.move_to(mx - 30, my - 6)
            ctx.curve_to(mx - 18, my + 22, mx + 18, my + 22, mx + 30, my - 6)
            ctx.close_path()
            ctx.fill_preserve()
            ctx.clip()
            ctx.rectangle(mx - 30, my - 8, 60, 9)
            ctx.set_source_rgb(*self.white)
            ctx.fill()
            ctx.reset_clip()
        else:
            ctx.arc(mx, my - 14, 22, math.radians(35), math.radians(145))
            ctx.stroke()
        if shades:
            drop = (1 - shades) * -260
            gy = top + bh * 0.36 + drop
            for side in (-1, 1):
                rounded(ctx, x + side * bw * 0.2 - 32, gy - 20, 64, 38, 12)
            ctx.set_source_rgb(*f.grey(0.3))
            ctx.fill()
            ctx.move_to(x - bw * 0.2 + 30, gy - 8), ctx.line_to(x + bw * 0.2 - 30, gy - 8)
            ctx.set_line_width(6)
            ctx.stroke()
            for side in (-1, 1):
                gx = x + side * bw * 0.2
                ctx.move_to(gx - 20, gy - 10), ctx.line_to(gx - 8, gy - 2)
            ctx.set_source_rgb(*f.grey(f.bright(800)))
            ctx.set_line_width(3)
            ctx.stroke()

    def _speech(self, ctx, t):
        for start, end, words, mouth in SPEECH:
            if not start <= t < end:
                continue
            px, lift, *_ = self._pixel_state(t)
            pop = back_out((t - start) / 0.15)
            size = 34 if mouth == "yell" else 25
            _w, h = text(ctx, words, 0, 0, size, self.ink, width=310, measure=True,
                        weight=Pango.Weight.HEAVY if mouth == "yell" else Pango.Weight.BOLD)
            bx, by, bw, bh = 340, 734 - h - 32, 350, h + 32
            ccx, ccy = bx + bw / 2, by + bh
            ctx.save()
            ctx.translate(ccx, ccy)
            ctx.scale(pop, pop)
            ctx.translate(-ccx, -ccy)
            rounded(ctx, bx, by, bw, bh, 22)
            head = FLOOR - 18 - lift - 170
            base = min(max(px + 30, bx + 30), bx + bw - 60)
            ctx.move_to(base, by + bh - 2)
            ctx.line_to(px + 60 if px < bx else px + 30, head + 24)
            ctx.line_to(base + 34, by + bh - 2)
            ctx.close_path()
            ctx.set_source_rgb(*self.white)
            ctx.fill()
            text(ctx, words, bx + 20, by + 16, size, self.ink, width=310,
                 weight=Pango.Weight.HEAVY if mouth == "yell" else Pango.Weight.BOLD)
            ctx.restore()

    def _celebrate(self, ctx, t):
        f = self.f
        if t >= CONFETTI_AT:
            k = t - CONFETTI_AT
            ox, oy = STOMP_X, FLOOR - 120
            for angle, speed, spin, size, hue_, sparkle, depth in self.confetti:
                px = ox + math.cos(angle) * speed * k * 1.3
                py = oy + math.sin(angle) * speed * k + 900 * k * k
                if sparkle:
                    star(ctx, px, py, size * 1.6, turn=spin + k * 6)
                    ctx.set_source_rgb(*f.grey(f.bright(1000 * depth)))
                    ctx.fill()
                    continue
                ctx.save()
                ctx.translate(px, py)
                ctx.rotate(spin + k * 8 * depth)
                ctx.scale(math.cos(spin * 3 + k * 14), 1)
                ctx.rectangle(-size, -size * 0.35, size * 2, size * 0.7)
                ctx.restore()
                ctx.set_source_rgb(*f.c(*hue_, f.white * 1.4 * depth))
                ctx.fill()
        if t >= BANNER_AT:
            s = back_out((t - BANNER_AT) / 0.35)
            ctx.save()
            ctx.translate(1310, 540)
            ctx.rotate(-0.06)
            ctx.scale(s, s)
            rounded(ctx, -470, -70, 940, 140, 30)
            ctx.set_source_rgb(*f.c(0, 1, 0.25, f.white * 0.9))
            ctx.fill_preserve()
            ctx.set_source_rgb(*self.ink)
            ctx.set_line_width(8)
            ctx.stroke()
            text(ctx, "ALL TESTS PASSED", 0, -64, 82, self.ink, weight=Pango.Weight.HEAVY, align=0.5)
            text(ctx, "(one bug was harmed)", 0, 36, 22, self.ink, italic=True, align=0.5)
            ctx.restore()


def hue(u):
    """Fully saturated hue around the gamut edge, 0-1."""
    h = (u * 6) % 6
    x = 1 - abs(h % 2 - 1)
    return [(1, x, 0), (x, 1, 0), (0, 1, x), (0, x, 1), (x, 0, 1), (1, 0, x)][int(h) % 6]


# --- Sound ---------------------------------------------------------------------------

def soundtrack(fps: Fraction) -> tuple[array.array, array.array]:
    n = int(DURATION * RATE)
    left, right = array.array("f", bytes(4 * n)), array.array("f", bytes(4 * n))
    rng = random.Random(3)

    def add(at, length, sample, gain=0.3, pan=0.0):
        start = int(at * RATE)
        gl, gr = gain * min(1, 1 - pan), gain * min(1, 1 + pan)
        for i in range(int(length * RATE)):
            j = start + i
            if j >= n:
                break
            v = sample(i / RATE)
            left[j] += gl * v
            right[j] += gr * v

    def sweep(f0, f1, length, decay=6.0, wobble=0.0, harmonics=1):
        phase = [0.0]

        def sample(x):
            freq = f0 + (f1 - f0) * x / length
            freq *= 1 + wobble * math.sin(2 * math.pi * 9 * x)
            phase[0] += 2 * math.pi * freq / RATE
            v = sum(math.sin(phase[0] * k) / k for k in range(1, harmonics * 2, 2))
            return v * math.exp(-decay * x) * min(1, x * 400)
        return sample

    add(DROP_END, 0.5, sweep(160, 520, 0.5, 5, wobble=0.08), 0.35)                  # Boing.
    add(LEFT_AT, 0.3, sweep(660, 880, 0.3, 8), 0.35, pan=-1)                         # Left ear…
    add(RIGHT_AT, 0.3, sweep(880, 1100, 0.3, 8), 0.35, pan=1)                        # …right ear!
    for k in range(1, int(DURATION) + 1):                                            # Clap-o-meter clicks,
        at = math.ceil(k * fps - 1e-9) / fps                                         # on the flash frame.
        if at < DURATION:
            add(float(at), 0.03, lambda x: math.sin(2 * math.pi * 2000 * x) * math.exp(-x * 220), 0.6)
    for at, *_ in ITEMS:                                                             # Ding per tick.
        add(at, 0.7, lambda x: (math.sin(2 * math.pi * 1318.5 * x) + 0.5 * math.sin(2 * math.pi * 2637 * x))
            * math.exp(-x * 6), 0.18)
    t = BUG_IN + 0.3
    while t < BUG_STOP:                                                              # Pitter-patter.
        add(t, 0.02, lambda x: math.sin(2 * math.pi * 3200 * x) * math.exp(-x * 300), 0.05, pan=0.6)
        t += 0.11
    add(JUMP_START, 0.5, sweep(400, 1300, 0.5, 1.5), 0.2)                            # Slide whistle.
    lp = [0.0]

    def splat(x):
        lp[0] += 0.15 * (rng.uniform(-1, 1) - lp[0])
        return lp[0] * 4 * math.exp(-x * 12)
    add(JUMP_END, 0.35, splat, 0.6)
    for i, note in enumerate((523.25, 659.25, 783.99, 1046.5)):                      # Fanfare.
        length = 0.9 if i == 3 else 0.25
        add(CONFETTI_AT + i * 0.11, length, sweep(note, note, length, 3 if i == 3 else 9, harmonics=3), 0.16)
    add(SHADES_AT + 0.25, 0.6, sweep(110, 70, 0.6, 4, harmonics=2), 0.4)             # Bwowww.
    return left, right


def write_wav(path: Path, fps: Fraction) -> None:
    left, right = soundtrack(fps)
    gain = 0.7 / max(0.7, *map(abs, left), *map(abs, right))  # Peak at -3 dBFS at most.
    pcm = array.array("h", bytes(4 * len(left)))
    for i, (a, b) in enumerate(zip(left, right, strict=True)):
        pcm[2 * i] = int(a * gain * 32767)
        pcm[2 * i + 1] = int(b * gain * 32767)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(2), out.setsampwidth(2), out.setframerate(RATE)
        out.writeframes(pcm.tobytes())


# --- Encoding ------------------------------------------------------------------------

MASTER = "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L({peak}0000,50)"  # P3 D65, nits x 10^4
ENCODERS = {
    "sdr": ["-c:v", "libx264", "-preset", "slow", "-crf", "12", "-pix_fmt", "yuv420p", "-color_primaries", "bt709",
            "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv"],
    "hdr": ["-c:v", "libx265", "-preset", "medium", "-crf", "12", "-pix_fmt", "yuv420p10le", "-color_primaries",
            "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc", "-color_range", "tv", "-x265-params",
            "log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:range=limited:hdr10=1"
            ":master-display={master}:max-cll={peak},180"],
    "hlg": ["-c:v", "libx265", "-preset", "medium", "-crf", "12", "-pix_fmt", "yuv420p10le", "-color_primaries",
            "bt2020", "-color_trc", "arib-std-b67", "-colorspace", "bt2020nc", "-color_range", "tv", "-x265-params",
            "log-level=error:colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc:range=limited"],
}


def raw_input(width, height, fps):
    return ["-f", "rawvideo", "-pix_fmt", "rgbf32le", "-s", f"{width}x{height}", "-r", str(fps), "-i", "-"]


def to_yuv(fmt: Format) -> list[str]:
    """RGB signal values -> limited-range YCbCr, tagged for the format (the transfer is already applied)."""
    matrix, prim = ("709", "709") if fmt.key == "sdr" else ("2020_ncl", "2020")
    trc = {"sdr": "709", "hdr": "smpte2084", "hlg": "arib-std-b67"}[fmt.key]
    pix = "yuv420p" if fmt.bits == 8 else "yuv420p10le"
    return ["-vf", f"format=gbrpf32le,zscale=tin={trc}:t={trc}:pin={prim}:p={prim}:rin=full:r=limited:m={matrix}"
                   f":d=error_diffusion:c=left,format={pix}"]


def encode_segment(job):
    key, width, height, fps, first, last, path = job
    fmt = FORMATS[key]
    card = Card(fmt, width, height, fps)
    peak = round(fmt.peak)
    encoder = [a.replace("{master}", MASTER.format(peak=peak)).replace("{peak}", str(peak)) for a in ENCODERS[key]]
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-y", *raw_input(width, height, fps), *to_yuv(fmt),
                             *encoder, str(path)], stdin=subprocess.PIPE)
    try:
        for n in range(first, last):
            proc.stdin.write(card.render(n))
    finally:
        proc.stdin.close()
    if proc.wait():
        raise SystemExit(f"ffmpeg failed encoding {path.name}")


def make_clip(key: str, fps: Fraction, width: int, height: int, output: Path, jobs: int) -> None:
    frames = int(DURATION * fps)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        bounds = [frames * i // jobs for i in range(jobs + 1)]
        segments = [(key, width, height, fps, a, b, tmp / f"part{i}.mkv")
                    for i, (a, b) in enumerate(itertools.pairwise(bounds))]
        write_wav(tmp / "sound.wav", fps)
        with multiprocessing.get_context("fork").Pool(jobs) as pool:
            pool.map(encode_segment, segments)
        (tmp / "parts.txt").write_text("".join(f"file '{s[-1]}'\n" for s in segments))
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(tmp / "parts.txt"),
                        "-i", str(tmp / "sound.wav"), "-map", "0:v", "-map", "1:a", "-c:v", "copy",
                        "-c:a", "aac", "-b:a", "256k", "-metadata", "title=lg-tv-play test card",
                        str(output)], check=True)


def still(key: str, fps: Fraction, width: int, height: int, at: float, output: Path) -> None:
    fmt = FORMATS[key]
    card = Card(fmt, width, height, fps)
    data = card.render(int(at * fps))
    view = {"sdr": "format=rgb48le",
            "hdr": "format=gbrpf32le,zscale=tin=smpte2084:pin=2020:rin=full:t=linear:p=2020:r=full:npl=203,tonemap=mobius:desat=0,"
                   "zscale=t=709:p=709,format=rgb48le",
            "hlg": "format=gbrpf32le,zscale=tin=arib-std-b67:pin=2020:rin=full:t=linear:p=2020:r=full:npl=203,tonemap=mobius:desat=0,"
                   "zscale=t=709:p=709,format=rgb48le"}[key]
    subprocess.run(["ffmpeg", "-v", "error", "-y", *raw_input(width, height, fps), "-vf", view, "-frames:v", "1",
                    str(output)], input=bytes(data), check=True)


def self_test() -> None:
    """Colour maths against published values, then one small frame of each format."""
    def close(a, b, tol=2e-3):
        assert abs(a - b) < tol, (a, b)
    close(pq(100), 0.5081)
    close(pq(203), 0.5807)
    close(pq(1000), 0.7518)
    close(pq(10000), 1.0)
    close(FORMATS["hlg"].grey(203)[0], 0.75)
    close(FORMATS["hlg"].grey(1000)[0], 1.0)
    close(FORMATS["sdr"].grey(100)[0], 1.0)
    assert FORMATS["sdr"].c(0, 1, 0, gamut="2020") == (0.0, 1.0, 0.0)  # Clipped to BT.709's green.
    assert gamut_exit((1, 0, 0), "709") < gamut_exit((1, 0, 0), "p3") < 1
    for key in FORMATS:
        card = Card(FORMATS[key], 480, 270, Fraction(24000, 1001))
        data = memoryview(card.render(250)).cast("f")
        assert len(data) == 480 * 270 * 3
        # The top-left corner pixel belongs to the overscan bracket: 70 % of graphics white.
        close(data[0], FORMATS[key].grey(FORMATS[key].white * 0.7)[0], 2e-4)
    print("ok")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("format", nargs="?", choices=list(FORMATS))
    parser.add_argument("-o", "--output", type=Path)
    parser.add_argument("--fps", type=Fraction, default=Fraction(24000, 1001))
    parser.add_argument("--peak", type=int, choices=(1000, 4000, 10000), default=1000,
                        help="HDR10 only: the master's peak in nits (content and metadata)")
    parser.add_argument("--size", default="3840x2160")
    parser.add_argument("--still", type=float, metavar="SECONDS", help="render one frame to a PNG")
    parser.add_argument("--jobs", type=int, default=4, help="parallel render/encode segments")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    if not args.format or not args.output:
        parser.error("give a format and --output")
    width, height = (int(v) for v in args.size.split("x"))
    FORMATS["hdr"] = dataclasses.replace(FORMATS["hdr"], peak=args.peak)  # Forked workers inherit it.
    if args.still is not None:
        still(args.format, args.fps, width, height, args.still, args.output)
    else:
        make_clip(args.format, args.fps, width, height, args.output, max(1, args.jobs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
