"""Turns a handful of quoted lines into a price for ANY line of the same stat.

  curve = fit([(43.5, .52, 1.0), (47.5, .38, .5)], {"dist": "normal", "sd": 13})
  curve.p_over(45.5)      chance of more than 45.5
  curve.gap(45.5)         how far that is from the nearest quoted line, in standard deviations

(line, chance of going over it, weight). A line that is quoted comes back exactly as quoted:
the shape only fills in between and just outside, bent to pass through every quote.

  normal, student_t       spreads, high-scoring totals       sd (and df), for when few lines are quoted
  lognormal               yards: can't go below zero, long right tail       sigma
  poisson                 goals, corners: rare and independent              nothing to set
  negbin                  counts that swing more than that: points, catches       r (smaller = wilder)
"""
from __future__ import annotations

import math
from functools import lru_cache
from statistics import NormalDist

N = NormalDist()
DISTS = ("normal", "student_t", "lognormal", "poisson", "negbin")
SCALE_LIMITS = (0.4, 2.5)        # a fitted spread further than this from the assumed one is junk
R_GRID = (1.5, 3, 6, 12, 25, 60)
MIN_SPAN = 0.5                   # quotes closer together than this (in standard deviations) say where
                                 # the middle is, not how wide the spread: two books half a point apart


def _z(p: float) -> float:
    return N.inv_cdf(min(max(p, 1e-6), 1 - 1e-6))


# ------------------------------------------------------------------ Student's t
def _beta_cf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta function (Lentz's method)."""
    tiny, c, d = 1e-30, 1.0, 1 - (a + b) * x / (a + 1)
    d = 1 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 200):
        for num in (m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
                    -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1))):
            d, c = 1 + num * d, 1 + num / c
            d, c = 1 / (d if abs(d) > tiny else tiny), c if abs(c) > tiny else tiny
            h *= d * c
        if abs(d * c - 1) < 1e-12:
            break
    return h


def t_cdf(x: float, df: float) -> float:
    a, b, w = df / 2, 0.5, df / (df + x * x)
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                     + a * math.log(w) + b * math.log(max(1 - w, 1e-300)))
    tail = (front * _beta_cf(a, b, w) / a if w < (a + 1) / (a + b + 2)
            else 1 - front * _beta_cf(b, a, 1 - w) / b) / 2 if x else 0.5
    return 1 - tail if x > 0 else tail


@lru_cache(maxsize=20_000)
def t_inv(p: float, df: float) -> float:
    lo, hi = -60.0, 60.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if t_cdf(mid, df) < p else (lo, mid)
    return (lo + hi) / 2


# --------------------------------------------------------------------- counts
def count_over(line: float, mean: float, r: float | None) -> float:
    """P(count > line), Poisson (r None) or negative binomial with variance mean + mean^2/r.
    On a whole-number line the bet is void if it lands there, so that chance is left out."""
    k, at = math.floor(line), 0.0
    if k < 0:
        return 1.0
    p = math.exp(-mean) if r is None else (r / (r + mean)) ** r
    total, q = 0.0, 0.0 if r is None else mean / (r + mean)
    for i in range(k + 1):
        total, at = total + p, p
        p *= mean / (i + 1) if r is None else q * (r + i) / (i + 1)
    over = max(0.0, 1 - total)
    return over / (over + total - at) if line == k and over + total - at > 0 else over


def _mean_for(line: float, p: float, r: float | None) -> float:
    lo, hi = 1e-4, max(10.0, 6 * line + 10)
    for _ in range(36):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if count_over(line, mid, r) < p else (lo, mid)
    return (lo + hi) / 2


# ------------------------------------------------------------------------ fit
class Curve:
    def __init__(self, anchors, sf, sd: float, how: str, wide: bool, log: bool = False):
        self.lines = [line for line, *_ in anchors]
        self.sf, self.sd, self.how, self.wide, self.log = sf, sd, how, wide, log
        self.at = [(_z(sf(line)), _z(p)) for line, p, _ in anchors]
        self.off = [quote - shape for shape, quote in self.at]

    def p_over(self, line: float) -> float:
        """Outside the quotes: the shape, shifted to meet the nearest one. Between two quotes:
        as far down from one to the other as the shape is, so it can never go back up."""
        xs, z = self.lines, _z(self.sf(line))
        if line <= xs[0]:
            return N.cdf(z + self.off[0])
        if line >= xs[-1]:
            return N.cdf(z + self.off[-1])
        i = next(i for i, x in enumerate(xs) if x >= line)
        a, b = self.at[i - 1], self.at[i]            # (the shape there, the quote there)
        part = (a[0] - z) / (a[0] - b[0]) if a[0] - b[0] > 1e-9 else .5
        return N.cdf(a[1] + (b[1] - a[1]) * part)

    def gap(self, line: float) -> float:
        if self.log:
            return min(abs(math.log(max(line, .5) / max(x, .5))) for x in self.lines) / self.sd
        return min(abs(line - x) for x in self.lines) / self.sd


@lru_cache(maxsize=20_000)           # most ladders haven't moved since the last pass
def _fit(anchors: tuple, shape: tuple) -> Curve | None:
    s = dict(shape)
    kind = s["dist"]
    log = kind == "lognormal"
    pts = [(x, p, w) for x, p, w in anchors if .005 < p < .995 and (x > 0 or not log and kind != "poisson"
                                                                   and kind != "negbin")]
    if not pts:
        return None
    wide = abs(_z(pts[0][1]) - _z(pts[-1][1])) >= MIN_SPAN
    if kind in ("poisson", "negbin"):
        def spread(r):
            means = [(_mean_for(x, p, r), w * p * (1 - p)) for x, p, w in pts]
            mean = sum(m * w for m, w in means) / sum(w for _, w in means)
            return sum(w * math.log(m / mean) ** 2 for m, w in means), mean, r
        rs = [None] if kind == "poisson" else [s["r"]] if len(pts) < 3 or not wide else [s["r"], *R_GRID]
        _, mean, r = min((spread(r) for r in rs), key=lambda t: t[0])
        sd = math.sqrt(mean + (mean * mean / r if r else 0))
        return Curve(pts, lambda x: count_over(x, mean, r), sd, f"{kind} mean {mean:.2f}" + (f" r {r:g}" if r else ""), wide)
    # the rest are one shape, moved and stretched: line = middle + scale * standard value
    quant = (lambda q: t_inv(round(q, 5), s["df"])) if kind == "student_t" else _z
    cdf = (lambda v: t_cdf(v, s["df"])) if kind == "student_t" else N.cdf
    at = math.log if log else float
    guess = s["sigma"] if log else s["sd"]
    if kind == "student_t" and s["df"] > 2:
        guess *= math.sqrt((s["df"] - 2) / s["df"])  # sd is the real spread; t's own is wider
    mid = scale = None
    w = [w * p * (1 - p) for _, p, w in pts]         # lines near even odds say most
    q, y = [quant(1 - p) for _, p, _ in pts], [at(x) for x, _, _ in pts]
    qm, ym = (sum(a * b for a, b in zip(w, v)) / sum(w) for v in (q, y))
    if wide:
        var = sum(a * (b - qm) ** 2 for a, b in zip(w, q)) / sum(w)
        if var > 1e-4:
            fitted = sum(a * (b - qm) * (c - ym) for a, b, c in zip(w, q, y)) / sum(w) / var
            if SCALE_LIMITS[0] * guess <= fitted <= SCALE_LIMITS[1] * guess:
                mid, scale = ym - fitted * qm, fitted
    if scale is None:
        mid, scale = ym - guess * qm, guess          # too little to go on: the assumed spread
    sf = lambda x: 1 - cdf(((math.log(x) if x > 0 else -40) if log else x) * 1.0 / scale - mid / scale)
    return Curve(pts, sf, scale, f"{kind} from {len(pts)} line{'s' if len(pts) > 1 else ''}", wide, log)


def fit(anchors: list[tuple[float, float, float]], shape: dict) -> Curve | None:
    """anchors: (line, chance over, weight). None if nothing usable is quoted."""
    return _fit(tuple(sorted((float(x), round(p, 6), round(w, 6)) for x, p, w in anchors)),
                tuple(sorted(shape.items())))
