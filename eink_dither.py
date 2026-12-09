"""Dithering for e-ink panels with a few colours (pure Python, no numpy).

Two ways to pick a panel colour for a pixel:

- "srgb": nearest colour by plain RGB distance, error spread in sRGB values.
  What the server always did; quick, but it treats dark tones as further
  apart than the eye does, so shadows get noisy and colours drift.
- perceptual: first the picture is fitted into what the panel can show
  (gamut_map: its black and white become the panel's, colours the panel
  can't mix move towards grey of the same brightness), then the error is
  spread in linear light (how light really adds up, which is what the eye
  averages over a dot pattern) and the nearest colour is picked by OKLab
  distance (how different colours look). With measured panel colours this
  gives truer tones, calmer shadows and no colour running into its
  neighbours. The fitting needs numpy; without it this step is skipped.

Methods: error diffusion with the usual kernels (Floyd-Steinberg, Atkinson,
Jarvis-Judice-Ninke, Stucki, Burkes, Sierra, Sierra Lite), optionally
serpentine (every other row right to left, which breaks up "worm"
patterns), with an adjustable strength (how much of the error is passed
on); or ordered dithering with a fixed threshold pattern (Bayer 8x8, or
interleaved gradient noise), which gives a regular texture that doesn't
"crawl" between similar photos.

The nearest colour comes from a lookup table of 64 levels per channel
(per palette and space, cached), so a picture of 0.4 Mpixel takes about
one to a few seconds depending on the kernel.
"""

from __future__ import annotations

import math
import threading

# (divisor, [(dx, dy, weight), ...]) — dx for left-to-right rows.
KERNELS = {
    "floyd-steinberg": (16, [(1, 0, 7), (-1, 1, 3), (0, 1, 5), (1, 1, 1)]),
    # Atkinson spreads 6/8 of the error: divisor 8, six taps of 1.
    "atkinson": (8, [(1, 0, 1), (2, 0, 1), (-1, 1, 1), (0, 1, 1), (1, 1, 1), (0, 2, 1)]),
    "jarvis": (48, [(1, 0, 7), (2, 0, 5),
                    (-2, 1, 3), (-1, 1, 5), (0, 1, 7), (1, 1, 5), (2, 1, 3),
                    (-2, 2, 1), (-1, 2, 3), (0, 2, 5), (1, 2, 3), (2, 2, 1)]),
    "stucki": (42, [(1, 0, 8), (2, 0, 4),
                    (-2, 1, 2), (-1, 1, 4), (0, 1, 8), (1, 1, 4), (2, 1, 2),
                    (-2, 2, 1), (-1, 2, 2), (0, 2, 4), (1, 2, 2), (2, 2, 1)]),
    "burkes": (32, [(1, 0, 8), (2, 0, 4),
                    (-2, 1, 2), (-1, 1, 4), (0, 1, 8), (1, 1, 4), (2, 1, 2)]),
    "sierra": (32, [(1, 0, 5), (2, 0, 3),
                    (-2, 1, 2), (-1, 1, 4), (0, 1, 5), (1, 1, 4), (2, 1, 2),
                    (-1, 2, 2), (0, 2, 3), (1, 2, 2)]),
    "sierra-lite": (4, [(1, 0, 2), (-1, 1, 1), (0, 1, 1)]),
}
ORDERED = ("bayer", "noise")
METHODS = tuple(KERNELS) + ORDERED

LEVELS = 64  # lookup table levels per channel

_BAYER8 = [
    [0, 32, 8, 40, 2, 34, 10, 42],
    [48, 16, 56, 24, 50, 18, 58, 26],
    [12, 44, 4, 36, 14, 46, 6, 38],
    [60, 28, 52, 20, 62, 30, 54, 22],
    [3, 35, 11, 43, 1, 33, 9, 41],
    [51, 19, 59, 27, 49, 17, 57, 25],
    [15, 47, 7, 39, 13, 45, 5, 37],
    [63, 31, 55, 23, 61, 29, 53, 21],
]


def srgb_to_linear(v: float) -> float:
    """sRGB 0..255 to linear light 0..1."""
    c = v / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def oklab(r: float, g: float, b: float) -> tuple[float, float, float]:
    """Linear RGB (0..1) to OKLab (Björn Ottosson, 2020)."""
    l = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b
    l, m, s = (math.copysign(abs(x) ** (1 / 3), x) for x in (l, m, s))
    return (
        0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
        1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
        0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s,
    )


_lut_cache: dict = {}
_lut_lock = threading.Lock()


def _lut(palette: list[tuple[int, int, int]], perceptual: bool) -> bytes:
    """Nearest palette index for every cell of a LEVELS^3 grid.

    srgb: cells are sRGB/8; perceptual: cells are sqrt(linear) (finer in the
    shadows, where the eye is), compared in OKLab."""
    key = (tuple(palette), perceptual)
    with _lut_lock:
        cached = _lut_cache.get(key)
    if cached is not None:
        return cached
    n = LEVELS
    if perceptual:
        targets = [oklab(*(srgb_to_linear(c) for c in p)) for p in palette]
        axis = [((k + 0.5) / n) ** 2 for k in range(n)]  # cell centre in linear light
    else:
        targets = [tuple(float(c) for c in p) for p in palette]
        axis = [(k + 0.5) * 256.0 / n for k in range(n)]
    out = bytearray(n * n * n)
    i = 0
    for r in axis:
        for g in axis:
            for b in axis:
                c = oklab(r, g, b) if perceptual else (r, g, b)
                best = 0
                best_d = 1e18
                for k, t in enumerate(targets):
                    d = (c[0] - t[0]) ** 2 + (c[1] - t[1]) ** 2 + (c[2] - t[2]) ** 2
                    if d < best_d:
                        best_d = d
                        best = k
                out[i] = best
                i += 1
    result = bytes(out)
    with _lut_lock:
        if len(_lut_cache) > 16:
            _lut_cache.clear()
        _lut_cache[key] = result
    return result


def _hull_planes(points):
    """Faces of the convex hull of a few 3D points, as (normal, offset)
    with normal . x <= offset inside (brute force: fine for 6-8 points)."""
    import itertools
    planes = []
    pts = [tuple(p) for p in points]
    for a, b, c in itertools.combinations(range(len(pts)), 3):
        pa, pb, pc = pts[a], pts[b], pts[c]
        u = [pb[i] - pa[i] for i in range(3)]
        v = [pc[i] - pa[i] for i in range(3)]
        n = [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]]
        norm = math.sqrt(sum(x * x for x in n))
        if norm < 1e-12:
            continue
        n = [x / norm for x in n]
        d = sum(n[i] * pa[i] for i in range(3))
        side = [sum(n[i] * q[i] for i in range(3)) - d for q in pts]
        if all(x <= 1e-9 for x in side):
            planes.append((n, d))
        elif all(x >= -1e-9 for x in side):
            planes.append(([-x for x in n], -d))
    return planes


def gamut_map(rgb_bytes: bytes, palette: list[tuple[int, int, int]]):
    """Fit a picture into what the panel can show (needs numpy).

    In linear light: the picture's black..white becomes the panel's
    black..white (so tones keep their order instead of clipping), then any
    colour the panel's colours can't mix (outside the convex hull of the
    palette) is moved towards the grey of the same brightness until it can.
    Dithering then only has to make colours that exist, so the error stays
    small: no streaks, no colour running into its neighbours.

    Returns three lists (linear r, g, b per pixel), or None without numpy."""
    try:
        import numpy as np
    except ImportError:
        return None
    lin_table = np.array([srgb_to_linear(v) for v in range(256)])
    px = lin_table[np.frombuffer(rgb_bytes, dtype=np.uint8)].reshape(-1, 3)
    pal = np.array([[srgb_to_linear(c) for c in p] for p in palette])
    luma = np.array([0.2126, 0.7152, 0.0722])
    pal_y = pal @ luma
    black = pal[int(np.argmin(pal_y))]
    white = pal[int(np.argmax(pal_y))]
    # Tone range: picture black..white -> panel black..white.
    p = black + px * (white - black)
    # The grey of the same brightness, on the panel's own black-white axis.
    yb, yw = float(black @ luma), float(white @ luma)
    t = np.clip(((p @ luma) - yb) / max(yw - yb, 1e-9), 0.0, 1.0)
    grey = black + t[:, None] * (white - black)
    # Largest s in [0, 1] with grey + s * (p - grey) inside every face.
    d = p - grey
    s = np.ones(len(p))
    for n, off in _hull_planes(pal):
        n = np.array(n)
        dn = d @ n
        room = off - grey @ n  # >= 0: grey is inside
        with np.errstate(divide="ignore", invalid="ignore"):
            lim = np.where(dn > 1e-12, np.maximum(room, 0.0) / dn, 1.0)
        s = np.minimum(s, lim)
    out = grey + np.clip(s, 0.0, 1.0)[:, None] * d
    return out[:, 0].tolist(), out[:, 1].tolist(), out[:, 2].tolist()


def dither(rgb_bytes: bytes, width: int, height: int, palette: list[tuple[int, int, int]],
           method: str = "floyd-steinberg", perceptual: bool = False, serpentine: bool = False,
           strength: float = 1.0) -> bytes:
    """Palette index per pixel (row by row) for an RGB picture."""
    if method not in METHODS:
        raise ValueError(f"unknown method {method}")
    lut = _lut(palette, perceptual)
    n = LEVELS
    nn = n * n
    total = width * height
    out = bytearray(total)

    if perceptual:
        mapped = gamut_map(rgb_bytes, palette)
        if mapped is not None:
            red, green, blue = mapped
        else:
            to_lin = [srgb_to_linear(v) for v in range(256)]
            red = [to_lin[v] for v in rgb_bytes[0::3]]
            green = [to_lin[v] for v in rgb_bytes[1::3]]
            blue = [to_lin[v] for v in rgb_bytes[2::3]]
        pal = [tuple(srgb_to_linear(c) for c in p) for p in palette]
        top = 1.0
        scale = n - 1e-9  # sqrt(linear) 0..1 -> cell
        sqrt = math.sqrt

        def cell(v):
            return int(sqrt(v) * scale) if v > 0.0 else 0
    else:
        red = [float(v) for v in rgb_bytes[0::3]]
        green = [float(v) for v in rgb_bytes[1::3]]
        blue = [float(v) for v in rgb_bytes[2::3]]
        pal = [tuple(float(c) for c in p) for p in palette]
        top = 255.0
        step = 256.0 / n

        def cell(v):
            return int(v / step) if v > 0.0 else 0

    if method in ORDERED:
        # Thresholds in the lookup's own (perceptually even) cell space.
        spread = 0.45 * strength * n
        if method == "bayer":
            def threshold(x, y):
                return (_BAYER8[y & 7][x & 7] + 0.5) / 64.0
        else:
            def threshold(x, y):
                v = 0.06711056 * x + 0.00583715 * y
                v = 52.9829189 * (v - math.floor(v))
                return v - math.floor(v)
        hi = n - 1
        i = 0
        for y in range(height):
            for x in range(width):
                off = (threshold(x, y) - 0.5) * spread
                cr = cell(min(top, red[i])) + off
                cg = cell(min(top, green[i])) + off
                cb = cell(min(top, blue[i])) + off
                cr = 0 if cr < 0 else (hi if cr > hi else int(cr))
                cg = 0 if cg < 0 else (hi if cg > hi else int(cg))
                cb = 0 if cb < 0 else (hi if cb > hi else int(cb))
                out[i] = lut[cr * nn + cg * n + cb]
                i += 1
        return bytes(out)

    div, taps = KERNELS[method]
    k = strength / div
    fwd = [(dx, dy * width + dx, w * k, dy) for dx, dy, w in taps]
    back = [(-dx, dy * width - dx, w * k, dy) for dx, dy, w in taps]
    for y in range(height):
        reverse = serpentine and (y & 1)
        row = y * width
        xs = range(width - 1, -1, -1) if reverse else range(width)
        spread_taps = back if reverse else fwd
        last_row = height - 1 - y  # how many rows below
        for x in xs:
            i = row + x
            r = red[i]
            g = green[i]
            b = blue[i]
            r = 0.0 if r < 0.0 else (top if r > top else r)
            g = 0.0 if g < 0.0 else (top if g > top else g)
            b = 0.0 if b < 0.0 else (top if b > top else b)
            idx = lut[cell(r) * nn + cell(g) * n + cell(b)]
            out[i] = idx
            pr, pg, pb = pal[idx]
            er = r - pr
            eg = g - pg
            eb = b - pb
            for dx, offset, wk, dy in spread_taps:
                nx = x + dx
                if nx < 0 or nx >= width or dy > last_row:
                    continue
                j = i + offset
                red[j] += er * wk
                green[j] += eg * wk
                blue[j] += eb * wk
    return bytes(out)
