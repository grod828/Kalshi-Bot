"""News protection: spot trouble within seconds, pull that game's orders, and stay
out until the odds have caught up.

Checked every config.BOOK_SECONDS, one game at a time. Any of these pauses the game:
  book jump     Kalshi's price moved NEWS_JUMP_CENTS or more within NEWS_WINDOW_S
  book emptied  a market that had real bids on both sides no longer does
  odds move     the sportsbooks' fair price moved NEWS_ODDS_MOVE or more between passes
  odds pulled   the sportsbooks took down half or more of the game's lines
  fast fills    FILL_LINES lines, or FILL_BURST_FRAC of the game's cap, filled within
                FILL_WINDOW_S
  Kalshi pulled our orders before they expired: its own fill limit tripped (order
                groups, order_manager.py) or the market was paused
A paused game comes back after NEWS_PAUSE_S, line by line, and only on odds confirmed
AFTER the alarm. A new alarm restarts the clock. Our own orders never set it off.

Separately, any line whose odds are older than MAX_QUOTE_AGE_S is pulled.
"""
from __future__ import annotations

import dataclasses
import math
import time
from collections import defaultdict, deque

import config
from book import Depth
from quoting import Desired


class Guard:
    def __init__(self, budget: float, clock=time.time, log=lambda game, what, detail: None):
        self.budget, self.clock, self.log = budget, clock, log
        self.paused: dict[str, float] = {}           # game -> when the latest alarm went off
        self.mids: dict[str, deque] = defaultdict(deque)     # ticker -> (ts, price)
        self.fills: deque = deque()                  # (ts, game, ticker, dollars)
        self.held: dict[str, float] | None = None    # ticker -> contracts at the last check
        self.odds: dict[str, tuple] = {}             # ticker -> (game, fair, odds time)

    def pause(self, game: str, why: str) -> None:
        if game not in self.paused:
            self.log(game, "PAUSED", why)
        self.paused[game] = self.clock()

    # ----------------------------------------------------------------- alarms
    def watch_books(self, base: list[Desired], depths: dict[str, Depth], snap) -> None:
        now = self.clock()
        for d in base:
            if d.ticker not in depths:
                continue
            mid = depths[d.ticker].mid(d.side, snap.own_size(d.ticker, d.side), config.NEWS_MIN_DEPTH,
                                       config.NEWS_MAX_GAP_CENTS)
            seen = self.mids[d.ticker]
            while seen and now - seen[0][0] > config.NEWS_WINDOW_S:
                seen.popleft()
            if mid is None:
                if seen:
                    self.pause(d.game, f"bids disappeared on {d.ticker}")
                    seen.clear()
                continue
            far = max(seen, key=lambda s: abs(s[1] - mid), default=None)
            if far and abs(far[1] - mid) >= config.NEWS_JUMP_CENTS:
                self.pause(d.game, f"Kalshi moved {far[1]:g}c to {mid:g}c on {d.ticker}")
                seen.clear()                         # measure the next move from here
            seen.append((now, mid))

    def watch_odds(self, odds: dict[str, tuple], base: list[Desired]) -> None:
        """odds: every line priced this pass, ticker -> (game, fair, odds time).
        base: the PREVIOUS pass's orders; games we weren't quoting can't hurt us."""
        old, self.odds = self.odds, odds
        for game in {d.game for d in base}:
            was = {t: o for t, o in old.items() if o[0] == game}
            gone = [t for t in was if t not in odds]
            moved = [(abs(odds[t][1] - o[1]), t) for t, o in was.items() if t in odds]
            if len(gone) * 2 >= len(was) > 0:
                self.pause(game, f"the sportsbooks took down {len(gone)} of {len(was)} lines")
            elif moved and max(moved)[0] >= config.NEWS_ODDS_MOVE - 1e-9:
                t = max(moved)[1]
                self.pause(game, f"the fair price moved {was[t][1] * 100:.1f}c to "
                                 f"{odds[t][1] * 100:.1f}c on {t}")

    def watch_fills(self, snap, game_of) -> None:
        now = self.clock()
        for t, n in snap.filled.items():
            new = n - (self.held or {}).get(t, 0)
            game = game_of(t)
            if self.held is not None and new > 0 and game:
                self.fills.append((now, game, t, new * snap.cost.get(t, 0) / n))
        self.held = dict(snap.filled)
        while self.fills and now - self.fills[0][0] > config.FILL_WINDOW_S:
            self.fills.popleft()
        for game in {f[1] for f in self.fills}:
            lines = {f[2] for f in self.fills if f[1] == game}
            dollars = sum(f[3] for f in self.fills if f[1] == game)
            if len(lines) >= config.FILL_LINES or dollars >= config.FILL_BURST_FRAC * self.budget:
                self.pause(game, f"{len(lines)} lines (${dollars:,.0f}) filled within {config.FILL_WINDOW_S}s")
                self.fills = deque(f for f in self.fills if f[1] != game)

    # ---------------------------------------------------------------- verdict
    def allowed(self, base: list[Desired]) -> tuple[list[Desired], list[str]]:
        """(the orders that may rest now, games that just came back)."""
        now, ok, back = self.clock(), [], []
        waiting = set()
        for d in base:
            since = self.paused.get(d.game)
            if since is not None and (now - since < config.NEWS_PAUSE_S or d.odds_ts <= since):
                waiting.add(d.game)
            elif now - d.odds_ts <= config.MAX_QUOTE_AGE_S:
                ok.append(d)
        for game in {d.game for d in base} & set(self.paused) - waiting:
            del self.paused[game]
            self.log(game, "resumed", "fresh odds since the alarm")
            back.append(game)
        return ok, back


def cap_account(want: list[Desired], held: float, cap: float) -> list[Desired]:
    """Shrink orders so everything held and resting stays under the account-wide
    limit. Fixed order, so the same lines keep their size from check to check."""
    out, room = [], cap - held
    for d in sorted(want, key=lambda d: (d.pull_ts, d.ticker)):      # soonest games first
        n = d.contracts if d.risk <= room + 1e-9 else math.floor(max(0.0, room) / d.loss + 1e-9)
        if n > 0:
            out.append(dataclasses.replace(d, contracts=n))
            room -= n * d.loss
    return out


def fill_limit(orders: list[Desired], budget: float) -> int:
    """Contracts Kalshi may fill in one game per 15 seconds before it cancels the rest
    itself: half of what's resting there or FILL_BURST_FRAC of the game's cap, whichever
    is less, but never less than the biggest single order."""
    dollars = config.FILL_BURST_FRAC * budget
    return max(max(d.contracts for d in orders),
               min(sum(d.contracts for d in orders) // 2, int(dollars / max(d.loss for d in orders))))
