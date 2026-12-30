"""Where the money may go: the true worst case of a game, and which lines deserve size.

worst_case(): positions in one game that can't all lose together shouldn't count as if they
could. NO on both teams costs 95c and always pays back $1, whoever wins. Each thing that can
happen (the winning margin, the total, a player's points) is tried at every value that
matters, the worst one is taken, and those are added up over the things.

Two different numbers, because Kalshi treats them differently (checked Dec 30, 2026):
  at risk    what we can really lose. Used for the per-game limit.
  tied up    cash Kalshi keeps until the result. It pays money back early only on markets it
             lists as mutually exclusive (who wins), and only if "Collateral return" is switched
             on in the account before the game's first order. Spreads, totals and player lines
             lower our worst case but free no cash. Used for the total limit.

route(): score = contracts traded an hour x cents we'd keep on each x how sure the price is.
The best lines get full size and the quietest get size.min_share of it, in steps of a quarter,
so a small change in rank doesn't resize every order.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class Leg:
    """One position. It pays $1 a contract when the outcome lands on our side."""
    what: tuple                  # the thing it depends on: ("margin",), ("total", "points"), ...
    test: str                    # "over" | "under" its line, or "is" exactly it
    line: float
    side: str                    # the side we hold, "yes" | "no"
    n: float
    cost: float                  # dollars paid in all, fees included
    tie: float | None = None     # what YES pays when the outcome is exactly 0 (NFL ties: 0.5)

    def pays(self, value: float) -> float:
        if value == 0 and self.tie is not None:
            yes = self.tie
        else:
            yes = float({"over": value > self.line, "under": value < self.line, "is": value == self.line}[self.test])
        return self.n * (yes if self.side == "yes" else 1 - yes)


def _worst(legs: list[Leg]) -> float:
    """The most these legs, all about the same thing, can lose together (less than 0: a sure profit)."""
    tries = {0.0} | {float(math.floor(leg.line + d)) for leg in legs for d in (-1, 0, .5, 1)}    # whole numbers only
    return sum(leg.cost for leg in legs) - min(sum(leg.pays(v) for leg in legs) for v in tries)


def worst_case(legs: list[Leg]) -> float:
    groups: dict[tuple, list[Leg]] = {}
    for leg in legs:
        groups.setdefault(leg.what, []).append(leg)
    return max(0.0, sum(_worst(g) for g in groups.values()))


class Turnover:
    """Contracts an hour on each line, from Kalshi's running totals."""

    def __init__(self, window_s: float):
        self.window_s, self.seen = window_s, {}

    def note(self, ticker: str, now: float, volume: float) -> None:
        q = self.seen.setdefault(ticker, deque())
        if not q or q[-1][0] != now:
            q.append((now, volume))
        while len(q) > 2 and now - q[1][0] >= self.window_s:
            q.popleft()

    def rate(self, ticker: str, day_volume: float) -> float:
        """The last half hour once we've watched ten minutes; the past day's average until then."""
        q = self.seen.get(ticker)
        if q and q[-1][0] - q[0][0] >= 600:
            return max(0.0, q[-1][1] - q[0][1]) * 3600 / (q[-1][0] - q[0][0])
        return day_volume / 24


def sureness(sharps: int, modelled: bool) -> float:
    """0 to 1: two sharp books agreeing is as good as it gets."""
    return (.5 + .25 * min(sharps, 2)) * (.75 if modelled else 1)


def route(scores: dict[str, float], games: dict[str, str], floor: float) -> tuple[dict[str, float], dict[str, float]]:
    """ticker -> score, ticker -> game. Returns (share of full size per line, share of the
    per-game limit per game), both from floor to 1."""
    step = lambda x: max(floor, math.ceil(max(0.0, min(1.0, x)) * 4 - 1e-9) / 4)
    ranked = sorted(scores, key=lambda t: (scores[t], t))
    good = [t for t in ranked if scores[t] > 0]
    lines = {t: floor for t in ranked} | {t: step((i + 1) / len(good)) for i, t in enumerate(good)}
    total: dict[str, float] = {}
    for t, s in scores.items():
        total[games[t]] = total.get(games[t], 0) + s
    best = max(total.values(), default=0)
    return lines, {g: step(s / best) if best > 0 else floor for g, s in total.items()}
