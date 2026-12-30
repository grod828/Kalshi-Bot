"""What each game is allowed to do right now. One Watch per game, updated on every odds read.

  ACTIVE            quote normally
  LINEUP_CAUTION    quote wider and smaller, or not at all: config.yaml's bands decide
  NEWS_SUSPENDED    sharp books took prices down: no orders until safety.calm_polls normal reads
  STALE_HALTED      the odds feed is failing or slow: no orders until it answers again
  PRE_MATCH_CLOSED  about to start, or the feed says it has: final, it never reopens

Checked in that order of seriousness, worst first. Moving into a state with no orders cancels
the whole game in one request (run_demo.step). Separately, steam() names single markets whose
sharp price just moved: they sit out one read and come back at the new price.
"""
from __future__ import annotations

from collections import deque

import settings
from oracle import Game

NO_ORDERS = {"NEWS_SUSPENDED": "NEWS_SUSPENDED", "STALE_HALTED": "STALE_FEED",      # state -> why orders were
             "PRE_MATCH_CLOSED": "PRE_MATCH_CUTOFF"}                               # cancelled, as a code
MAIN = ("winner", "winner3", "spread", "total")


class Watch:
    def __init__(self, cfg: dict, bands: list[dict], changed=lambda was, state, why: None):
        self.cfg, self.rows, self.changed = cfg["safety"], bands, changed
        self.state, self.why = "", ""                # not looked at yet
        self.closed, self.suspended = False, ""
        self.calm = 0
        self.known: dict[tuple, float] = {}          # (market, sharp book) -> last seen open
        self.past: dict[tuple, deque] = {}           # market -> (ts, {line or outcome: price})
        self.band = bands[-1]

    def close(self, why: str) -> str:
        self.closed = True
        return self._go("PRE_MATCH_CLOSED", why)

    def _go(self, state: str, why: str = "") -> str:
        if state != self.state:
            self.changed(self.state, state, why)     # kept for the records: order_manager.record_states
        self.state, self.why = state, why
        return state

    def _missing(self, game: Game, now: float) -> str:
        """What the sharp books have taken down since they last had it up."""
        here = {(k, b) for k, m in game.markets.items() for b in m.live}
        old = now - self.cfg["forget_after_min"] * 60
        self.known = {k: t for k, t in self.known.items() if t > old}
        gone = [k for k in self.known if k not in here]
        total = len(self.known)
        self.known.update(dict.fromkeys(here, now))
        if not game.open:
            return "the odds feed shows no odds for this game"
        for key in {k for k, _ in gone if k[2] in MAIN and k[1] == "all"}:
            if not any(m == key for m, _ in here):
                return f"every sharp book took down the {key[2].replace('3', '')} market"
        if total and len(gone) / total >= self.cfg["pulled_share"]:
            return f"sharp books took down {len(gone)} of {total} markets"
        return ""

    def update(self, game: Game | None, start: float, now: float, feed_down: str = "") -> str:
        """game: this read's prices (None: the feed left the game out, or didn't answer)."""
        left = start - now
        self.band = settings.band(self.rows, left / 60)
        if self.closed:
            return self.state
        if left <= self.cfg["cutoff_s"]:
            return self.close("too close to the start")
        if game is not None and game.started:
            return self.close("the feed says it has started")
        if feed_down:
            return self._go("STALE_HALTED", feed_down)       # says nothing about news either way
        trouble = self._missing(game, now) if game else "the odds feed dropped this game"
        if trouble:
            self.suspended, self.calm = trouble, 0
        elif self.suspended:
            self.calm += 1
            if self.calm >= self.cfg["calm_polls"]:
                self.suspended = ""
        if self.suspended:
            return self._go("NEWS_SUSPENDED", self.suspended)
        return self._go(self.band["state"], "lineups and late scratches" if self.band["state"] != "ACTIVE" else "")

    def steam(self, game: Game, now: float) -> dict[tuple, str]:
        """market -> why, for each whose sharp price moved too far within the window."""
        out = {}
        for key, m in game.markets.items():
            prices = {x: r.lead for x, r in (m.outcomes or m.ladder).items()}
            seen = self.past.setdefault(key, deque())
            while seen and now - seen[0][0] > self.cfg["steam_window_s"]:
                seen.popleft()
            far = max((abs(p - was[x]) for _, was in seen for x, p in prices.items() if x in was), default=0)
            if far >= self.cfg["steam_cents"] / 100 - 1e-9:
                out[key] = f"sharp price moved {far * 100:.1f}c"
                seen.clear()                         # measure the next move from the new price
            seen.append((now, prices))
        return out
