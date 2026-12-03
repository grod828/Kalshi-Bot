"""Volatility regime per market -> pull quotes, or widen the required edge.

Computed on OUR fair value (the number we price from), which audit.py records
every pass. Snapshots are cut into config.VOL_BAR_SECONDS bars (open/high/
low/close; a bar with no snapshot repeats the last close), then:

  expanding  Chaikin Volatility >= VOL_CHAIKIN_SPIKE  -> pull: no quote
             (the high-low range is suddenly much wider: usually news)
  trending   efficiency ratio >= VOL_TREND_ER         -> + ATR_EDGE_MULT x ATR
             (price moving steadily one way: average true range, gaps included)
  ranging    otherwise                                -> + BOLL_EDGE_MULT x
             Bollinger half-width (k standard deviations of closes)
  warming up fewer than VOL_MIN_BARS bars             -> no adjustment

The add-on is capped at VOL_MAX_EXTRA_EDGE. Prices are probabilities (0-1),
so 0.01 = 1 cent. Every threshold is a placeholder to calibrate on logged
data: pre-game prop prices sit still for hours and then jump on news.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass

import config

Bar = tuple[float, float, float, float]       # open, high, low, close


@dataclass(frozen=True)
class VolState:
    regime: str          # "warming up" | "expanding" | "trending" | "ranging"
    indicator: str       # which measure set the add-on ("" when none)
    value: float         # that measure, in its own units
    extra_edge: float    # added to min_edge (0 when pulled or warming up)
    bars: int

    @property
    def pull(self) -> bool:
        return self.regime == "expanding"


def make_bars(snapshots: list[tuple[float, float]], bar_seconds: float) -> list[Bar]:
    """[(ts, price)] -> OHLC bars, oldest first. Each bar opens at the previous
    bar's close (the price standing when the bar began), so a jump inside a bar
    counts in its range even though only CHANGES are stored; a bar with no
    snapshot repeats the last close."""
    if not snapshots:
        return []
    buckets: dict[int, list[float]] = {}
    for ts, px in sorted(snapshots):
        buckets.setdefault(int(ts // bar_seconds), []).append(px)
    first, last = min(buckets), max(buckets)
    bars, close = [], None
    for b in range(first, last + 1):
        pxs = buckets.get(b)
        if pxs:
            if close is not None:
                pxs = [close] + pxs
            bars.append((pxs[0], max(pxs), min(pxs), pxs[-1]))
            close = pxs[-1]
        else:
            bars.append((close, close, close, close))
    return bars


def true_ranges(bars: list[Bar]) -> list[float]:
    out = [bars[0][1] - bars[0][2]] if bars else []
    for prev, (_, h, l, _) in zip(bars, bars[1:]):
        pc = prev[3]
        out.append(max(h - l, abs(h - pc), abs(l - pc)))
    return out


def atr(bars: list[Bar], n: int) -> float:
    """Wilder's average true range over the last n bars (fewer if that's all there is)."""
    tr = true_ranges(bars)
    n = max(1, min(n, len(tr)))
    value = sum(tr[:n]) / n
    for x in tr[n:]:
        value = (value * (n - 1) + x) / n
    return value


def bollinger_half_width(bars: list[Bar], n: int, k: float) -> float:
    closes = [b[3] for b in bars[-n:]]
    return k * statistics.pstdev(closes) if len(closes) > 1 else 0.0


def efficiency_ratio(bars: list[Bar], n: int) -> float:
    """|net move| / total path over the last n bars: 1 = straight line, 0 = chop."""
    closes = [b[3] for b in bars[-(n + 1):]]
    path = sum(abs(b - a) for a, b in zip(closes, closes[1:]))
    return abs(closes[-1] - closes[0]) / path if path > 0 else 0.0


def chaikin_volatility(bars: list[Bar], ema_n: int, roc_n: int) -> tuple[float, float] | None:
    """(% change of the EMA of high-low range over roc_n bars, latest EMA).
    None until there are ema_n + roc_n bars."""
    if len(bars) < ema_n + roc_n:
        return None
    alpha, ema, series = 2 / (ema_n + 1), None, []
    for _, h, l, _ in bars:
        ema = (h - l) if ema is None else alpha * (h - l) + (1 - alpha) * ema
        series.append(ema)
    now, then = series[-1], series[-1 - roc_n]
    pct = (now - then) / then * 100 if then > 0 else (math.inf if now > 0 else 0.0)
    return pct, now


def assess(snapshots: list[tuple[float, float]]) -> VolState:
    """Regime + edge add-on for one market from its fair-value snapshots."""
    c = config
    bars = make_bars(snapshots, c.VOL_BAR_SECONDS)
    if len(bars) < c.VOL_MIN_BARS:
        return VolState("warming up", "", 0.0, 0.0, len(bars))
    cv = chaikin_volatility(bars, c.VOL_CHAIKIN_EMA, c.VOL_CHAIKIN_ROC)
    # A spike needs a real range too: from a dead-flat market any wobble is +inf%.
    if cv and cv[0] >= c.VOL_CHAIKIN_SPIKE and cv[1] >= c.VOL_CHAIKIN_MIN_RANGE:
        return VolState("expanding", "chaikin", cv[0], 0.0, len(bars))
    er = efficiency_ratio(bars, c.VOL_ER_BARS)
    if er >= c.VOL_TREND_ER:
        value = atr(bars, c.VOL_ATR_BARS)
        extra = c.ATR_EDGE_MULT * value
        regime, ind = "trending", "atr"
    else:
        value = bollinger_half_width(bars, c.VOL_BOLL_BARS, c.VOL_BOLL_K)
        extra = c.BOLL_EDGE_MULT * value
        regime, ind = "ranging", "bollinger"
    return VolState(regime, ind, value, min(extra, c.VOL_MAX_EXTRA_EDGE), len(bars))


def history_seconds() -> float:
    """How much history assess() can use: enough bars for the longest lookback."""
    c = config
    bars = max(c.VOL_BOLL_BARS, c.VOL_CHAIKIN_EMA + c.VOL_CHAIKIN_ROC,
               c.VOL_ER_BARS + 1, c.VOL_ATR_BARS) + 1
    return bars * c.VOL_BAR_SECONDS
