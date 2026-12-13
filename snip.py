#!/usr/bin/env python3
"""snip: fast in-place screenshot tool for Hyprland and other wlroots compositors.

  Left-drag      select an area; then drag its edges/corners to resize, inside to move
  Right-click    select the whole monitor under the cursor
  R              clear the selection and start over
  Toolbar        adjust / pen / highlighter / shapes / text / blur  |  undo, redo, copy, save
                 (hover a tool for its options: size, shape kind, colour)
  Colours        each tool has its own colour; the rainbow swatch in its menu opens that tool's
                 picker (with eyedropper). I = eyedropper. Custom colours are remembered per tool
  Text tool      click to place, type; Enter new line, Backspace, Esc finish editing
  Enter, Ctrl+C  copy to clipboard        Ctrl+S  save to the screenshots folder
  Ctrl+Z         undo                     Ctrl+Shift+Z / Ctrl+Y  redo
  Esc            cancel

Normally started through the `snip` launcher, which keeps one resident process (--daemon) so a
screenshot only costs the capture itself; the launcher signals it with SIGUSR1, or starts it.
It exits after 10 idle minutes so it uses no memory between bursts of use.

Environment:
  SNIP_SAVE_DIR    where Ctrl+S saves (default: $XDG_PICTURES_DIR/Screenshots)
  SNIP_IDLE_SECS   resident process idle timeout in seconds (default 600)
  SNIP_BENCH       development: time the overlay instead of delivering (e.g. SNIP_BENCH=cancel)
"""
import os
import sys
import time

T0 = time.perf_counter()
LAYER_SHELL_LIB = "libgtk4-layer-shell.so.0"     # soname: resolved by the dynamic loader
STATE_FILE = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
                          "snip", "state.json")
IDLE_SECS = int(os.environ.get("SNIP_IDLE_SECS", 600))      # resident process quits after this


def _ensure_preload():
    # gtk4-layer-shell must be loaded before libwayland-client when used from Python.
    pre = os.environ.get("LD_PRELOAD", "")
    if "libgtk4-layer-shell" not in pre:
        os.environ["LD_PRELOAD"] = (LAYER_SHELL_LIB + " " + pre).strip()
        os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)] + sys.argv[1:])


if __name__ == "__main__":
    _ensure_preload()

import fcntl
import io
import json
import math
import subprocess
import threading

import cairo

# ---------------------------------------------------------------- look & feel
COLORS = ["#ff453a", "#ff9f0a", "#ffd60a", "#32d74b", "#0a84ff", "#bf5af2", "#ffffff", "#1c1c1e"]
WIDTHS = [3, 6, 10]
HL_WIDTHS = [14, 22, 32]        # highlighter stroke widths
HL_ALPHA = 0.42
DRAW_TOOLS = ("pen", "highlight", "shape", "text")
FONT_SIZES = [16, 24, 36]
SHAPES = ["rect", "ellipse", "arrow", "line"]
ACCENT = (0.36, 0.62, 1.0)
BAR_BG = (0.11, 0.11, 0.13, 0.94)
ICON_FG = (0.93, 0.93, 0.96)
BTN = 36        # toolbar button size
PAD = 6         # padding inside bars
GAP = 8         # distance between region / bar / submenu
SEP = 11        # separator width between tool and action buttons
ITEM = 30       # submenu item size


def rgb(h):
    return tuple(int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))


def to_hex(r, g, b):
    return "#%02x%02x%02x" % tuple(round(min(max(c, 0), 1) * 255) for c in (r, g, b))


def save_dir():
    if os.environ.get("SNIP_SAVE_DIR"):
        return os.path.expanduser(os.environ["SNIP_SAVE_DIR"])
    pictures = os.path.expanduser("~/Pictures")
    try:
        with open(os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                               "user-dirs.dirs")) as f:
            for line in f:
                if line.startswith("XDG_PICTURES_DIR="):
                    pictures = os.path.expandvars(line.split("=", 1)[1].strip().strip('"'))
    except OSError:
        pass
    return os.path.join(pictures, "Screenshots")


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def rounded_rect(cr, x, y, w, h, r):
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def inside(r, x, y):
    return r[0] <= x <= r[0] + r[2] and r[1] <= y <= r[1] + r[3]


def pil_to_surface(im):
    im = im.convert("RGBA")
    data = bytearray(im.tobytes("raw", "BGRA"))
    stride = cairo.ImageSurface.format_stride_for_width(cairo.FORMAT_ARGB32, im.width)
    return cairo.ImageSurface.create_for_data(data, cairo.FORMAT_ARGB32, im.width, im.height, stride)


def paint_surface(cr, surf, px_per_unit, smooth=False):
    cr.save()
    cr.scale(1 / px_per_unit, 1 / px_per_unit)
    cr.set_source_surface(surf, 0, 0)
    pat = cr.get_source()
    pat.set_filter(cairo.FILTER_BILINEAR if smooth else cairo.FILTER_GOOD)
    pat.set_extend(cairo.EXTEND_PAD)
    cr.paint()
    cr.restore()


class Mon:
    """One monitor: its frozen screenshot (raw RGB from grim) and GPU textures made from it."""

    def __init__(self, name, x, y, pw, ph, scale, raw):
        self.name, self.x, self.y = name, x, y
        self.pw, self.ph, self.raw = pw, ph, raw          # raw = packed RGB rows
        self.w, self.h = round(pw / scale), round(ph / scale)
        self.ps = pw / self.w                             # image px per logical px
        self.tex = self.blur_tex = self.hide_tex = None   # Gdk textures (GPU)
        self.blur_pil = self.hide_pil = None              # small blurred images (PIL)
        self.blur_ps = self.hide_ps = 1
        self._hide_surf = None
        self.area = None

    def pil(self):
        from PIL import Image
        return Image.frombuffer("RGB", (self.pw, self.ph), self.raw, "raw", "RGB", 0, 1)

    def prepare_blurs(self):
        """Runs in a worker thread: Pillow releases the GIL for this heavy lifting."""
        from PIL import ImageFilter
        im = self.pil()
        self.blur_pil = im.reduce(4).filter(ImageFilter.GaussianBlur(4))       # backdrop
        self.hide_pil = im.reduce(10).filter(ImageFilter.GaussianBlur(2.5))    # blur tool
        self.blur_ps, self.hide_ps = self.blur_pil.width / self.w, self.hide_pil.width / self.w

    def hide_surface(self):
        if self._hide_surf is None:
            self._hide_surf = pil_to_surface(self.hide_pil)
        return self._hide_surf


def parse_ppm(data):
    """grim -t ppm output -> (width, height, offset of pixel data)."""
    fields, pos = [], 0
    while len(fields) < 4:
        while data[pos:pos + 1].isspace():
            pos += 1
        if data[pos:pos + 1] == b"#":
            pos = data.index(b"\n", pos)
            continue
        end = pos
        while not data[end:end + 1].isspace():
            end += 1
        fields.append(data[pos:end])
        pos = end
    return int(fields[1]), int(fields[2]), pos + 1


# ---------------------------------------------------------------- drawing
def text_layout(cr, a):
    import gi
    gi.require_version("Pango", "1.0")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Pango, PangoCairo
    lay = PangoCairo.create_layout(cr)
    fd = Pango.FontDescription.from_string("Sans Bold")
    fd.set_absolute_size(a["size"] * Pango.SCALE)
    lay.set_font_description(fd)
    lay.set_text(a["text"], -1)
    return lay


SCRATCH = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))


def measure_text(a):
    w, h = text_layout(SCRATCH, a).get_pixel_size()
    x, y = a["pos"]
    a["_bbox"] = (x, y, max(w, 2), max(h, a["size"] * 1.2))
    return a["_bbox"]


def annot_bounds(a):
    t = a["type"]
    if t == "text":
        x, y, w, h = measure_text(a)
        return (x - 2, y - 2, w + 4, h + 4)
    pts = a["pts"] if t in ("pen", "highlight") else [a["p0"], a["p1"]]
    m = 0 if t == "blur" else a["width"] + 2 + (max(12, a["width"] * 3.2) if t == "arrow" else 0)
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs) - m, min(ys) - m, max(xs) - min(xs) + 2 * m, max(ys) - min(ys) + 2 * m)


def draw_annot(cr, a, mon=None):
    if a["type"] == "blur":
        (x0, y0), (x1, y1) = a["p0"], a["p1"]
        if mon is None or abs(x1 - x0) < 1 or abs(y1 - y0) < 1:
            return
        cr.save()
        cr.rectangle(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        cr.clip()
        paint_surface(cr, mon.hide_surface(), mon.hide_ps, smooth=True)
        cr.restore()
        return
    if a["type"] == "text":
        lay = text_layout(cr, a)
        from gi.repository import PangoCairo
        w, h = lay.get_pixel_size()
        x, y = a["pos"]
        a["_bbox"] = (x, y, max(w, 2), max(h, a["size"] * 1.2))
        cr.save()
        cr.move_to(x, y)
        cr.set_source_rgb(*rgb(a["color"]))
        PangoCairo.show_layout(cr, lay)
        cr.restore()
        return
    t = a["type"]
    if t == "highlight":
        cr.set_source_rgba(*rgb(a["color"]), HL_ALPHA)   # one path, so overlaps don't darken
    else:
        cr.set_source_rgb(*rgb(a["color"]))
    cr.set_line_width(a["width"])
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    if t in ("pen", "highlight"):
        pts = a["pts"]
        if len(pts) == 1:
            cr.arc(pts[0][0], pts[0][1], a["width"] / 2, 0, 2 * math.pi)
            cr.fill()
            return
        cr.move_to(*pts[0])
        for p in pts[1:]:
            cr.line_to(*p)
        cr.stroke()
        return
    (x0, y0), (x1, y1) = a["p0"], a["p1"]
    if t == "rect":
        cr.rectangle(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        cr.stroke()
    elif t == "ellipse":
        rx, ry = abs(x1 - x0) / 2, abs(y1 - y0) / 2
        if rx < 0.5 or ry < 0.5:
            return
        cr.save()
        cr.translate((x0 + x1) / 2, (y0 + y1) / 2)
        cr.scale(rx, ry)
        cr.arc(0, 0, 1, 0, 2 * math.pi)
        cr.restore()
        cr.stroke()
    elif t == "line":
        cr.move_to(x0, y0)
        cr.line_to(x1, y1)
        cr.stroke()
    elif t == "arrow":
        length = math.hypot(x1 - x0, y1 - y0)
        if length < 1:
            return
        ang = math.atan2(y1 - y0, x1 - x0)
        head = min(max(12, a["width"] * 3.2), length)
        bx, by = x1 - math.cos(ang) * head * 0.7, y1 - math.sin(ang) * head * 0.7
        cr.move_to(x0, y0)
        cr.line_to(bx, by)
        cr.stroke()
        cr.move_to(x1, y1)
        cr.line_to(x1 - head * math.cos(ang - 0.45), y1 - head * math.sin(ang - 0.45))
        cr.line_to(x1 - head * math.cos(ang + 0.45), y1 - head * math.sin(ang + 0.45))
        cr.close_path()
        cr.fill()


def draw_color_dot(cr, cx, cy, color):
    cr.arc(cx + 8, cy + 8, 3.6, 0, 2 * math.pi)
    cr.set_source_rgb(*rgb(color))
    cr.fill_preserve()
    cr.set_source_rgba(0, 0, 0, 0.6)
    cr.set_line_width(1)
    cr.stroke()


def draw_icon(cr, kind, cx, cy, color=None):
    cr.save()
    cr.set_source_rgb(*ICON_FG)
    cr.set_line_width(1.8)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.translate(cx, cy)
    if kind == "highlight":
        if color:
            cr.set_source_rgba(*rgb(color), 0.9)
            cr.set_line_width(4)
            cr.move_to(-9, 8.5)
            cr.line_to(3, 8.5)
            cr.stroke()
            cr.set_source_rgb(*ICON_FG)
            cr.set_line_width(1.8)
        cr.save()
        cr.rotate(-math.pi / 4)
        cr.move_to(-9, -1.5)
        cr.line_to(-5, -4)
        cr.line_to(9, -4)
        cr.line_to(9, 4)
        cr.line_to(-5, 4)
        cr.line_to(-9, 1.5)
        cr.close_path()
        cr.move_to(-5, -4)
        cr.line_to(-5, 4)
        cr.stroke()
        cr.restore()
    elif kind == "eyedrop":
        cr.set_line_width(2.2)
        cr.move_to(-7, 7)
        cr.line_to(2, -2)
        cr.stroke()
        cr.arc(4.5, -4.5, 3.6, 0, 2 * math.pi)
        cr.fill()
        cr.set_line_width(1.6)
        cr.move_to(-1, -5)
        cr.line_to(5, 1)
        cr.stroke()
    elif kind == "pen":
        cr.save()
        cr.rotate(-math.pi / 4)
        cr.move_to(-9, 0)
        cr.line_to(-4, -3)
        cr.line_to(9, -3)
        cr.line_to(9, 3)
        cr.line_to(-4, 3)
        cr.close_path()
        cr.move_to(-4, -3)
        cr.line_to(-4, 3)
        cr.stroke()
        cr.restore()
    elif kind == "redo":
        cr.scale(-1, 1)
        draw_icon(cr, "undo", 0, 0)
    elif kind == "undo":
        cr.move_to(-4, -7)
        cr.line_to(-8, -3)
        cr.line_to(-4, 1)
        cr.move_to(-8, -3)
        cr.line_to(2, -3)
        cr.arc(2, 2.5, 5.5, -math.pi / 2, math.pi / 2)
        cr.line_to(-3, 8)
        cr.stroke()
    elif kind == "blur":
        for i in range(3):
            for j in range(3):
                cr.rectangle(-8 + i * 5.6, -8 + j * 5.6, 4.6, 4.6)
                cr.set_source_rgba(*ICON_FG, (0.35, 0.7, 1.0)[(i + j) % 3])
                cr.fill()
    elif kind == "text":
        cr.move_to(-7, -6)
        cr.line_to(-7, -8)
        cr.line_to(7, -8)
        cr.line_to(7, -6)
        cr.move_to(0, -8)
        cr.line_to(0, 8)
        cr.move_to(-3, 8)
        cr.line_to(3, 8)
        cr.stroke()
    elif kind == "adjust":
        cr.move_to(-5, -9)
        cr.line_to(-5, 6)
        cr.line_to(-1.5, 2.6)
        cr.line_to(1.6, 8.6)
        cr.line_to(4.2, 7.4)
        cr.line_to(1.2, 1.6)
        cr.line_to(6, 1.6)
        cr.close_path()
        cr.stroke()
    elif kind == "shape":
        cr.rectangle(-9, -9, 11, 11)
        cr.stroke()
        cr.arc(3, 3, 6, 0, 2 * math.pi)
        cr.stroke()
    elif kind == "copy":
        rounded_rect(cr, -8, -9, 11, 13, 2)
        cr.stroke()
        rounded_rect(cr, -3, -4, 11, 13, 2)
        cr.set_source_rgba(*BAR_BG[:3], 1)
        cr.fill_preserve()
        cr.set_source_rgb(*ICON_FG)
        cr.stroke()
    elif kind == "save":
        cr.move_to(0, -9)
        cr.line_to(0, 3)
        cr.move_to(-5, -2)
        cr.line_to(0, 3)
        cr.line_to(5, -2)
        cr.move_to(-9, 3)
        cr.line_to(-9, 8)
        cr.line_to(9, 8)
        cr.line_to(9, 3)
        cr.stroke()
    elif kind == "rect":
        cr.rectangle(-7, -6, 14, 12)
        cr.stroke()
    elif kind == "ellipse":
        cr.save()
        cr.scale(7.5, 6)
        cr.arc(0, 0, 1, 0, 2 * math.pi)
        cr.restore()
        cr.stroke()
    elif kind == "line":
        cr.move_to(-7, 7)
        cr.line_to(7, -7)
        cr.stroke()
    elif kind == "arrow":
        cr.move_to(-7, 7)
        cr.line_to(5, -5)
        cr.stroke()
        cr.move_to(7, -7)
        cr.line_to(0, -6)
        cr.line_to(6, 0)
        cr.close_path()
        cr.fill()
    cr.restore()


def pill_text(cr, text, x, y, size=13):
    cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(size)
    ext = cr.text_extents(text)
    w, h = ext.x_advance + 20, size + 14
    rounded_rect(cr, x, y, w, h, h / 2)
    cr.set_source_rgba(*BAR_BG)
    cr.fill()
    cr.set_source_rgb(*ICON_FG)
    cr.move_to(x + 10, y + h / 2 + size * 0.36)
    cr.show_text(text)
    return w, h


def text_width(cr, text, size=13):
    cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(size)
    return cr.text_extents(text).x_advance + 20


# ---------------------------------------------------------------- state
class Overlay:
    def __init__(self, mons):
        self.mons = mons
        self.phase = "select"          # "select" while choosing, "edit" once chosen
        self.mon = None                # monitor that owns the region
        self.region = None             # (x, y, w, h) in that monitor's logical coords
        self.prev = None               # region to restore if a reselect is just a click
        self.drag = None
        self.tool = "adjust"           # "adjust" (default), "pen" or "shape"
        self.shape = "rect"
        self.colors = {"pen": COLORS[0], "highlight": "#ffd60a", "shape": COLORS[0], "text": COLORS[0]}
        self.width = WIDTHS[1]
        self.hl_width = HL_WIDTHS[1]
        self.font = FONT_SIZES[1]
        self.editing = None            # text annotation being typed into
        self.annots = []
        self.redo_stack = []           # drawings removed by undo, newest last
        self.cur = None
        self.menu = None               # open submenu: "pen" / "shape"
        self.hover = None
        saved = load_state().get("custom")
        self.customs = saved if isinstance(saved, dict) else {}   # tool -> its own custom colour
        self.picker = None             # open colour picker: {"target", "h", "s", "v"}
        self.picking = False           # eyedropper armed
        self.pick_pos = None           # (mon, x, y) under the eyedropper
        self.on_redraw = lambda mon=None: None
        self.on_finish = lambda action: None

    # ---- layout of toolbar and submenu, in the region monitor's coords
    def layout(self):
        m = self.mon
        rx, ry, rw, rh = self.region
        bw, bh = PAD * 2 + 10 * BTN + SEP, BTN + PAD * 2
        bx = min(max(6, rx + rw / 2 - bw / 2), m.w - bw - 6)
        if ry + rh + GAP + bh <= m.h - 6:
            by, out = ry + rh + GAP, "down"
        elif ry - GAP - bh >= 6:
            by, out = ry - GAP - bh, "up"
        else:                                      # no room outside: sit inside the bottom edge
            by, out = ry + rh - bh - 16, "up"
        buttons, x = [], bx + PAD
        for bid in ("adjust", "pen", "highlight", "shape", "text", "blur", None, "undo", "redo", "copy", "save"):
            if bid is None:
                x += SEP
                continue
            buttons.append((bid, (x, by + PAD, BTN, BTN)))
            x += BTN
        L = {"bar": (bx, by, bw, bh), "buttons": buttons, "sep_x": bx + PAD + 6 * BTN + SEP / 2,
             "sub": None, "hit_sub": None, "items": [], "picker": None}
        if self.menu:
            sw, sh = PAD * 2 + (len(COLORS) + 1) * ITEM, PAD * 2 + 2 * ITEM + 4
            btn = dict(buttons)[self.menu]
            sx = min(max(6, btn[0] + BTN / 2 - sw / 2), m.w - sw - 6)
            down_y, up_y = by + bh + GAP, by - GAP - sh
            if out == "down":
                sy = down_y if down_y + sh <= m.h - 6 else up_y
            else:
                sy = up_y if up_y >= 6 else down_y
            L["sub"] = (sx, sy, sw, sh)
            # hit area also covers the gap between bar and submenu so hover survives crossing it
            L["hit_sub"] = (sx, min(sy, by + bh), sw, sh + GAP) if sy > by else (sx, sy, sw, sh + GAP)
            row1 = {"pen": [("size", w) for w in WIDTHS],
                    "highlight": [("hlsize", w) for w in HL_WIDTHS],
                    "shape": [("shape", s) for s in SHAPES],
                    "text": [("font", f) for f in FONT_SIZES]}[self.menu]
            for i, key in enumerate(row1):
                L["items"].append((key, (sx + PAD + i * ITEM, sy + PAD, ITEM, ITEM)))
            for i, c in enumerate(COLORS):
                L["items"].append((("color", c), (sx + PAD + i * ITEM, sy + PAD + ITEM + 4, ITEM, ITEM)))
            L["items"].append((("custom", None), (sx + PAD + len(COLORS) * ITEM, sy + PAD + ITEM + 4, ITEM, ITEM)))
        if self.picker and L["sub"]:
            pw, ph = PAD * 2 + (len(COLORS) + 1) * ITEM, PAD * 2 + 120 + 8 + 14 + 10 + 28
            if L["sub"]:
                sx, sy, sw, sh = L["sub"]
                px = sx
                if sy > by and sy + sh + GAP + ph <= m.h - 6:      # room past the submenu: continue outwards
                    py = sy + sh + GAP
                elif sy < by and sy - GAP - ph >= 6:
                    py = sy - GAP - ph
                else:                                              # otherwise sit beside the submenu
                    px = sx + sw + GAP if sx + sw + GAP + pw <= m.w - 6 else sx - GAP - pw
                    py = min(max(6, sy if sy > by else sy + sh - ph), m.h - ph - 6)
                    if px < 6:                                     # no room beside either: above/below the bar
                        px = sx
                        py = min(max(6, by - GAP - ph if sy > by else by + bh + GAP), m.h - ph - 6)
            ix, iw = px + PAD, pw - 2 * PAD
            L["picker"] = (px, py, pw, ph)
            L["sv"] = (ix, py + PAD, iw, 120)
            L["hue"] = (ix, py + PAD + 128, iw, 14)
            L["preview"] = (ix, py + PAD + 152, 44, 28)
            L["eye"] = (px + pw - PAD - 32, py + PAD + 152, 32, 28)
        return L

    def hit(self, x, y):
        if self.phase != "edit" or not self.region:
            return None
        L = self.layout()
        if L["picker"]:
            for part in ("sv", "hue", "eye"):
                if inside(L[part], x, y):
                    return ("picker", part)
            if inside(L["picker"], x, y):
                return ("picker", "panel")
        for key, r in L["items"]:
            if inside(r, x, y):
                return ("item", key)
        if L["hit_sub"] and inside(L["hit_sub"], x, y):
            return ("sub", None)
        for bid, r in L["buttons"]:
            if inside(r, x, y):
                return ("btn", bid)
        if inside(L["bar"], x, y):
            return ("bar", None)
        return None

    def handle_at(self, x, y):
        """Which part of the region is under (x, y): 'n','se',... for edges/corners, 'move' inside."""
        rx, ry, rw, rh = self.region
        T = 12
        if not (rx - T <= x <= rx + rw + T and ry - T <= y <= ry + rh + T):
            return None
        dl, dr, dt, db = abs(x - rx), abs(x - rx - rw), abs(y - ry), abs(y - ry - rh)
        v = ("n" if dt <= db else "s") if min(dt, db) <= T else ""
        h = ("w" if dl <= dr else "e") if min(dl, dr) <= T else ""
        if v or h:
            return v + h
        return "move" if inside(self.region, x, y) else None

    def adjust_to(self, x, y):
        d, m = self.drag, self.mon
        ox, oy, ow, oh = d["orig"]
        dx, dy = x - d["start"][0], y - d["start"][1]
        if d["mode"] == "move":
            self.region = (min(max(0, ox + dx), m.w - ow), min(max(0, oy + dy), m.h - oh), ow, oh)
            return
        x0, y0, x1, y1 = ox, oy, ox + ow, oy + oh
        if "w" in d["mode"]:
            x0 += dx
        if "e" in d["mode"]:
            x1 += dx
        if "n" in d["mode"]:
            y0 += dy
        if "s" in d["mode"]:
            y1 += dy
        x0, x1 = (min(max(0, v), m.w) for v in (x0, x1))
        y0, y1 = (min(max(0, v), m.h) for v in (y0, y1))
        self.region = (min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))

    # ---- colour picker
    def apply_color(self, target, hexv):
        """Set one tool's colour; other tools keep theirs."""
        self.colors[target] = hexv
        if target == "text" and self.editing:
            self.editing["color"] = hexv
        self.tool = target

    def open_picker(self, target):
        import colorsys
        h, s, v = colorsys.rgb_to_hsv(*rgb(self.customs.get(target) or self.colors[target]))
        self.picker = {"target": target, "h": h, "s": s, "v": v}

    def set_custom(self, hexv, update_hsv=False):
        if self.picker:
            self.customs[self.picker["target"]] = hexv
            if update_hsv:
                import colorsys
                h, s, v = colorsys.rgb_to_hsv(*rgb(hexv))
                self.picker.update(h=h, s=s, v=v)
            self.apply_color(self.picker["target"], hexv)

    def pick_at(self, part, x, y):
        import colorsys
        r = self.layout()[part]
        fx = min(max(0, (x - r[0]) / r[2]), 1)
        fy = min(max(0, (y - r[1]) / r[3]), 1)
        p = self.picker
        if part == "hue":
            p["h"] = min(fx, 0.9999)
        else:
            p["s"], p["v"] = fx, 1 - fy
        self.set_custom(to_hex(*colorsys.hsv_to_rgb(p["h"], p["s"], p["v"])))
        self.on_redraw(self.mon)

    def sample(self, mon, x, y):
        px = min(max(0, int(x * mon.ps)), mon.pw - 1)
        py = min(max(0, int(y * mon.ps)), mon.ph - 1)
        i = (py * mon.pw + px) * 3
        r, g, b = mon.raw[i:i + 3]
        return "#%02x%02x%02x" % (r, g, b)

    def close_picker(self):
        if self.picker is not None:
            self.picker = None
            self.save_state()
        self.picking, self.pick_pos = False, None

    def save_state(self):
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            with open(STATE_FILE, "w") as f:
                json.dump({"custom": self.customs}, f)
        except OSError:
            pass

    # ---- input
    def motion(self, mon, x, y):
        if self.picking:
            old = self.pick_pos[0] if self.pick_pos else None
            self.pick_pos = (mon, x, y)
            self.on_redraw(mon)
            if old is not None and old is not mon:
                self.on_redraw(old)
            return "crosshair"
        if self.drag or self.phase != "edit" or mon is not self.mon:
            return "crosshair"
        h = self.hit(x, y)
        menu = self.menu
        if self.picker:                  # picker open: menus stay put until it is closed
            pass
        elif h and h[0] == "btn":
            menu = h[1] if h[1] in ("pen", "highlight", "shape", "text") else None
        elif not h:
            menu = None
        if (menu, h) != (self.menu, self.hover):
            self.menu, self.hover = menu, h
            self.on_redraw(self.mon)
        if h:
            if h[0] == "picker":
                return "crosshair" if h[1] in ("sv", "hue") else ("pointer" if h[1] == "eye" else "default")
            return "pointer" if h[0] in ("btn", "item") else "default"
        if self.tool == "adjust":
            hd = self.handle_at(x, y)
            if hd:
                return "move" if hd == "move" else hd + "-resize"
        if inside(self.region, x, y):
            if self.tool == "text":
                return "text"
            return "crosshair" if self.tool in ("pen", "highlight", "shape", "blur") else "default"
        return "default"

    def press_left(self, mon, x, y):
        if self.picking:                 # eyedropper: take the colour under the click
            self.drag = {"kind": "ui"}
            if mon is self.mon and self.hit(x, y) == ("picker", "eye"):
                self.picking = False
            else:
                self.set_custom(self.sample(mon, x, y), update_hsv=True)
                self.picking, self.pick_pos = False, None
                self.save_state()
            self.on_redraw()
            return
        if self.phase == "edit" and mon is self.mon:
            h = self.hit(x, y)
            if h and h[0] == "picker":
                part = h[1]
                if part in ("sv", "hue"):
                    self.drag = {"kind": "pick_" + part}
                    self.pick_at(part, x, y)
                else:
                    self.drag = {"kind": "ui"}
                    if part == "eye":
                        self.picking = True
                        self.pick_pos = (mon, x, y)
                        self.on_redraw()
                return
            if self.picker and not h:    # click outside the picker just closes it
                self.close_picker()
                self.menu = None
                self.drag = {"kind": "ui"}
                self.on_redraw(self.mon)
                return
            if h:
                self.drag = {"kind": "ui"}
                self.click(h)
                return
            hd = self.handle_at(x, y) if self.tool == "adjust" else None
            if hd:
                self.drag = {"kind": "adjust", "mode": hd, "start": (x, y), "orig": self.region}
                self.menu = None
                return
            if inside(self.region, x, y):
                if self.tool == "pen":
                    self.cur = {"type": "pen", "pts": [(x, y)], "color": self.colors["pen"], "width": self.width}
                    self.drag = {"kind": "draw"}
                elif self.tool == "highlight":
                    self.cur = {"type": "highlight", "pts": [(x, y)], "color": self.colors["highlight"],
                                "width": self.hl_width}
                    self.drag = {"kind": "draw"}
                elif self.tool == "shape":
                    self.cur = {"type": self.shape, "p0": (x, y), "p1": (x, y),
                                "color": self.colors["shape"], "width": self.width}
                    self.drag = {"kind": "draw"}
                elif self.tool == "blur":
                    self.cur = {"type": "blur", "p0": (x, y), "p1": (x, y)}
                    self.drag = {"kind": "draw"}
                elif self.tool == "text":
                    self.commit_text()
                    hit = next((a for a in reversed(self.annots) if a["type"] == "text"
                                and "_bbox" in a and inside(a["_bbox"], x, y)), None)
                    if hit is None:
                        hit = {"type": "text", "pos": (x, y - self.font * 0.6), "text": "",
                               "color": self.colors["text"], "size": self.font}
                        self.annots.append(hit)
                    self.editing = hit
                    self.drag = {"kind": "none"}
                    self.on_redraw(self.mon)
                else:
                    self.drag = {"kind": "none"}
                return
            self.drag = {"kind": "none"}      # outside the area on the same monitor: ignore
            self.commit_text()
            return
        self.commit_text()
        # start a new selection (first one, or on the other monitor)
        if mon is not self.mon:
            self.annots, self.editing, self.redo_stack = [], None, []
            self.prev = None
        else:
            self.prev = self.region if self.phase == "edit" else None
        old = self.mon
        self.mon, self.phase, self.menu, self.hover = mon, "select", None, None
        self.region = (x, y, 0, 0)
        self.drag = {"kind": "select", "start": (x, y)}
        self.on_redraw(mon)
        if old is not None and old is not mon:
            self.on_redraw(old)

    def drag_to(self, mon, x, y):
        if not self.drag:
            return
        k = self.drag["kind"]
        if k == "select":
            x, y = min(max(0, x), mon.w), min(max(0, y), mon.h)
            sx, sy = self.drag["start"]
            self.region = (min(sx, x), min(sy, y), abs(x - sx), abs(y - sy))
        elif k == "adjust":
            self.adjust_to(x, y)
        elif k in ("pick_sv", "pick_hue"):
            self.pick_at(k[5:], x, y)
            return
        elif k == "draw":
            if self.cur["type"] in ("pen", "highlight"):
                lx, ly = self.cur["pts"][-1]
                if math.hypot(x - lx, y - ly) >= 1.5:
                    self.cur["pts"].append((x, y))
            else:
                self.cur["p1"] = (x, y)
        else:
            return
        self.on_redraw(self.mon)

    def release(self, mon, x, y):
        if not self.drag:
            return
        self.drag_to(mon, x, y)
        k = self.drag["kind"]
        self.drag_orig = self.drag.get("orig")
        self.drag = None
        if k == "select":
            rx, ry, rw, rh = self.region
            if rw >= 4 and rh >= 4:
                x0, y0 = math.floor(rx), math.floor(ry)
                self.region = (x0, y0, math.ceil(rx + rw) - x0, math.ceil(ry + rh) - y0)
                self.phase = "edit"
            elif self.prev:                       # just a click: keep the old selection
                self.region, self.phase = self.prev, "edit"
            else:
                self.region, self.phase = None, "select"
        elif k == "adjust":
            rx, ry, rw, rh = self.region
            if rw < 4 or rh < 4:
                self.region = self.drag_orig
            else:
                x0, y0 = round(rx), round(ry)
                self.region = (x0, y0, round(rx + rw) - x0, round(ry + rh) - y0)
        elif k in ("pick_sv", "pick_hue"):
            self.save_state()
        elif k == "draw" and self.cur:
            a = self.cur
            if a["type"] in ("pen", "highlight") or math.hypot(a["p1"][0] - a["p0"][0], a["p1"][1] - a["p0"][1]) >= 3:
                self.annots.append(a)
                self.redo_stack.clear()
            self.cur = None
        self.on_redraw()

    def commit_text(self):
        a, self.editing = self.editing, None
        if a is not None:
            if not a["text"].strip() and a in self.annots:
                self.annots.remove(a)
            elif a["text"].strip():
                self.redo_stack.clear()
            self.on_redraw(self.mon)

    def undo(self):
        self.commit_text()
        if self.annots:
            self.redo_stack.append(self.annots.pop())
        self.on_redraw(self.mon)

    def redo(self):
        self.commit_text()
        if self.redo_stack:
            self.annots.append(self.redo_stack.pop())
        self.on_redraw(self.mon)

    def press_right(self, mon, x, y):
        if self.drag or (self.phase == "edit" and mon is self.mon and self.hit(x, y)):
            return
        self.commit_text()
        if mon is not self.mon:
            self.annots, self.editing, self.redo_stack = [], None, []
        self.mon, self.region, self.phase, self.menu = mon, (0, 0, mon.w, mon.h), "edit", None
        self.on_redraw()

    def click(self, h):
        kind, key = h
        if kind == "item" and key[0] == "custom":
            if self.picker:
                self.close_picker()
            else:
                if self.customs.get(self.menu):
                    self.apply_color(self.menu, self.customs[self.menu])
                self.open_picker(self.menu)
            self.on_redraw(self.mon)
            return
        if kind == "btn":
            self.close_picker()
            self.commit_text()
            if key == "adjust":
                self.tool = "adjust"
            elif key in ("pen", "highlight", "shape", "text", "blur"):
                self.tool = "adjust" if self.tool == key else key
            elif key == "undo":
                self.undo()
            elif key == "redo":
                self.redo()
            elif key in ("copy", "save"):
                self.on_finish(key)
                return
        elif kind == "item":
            what, val = key
            if what == "size":
                self.width, self.tool = val, "pen"
            elif what == "hlsize":
                self.hl_width, self.tool = val, "highlight"
            elif what == "shape":
                self.shape, self.tool = val, "shape"
            elif what == "font":
                self.font, self.tool = val, "text"
                if self.editing:
                    self.editing["size"] = val
            elif what == "color":
                self.apply_color(self.menu, val)
            self.close_picker()
            self.menu = None
        self.on_redraw(self.mon)

    def key(self, name, ctrl, char="", shift=False):
        name = (name or "").lower()
        if name == "escape" and (self.picking or self.picker):
            if self.picking:
                self.picking, self.pick_pos = False, None
            else:
                self.close_picker()
            self.on_redraw()
            return True
        if self.editing is not None:
            a = self.editing
            if ctrl and name in ("c", "s", "z", "y"):
                self.commit_text()             # finish typing, then copy / save / undo below
            elif ctrl:
                return True
            else:
                if name == "escape":
                    self.commit_text()
                    return True
                if name == "backspace":
                    a["text"] = a["text"][:-1]
                elif name in ("return", "kp_enter"):
                    a["text"] += "\n"
                elif char and char.isprintable():
                    a["text"] += char
                self.on_redraw(self.mon)
                return True
        if name == "escape":
            self.on_finish("cancel")
            return True
        if self.phase != "edit":
            return False
        if name == "i" and not ctrl:           # eyedropper for the current drawing tool
            if self.tool not in DRAW_TOOLS:
                return True
            if not (self.picker and self.picker["target"] == self.tool):
                self.close_picker()
                self.menu = self.tool
                self.open_picker(self.tool)
            self.picking = True
            self.on_redraw()
            return True
        if name == "r" and not ctrl:
            self.close_picker()
            self.region, self.prev, self.annots, self.cur, self.editing = None, None, [], None, None
            self.redo_stack = []
            self.phase, self.menu, self.hover = "select", None, None
            self.on_redraw()
            return True
        if name in ("return", "kp_enter") or (ctrl and name == "c"):
            self.on_finish("copy")
        elif ctrl and name == "s":
            self.on_finish("save")
        elif ctrl and (name == "y" or (name == "z" and shift)):
            self.redo()
        elif ctrl and name == "z":
            self.undo()
        else:
            return False
        return True

    # ---- rendering (GTK snapshot: textures and fills on the GPU, small cairo nodes for vectors)
    def snapshot(self, snap, mon):
        from gi.repository import Gdk, Graphene, Gsk

        def R(x, y, w, h):
            return Graphene.Rect().init(x, y, w, h)

        def col(r, g, b, a):
            c = Gdk.RGBA()
            c.red, c.green, c.blue, c.alpha = r, g, b, a
            return c

        def cairo_node(bounds, fn, *args):
            x, y, w, h = bounds
            if w > 0 and h > 0:
                fn(snap.append_cairo(R(x, y, w, h)), *args)

        full = R(0, 0, mon.w, mon.h)
        edit = self.phase == "edit"
        if self.picking:                 # eyedropper: show the real, undimmed screen
            snap.append_texture(mon.tex, full)
        elif edit and mon.blur_tex:
            snap.append_scaled_texture(mon.blur_tex, Gsk.ScalingFilter.LINEAR, full)
            snap.append_color(col(0, 0, 0, 0.35), full)
        else:
            snap.append_texture(mon.tex, full)
            snap.append_color(col(0, 0, 0, 0.45), full)

        sel = self.region if mon is self.mon else None
        if sel and sel[2] > 0 and sel[3] > 0:
            rx, ry, rw, rh = sel
            snap.push_clip(R(rx, ry, rw, rh))
            snap.append_texture(mon.tex, full)
            for a in self.annots + ([self.cur] if self.cur else []):
                if a["type"] == "blur":
                    tex = mon.hide_tex or mon.blur_tex
                    b = annot_bounds(a)
                    if tex and b[2] > 0 and b[3] > 0:
                        snap.push_clip(R(*b))
                        snap.append_scaled_texture(tex, Gsk.ScalingFilter.LINEAR, full)
                        snap.pop()
                else:
                    cairo_node(annot_bounds(a), draw_annot, a, mon)
            snap.pop()
            if self.editing is not None:
                bx, by, bw, bh = measure_text(self.editing)
                cairo_node((bx - 8, by - 6, bw + 16, bh + 12), self.draw_caret, self.editing)
            accent = col(*ACCENT, 0.95)
            for r in ((rx - 1.5, ry - 1.5, rw + 3, 1.5), (rx - 1.5, ry + rh, rw + 3, 1.5),
                      (rx - 1.5, ry, 1.5, rh), (rx + rw, ry, 1.5, rh)):
                snap.append_color(accent, R(*r))
            if edit and self.tool == "adjust":
                white = col(1, 1, 1, 1)
                for hx in (rx, rx + rw / 2, rx + rw):
                    for hy in (ry, ry + rh / 2, ry + rh):
                        if (hx, hy) != (rx + rw / 2, ry + rh / 2):
                            snap.append_color(accent, R(hx - 5, hy - 5, 10, 10))
                            snap.append_color(white, R(hx - 3.5, hy - 3.5, 7, 7))
            if not edit or (self.drag and self.drag["kind"] == "adjust"):
                label = f"{round(rw * mon.ps)} × {round(rh * mon.ps)}"
                ly = ry - 33 if ry >= 36 else ry + 6
                cairo_node((rx, ly, text_width(SCRATCH, label), 27),
                           lambda cr: pill_text(cr, label, rx, ly))
            if edit:
                L = self.layout()
                boxes = [L["bar"]] + [L[k] for k in ("sub", "picker") if L[k]]
                x0 = min(b[0] for b in boxes) - 2
                y0 = min(b[1] for b in boxes) - 2
                x1 = max(b[0] + b[2] for b in boxes) + 2
                y1 = max(b[1] + b[3] for b in boxes) + 2
                cairo_node((x0, y0, x1 - x0, y1 - y0), self.draw_toolbar)
        if self.picking:
            if self.pick_pos and self.pick_pos[0] is mon:
                self.snapshot_loupe(snap, mon, R, col, cairo_node, Gsk)
            hint = "Click anywhere to pick a colour   ·   Esc: cancel"
            hw = text_width(SCRATCH, hint)
            cairo_node((mon.w / 2 - hw / 2, 24, hw, 27),
                       lambda cr: pill_text(cr, hint, mon.w / 2 - hw / 2, 24))
        elif not edit and not sel:
            hint = "Drag to select   ·   Right-click: whole screen   ·   Esc: cancel"
            hw = text_width(SCRATCH, hint)
            cairo_node((mon.w / 2 - hw / 2, 24, hw, 27),
                       lambda cr: pill_text(cr, hint, mon.w / 2 - hw / 2, 24))

    def snapshot_loupe(self, snap, mon, R, col, cairo_node, Gsk):
        """Magnified pixels around the eyedropper."""
        _, px, py = self.pick_pos
        Z, S = 10, 110
        lx = px + 24 if px + 24 + S <= mon.w else px - 24 - S
        ly = py + 24 if py + 24 + S + 30 <= mon.h else py - 24 - S - 30
        cx, cy = lx + S / 2, ly + S / 2
        tx = min(max(0, math.floor(px * mon.ps)), mon.pw - 1) + 0.5     # centre of the pixel under the cursor
        ty = min(max(0, math.floor(py * mon.ps)), mon.ph - 1) + 0.5
        snap.push_clip(R(lx, ly, S, S))
        snap.append_color(col(0, 0, 0, 1), R(lx, ly, S, S))
        snap.append_scaled_texture(mon.tex, Gsk.ScalingFilter.NEAREST,
                                   R(cx - tx * Z, cy - ty * Z, mon.pw * Z, mon.ph * Z))
        snap.pop()
        white, black = col(1, 1, 1, 0.9), col(0, 0, 0, 0.8)
        for c, d, t in ((black, 2, 1), (white, 1, 1)):
            x0, y0, sz = cx - Z / 2 - d, cy - Z / 2 - d, Z + 2 * d
            for r in ((x0, y0, sz, t), (x0, y0 + sz - t, sz, t), (x0, y0, t, sz), (x0 + sz - t, y0, t, sz)):
                snap.append_color(c, R(*r))
        for r in ((lx - 2, ly - 2, S + 4, 2), (lx - 2, ly + S, S + 4, 2), (lx - 2, ly, 2, S), (lx + S, ly, 2, S)):
            snap.append_color(white, R(*r))
        hexv = self.sample(mon, px, py)

        def label(cr):
            w, h = pill_text(cr, "      " + hexv, lx, ly + S + 4, 12)
            cr.new_path()
            cr.arc(lx + 14, ly + S + 4 + h / 2, 6, 0, 2 * math.pi)
            cr.set_source_rgb(*rgb(hexv))
            cr.fill_preserve()
            cr.set_source_rgba(1, 1, 1, 0.6)
            cr.set_line_width(1)
            cr.stroke()
        cairo_node((lx, ly + S + 4, max(S, text_width(SCRATCH, "      " + hexv, 12)), 26), label)

    def draw_caret(self, cr, a):
        from gi.repository import Pango
        lay = text_layout(cr, a)
        x, y = a["pos"]
        bx, by, bw, bh = a.get("_bbox", (x, y, 2, a["size"] * 1.2))
        cr.save()
        cr.set_dash([4, 3])
        cr.set_line_width(1)
        cr.set_source_rgba(1, 1, 1, 0.7)
        cr.rectangle(bx - 5, by - 3, bw + 10, bh + 6)
        cr.stroke()
        cr.restore()
        strong, _ = lay.get_cursor_pos(len(a["text"].encode("utf-8")))
        cx, cy, ch = x + strong.x / Pango.SCALE, y + strong.y / Pango.SCALE, strong.height / Pango.SCALE
        cr.set_source_rgb(*rgb(a["color"]))
        cr.set_line_width(2)
        cr.move_to(cx + 1, cy)
        cr.line_to(cx + 1, cy + ch)
        cr.stroke()

    def draw_toolbar(self, cr):
        L = self.layout()
        bx, by, bw, bh = L["bar"]
        rounded_rect(cr, bx, by, bw, bh, 11)
        cr.set_source_rgba(*BAR_BG)
        cr.fill_preserve()
        cr.set_source_rgba(1, 1, 1, 0.08)
        cr.set_line_width(1)
        cr.stroke()
        for bid, (x, y, w, h) in L["buttons"]:
            if self.tool == bid:
                rounded_rect(cr, x + 2, y + 2, w - 4, h - 4, 7)
                cr.set_source_rgba(*ACCENT, 0.38)
                cr.fill()
            elif (bid == "undo" and not self.annots) or (bid == "redo" and not self.redo_stack):
                cr.push_group()
                draw_icon(cr, bid, x + w / 2, y + h / 2)
                cr.pop_group_to_source()
                cr.paint_with_alpha(0.3)
                continue
            elif self.hover == ("btn", bid) or self.menu == bid:
                rounded_rect(cr, x + 2, y + 2, w - 4, h - 4, 7)
                cr.set_source_rgba(1, 1, 1, 0.10)
                cr.fill()
            draw_icon(cr, bid, x + w / 2, y + h / 2,
                      self.colors["highlight"] if bid == "highlight" else None)
            if bid in ("pen", "shape", "text"):            # small dot: this tool's current colour
                draw_color_dot(cr, x + w / 2, y + h / 2, self.colors[bid])
        sx = L["sep_x"]
        cr.set_source_rgba(1, 1, 1, 0.15)
        cr.move_to(sx, by + 12)
        cr.line_to(sx, by + bh - 12)
        cr.stroke()

        if L["picker"]:
            self.draw_picker(cr, L)
        if not L["sub"]:
            return
        x, y, w, h = L["sub"]
        rounded_rect(cr, x, y, w, h, 11)
        cr.set_source_rgba(*BAR_BG)
        cr.fill_preserve()
        cr.set_source_rgba(1, 1, 1, 0.08)
        cr.set_line_width(1)
        cr.stroke()
        for (what, val), (ix, iy, iw, ih) in L["items"]:
            cx, cy = ix + iw / 2, iy + ih / 2
            selected = ((what == "size" and val == self.width) or (what == "font" and val == self.font) or
                        (what == "shape" and val == self.shape) or
                        (what == "hlsize" and val == self.hl_width) or
                        (what == "color" and val == self.colors[self.menu]))
            if what == "custom":
                cur = self.colors[self.menu]
                custom = self.customs.get(self.menu)
                for k in range(12):                        # rainbow ring marks the custom slot
                    cr.arc(cx, cy, 10, k * math.pi / 6, (k + 1) * math.pi / 6 + 0.02)
                    import colorsys
                    cr.set_source_rgb(*colorsys.hsv_to_rgb(k / 12, 0.85, 1))
                    cr.set_line_width(3)
                    cr.stroke()
                if custom:
                    cr.arc(cx, cy, 7, 0, 2 * math.pi)
                    cr.set_source_rgb(*rgb(custom))
                    cr.fill()
                else:
                    cr.set_source_rgb(*ICON_FG)
                    cr.set_line_width(1.8)
                    cr.move_to(cx - 4, cy)
                    cr.line_to(cx + 4, cy)
                    cr.move_to(cx, cy - 4)
                    cr.line_to(cx, cy + 4)
                    cr.stroke()
                if self.picker or (custom and cur == custom and cur not in COLORS):
                    cr.arc(cx, cy, 13.5, 0, 2 * math.pi)
                    cr.set_source_rgb(*ICON_FG)
                    cr.set_line_width(1.5)
                    cr.stroke()
                continue
            if what != "color":
                if selected:
                    rounded_rect(cr, ix + 2, iy + 2, iw - 4, ih - 4, 6)
                    cr.set_source_rgba(*ACCENT, 0.38)
                    cr.fill()
                elif self.hover == ("item", (what, val)):
                    rounded_rect(cr, ix + 2, iy + 2, iw - 4, ih - 4, 6)
                    cr.set_source_rgba(1, 1, 1, 0.10)
                    cr.fill()
            if what == "font":
                cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                cr.set_font_size({16: 12, 24: 16, 36: 21}.get(val, 16))
                ext = cr.text_extents("A")
                cr.move_to(cx - ext.x_advance / 2, cy + ext.height / 2)
                cr.set_source_rgb(*rgb(self.colors["text"]))
                cr.show_text("A")
                cr.new_path()
            elif what == "hlsize":
                cr.set_source_rgba(*rgb(self.colors["highlight"]), 0.75)
                cr.set_line_width(val / 3)
                cr.set_line_cap(cairo.LINE_CAP_ROUND)
                cr.move_to(cx - 8, cy)
                cr.line_to(cx + 8, cy)
                cr.stroke()
            elif what == "size":
                cr.arc(cx, cy, val / 2 + 1, 0, 2 * math.pi)
                cr.set_source_rgb(*rgb(self.colors["pen"]))
                cr.fill()
            elif what == "shape":
                draw_icon(cr, val, cx, cy)
            else:
                r = 9 if self.hover == ("item", (what, val)) else 8
                cr.arc(cx, cy, r, 0, 2 * math.pi)
                cr.set_source_rgb(*rgb(val))
                cr.fill_preserve()
                cr.set_source_rgba(1, 1, 1, 0.25)
                cr.set_line_width(1)
                cr.stroke()
                if selected:
                    cr.arc(cx, cy, 12, 0, 2 * math.pi)
                    cr.set_source_rgb(*ICON_FG)
                    cr.set_line_width(2)
                    cr.stroke()
        if L["picker"]:                  # drawn again on top so it overlaps the submenu, not the reverse
            self.draw_picker(cr, L)

    def draw_picker(self, cr, L):
        import colorsys
        p = self.picker
        x, y, w, h = L["picker"]
        rounded_rect(cr, x, y, w, h, 11)
        cr.set_source_rgba(*BAR_BG)
        cr.fill_preserve()
        cr.set_source_rgba(1, 1, 1, 0.08)
        cr.set_line_width(1)
        cr.stroke()
        # saturation (x) / brightness (y) square for the current hue
        sx, sy, sw, sh = L["sv"]
        rounded_rect(cr, sx, sy, sw, sh, 6)
        cr.save()
        cr.clip()
        cr.set_source_rgb(*colorsys.hsv_to_rgb(p["h"], 1, 1))
        cr.paint()
        g = cairo.LinearGradient(sx, 0, sx + sw, 0)
        g.add_color_stop_rgba(0, 1, 1, 1, 1)
        g.add_color_stop_rgba(1, 1, 1, 1, 0)
        cr.set_source(g)
        cr.paint()
        g = cairo.LinearGradient(0, sy, 0, sy + sh)
        g.add_color_stop_rgba(0, 0, 0, 0, 0)
        g.add_color_stop_rgba(1, 0, 0, 0, 1)
        cr.set_source(g)
        cr.paint()
        cr.restore()
        mx, my = sx + p["s"] * sw, sy + (1 - p["v"]) * sh
        cr.arc(mx, my, 6, 0, 2 * math.pi)
        cr.set_source_rgb(1, 1, 1)
        cr.set_line_width(2)
        cr.stroke()
        cr.arc(mx, my, 7.5, 0, 2 * math.pi)
        cr.set_source_rgba(0, 0, 0, 0.5)
        cr.set_line_width(1)
        cr.stroke()
        # hue slider
        hx, hy, hw, hh = L["hue"]
        g = cairo.LinearGradient(hx, 0, hx + hw, 0)
        for k in range(7):
            g.add_color_stop_rgb(k / 6, *colorsys.hsv_to_rgb(k / 6 % 1, 1, 1))
        rounded_rect(cr, hx, hy, hw, hh, hh / 2)
        cr.set_source(g)
        cr.fill()
        kx = hx + p["h"] * hw
        rounded_rect(cr, kx - 3, hy - 2, 6, hh + 4, 3)
        cr.set_source_rgb(1, 1, 1)
        cr.fill_preserve()
        cr.set_source_rgba(0, 0, 0, 0.5)
        cr.set_line_width(1)
        cr.stroke()
        # preview + hex + eyedropper
        cur = self.colors[p["target"]]
        px, py, pw, ph = L["preview"]
        rounded_rect(cr, px, py, pw, ph, 6)
        cr.set_source_rgb(*rgb(cur))
        cr.fill_preserve()
        cr.set_source_rgba(1, 1, 1, 0.25)
        cr.stroke()
        cr.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(13)
        cr.set_source_rgb(*ICON_FG)
        cr.move_to(px + pw + 10, py + ph / 2 + 4.5)
        cr.show_text(cur.upper())
        cr.new_path()
        ex, ey, ew, eh = L["eye"]
        if self.picking:
            rounded_rect(cr, ex, ey, ew, eh, 6)
            cr.set_source_rgba(*ACCENT, 0.38)
            cr.fill()
        elif self.hover == ("picker", "eye"):
            rounded_rect(cr, ex, ey, ew, eh, 6)
            cr.set_source_rgba(1, 1, 1, 0.10)
            cr.fill()
        draw_icon(cr, "eyedrop", ex + ew / 2, ey + eh / 2)

    def export_png(self):
        if getattr(self, "prep_thread", None):
            self.prep_thread.join()
        m, (rx, ry, rw, rh) = self.mon, self.region
        s = m.ps
        X0, Y0 = round(rx * s), round(ry * s)
        W, H = max(1, min(round(rw * s), m.pw - X0)), max(1, min(round(rh * s), m.ph - Y0))
        out = m.pil().crop((X0, Y0, X0 + W, Y0 + H))
        if self.annots:
            from PIL import Image
            surf = pil_to_surface(out)
            cr = cairo.Context(surf)
            cr.scale(s, s)
            cr.translate(-X0 / s, -Y0 / s)
            for a in self.annots:
                draw_annot(cr, a, m)
            surf.flush()
            out = Image.frombuffer("RGBA", (W, H), surf.get_data(), "raw", "BGRA", surf.get_stride(), 1)
        buf = io.BytesIO()
        out.save(buf, "PNG", compress_level=1)
        return buf.getvalue()


# ---------------------------------------------------------------- capture & GTK
CHILD_ENV = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}
RUNTIME = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
PID_FILE = os.path.join(RUNTIME, "snip.pid")


def load_gtk():
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gsk", "4.0")
    gi.require_version("Graphene", "1.0")
    gi.require_version("Gtk4LayerShell", "1.0")
    from gi.repository import Gdk, GLib, Gtk
    from gi.repository import Gtk4LayerShell as LS
    if not LS.is_supported():
        sys.exit("snip: the compositor does not support wlr-layer-shell, or gtk4-layer-shell was not "
                 "preloaded (start snip through the `snip` launcher)")
    return Gdk, GLib, Gtk, LS


def texture_from_pil(Gdk, GLib, im):
    return Gdk.MemoryTexture.new(im.width, im.height, Gdk.MemoryFormat.R8G8B8,
                                 GLib.Bytes.new(im.tobytes()), im.width * 3)


def hypr_monitors():
    """Monitor list straight from Hyprland's socket, so capture can start before GTK is loaded.
    Returns None when not running under Hyprland."""
    import socket
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not sig:
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(os.path.join(RUNTIME, "hypr", sig, ".socket.sock"))
            sock.sendall(b"j/monitors")
            chunks = []
            while chunk := sock.recv(65536):
                chunks.append(chunk)
        info = json.loads(b"".join(chunks))
    except (OSError, ValueError):
        return None
    return [(m["name"], m["x"], m["y"], m["scale"]) for m in info if not m.get("disabled")]


def gdk_monitors(Gdk):
    """Monitor list from GTK: works on any Wayland compositor."""
    gmons = Gdk.Display.get_default().get_monitors()
    mons = []
    for i in range(gmons.get_n_items()):
        g = gmons.get_item(i)
        geo = g.get_geometry()
        mons.append((g.get_connector(), geo.x, geo.y, g.get_scale()))
    return mons


def spawn_grims(monitors):
    try:
        return [(m, subprocess.Popen(["grim", "-t", "ppm", "-o", m[0], "-"],
                                     stdout=subprocess.PIPE, env=CHILD_ENV)) for m in monitors]
    except FileNotFoundError:
        sys.exit("snip: grim is not installed")


class Session:
    """One screenshot: frozen monitors -> overlay windows -> result handed to on_done."""

    def __init__(self, gtk, grims, on_done, bench=None):
        Gdk, GLib, Gtk, LS = self.gtk = gtk
        self.on_done, self.result = on_done, {}
        mons = []
        for (name, x, y, scale), p in grims:
            data, _ = p.communicate()
            if p.returncode == 0 and data:
                pw, ph, off = parse_ppm(data)
                mon = Mon(name, x, y, pw, ph, scale, data[off:off + pw * ph * 3])
                mon.tex = Gdk.MemoryTexture.new(pw, ph, Gdk.MemoryFormat.R8G8B8, GLib.Bytes.new(mon.raw), pw * 3)
                mons.append(mon)
        self.mons = mons
        if not mons:
            print("snip: screen capture failed (does the compositor support wlr-screencopy?)",
                  file=sys.stderr)
            self.result["action"] = "error"
            GLib.idle_add(lambda: self.on_done(self) or False)
            return
        ov = self.ov = Overlay(mons)
        ov.on_redraw = self.redraw
        ov.on_finish = self.finish

        class Canvas(Gtk.Widget):
            def __init__(self, mon):
                super().__init__()
                self.mon = mon

            def do_snapshot(self, snap):
                ov.snapshot(snap, self.mon)

        gmons = Gdk.Display.get_default().get_monitors()
        by_name = {gmons.get_item(i).get_connector(): gmons.get_item(i) for i in range(gmons.get_n_items())}
        self.windows = []
        for m in mons:
            win = Gtk.Window()
            LS.init_for_window(win)
            LS.set_namespace(win, "snip")
            LS.set_layer(win, LS.Layer.OVERLAY)
            if m.name in by_name:
                LS.set_monitor(win, by_name[m.name])
            for e in (LS.Edge.TOP, LS.Edge.BOTTOM, LS.Edge.LEFT, LS.Edge.RIGHT):
                LS.set_anchor(win, e, True)
            LS.set_exclusive_zone(win, -1)
            LS.set_keyboard_mode(win, LS.KeyboardMode.EXCLUSIVE)

            area = Canvas(m)
            area.set_cursor_from_name("crosshair")
            m.area = area

            def end_point(g, dx, dy):
                _, sx, sy = g.get_start_point()
                return sx + dx, sy + dy

            drag = Gtk.GestureDrag(button=1)
            drag.connect("drag-begin", lambda g, x, y, m=m: ov.press_left(m, x, y))
            drag.connect("drag-update", lambda g, dx, dy, m=m: ov.drag_to(m, *end_point(g, dx, dy)))
            drag.connect("drag-end", lambda g, dx, dy, m=m: ov.release(m, *end_point(g, dx, dy)))
            right = Gtk.GestureClick(button=3)
            right.connect("pressed", lambda g, n, x, y, m=m: ov.press_right(m, x, y))
            motion = Gtk.EventControllerMotion()
            motion.connect("motion", lambda c, x, y, m=m: m.area.set_cursor_from_name(ov.motion(m, x, y)))
            for c in (drag, right, motion):
                area.add_controller(c)
            keys = Gtk.EventControllerKey()

            def on_key(c, kv, kc, st):
                u = Gdk.keyval_to_unicode(kv)
                return ov.key(Gdk.keyval_name(kv), bool(st & Gdk.ModifierType.CONTROL_MASK),
                              chr(u) if u else "", bool(st & Gdk.ModifierType.SHIFT_MASK))
            keys.connect("key-pressed", on_key)
            win.add_controller(keys)
            win.set_child(area)
            win.connect("close-request", lambda w: self.finish("cancel") or True)
            self.windows.append(win)
            win.present()

        if bench:
            painted = set()

            def after_paint(clock, m):
                painted.add(m.name)
                if len(painted) == len(mons) and "t_paint" not in self.result:
                    self.result["t_paint"] = time.perf_counter()
                    GLib.timeout_add(300, lambda: self.finish(bench) or False)
            for w, m in zip(self.windows, mons):
                w.get_frame_clock().connect("after-paint", after_paint, m)

        # blurred backdrops: computed off the main thread, uploaded when ready
        def blurs_ready():
            for m in mons:
                m.blur_tex = texture_from_pil(Gdk, GLib, m.blur_pil)
                m.hide_tex = texture_from_pil(Gdk, GLib, m.hide_pil)
            self.redraw()
            return False

        def prep():
            for m in mons:
                m.prepare_blurs()
            GLib.idle_add(blurs_ready)

        ov.prep_thread = threading.Thread(target=prep, daemon=True)
        ov.prep_thread.start()

    def redraw(self, mon=None):
        for m in (self.mons if mon is None else [mon]):
            if m.area:
                m.area.queue_draw()

    def finish(self, action):
        if "action" in self.result:
            return
        Gdk, GLib, Gtk, LS = self.gtk
        self.result["action"] = action
        for w in self.windows:            # take the overlay off screen first...
            w.set_visible(False)
        Gdk.Display.get_default().flush()

        def done():                       # ...then encode and hand over the image
            if action in ("copy", "save"):
                self.result["png"] = self.ov.export_png()
            for w in self.windows:
                w.destroy()
            self.on_done(self)
            self.release()
            return False
        GLib.idle_add(done)

    def release(self):
        """Drop every big buffer explicitly: GTK signal closures keep Python objects alive in
        ways the garbage collector cannot see, so waiting for refcounts would leak each shot."""
        import ctypes
        import gc
        for m in self.mons:
            m.raw = m.tex = m.blur_tex = m.hide_tex = m.area = None
            m.blur_pil = m.hide_pil = m._hide_surf = None
        if getattr(self, "ov", None):
            self.ov.mons, self.ov.annots, self.ov.redo_stack, self.ov.mon = [], [], [], None
            self.ov.on_redraw = self.ov.on_finish = None
        self.ov, self.mons, self.windows, self.result = None, [], [], {}
        gc.collect()
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)        # glibc: hand freed memory back to the OS
        except (OSError, AttributeError):
            pass


def deliver(res):
    action, png = res.get("action"), res.get("png")
    try:
        if action == "copy":
            subprocess.run(["wl-copy", "--type", "image/png"], input=png, env=CHILD_ENV)
            notify(["-t", "2000", "Screenshot copied", "Ready to paste"])
        elif action == "save":
            folder = save_dir()
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, time.strftime("%Y-%m-%d_%H-%M-%S") + ".png")
            with open(path, "wb") as f:
                f.write(png)
            subprocess.Popen(
                ["sh", "-c", 'a=$(notify-send "Screenshot saved" "$1" --action=open=Open); '
                             '[ "$a" = open ] && xdg-open "$1"', "sh", path],
                env=CHILD_ENV, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError as e:
        print(f"snip: {e.filename} is not installed", file=sys.stderr)


def notify(args):
    try:
        subprocess.Popen(["notify-send", *args], env=CHILD_ENV,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        pass


def take_lock(name):
    lock = open(os.path.join(RUNTIME, name), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return None
    return lock


def run_once(bench=None):
    """Standalone: capture, show overlay, deliver, exit."""
    if not take_lock("snip.lock"):
        return
    mons = hypr_monitors()
    grims = spawn_grims(mons) if mons else None       # on Hyprland, grim runs while GTK loads
    gtk = load_gtk()
    loop = gtk[1].MainLoop()
    session = Session(gtk, grims or spawn_grims(gdk_monitors(gtk[0])), lambda s: loop.quit(), bench)
    loop.run()
    res = session.result
    if bench:
        if "t_paint" in res:
            print(f"cold start: python start -> first frame {(res['t_paint'] - T0) * 1000:.0f} ms")
    else:
        deliver(res)


def run_daemon(shoot_now=False, bench=None):
    """Resident: GTK stays loaded; SIGUSR1 (sent by the launcher) starts a screenshot."""
    import signal
    lock = take_lock("snip.lock")
    if not lock:
        return
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))
    mons = hypr_monitors() if shoot_now else None
    grims = spawn_grims(mons) if mons else None
    gtk = load_gtk()
    Gdk, GLib, Gtk, LS = gtk
    if shoot_now and not grims:
        grims = spawn_grims(gdk_monitors(Gdk))
    state = {"session": None, "last": time.monotonic()}

    def session_done(sess):
        state["session"] = None
        state["last"] = time.monotonic()
        res = sess.result
        if bench and "t_paint" in res:
            print(f"warm shot: signal -> first frame {(res['t_paint'] - state['t_sig']) * 1000:.0f} ms", flush=True)
        elif not bench:
            deliver(res)

    def shoot(grims=None):
        if state["session"] is not None:
            return True
        state["t_sig"] = time.perf_counter()
        if grims is None:
            grims = spawn_grims(gdk_monitors(Gdk))
        state["session"] = Session(gtk, grims, session_done, bench)
        return True

    def quit_daemon():
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)
        loop.quit()
        return False

    loop = GLib.MainLoop()
    try:
        import gi
        gi.require_version("GLibUnix", "2.0")
        from gi.repository import GLibUnix
        signal_add = GLibUnix.signal_add
    except (ImportError, ValueError):
        signal_add = GLib.unix_signal_add
    signal_add(GLib.PRIORITY_HIGH, signal.SIGUSR1, shoot)
    signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, quit_daemon)
    signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, quit_daemon)
    if grims:
        GLib.idle_add(lambda: shoot(grims) and False)

    def idle_check():
        if state["session"] is None and time.monotonic() - state["last"] >= IDLE_SECS:
            return quit_daemon()
        return True
    GLib.timeout_add_seconds(min(60, max(1, IDLE_SECS // 2)), idle_check)
    loop.run()


def main():
    bench = os.environ.get("SNIP_BENCH")      # e.g. SNIP_BENCH=cancel: time it, no side effects
    if "--daemon" in sys.argv:
        run_daemon(shoot_now="--shot" in sys.argv, bench=bench)
    else:
        run_once(bench)


if __name__ == "__main__":
    main()
