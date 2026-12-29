"""The images of the X posts (xauto.py), drawn with Pillow: one 1200x1200 frame, ten kinds of content.

Every card is the site's light theme: white, Inter, one blue, real token icons. The finding is the
headline, one chart under it, the source at the bottom. Nothing here reads or computes a figure: a
drawing takes a ``Story``'s ready numbers (xfigures.py) and lays them out. ``draw`` picks the drawing by
kind; ``hours_video`` is the one that moves (needs ffmpeg, from the system or the ``video`` extra).

Coordinates are in the final 1200x1200; everything is drawn at twice the size and scaled down.
"""

from __future__ import annotations

import io
import math
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, features

FONTS = Path(__file__).resolve().parent / "fonts"
S, W = 2, 1200
L, R = 72, 1128                      # the side margins
BLUE, INK, G2, LINE = "#3861fb", "#0d1421", "#58667e", "#e3e7ee"
SHADE, SOFT, PALE = "#eef2ff", "#b9c8ff", "#a9bbff"
WEIGHT = {400: "Regular", 600: "SemiBold", 700: "Bold"}
ASC, DESC = 0.96875, 0.2412          # Inter's own ascent and descent, as a browser lays a line out
MID = (ASC - DESC) / 2               # from a line's middle down to its baseline, per pixel of size
TABULAR = ["tnum"] if features.check("raqm") else None
FPS, VIDEO_S = 30, 11.0


class Unfit(ValueError):
    """The words or numbers do not fit the frame: no card rather than a cut one."""


@lru_cache(maxsize=256)
def font(size: float, weight: int = 400) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / f"Inter-{WEIGHT[weight]}.ttf"), size * S)


def usd(v: float, digits: int | None = None) -> str:
    """$1.7M, $837K, $412: one decimal for millions unless ``digits`` says otherwise."""
    if v >= 999_500 or digits is not None:
        return f"${v / 1e6:.{1 if digits is None else digits}f}M"
    return f"${v / 1e3:.0f}K" if v >= 999.5 else f"${v:.0f}"


class Canvas:
    def __init__(self, w: int = W, h: int = W):
        self.img = Image.new("RGB", (w * S, h * S), "#ffffff")
        self.d = ImageDraw.Draw(self.img)

    # --- text ---
    @staticmethod
    def width(s: str, size: float, weight: int = 400, tab: bool = True, spacing: float = 0) -> float:
        f = font(size, weight)
        return f.getlength(s, features=TABULAR if tab else None) / S + spacing * len(s)

    def text(self, x: float, y: float, s: str, size: float, fill: str = G2, anchor: str = "l",
             weight: int = 400, tab: bool = True, spacing: float = 0) -> None:
        """``y`` is the baseline; ``anchor`` l, m or r. ``tab``: figures of one width, as in the charts."""
        f, feat = font(size, weight), TABULAR if tab else None
        w = self.width(s, size, weight, tab, spacing)
        x -= w if anchor == "r" else w / 2 if anchor == "m" else 0
        if not spacing:
            self.d.text((x * S, y * S), s, font=f, fill=fill, anchor="ls", features=feat)
            return
        for i, ch in enumerate(s):  # each letter where the kerned line puts it, plus the spacing so far
            at = f.getlength(s[:i + 1], features=feat) - f.getlength(ch, features=feat)
            self.d.text((x * S + at + i * spacing * S, y * S), ch, font=f, fill=fill, anchor="ls", features=feat)

    def mid(self, x: float, y: float, s: str, size: float, fill: str = INK, anchor: str = "l", **kw) -> None:
        """Text whose line is centred on ``y``."""
        self.text(x, y + MID * size, s, size, fill, anchor, **kw)

    def fitted(self, s: str, size: float, width: float, floor: float, **kw) -> float:
        while self.width(s, size, **kw) > width:
            size -= 1
            if size < floor:
                raise Unfit(f"too long for its line: {s}")
        return size

    # --- shapes ---
    def rect(self, x0, y0, x1, y1, fill, radius: float = 0, corners=(True, True, True, True)) -> None:
        if x1 - x0 <= 0 or y1 - y0 <= 0:
            return
        box = (round(x0 * S), round(y0 * S), round(x1 * S) - 1, round(y1 * S) - 1)
        if box[2] < box[0] or box[3] < box[1]:
            return
        radius = min(radius, (x1 - x0) / 2, (y1 - y0))
        if radius > 0:
            self.d.rounded_rectangle(box, radius=radius * S, fill=fill, corners=corners)
        else:
            self.d.rectangle(box, fill=fill)

    def hline(self, x0, x1, y, fill, width: float = 2) -> None:
        self.rect(x0, y - width / 2, x1, y + width / 2, fill)

    def vline(self, x, y0, y1, fill, width: float = 2) -> None:
        self.rect(x - width / 2, y0, x + width / 2, y1, fill)

    def poly(self, pts, fill) -> None:
        self.d.polygon([(x * S, y * S) for x, y in pts], fill=fill)

    def path(self, pts, fill, width: float) -> None:
        """A line through ``pts`` with round joins and ends."""
        p = [(x * S, y * S) for x, y in pts]
        self.d.line(p, fill=fill, width=round(width * S), joint="curve")
        r = width * S / 2
        for x, y in (p[0], p[-1]):
            self.d.ellipse((x - r, y - r, x + r, y + r), fill=fill)

    def dot(self, x, y, r, fill, ring: float = 0) -> None:
        if ring:
            self.dot(x, y, r + ring / 2, "#ffffff")
            r -= ring / 2
        self.d.ellipse(((x - r) * S, (y - r) * S, (x + r) * S, (y + r) * S), fill=fill)

    def icon(self, img: bytes | None, x: float, y: float, size: float) -> bool:
        """A token's own icon in a circle, its top left at ``x, y``; False when there is none to draw."""
        if not img:
            return False
        try:
            pic = Image.open(io.BytesIO(img)).convert("RGBA")
        except Exception:  # noqa: BLE001 - a broken icon costs the icon, not the post
            return False
        n = round(size * S)
        pic = pic.resize((n, n), Image.LANCZOS)
        mask = Image.new("L", (n * 4, n * 4), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, n * 4 - 1, n * 4 - 1), fill=255)
        mask = mask.resize((n, n), Image.LANCZOS)
        a = Image.composite(pic.getchannel("A"), Image.new("L", (n, n), 0), mask)
        self.img.paste(pic.convert("RGB"), (round(x * S), round(y * S)), a)
        return True

    def done(self) -> Image.Image:
        return self.img.resize((self.img.width // S, self.img.height // S), Image.LANCZOS)


# === the frame every card shares =============================================

def _balance(s: str, size: float) -> list[str]:
    """One line if it fits, else the two lines closest in width (CSS ``text-wrap: balance``)."""
    w = lambda t: Canvas.width(t, size, 700, tab=False, spacing=-0.8)
    if w(s) <= R - L:
        return [s]
    words = s.split()
    cuts = [(max(w(" ".join(words[:n])), w(" ".join(words[n:]))), n) for n in range(1, len(words))]
    best, n = min(cuts)
    if best > R - L:
        raise Unfit(f"headline over two lines: {s}")
    return [" ".join(words[:n]), " ".join(words[n:])]


def frame(series: str, title: str, sub: str, src: str) -> Canvas:
    from venue_pages import _hex, draw_logo
    c = Canvas()
    draw_logo(c.d, L * S, 57.25 * S, 38 * S, _hex(INK), _hex("#ffffff"))
    c.mid(124, 76.25, "Canton Venues", 30, weight=700)
    c.mid(R, 74.75, series, 28, G2, "r")
    for n, row in enumerate(_balance(title, 58)):
        c.mid(L, 169.1 + n * 66.8, row, 58, weight=700, tab=False, spacing=-0.8)
    c.mid(L, 304.25, sub, c.fitted(sub, 30, R - L, 25), G2)
    site = c.width("cantonvenues.com", 26, 600)
    *left, src = src.split("\n")  # what the figure leaves out has a line of its own, over the source
    for row in left:
        c.mid(L, 1100, row, c.fitted(row, 26, R - L, 21), G2)
    c.mid(L, 1134.45, src, c.fitted(src, 26, R - L - site - 24, 21), G2)
    c.mid(R, 1134.45, "cantonvenues.com", 26, anchor="r", weight=600)
    return c


def stats(c: Canvas, top: float, cells: list[tuple[str, str]], hide: set[int] = frozenset()) -> None:
    """Three figures side by side, each with its caption (up to two lines)."""
    col = (R - L - 64) / 3
    for i, (big, small) in enumerate(cells):
        x = L + i * (col + 32)
        if i not in hide:
            c.mid(x, top + 29.9, big, c.fitted(big, 52, col, 34, weight=700, tab=False, spacing=-0.6),
                  weight=700, tab=False, spacing=-0.6)
        words, rows = small.split(), [""]
        for w in words:
            nxt = f"{rows[-1]} {w}".strip()
            if c.width(nxt, 27) <= col:
                rows[-1] = nxt
            else:
                rows.append(w)
        if len(rows) > 2:
            raise Unfit(f"caption over two lines: {small}")
        for n, row in enumerate(rows):
            c.mid(x, top + 63.8 + 17.55 + n * 35.1, row, 27, G2)


def _ticks(hi: float, steps, most: float = 4.2) -> tuple[float, float]:
    """(step, top): a round step that draws ``hi`` with at most ``most`` gridlines."""
    step = next((s for s in steps if hi / s <= most), None)
    if step is None or hi <= 0:
        raise Unfit(f"no axis for {hi}")
    return step, math.ceil(hi / step) * step


MONEY_STEPS = [m * 10 ** e for e in range(3, 9) for m in (1, 2, 2.5, 5)]


def _axis_usd(v: float) -> str:
    return "$0" if not v else f"${v / 1e6:g}M" if v >= 1e6 else f"${v / 1e3:g}K"


# === the drawings ============================================================

def _hours_frame(s, moving: bool) -> tuple[Canvas, dict]:
    d = s.d
    v, inside = d["usd"], d["inside"]
    c = frame(s.series, s.title, s.sub, s.src)
    n, first = sum(inside), inside.index(True)
    total = sum(x for x, i in zip(v, inside) if i)
    stats(c, 360, [(f"${total / 1e6:.2f}M", "traded in the break"), (f"{n} hours", "COMEX closed"),
                   (f"${total / n / 1e3:.0f}K", f"an hour, ${d['before'] / 1e3:.0f}K on Friday")],
          hide={0, 1} if moving else frozenset())
    x0, x1, y0, y1 = 172, 1128, 610, 1010
    step, _ = _ticks(max(v), MONEY_STEPS, 2.9)
    top = max(max(v) * 1.012, step * 2.5)
    w, sy = (x1 - x0) / len(v), lambda z: y1 - (y1 - y0) * z / top
    c.rect(x0 + first * w, y0 - 64, x0 + (first + n) * w, y1, SHADE)
    c.text(x0 + first * w + 16, y0 - 24, f"COMEX {d['contract']} contract closed", 28, INK, weight=600)
    z = step
    while z <= top:
        c.hline(x0, x1, sy(z), LINE)
        c.text(x0 - 16, sy(z) + 10, _axis_usd(z), 26, G2, "r")
        z += step
    for i, lab in enumerate(d["ticks"]):  # a tick at each New York midnight, the day's name between two
        if lab["at"] is not None:
            c.vline(x0 + lab["at"] * w, y1, y1 + 14, INK)
        if lab["name"]:
            c.text(x0 + lab["mid"] * w, y1 + 46, lab["name"], 28, G2, "m")
    return c, {"x0": x0, "y1": y1, "w": w, "sy": sy, "v": v, "inside": inside}


def _hours_bars(c: Canvas, g: dict, grown: float | None = None, dy: float = 0) -> tuple[float, float]:
    """The hourly bars, all of them or the first ``grown``; (dollars, hours) of the break shown so far."""
    usd_, hours = 0.0, 0.0
    for i, (v, inside) in enumerate(zip(g["v"], g["inside"])):
        q = 1.0 if grown is None else max(0.0, min(1.0, grown - i))
        h = (g["y1"] - g["sy"](v)) * q * (2 - q)
        c.rect(g["x0"] + i * g["w"] + 1.6, g["y1"] - h - dy, g["x0"] + (i + 1) * g["w"] - 1.6, g["y1"] - dy,
               BLUE if inside else "#b6bfd0", 2)
        if inside:
            usd_, hours = usd_ + v * q, hours + q
    c.hline(172, 1128, g["y1"] - dy, INK)
    return usd_, hours


def hours(s, icons) -> Image.Image:
    c, g = _hours_frame(s, moving=False)
    _hours_bars(c, g)
    return c.done()


def ffmpeg() -> str | None:
    """The system's ffmpeg, or the one imageio-ffmpeg carries (the ``video`` extra); None without either."""
    if path := shutil.which("ffmpeg"):
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001 - not installed, or no build for this machine: the still goes out
        return None


def hours_video(s, path: Path, seconds: float = VIDEO_S) -> Path:
    """The hours card as an mp4: the bars grow left to right while the two counters run, then it holds."""
    exe = ffmpeg()
    if exe is None:
        raise Unfit("no ffmpeg")
    base, g = _hours_frame(s, moving=True)
    still = base.done()
    top, bottom = 356, 1014  # only this band moves
    band = base.img.crop((0, top * S, W * S, bottom * S))
    cmd = [exe, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{W}", "-r", str(FPS),
           "-i", "-", "-an",
           # the colours players assume for HD, written into the file: white is 235, the top of the TV range
           "-vf", "scale=out_color_matrix=bt709:out_range=tv:flags=accurate_rnd+full_chroma_int+full_chroma_inp",
           "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
           "-c:v", "libx264", "-preset", "medium", "-threads", "2", "-pix_fmt", "yuv420p", "-crf", "17", "-movflags", "+faststart", "-f", "mp4", str(path)]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        last, whole = None, False
        for f in range(round(seconds * FPS)):
            t = f / FPS
            k = max(0.0, min(1.0, (t - 0.6) / 7.4))
            if last is None or not whole and k > 0:
                c = Canvas.__new__(Canvas)
                c.img = band.copy()
                c.d = ImageDraw.Draw(c.img)
                got, n = _hours_bars(c, g, k * len(g["v"]), dy=top)
                col = (R - L - 64) / 3 + 32
                for i, big in enumerate((f"${got / 1e6:.2f}M", f"{math.floor(n + 1e-6)} hours")):
                    c.mid(L + i * col, 360 - top + 29.9, big, 52, weight=700, tab=False, spacing=-0.6)
                out = still.copy()
                out.paste(c.done(), (0, top))
                last, whole = out.tobytes(), k == 1
            p.stdin.write(last)
        p.stdin.close()
        err = p.stderr.read()
        if p.wait(timeout=120) != 0:
            raise Unfit(f"ffmpeg: {err.decode(errors='replace')[-200:]}")
    except (BrokenPipeError, subprocess.TimeoutExpired) as exc:
        raise Unfit(f"ffmpeg: {type(exc).__name__}") from None
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        p.stderr.close()
    return path


# darkest for the largest: (share of the total from, fill, text)
TILES = ((0.25, "#1d3fc4", "#ffffff"), (0.15, BLUE, "#ffffff"), (0.11, SOFT, INK), (0.08, "#cfd9ff", INK), (0, "#e6ecff", INK))


def tiles(values: list[float], x=L, y=356, w=R - L, h=740, gap=6) -> list[tuple[float, float, float, float]]:
    """Each value's rectangle, areas to scale, values given largest first: the largest is the left column;
    right of it the third and fourth, then the second on its own, then the rest in one row."""
    if len(values) < 2:
        raise Unfit("a map needs two tiles")
    rest = list(range(1, len(values)))
    rows = [rest[1:3], rest[:1], rest[3:]] if len(rest) > 2 else [[i] for i in rest]
    rows = [r for r in rows if r]

    def fit(k):
        left = k * values[0] / h
        right = w - gap - left
        hs = [k * sum(values[i] for i in r) / (right - (len(r) - 1) * gap) for r in rows] if right > 100 else [1e9]
        return left, right, hs, sum(hs) + (len(rows) - 1) * gap
    lo, hi = 0.0, h * w / sum(values)
    for _ in range(80):
        m = (lo + hi) / 2
        lo, hi = (lo, m) if fit(m)[3] > h else (m, hi)
    left, _, hs, _ = fit(lo)
    out = {0: (x, y, left, h)}
    cy = y
    for r, rh in zip(rows, hs):
        cx = x + left + gap
        for i in r:
            tw = lo * values[i] / rh
            out[i] = (cx, cy, tw, rh)
            cx += tw + gap
        cy += rh + gap
    return [out[i] for i in range(len(values))]


def week(s, icons) -> Image.Image:
    c = frame(s.series, s.title, s.sub, s.src)
    rows, total = s.d["tiles"], s.d["total"]
    for (name, key, v), (x, y, w, h) in zip(rows, tiles([r[2] for r in rows])):
        bg, fg = next((b, f) for lim, b, f in TILES if v / total >= lim)
        c.rect(x, y, x + w, y + h, bg, 4)
        if w < 130 or h < 118:
            raise Unfit(f"{name}: too small a tile")
        tx = x + 24 + (48 if c.icon(icons.get(key), x + 24, y + 25, 36) else 0)
        c.mid(tx, y + 22 + 20.9, name, c.fitted(name, 31, x + w - 10 - tx, 22, weight=600), fg, weight=600)
        amount, part = usd(v, 1), f"{v / total:.0%}"
        size = c.fitted(amount, 54 if w > 330 else 40, w - 34, 28, weight=700)
        if h >= 121 + size * 1.15:
            c.mid(x + 24, y + 73.85 + size * 0.575, amount, size, fg, weight=700, spacing=-0.5)
            c.mid(x + 24, y + 73.85 + size * 1.15 + 20.25, part, 30, fg)
            continue
        # a low tile has no room for a third line: the share stands beside the amount
        beside = c.width(part, 30) + 16
        size = c.fitted(amount, 36, w - 34 - beside, 28, weight=700)
        c.mid(x + 24, y + 90, amount, size, fg, weight=700, spacing=-0.5)
        c.mid(x + 24 + c.width(amount, size, 700) + 16, y + 90, part, 30, fg)
    return c.done()


def cost(s, icons) -> Image.Image:
    c = frame(s.series, s.title, s.sub, s.src)
    sizes, sell, buy = s.d["sizes"], s.d["sell"], s.d["buy"]
    x0, x1, y0, y1 = 170, 1120, 470, 860
    step, _ = _ticks(max(sell + buy), [0.5, 1, 2, 2.5, 5, 10, 20, 25, 50, 100], 5.0)
    top = max(step * 5, math.ceil(max(sell + buy) / step) * step) if max(sell + buy) > step * 4 else step * 4
    sy = lambda v: y1 - (y1 - y0) * v / top
    z = step
    while z <= top + 1e-9:
        c.hline(x0, x1, sy(z), LINE)
        c.text(x0 - 18, sy(z) + 10, f"{z / 100:.{3 if step < 1 else 2}f}%", 27, G2, "r")
        z += step
    w = (x1 - x0) / len(sizes)
    money = lambda bps, size: f"${bps * size / 1e4:,.2f}" if size < 50_000 else f"${bps * size / 1e4:,.0f}"
    for i, size in enumerate(sizes):
        cx = x0 + w * (i + 0.5)
        c.rect(cx - 47, sy(sell[i]), cx - 1, y1, BLUE, 4, (True, True, False, False))
        c.rect(cx + 1, sy(buy[i]), cx + 47, y1, "#aebdf5", 4, (True, True, False, False))
        c.text(cx, y1 + 46, f"${size // 1000}K", 30, INK, "m", weight=600)
        c.text(cx, y1 + 118, money(sell[i], size), 29, INK, "m")
        c.text(cx, y1 + 170, money(buy[i], size), 29, INK, "m")
    c.hline(x0, x1, y1, INK)
    c.text(L, y1 + 118, "Sell", 29, G2)
    c.text(L, y1 + 170, "Buy", 29, G2)
    for x, name, col in ((x0, "Selling", BLUE), (x0 + 170, "Buying", "#aebdf5")):
        c.rect(x, 386, x + 24, 410, col, 3)
        c.text(x + 36, 408, name, 28, INK)
    return c.done()


def new(s, icons) -> Image.Image:
    c = frame(s.series, s.title, s.sub, s.src)
    cum, labels = [0.0, *s.d["cumulative"]], s.d["labels"]
    stats(c, 366, s.d["stats"])
    x0, x1, y0, y1 = 160, 1110, 590, 1020
    step, _ = _ticks(cum[-1], sorted([*MONEY_STEPS, *(4 * 10 ** e for e in range(3, 9))]), 3.9)
    top, n = max(cum[-1] * 1.12, step * 3.5 if cum[-1] > step * 3 else 0), len(cum) - 1
    sx, sy = (lambda i: x0 + (x1 - x0) * i / n), (lambda v: y1 - (y1 - y0) * v / top)
    z = step
    while z <= top and z <= cum[-1] * 1.02:
        c.hline(x0, x1, sy(z), LINE)
        c.text(x0 - 16, sy(z) + 10, _axis_usd(z), 27, G2, "r")
        z += step
    pts = [(sx(i), sy(v)) for i, v in enumerate(cum)]
    c.poly([(x0, y1), *pts, (x1, y1)], SHADE)
    c.path(pts, BLUE, 5)
    c.dot(x1, sy(cum[-1]), 10, BLUE, ring=4)
    c.text(x1, sy(cum[-1]) - 28, usd(cum[-1], 1), 36, INK, "r", weight=700)
    c.hline(x0, x1, y1, INK)
    for i, lab in labels:
        c.text(sx(i + 0.5), y1 + 44, lab, 27, G2, "m")
    return c.done()


def answer(s, icons) -> Image.Image:
    c = frame(s.series, s.title, s.sub, s.src)
    rows = s.d["rows"]
    for i, (name, key, v) in enumerate(rows):
        y = 420 + i * 160
        tx = L + (58 if c.icon(icons.get(key), L, y + 5, 44) else 0)
        c.mid(tx, y + 27, name, 36, weight=600)
        c.mid(R, y + 27, usd(v, 2), 40, anchor="r", weight=700)
        c.rect(L, y + 70, L + (R - L) * v / rows[0][2], y + 96, SOFT if i else BLUE, 4, (False, True, True, False))
    return c.done()


def _segments(pts):
    """A line broken where a reading is missing."""
    out, cur = [], []
    for p in [*pts, None]:
        if p is None:
            if len(cur) > 1:
                out.append(cur)
            cur = []
        else:
            cur.append(p)
    return out


def world_metal(s, icons) -> Image.Image:
    c, d = frame(s.series, s.title, s.sub, s.src), s.d
    stats(c, 360, d["stats"])
    x = L
    for name, col in ((d["name"], BLUE), (d["spot_name"], "#9aa5ba")):
        c.rect(x, 500.2, x + 34, 508.2, col, 4)
        c.mid(x + 46, 504.2, name, 27)
        x += 46 + c.width(name, 27) + 40
    x0, x1, y0, y1 = 172, 1128, 580, 1010
    t0, t1 = d["start"], d["end"]
    vals = [v for _, v, _ in d["points"] if v] + [z for _, _, z in d["points"] if z]
    lo, hi = min(vals), max(vals)
    step = next((z for z in (0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10, 20, 25, 50, 100, 200, 500) if (hi - lo) / z <= 4.4), None)
    if step is None:
        raise Unfit(f"no axis for {lo} to {hi}")
    a, b = math.floor(lo / step + 0.05) * step, math.ceil(hi / step - 0.05) * step  # a hair past a gridline adds no row
    sx, sy = (lambda t: x0 + (x1 - x0) * (t - t0) / (t1 - t0)), (lambda v: y1 - (y1 - y0) * (v - a) / (b - a))
    for p, q in d["closed"]:
        c.rect(sx(p), y0 - 60, sx(q), y1, SHADE)
        c.text(sx(p) + 14, y0 - 22, "Spot market closed", 26, INK, weight=600)
    for k in range(round((b - a) / step) + 1):
        v = a + k * step
        c.hline(x0, x1, sy(v), LINE if k else INK)
        c.text(x0 - 16, sy(v) + 10, f"${v:,.{0 if step >= 1 else 2 if step == 0.25 else 1}f}", 26, G2, "r")
    for seg in _segments([(sx(t), sy(z)) if z else None for t, _, z in d["points"]]):
        c.path(seg, "#9aa5ba", 9)
    for seg in _segments([(sx(t), sy(v)) if v else None for t, v, _ in d["points"]]):
        c.path(seg, BLUE, 3.5)
    for k, name in enumerate(d["days"]):
        c.text(sx(t0 + (k + 0.5) * 86400), y1 + 46, name, 28, G2, "m")
    return c.done()


def world_crypto(s, icons) -> Image.Image:
    c, d = frame(s.series, s.title, s.sub, s.src), s.d
    x0, x1, top, rh = 372, 1128, 410, 196
    band = d["band"]          # the shaded half-width, half of what a row can show
    for n, row in enumerate(d["rows"]):
        yc = top + n * (rh + 22) + rh / 2
        sy = lambda v, yc=yc: yc - max(-2 * band, min(2 * band, v)) / (2 * band) * rh / 2
        c.rect(x0, sy(band), x1, sy(-band), SHADE)
        c.hline(x0, x1, yc, "#b6bfd0")
        h = row["hours"]
        for seg in _segments([(x0 + (x1 - x0) * (j + 0.5) / len(h), sy(v)) if v is not None else None for j, v in enumerate(h)]):
            c.path(seg, BLUE, 4)
        if n == 0:
            c.text(x1, sy(band) - 12, f"+{band:.2%}", 24, G2, "r")
            c.text(x1, sy(-band) + 30, f"-{band:.2%}", 24, G2, "r")
        y = round(yc - 58)
        tx = L + (46 if c.icon(icons.get(row["key"]), L, y + 3.25, 34) else 0)
        c.mid(tx, y + 20.25, row["name"], 30, weight=600)
        c.mid(L, y + 40.5 + 26.45, f"{row['median']:.2%}", 46, weight=700, tab=False)
        c.mid(L, y + 93.4 + 21.4, "median gap", 25, G2)
    days = d["days"]
    for k, name in enumerate(days):
        c.text(x0 + (x1 - x0) * (k + 0.5) / len(days), top + 3 * rh + 44 + 34, name, 28, G2, "m")
    return c.done()


def depth(s, icons) -> Image.Image:
    c = frame(s.series, s.title, s.sub, s.src)
    rows = s.d["rows"]
    for i, (name, key, v) in enumerate(rows):
        y = 388 + i * 140
        tx = L + (54 if c.icon(icons.get(key), L, y + 2.95, 40) else 0)
        c.mid(tx, y + 22.95, name, 34, weight=600)
        c.mid(R, y + 23.4, usd(v), 36, anchor="r", weight=700, tab=False)
        c.rect(L, y + 59.9, L + (R - L) * v / rows[0][2], y + 97.9, PALE if i else BLUE, 4, (False, True, True, False))
    return c.done()


# each asset keeps its colour month after month: (fill, text)
MIX = {"Bitcoin": ("#1d3fc4", "#ffffff"), "Gold and silver": ("#6f8cff", "#ffffff"), "Ether": (PALE, INK),
       "Canton Coin": ("#cfd9ff", INK), "Solana": (INK, "#ffffff"), "HYPE": (G2, "#ffffff"), "Other": ("#e3e7ee", INK)}


def mix(s, icons) -> Image.Image:
    c, cols = frame(s.series, s.title, s.sub, s.src), s.d["months"]
    w, y0, y1 = 216, 372, 1010
    for n, (label, shares) in enumerate(cols):
        x, y = L + n * 304, y1
        for name, (fill, fg) in MIX.items():
            v = shares.get(name, 0)
            h = (y1 - y0) * v
            if h < 3:
                continue
            y -= h
            c.rect(x, y, x + w, y + max(h - 4, 1), fill, 2)
            if h > 20:
                c.text(x + w / 2, y + h / 2 + (8 if h > 34 else 6), f"{v:.0%}", 28 if h > 34 else 22, fg, "m", weight=600)
                if n == len(cols) - 1:
                    c.text(x + w + 22, y + h / 2 + 8, name, 28, INK, weight=600)
        c.text(x + w / 2, y1 + 46, label, 28, G2, "m")
    return c.done()


def book(s, icons) -> Image.Image:
    c, d = frame(s.series, s.title, s.sub, s.src), s.d
    bids, asks = d["bids"], d["asks"]  # running totals at even steps from the middle price out to 1%
    stats(c, 360, [(usd(bids[-1]), "to buy"), (usd(asks[-1]), "to sell"), (usd(d["near"]), "within 0.1%")])
    x0, x1, y0, y1 = 172, 1128, 580, 1010
    xm = (x0 + x1) / 2
    step, top = _ticks(max(bids[-1], asks[-1]), MONEY_STEPS)
    sy = lambda v: y1 - (y1 - y0) * v / top
    for k in range(round(top / step) + 1):
        c.hline(x0, x1, sy(k * step), LINE if k else INK)
        c.text(x0 - 16, sy(k * step) + 10, _axis_usd(k * step), 26, G2, "r")
    for vals, sign, col, fill in ((bids, -1, BLUE, "#dfe6ff"), (asks, 1, G2, "#e6eaf1")):
        pts = []
        for i, v in enumerate(vals):
            x = xm + sign * (x1 - xm) * i / (len(vals) - 1)
            if pts:
                pts.append((x, pts[-1][1]))
            pts.append((x, sy(v)))
        c.poly([(xm, y1), *pts, (pts[-1][0], y1)], fill)
        c.path(pts, col, 4)
    c.hline(x0, x1, y1, INK)
    for z, lab, an in ((-1, "-1%", "l"), (-0.5, "-0.5%", "m"), (0, "mid price", "m"), (0.5, "+0.5%", "m"), (1, "+1%", "r")):
        c.text(xm + (x1 - xm) * z, y1 + 46, lab, 28, G2, an)
    return c.done()


DRAW = {"week": week, "hours": hours, "answer": answer, "cost": cost, "new": new, "world_metal": world_metal,
        "world_crypto": world_crypto, "depth": depth, "mix": mix, "book": book}


def draw(s, icons: dict[str, bytes]) -> Image.Image:
    """The card of a story. ``icons``: token key -> the icon's file, missing ones are simply not drawn."""
    return DRAW[s.kind](s, icons)


def png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
