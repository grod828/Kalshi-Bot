"""The any-sport planner: every market listed in config.yaml, priced from the odds feed.

run_demo.py asks plan() for the orders we want and does the rest as always: first in line
within our price range, limits, news guard, paper fills. One pass here:
  1. read Kalshi's listings (every feed.listing_refresh_s) and the odds feed (every pass)
  2. match each Kalshi game to one game in the feed: both teams must fit, or it isn't traded
  3. work out each game's state (states.py) and pull the games that may not have orders
  4. price each line: quoted directly, or from the fitted curve (dists.py)
  5. make sure the prices hold together, so nobody can profit by filling several of them

Kalshi's own start times can be wrong: on Dec 30, 2026 every Premier League goal total was
listed an hour late. The earliest time any source gives for the game counts.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import math
import re
import time
import urllib.error
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from difflib import SequenceMatcher

import book
import capital
import config
import settings
import sgo_adapter
from audit import game_id
from fees import WORST_CASE, FeeSchedule, schedule_from_api
from kalshi_markets import TRADEABLE_STATUSES, LiveKalshiMarkets, kickoff_ts, parse_event_date
from mapping import kalshi_game_date, norm, norm_team
from oracle import SIDES, Game, read_game
from order_manager import ticker_game
from quoting import Config, Desired
from states import NO_ORDERS, Watch

MATCHUP = re.compile(r"^(.*?)\s+(?:vs\.?|at|@)\s+(.*?)(?::.*)?$", re.I)
SHORTS = re.compile(r"^(\S+)\s+(?:vs\.?|at|@)\s+(\S+)")
TEAM_FIT, PLAYER_FIT = 0.85, 0.92
QUIET_S = 600                    # a series with nothing starting soon is read this often
LISTING_S = 6                    # seconds per pass for re-reading listings
LISTING_TOO_OLD_S = 900


@dataclass
class Contract:
    """One Kalshi line. The field names after `ticker` are the ones recorder.py saves."""
    ticker: str
    market_type: str                                 # its series
    entity: str                                      # team, player, "Tie" or the matchup
    line: float | None
    game_date: str
    event_id: str
    start_ts: float | None
    league: str = ""
    code: str = ""                                   # '26DEC31BALCIN': the same in every series
    who: str = ""                                    # for team lines: the team's short name
    teams: tuple = ()                                # ((name, short), (name, short))
    fees: FeeSchedule = WORST_CASE
    top: book.Book | None = None
    day_volume: float = 0.0                          # contracts traded in the past 24 hours


# why a line has no order -> the same as a code, for the records (markout.py)
CODES = {"no fresh sportsbook price": "STALE_FEED", "books disagree": "BOOKS_DISAGREE",
         "sharp price just moved": "STEAM_MOVE", "quiet time before lineups": "LINEUP_QUIET",
         "too close to certain": "TOO_EXTREME", "no room for our edge": "NO_EDGE", "not open yet": "NOT_OPEN",
         "game not in the odds feed": "NOT_IN_FEED", "player not in the odds feed": "NOT_IN_FEED",
         "no sportsbook quotes this line": "NOT_PRICED", "too far from any quoted line": "NOT_PRICED",
         "start time unknown": "NOT_IN_FEED", **NO_ORDERS}


# ------------------------------------------------------------------- Kalshi side
def read_event(league: str, series: str, market: dict, ev: dict, info: dict) -> list[Contract]:
    names, shorts = MATCHUP.match(ev.get("title", "")), SHORTS.match(ev.get("sub_title", ""))
    date, code = parse_event_date(ev.get("event_ticker", "")), ev.get("event_ticker", "").split("-", 1)[-1]
    if not names or not shorts or not date:
        return []
    teams = tuple(zip(names.groups(), shorts.groups()))
    out, kind = [], market["kind"]
    for m in ev.get("markets") or []:
        if m.get("status") not in TRADEABLE_STATUSES:
            continue
        line, last = m.get("floor_strike"), m["ticker"].split("-")[-1]
        if kind in ("winner", "both_score"):
            line = None
        elif line is None or m.get("strike_type") not in ("greater", "greater_or_equal"):
            continue
        else:
            line = float(line) - (.5 if m["strike_type"] == "greater_or_equal" else 0)
        who, entity = "", ev["title"].split(":")[0]
        if kind == "player":
            entity = m.get("title", "").split(":")[0].strip()
        elif kind in ("winner", "spread", "team_total"):
            who = last if kind == "winner" else re.sub(r"\d+$", "", last)
            entity = next((n for n, s in teams if s == who), "Tie" if who == "TIE" else "")
        if not entity:
            continue
        out.append(Contract(m["ticker"], series, entity, line, date, ev["event_ticker"], kickoff_ts(m), league, code,
                            who, teams, schedule_from_api(info, ev) if info else WORST_CASE, book.from_market(m),
                            float(m.get("volume_24h_fp") or 0)))
    return out


# ---------------------------------------------------------------------- matching
def team_fit(name: str, short: str, theirs: dict) -> float:
    """0 to 1. Kalshi says 'New York I' (NYI); the feed 'New York Islanders', 'Islanders', 'NYI'."""
    ours, longs = norm_team(name), [norm_team(theirs[k]) for k in ("long", "medium") if theirs.get(k)]
    if ours in longs:
        return 1.0
    alike = max((SequenceMatcher(None, ours, x).ratio() for x in longs), default=0)
    starts = any(x.startswith(ours) for x in longs)
    if short and short == theirs.get("short"):
        return .98 if starts else .9 if alike >= .6 else 0   # BU is Boston University, and Baylor
    return .95 if starts else alike


def pair(teams: tuple, date: str, games: list[Game]) -> tuple[Game, dict[str, str]] | None:
    """(the feed's game, our team short name -> home/away). None unless exactly one fits."""
    fits = []
    for g in games:
        if g.date != date:
            continue
        for order in (SIDES, SIDES[::-1]):
            score = min(team_fit(n, s, g.names[side]) for (n, s), side in zip(teams, order))
            if score >= TEAM_FIT:
                fits.append((score, g, {s: side for (_, s), side in zip(teams, order)}))
    fits.sort(key=lambda f: -f[0])
    if not fits or len(fits) > 1 and fits[0][0] - fits[1][0] < .02:
        return None
    return fits[0][1:]


def find_player(name: str, game: Game) -> str:
    who = norm(name)
    if who in game.players:
        return game.players[who]
    near = sorted(((SequenceMatcher(None, who, n).ratio(), n) for n in game.players), reverse=True)[:2]
    if near and near[0][0] >= PLAYER_FIT and (len(near) < 2 or near[0][0] - near[1][0] > .04):
        return game.players[near[0][1]]
    return ""


# --------------------------------------------------------------------- odds feed
class Feed(sgo_adapter.SportsGameOddsAdapter):
    """Asks for games by start time alone, so ones that went live early still show up."""

    def __init__(self, cfg: dict, leagues: dict):
        super().__init__(market_types=[], verbose=False)
        self.cfg, self.leagues = cfg, leagues
        self.took = 0.0                              # the slowest league's answer, last read
        self.learned = False                         # which books this plan has
        self.wanted: dict[str, set[tuple]] = {}
        for league in leagues.values():
            want = self.wanted.setdefault(league["feed"], set())
            want.update(k for m in league["series"].values() for k in feed_keys(m))

    def params(self, league: str, odd_ids: list[str]) -> dict:
        now = dt.datetime.now(dt.timezone.utc)
        at = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
        known = [sgo_adapter.SGO_BOOK.get(b, b) for b in self.cfg["feed"]["books"]]
        return {"leagueID": league, "oddID": ",".join(odd_ids), "includeOpposingOdds": "true",
                "includeAltLines": "true", "limit": self.limit,
                "bookmakerID": ",".join(sorted(set(known) - sgo_adapter._PLAN["books"])),
                "startsAfter": at(now - dt.timedelta(minutes=10)),
                "startsBefore": at(now + dt.timedelta(hours=self.cfg["safety"]["open_hours"]))}

    def _one(self, league: str) -> tuple[list[Game], float]:
        began, want = time.monotonic(), self.wanted[league]
        events = self.events(league, odd_ids(want))
        took, now = time.monotonic() - began, time.time()
        return [g for e in events if (g := read_game(e, want, self.cfg, now))], took

    def read(self, leagues: list[str]) -> dict[str, list[Game]]:
        """All at once, except the first time: each league would find out about every book
        that isn't in our plan separately, and that alone passes the free plan's speed limit."""
        with ThreadPoolExecutor(max_workers=6 if self.learned else 1) as pool:
            got = dict(zip(leagues, pool.map(self._one, leagues)))
        self.learned = True
        self.took = max((t for _, t in got.values()), default=0.0)
        return {league: games for league, (games, _) in got.items()}


def feed_keys(m: dict) -> list[tuple]:
    """The feed's (stat, who, kind) for one series."""
    stat = m.get("stat", "points")
    return {"winner": [(stat, "all", "winner3" if m.get("three_way") else "winner")],
            "spread": [(stat, "all", "spread")], "total": [(stat, "all", "total")],
            "team_total": [(stat, s, "total") for s in SIDES], "player": [(stat, "player", "total")],
            "both_score": [("bothTeamsScored", "all", "total")]}[m["kind"]]


def odd_ids(want: set[tuple]) -> list[str]:
    out = set()
    for stat, who, kind in want:
        if kind == "winner":
            out |= {f"{stat}-home-game-ml-home"}
        elif kind == "winner3":
            out |= {f"{stat}-home-reg-ml3way-home", f"{stat}-away-reg-ml3way-away", f"{stat}-all-reg-ml3way-draw"}
        elif kind == "spread":
            out |= {f"{stat}-home-game-sp-home"}
        elif stat == "bothTeamsScored":
            out |= {f"{stat}-all-game-yn-yes"}
        else:
            ent = "PLAYER_ID" if who == "player" else who
            out |= {f"{stat}-{ent}-game-ou-over"} | ({f"{stat}-{ent}-game-yn-yes"} if who == "player" else set())
    return sorted(out)


# ----------------------------------------------------------------------- planner
def fair_yes(c: Contract, m: dict, game: Game, sides: dict, shapes: dict, cfg: dict):
    """(chance of YES, modelled?, market key, odds time, sharp books behind it), or a reason in words."""
    kind = m["kind"]
    key = feed_keys(m)[0]
    if kind == "team_total":
        key = (key[0], sides.get(c.who, ""), "total")
    elif kind == "player":
        pid = find_player(c.entity, game)
        if not pid:
            return "player not in the odds feed"
        key = (key[0], pid, "total")
    market = game.markets.get(key)
    if market is None or not (market.outcomes or market.ladder):
        return "no fresh sportsbook price"
    if market.flag:
        return "books disagree"
    if kind == "winner":
        rung = market.outcomes.get("draw" if c.who == "TIE" else sides.get(c.who, ""))
        return (rung.p, False, key, rung.ts, rung.sharps) if rung else "no fresh sportsbook price"
    line, flip = 0.5 if kind == "both_score" else c.line, False
    if kind == "spread" and sides.get(c.who) == "away":
        line, flip = -line, True                     # away wins by over 6.5 = home's margin under -6.5
    if line in market.disputed:
        return "books disagree"
    rung = market.ladder.get(line)
    if rung:
        p, modelled, ts, sharps = rung.p, False, rung.ts, rung.sharps
    else:
        shape = shapes.get(m.get("shape", ""), {"model": False})
        if not shape.get("model", True):
            return "no sportsbook quotes this line"
        curve = market.curve(shape)
        if curve is None or curve.gap(line) > cfg["pricing"]["model_max_sd" if curve.wide else "model_max_sd_alone"]:
            return "too far from any quoted line"
        p, modelled, ts = curve.p_over(line), True, min(r.ts for r in market.ladder.values())
        sharps = max(r.sharps for r in market.ladder.values())
        # whatever the curve says, stay between the quoted lines on either side
        below = [r.p for x, r in market.ladder.items() if x < line]
        above = [r.p for x, r in market.ladder.items() if x > line]
        p = min(max(p, max(above, default=0)), min(below, default=1))
    return (1 - p if flip else p), modelled, key, ts, sharps


class Universal:
    def __init__(self, cfg: dict, leagues: list[str] | None = None, feed=None, kalshi=None, clock=time.time):
        unknown = set(leagues or []) - set(cfg["leagues"])
        if unknown:
            raise SystemExit(f"config.yaml has no league called {', '.join(sorted(unknown))}. "
                             f"It has: {', '.join(cfg['leagues'])}")
        self.cfg, self.clock = cfg, clock
        self.leagues = {k: v for k, v in cfg["leagues"].items() if not leagues or k in leagues}
        self.market = {t: (lg, m) for lg, v in self.leagues.items() for t, m in v["series"].items()}
        self.feed = feed or Feed(cfg, self.leagues)
        self.kalshi = kalshi or LiveKalshiMarkets(env="prod", series={"any": list(self.market)}, verbose=False)
        self.contracts: dict[str, list[Contract]] = {}       # series -> its lines
        self.read_at: dict[str, float] = {}                  # series -> when we last read it
        self.due: dict[str, float] = {}                      # series -> when to look again
        self.watches: dict[str, Watch] = {}                  # game id -> Watch
        self.halted: dict[str, str] = {}                     # game id -> why it has no orders
        self.pairs: dict[str, tuple] = {}                    # game id -> (feed's start, team -> side)
        self.last: tuple[list, dict] = ([], {})
        self.listed: set[str] = set()                        # games on Kalshi right now
        self.failures = 0
        self.counts: Counter = Counter()
        self.why: dict[str, str] = {}                        # ticker -> code: why it isn't priced
        self.codes: dict[str, str] = {}                      # game id -> code for `halted`
        self.changes: list[tuple] = []                       # game states, for the records
        self.known: dict[str, Contract] = {}                 # every line we've ever read
        self.tags: dict[str, tuple] = {}                     # ticker -> (sport, kind, sharp books)
        self.scores: dict[str, float] = {}                   # ticker -> see capital.route
        self.shares: dict[str, float] = {}                   # game id -> part of the per-game limit
        self.turnover = capital.Turnover(cfg["capital"]["volume_window_min"] * 60)
        self._teach_config()

    def _teach_config(self) -> None:
        """The order manager, guard and limits look series up in config: add ours."""
        for t, (lg, m) in self.market.items():
            if not any(t in s for s in config.ALL_SERIES.values()):
                config.ALL_SERIES[f"any:{t}"] = [t]
                config.SPORT_OF[f"any:{t}"] = self.leagues[lg]["sport"]
            if m["kind"] == "player":
                config.PLAYER_SERIES.add(t)
        size = self.cfg["size"]
        config.EVENT_CORRELATION = size["event_correlation"]
        config.INVENTORY_AVERSION = size["inventory_aversion"]
        config.LEAD_SLACK_CENTS = size["min_requote_ticks"]
        config.QUOTE_OPEN_HOURS_BEFORE_START = self.cfg["safety"]["open_hours"]
        config.MAX_QUOTE_AGE_S = self.cfg["feed"]["max_quote_age_s"]
        trade, tell = self.cfg["execution"], self.cfg["telemetry"]
        config.PENNY, config.MIN_NET_EDGE = trade["penny"], trade["min_net_edge_cents"] / 100
        config.TOXIC_TICKS, config.HOLD_TICKS = trade["toxic_ticks"], trade["max_passive_edge_ticks"]
        config.MIN_LIFE_S = trade["min_order_life_s"]
        config.MARKOUT_MINUTES, config.WEBHOOKS_ON = tuple(tell["markout_minutes"]), tell["webhooks"]
        config.WEBHOOK_HOURLY, config.WEBHOOK_QUIET_MIN = tell["max_messages_per_hour"], tell["quiet_min"]
        config.DAILY_SUMMARY, config.EVENT_LOSS_ALERT = tell["daily_summary"], tell["event_loss_alert_dollars"]

    # -------------------------------------------------------------- reading
    def _listings(self) -> None:
        """Re-read the listings that are due, longest wait first. Once orders may be resting,
        only for LISTING_S per pass, so the rest take their turn next time. If Kalshi says we
        ask too fast, what we read earlier still counts: every order is placed against its
        live order book anyway."""
        now, began = self.clock(), time.monotonic()
        soon, first = now + (self.cfg["safety"]["open_hours"] + 1) * 3600, not self.read_at
        due = sorted((t for t in self.market if now >= self.due.get(t, 0)), key=lambda t: self.read_at.get(t, 0))
        for t in due:
            if not first and time.monotonic() - began > LISTING_S:
                break
            try:
                events = list(self.kalshi.events(t))
                info = self.kalshi.series_info(t) if events else {}
            except urllib.error.HTTPError as e:
                if e.code != 429:
                    raise
                print(f"        Kalshi is limiting us: {len(due) - due.index(t)} listings wait for the next pass")
                break
            lg, m = self.market[t]
            got = [c for ev in events for c in read_event(lg, t, m, ev, info)]
            self.contracts[t] = [c for c in got if c.start_ts is None or c.start_ts < soon]
            for c in got:
                self.known[c.ticker] = c
                self.turnover.note(c.ticker, now, c.top.volume)
            self.read_at[t] = now
            self.due[t] = now + (self.cfg["feed"]["listing_refresh_s"] - 1 if self.contracts[t] else QUIET_S)
            time.sleep(self.kalshi.pause_s)
        for t, at in self.read_at.items():
            if now - at > LISTING_TOO_OLD_S:
                self.contracts[t] = []

    def _odds(self, leagues: list[str]) -> tuple[dict, str]:
        """(league -> games, what's wrong with the feed if anything)."""
        try:
            games = self.feed.read(leagues)
            if self.feed.took <= self.cfg["feed"]["max_latency_s"]:
                self.failures = 0
                return games, ""
            why = f"the odds feed took {self.feed.took:.0f}s to answer"
        except (urllib.error.URLError, OSError, ValueError) as e:
            why = f"the odds feed failed ({e})"
        self.failures += 1
        if self.failures >= self.cfg["safety"]["failures_to_quit"]:
            raise RuntimeError(f"{why}, {self.failures} times in a row")
        return {}, why

    def _again(self) -> tuple[list[Desired], dict]:
        """The last plan, minus anything too old or too close to the start."""
        now, oldest = self.clock(), self.clock() - self.cfg["feed"]["max_quote_age_s"]
        return ([d for d in self.last[0] if d.odds_ts >= oldest and now < min(d.pull_ts, d.until or d.pull_ts)],
                self.last[1])

    # -------------------------------------------------------------- one pass
    def plan(self, con=None, keep=None) -> tuple[list[Desired], dict]:
        self._listings()
        near = self.clock() + self.cfg["safety"]["open_hours"] * 3600
        ask = {self.leagues[c.league]["feed"] for v in self.contracts.values() for c in v
               if c.start_ts is None or c.start_ts < near}        # no games, no need to spend odds on it
        feed, down = self._odds(sorted(ask))
        if down and self.failures < self.cfg["safety"]["failures_to_halt"]:
            print(f"        {down}; keeping the last prices for now")
            return self._again()
        now = self.clock()
        games: dict[str, list[Contract]] = {}
        for lines in self.contracts.values():
            for c in lines:
                games.setdefault(game_id(self.leagues[c.league]["sport"], c.code), []).append(c)
        self.counts, self.halted, self.codes, out, odds = Counter(), {}, {}, [], {}
        self.why, self.scores = {}, {}
        for gid, lines in games.items():
            league = self.leagues[lines[0].league]
            found = pair(lines[0].teams, lines[0].game_date, feed.get(league["feed"], []))
            if found:
                self.pairs[gid] = (found[0].start, found[1])
            starts = [c.start_ts for c in lines if c.start_ts] + ([self.pairs[gid][0]] if gid in self.pairs else [])
            if not starts:
                self._skip("start time unknown", *lines)
                continue
            start = min(starts)
            if start - now > self.cfg["safety"]["open_hours"] * 3600:
                self._skip("not open yet", *lines)
                continue
            if gid not in self.pairs:
                self._skip("game not in the odds feed", *lines)
                continue
            if gid not in self.watches:
                self.watches[gid] = Watch(self.cfg, self.cfg["bands"][league.get("bands", "default")],
                                          lambda *change, g=gid: self.changes.append((self.clock(), g, *change)))
            watch = self.watches[gid]
            game = found[0] if found else None
            state, steamed = watch.update(game, start, now, down), watch.steam(game, now) if game else {}
            if state in NO_ORDERS:
                self.halted[gid], self.codes[gid] = watch.why, NO_ORDERS[state]
            if game:
                self._price(gid, lines, game, found[1], watch, state, steamed, start, out, odds)
        out = self._route(out)
        self.listed = set(games)
        self.last = out, odds
        if keep:
            every = {c.ticker: c for v in self.contracts.values() for c in v}
            keep.tops(every, {t: c.top for t, c in every.items()})
            for gs in feed.values():                 # one write per read: every game together
                for g in gs:
                    for vid in g.quotes:
                        _, _, stat, ent, kind, point = vid.split(":")
                        g.keys[vid] = Contract(
                            vid, f"{stat}:{kind}", ent if ent != "all" else point if kind.startswith("winner") else "game",
                            None if kind.startswith("winner") else float(point), g.date, g.id, g.start)
            if not down:                             # no answer is not "every book took its prices down"
                keep.odds({v: k for gs in feed.values() for g in gs for v, k in g.keys.items()},
                          {v: q for gs in feed.values() for g in gs for v, q in g.quotes.items()})
        return out, odds

    def _skip(self, reason: str, *lines: Contract) -> None:
        self.counts[reason] += len(lines)
        self.why.update({c.ticker: CODES[reason] for c in lines})

    def _route(self, out: list[Desired]) -> list[Desired]:
        """Full size where contracts change hands and the price is sure, less where they don't."""
        lines, self.shares = capital.route(self.scores, {d.ticker: d.game for d in out},
                                           self.cfg["capital"]["min_share"])
        sized = [(d, max(1, int(d.contracts * lines[d.ticker]))) for d in out]
        return [dataclasses.replace(d, contracts=n, size=n) for d, n in sized]

    def _price(self, gid, lines, game, sides, watch, state, steamed, start, out, odds) -> None:
        pricing, size, shapes = self.cfg["pricing"], self.cfg["size"], self.cfg["shapes"]
        pull = start - self.cfg["safety"]["cutoff_s"]
        left = (start - self.clock()) / 60           # orders end by themselves when a quiet band begins
        until = next((start - before["above"] * 60 for before, r in zip(watch.rows, watch.rows[1:])
                      if not r["size"] and before["above"] < left), 0.0)
        for c in lines:
            _, m = self.market[c.ticker.split("-")[0]]
            got = fair_yes(c, m, game, sides, shapes, self.cfg)
            if isinstance(got, str):
                self._skip(got, c)
                continue
            p, modelled, key, ts, sharps = got
            odds[c.ticker] = (gid, p, ts)
            self.tags[c.ticker] = self.leagues[c.league]["sport"], m["kind"], sharps
            side = m.get("side", "no")
            fair = p if side == "yes" else 1 - p
            if state in NO_ORDERS:
                self._skip(state, c)
                continue
            if key in steamed:
                self._skip("sharp price just moved", c)
                continue
            if not watch.band["size"]:
                self._skip("quiet time before lineups", c)
                continue
            if not pricing["min_price_cents"] <= fair * 100 <= pricing["max_price_cents"]:
                self._skip("too close to certain", c)
                continue
            edge = (pricing["target_edge_cents"] + pricing["adverse_selection_cents"]) * watch.band["edge"] / 100
            edge += pricing["model_extra_cents"] / 100 if modelled else 0
            fee = c.fees.per_contract
            top = math.floor((fair - edge) * 100 + 1e-9)
            while top > 0 and fair - top / 100 - fee(top / 100) < edge - 1e-9:
                top -= 1
            low = max(1, top - int(pricing["room_cents"]))
            if top < 1:
                self._skip("no room for our edge", c)
                continue
            loss = low / 100 + fee(low / 100)
            n = int(size["max_line_dollars"] * watch.band["size"] / loss)
            if n < 1:
                self._skip("no room for our edge", c)
                continue
            rival = c.top.side(side).bid if c.top else None
            at = low if rival is None else max(low, int(rival) + 1)      # where we'd have to stand
            keep = fair - at / 100 - fee(at / 100) if at <= top else 0.0
            self.scores[c.ticker] = (self.turnover.rate(c.ticker, c.day_volume) * max(0.0, keep) * 100
                                     * capital.sureness(sharps, modelled))
            out.append(Desired(c.ticker, side, low, n, loss, gid, pull, max_price_cents=top, fees=c.fees,
                               fair=fair, size=n, weight=pricing["kalshi_weight"], min_edge=edge, until=until,
                               volume=c.top.volume if c.top else 0.0, odds_ts=ts))

    # ------------------------------------------------------------ positions
    def _leg(self, ticker: str, side: str, n: float, cost: float) -> capital.Leg:
        """What this position wins on. A line we can't place counts by itself, at full cost."""
        c, m = self.known.get(ticker), self.market.get(ticker.split("-")[0], (None, {}))[1]
        alone, kind = capital.Leg(("line", ticker), "over", 0.5, side, n, cost), m.get("kind")
        if c is None:
            return alone
        if kind in ("winner", "spread"):             # both are about the home team's winning margin
            who = "draw" if c.who == "TIE" else self.pairs.get(ticker_game(ticker), (0, {}))[1].get(c.who)
            if not who:
                return alone
            if kind == "winner":
                tie = .5 if self.leagues[c.league]["sport"] == "nfl" else None       # Kalshi splits an NFL tie
                return capital.Leg(("margin",), {"home": "over", "away": "under", "draw": "is"}[who], 0.0,
                                   side, n, cost, tie)
            return capital.Leg(("margin",), "over" if who == "home" else "under",
                               c.line if who == "home" else -c.line, side, n, cost)
        if c.line is None:
            return alone
        return capital.Leg((kind, m.get("stat", "points"), c.who, c.entity if kind == "player" else ""), "over",
                           c.line, side, n, cost)

    def book_risk(self, held: dict[tuple, list]) -> tuple[dict[str, float], float]:
        """held: (ticker, side) -> [contracts, dollars paid]. Returns (game id -> the most we can still
        lose there, cash Kalshi keeps until the results). See capital.py for why they differ."""
        games: dict[str, list] = {}
        cash: dict[str, list] = {}
        for (t, side), (n, cost) in held.items():
            leg = self._leg(t, side, n, cost)
            games.setdefault(ticker_game(t) or t, []).append(leg)
            kind = self.market.get(t.split("-")[0], (None, {}))[1].get("kind")
            back = self.cfg["capital"]["collateral_return"] and kind == "winner"
            cash.setdefault("-".join(t.split("-")[:2]) if back else t, []).append(leg)
        return ({g: capital.worst_case(legs) for g, legs in games.items()},
                sum(capital.worst_case(legs) for legs in cash.values()))

    # ----------------------------------------------------- for run_demo.py
    def hold_together(self, want: list[Desired]) -> list[Desired]:
        """The sportsbook side always holds together (oracle.py). Mixing in Kalshi's own middle
        price line by line can undo that, so this looks at the final set and drops an order when
          - we'd pay as much for NO on every outcome of a game as they can pay back together
          - a neighbour says it isn't worth it: NO on over 3.5 can't be worth more than NO on
            over 4.5, so we don't pay more for it than the 4.5 price allows"""
        drop: set[str] = set()
        winners: dict[str, list[Desired]] = {}
        ladders: dict[str, list[Desired]] = {}
        for d in want:
            parts, kind = d.ticker.split("-"), self.market[d.ticker.split("-")[0]][1]["kind"]
            event = "-".join(parts[:2])
            if kind == "winner":
                winners.setdefault(event, []).append(d)
            elif kind != "both_score":
                who = {"player": parts[2], "total": ""}.get(kind, re.sub(r"\d+$", "", parts[-1]))
                ladders.setdefault(f"{event}|{who}|{d.side}", []).append(d)
        for event, ds in winners.items():
            outcomes = sum(c.event_id == event for c in self.contracts.get(event.split("-")[0], []))
            for side, pays in (("no", outcomes - 1), ("yes", 1)):
                same = [d for d in ds if d.side == side]
                if len(same) == outcomes and sum(d.loss for d in same) >= pays - 1e-9:
                    drop.add(min(same, key=lambda d: d.fair - d.loss).ticker)
        lines = {c.ticker: c.line for v in self.contracts.values() for c in v}
        for ds in ladders.values():
            ds.sort(key=lambda d: lines.get(d.ticker) or 0, reverse=ds[0].side == "no")
            cap = 1.0                                # walking down from the line worth the most
            for d in ds:
                if d.loss + d.min_edge - config.BLEND_HOLD_SLACK > cap + 1e-9:
                    drop.add(d.ticker)
                cap = min(cap, d.fair)
        return [d for d in want if d.ticker not in drop]

    def summary(self) -> str:
        states = Counter(w.state for g, w in self.watches.items() if g in self.listed)
        why = ", ".join(f"{n} {k}" for k, n in self.counts.most_common(4))
        halts = "; ".join(f"{g.split('|')[-1]}: {w}" for g, w in list(self.halted.items())[:4])
        return (", ".join(f"{n} {s}" for s, n in states.most_common()) or "no games in the window") + \
            (f" | not priced: {why}" if why else "") + (f" | {halts}" if halts else "")
