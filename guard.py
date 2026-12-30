"""News protection: spot trouble within seconds, pull that game's orders, and stay
out until the odds have caught up.

Checked every config.BOOK_SECONDS, one game at a time. Any of these pauses the game:
  book jump     Kalshi's price moved NEWS_GAME_JUMP_CENTS or more within NEWS_WINDOW_S, or
                NEWS_JUMP_CENTS on NEWS_GAME_PLAYERS different players
  odds move     the sportsbooks' fair price moved that much between passes
  odds pulled   the sportsbooks took down half or more of the game's lines
  fast fills    FILL_LINES lines (FILL_LINES_SHARE of ours if more), or FILL_BURST_FRAC of the game's cap, filled within
                FILL_WINDOW_S
  Kalshi pulled our orders before they expired: its own fill limit tripped (order
                groups, order_manager.py) or the market was paused
On player markets (NFL, goalscorers), a smaller jump, or bids vanishing, pauses only that player's lines. On
other markets it pauses the game.
A paused game or player comes back after NEWS_PAUSE_S, line by line, and only on odds confirmed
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


def player_of(ticker: str) -> str | None:
    """KXNFLREC-26DEC28NYGDET-DETSLAPORTA87-4 -> 'DETSLAPORTA87'; None off player markets."""
    parts = ticker.split("-")
    return parts[2] if parts[0] in config.PLAYER_SERIES and len(parts) > 2 else None


class Guard:
    def __init__(self, budget: float, clock=time.time, log=lambda game, what, detail, code="": None):
        self.budget, self.clock, self.log = budget, clock, log
        self.paused: dict = {}                       # game or (game, player) -> latest alarm
        self.code: dict = {}                         # the same -> what set it off, for the records
        self.jumped: deque = deque()                 # (ts, game, player) of recent price jumps
        self.posted: dict[str, int] = {}             # game -> lines we had up
        self.mids: dict[str, deque] = defaultdict(deque)     # ticker -> (ts, price)
        self.fills: deque = deque()                  # (ts, game, ticker, dollars)
        self.held: dict[str, float] | None = None    # ticker -> contracts at the last check
        self.odds: dict[str, tuple] = {}             # ticker -> (game, fair, odds time)

    def pause(self, game: str, why: str, player: str | None = None, code: str = "KALSHI_JUMP") -> None:
        key = (game, player) if player else game
        if key not in self.paused:
            self.log(game, "PAUSED", f"{player} only: {why}" if player else why, code)
            self.code[key] = code
        self.paused[key] = self.clock()

    def reason(self, d: Desired) -> str:
        """Why this line may not rest now, as a code."""
        return next((self.code[k] for k in (d.game, (d.game, player_of(d.ticker))) if k in self.paused), "STALE_FEED")

    def games(self) -> set[str]:
        return {k for k in self.paused if isinstance(k, str)}

    def alarms(self) -> set[str]:
        """Games to clear of every order now. Later in a pause lines come back one by one, as each
        gets fresh odds; clearing the game then would cancel those again at every check."""
        return {g for g in self.games() if self.clock() - self.paused[g] < config.NEWS_PAUSE_S}

    def summary(self) -> str:
        g, p = len(self.games()), len(self.paused) - len(self.games())
        return ", ".join(f"{n} {w}{'s' if n > 1 else ''}" for n, w in ((g, "game"), (p, "player")) if n)

    def jump(self, d_game: str, ticker: str, cents: float, why: str, code: str = "KALSHI_JUMP") -> None:
        """A price moved: stop the player, or the game if it's big or widespread."""
        now, player = self.clock(), player_of(ticker)
        while self.jumped and now - self.jumped[0][0] > config.NEWS_WINDOW_S:
            self.jumped.popleft()
        if player:
            self.jumped.append((now, d_game, player))
        players = {p for _, g, p in self.jumped if g == d_game}
        whole = (not player or cents >= config.NEWS_GAME_JUMP_CENTS - 1e-9
                 or len(players) >= config.NEWS_GAME_PLAYERS)
        self.pause(d_game, why, None if whole else player, code)

    # ----------------------------------------------------------------- alarms
    def watch_books(self, base: list[Desired], depths: dict[str, Depth], snap) -> None:
        now = self.clock()
        self.posted = defaultdict(int)
        for d in base:
            self.posted[d.game] += bool(snap.own_size(d.ticker, d.side))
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
                    self.pause(d.game, f"bids disappeared on {d.ticker}", player_of(d.ticker))
                    seen.clear()
                continue
            far = max(seen, key=lambda s: abs(s[1] - mid), default=None)
            if far and abs(far[1] - mid) >= config.NEWS_JUMP_CENTS:
                self.jump(d.game, d.ticker, abs(far[1] - mid), f"Kalshi moved {far[1]:g}c to {mid:g}c on {d.ticker}")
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
                self.pause(game, f"the sportsbooks took down {len(gone)} of {len(was)} lines",
                           code="NEWS_SUSPENDED")
            else:
                for by, t in sorted(moved, reverse=True):
                    if by >= config.NEWS_ODDS_MOVE - 1e-9:
                        self.jump(game, t, by * 100, f"the fair price moved {was[t][1] * 100:.1f}c to "
                                                     f"{odds[t][1] * 100:.1f}c on {t}", "STEAM_MOVE")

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
            if len(lines) >= max(config.FILL_LINES, config.FILL_LINES_SHARE * self.posted.get(game, 0)) or dollars >= config.FILL_BURST_FRAC * self.budget:
                self.pause(game, f"{len(lines)} lines (${dollars:,.0f}) filled within {config.FILL_WINDOW_S}s",
                           code="FAST_FILLS")
                self.fills = deque(f for f in self.fills if f[1] != game)

    # ---------------------------------------------------------------- verdict
    def allowed(self, base: list[Desired]) -> tuple[list[Desired], list[str]]:
        """(the orders that may rest now, games that just came back)."""
        now, ok, back = self.clock(), [], []
        waiting = set()
        for d in base:
            keys = [k for k in (d.game, (d.game, player_of(d.ticker))) if k in self.paused]
            stuck = [k for k in keys if now - self.paused[k] < config.NEWS_PAUSE_S
                     or d.odds_ts <= self.paused[k]]
            if stuck:
                waiting.update(stuck)
            elif now - d.odds_ts <= config.MAX_QUOTE_AGE_S:
                ok.append(d)
        seen = {d.game for d in base} | {(d.game, player_of(d.ticker)) for d in base}
        for key in seen & set(self.paused) - waiting:
            del self.paused[key]
            whole = isinstance(key, str)
            self.log(key if whole else key[0], "resumed", ("" if whole else f"{key[1]}: ") + "fresh odds since the alarm")
            if whole:
                back.append(key)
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
