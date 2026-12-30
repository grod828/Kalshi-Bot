"""SportsGameOdds games -> fair chances, for any sport and any line.

read_game(event, ...) turns one game into markets, whatever the sport:
  outcomes   who wins: every outcome's chance, adding up to 1 (two-way, or three with a draw)
  ladder     spreads, totals, team totals, player stats: the chance of going over each line

Per book, the padding comes off with the power method (p^k, with k chosen so the outcomes add
up to 1). A line where a book shows only the over uses the same k as that book's two-sided
lines on that ladder, and never less than feed.one_sided_power. Then the books are averaged
by weight. A spread is a ladder too: the home team's winning margin going over a line.

What makes a market unusable for now (Market.flag):
  - one sharp book far from the others, on the main line or on over a third of them: a bad
    print, or news only one of them has. On fewer, just those lines sit out (Market.disputed)
  - lines out of order by more than a rounding error: something in there is stale
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from functools import lru_cache

import dists
from mapping import kalshi_game_date, norm
from pricing import BookQuote, american_to_prob, isotonic_decreasing
from sgo_adapter import BOOK_MAP, _american, _confirmed_at

SIDES = ("home", "away")


@lru_cache(maxsize=100_000)
def devig(implied: tuple, method: str = "power") -> tuple[tuple, float]:
    """(chances that add up to 1, the power that did it)."""
    total = sum(implied)
    if method != "power" or total <= 1 or len(implied) < 2:
        return tuple(p / total for p in implied), 1.0
    lo, hi = 1.0, 30.0
    for _ in range(50):
        k = (lo + hi) / 2
        lo, hi = (k, hi) if sum(p ** k for p in implied) > 1 else (lo, k)
    out = [p ** k for p in implied]
    return tuple(p / sum(out) for p in out), k


@dataclass
class Rung:
    p: float                     # chance of going over
    lead: float                  # the same from the sharp books alone (or their stand-ins)
    weight: float
    ts: float                    # the oldest price behind it
    sharps: int = 0              # how many of the sharp books are in it


@dataclass
class Market:
    outcomes: dict[str, Rung] = field(default_factory=dict)      # "home" | "away" | "draw"
    ladder: dict[float, Rung] = field(default_factory=dict)      # line -> Rung
    live: set[str] = field(default_factory=set)                  # leading books showing a price
    flag: str = ""                                                # why none of it is usable now
    disputed: dict[float, str] = field(default_factory=dict)     # single lines, and why

    def curve(self, shape: dict) -> dists.Curve | None:
        shape = {k: v for k, v in shape.items() if k != "model"}
        return dists.fit([(x, r.p, r.weight) for x, r in self.ladder.items()], shape)


@dataclass
class Game:
    id: str
    league: str
    date: str
    start: float
    started: bool
    open: bool                                       # the feed says odds are available at all
    names: dict[str, dict]                           # "home"/"away" -> long, medium, short
    players: dict[str, str]                          # cleaned-up name -> the feed's id
    markets: dict[tuple, Market] = field(default_factory=dict)   # (stat, who, kind) -> Market
    keys: dict = field(default_factory=dict)         # raw prices, in recorder.py's shape
    quotes: dict = field(default_factory=dict)


class Raw:
    """Every fresh price of one market: line or outcome -> book -> {side: chance with padding}."""

    def __init__(self):
        self.at: dict = {}
        self.ts: dict = {}
        self.shown: set[str] = set()

    def add(self, point, book: str, side: str, odds: int, ts: float) -> None:
        self.at.setdefault(point, {}).setdefault(book, {})[side] = american_to_prob(odds)
        self.ts[point, book] = min(ts, self.ts.get((point, book), ts))
        self.shown.add(book)


def _average(by_book: dict[str, float], books: dict) -> float:
    total = sum(books[b]["weight"] for b in by_book)
    return sum(books[b]["weight"] * p for b, p in by_book.items()) / total


def _agree(by_book: dict[str, float], lead: list[str], books: dict, gap: float) -> str:
    """Why this price isn't trustworthy, if it isn't. Drops followers that are far off."""
    leaders = {b: by_book[b] for b in lead if b in by_book}
    if len(leaders) >= 2:
        away = {b: abs(p - _average({x: q for x, q in leaders.items() if x != b}, books))
                for b, p in leaders.items()}
        worst = max(away, key=away.get)
        if away[worst] > gap:
            return f"{worst} is {away[worst] * 100:.1f}c away from the other leading books"
    middle = _average(leaders or by_book, books)
    for b in [b for b, p in by_book.items() if b not in leaders and abs(p - middle) > gap and len(by_book) > 1]:
        del by_book[b]
    return "" if by_book else "no two books agree"


def _settle(raw: Raw, kind: str, cfg: dict) -> Market:
    """All books' prices on one market -> fair chances."""
    feed, gap = cfg["feed"], cfg["safety"]["max_book_gap_cents"] / 100
    books = feed["books"]
    sharp = [b for b in raw.shown if books[b].get("sharp")]
    lead = sharp or [b for b in feed["stand_ins"] if b in raw.shown] or sorted(raw.shown)
    m = Market(live=set(lead))

    if kind == "winner":
        want = ("home", "away", "draw") if "draw" in raw.at else SIDES
        fair: dict[str, dict[str, float]] = {o: {} for o in want}
        for b in raw.shown:
            if all(b in raw.at.get(o, {}) for o in want):
                ps, _ = devig(tuple(raw.at[o][b]["yes"] for o in want), feed["devig"])
                for o, p in zip(want, ps):
                    fair[o][b] = p
        if not fair["home"]:
            return m
        for o in want:
            m.flag = m.flag or _agree(fair[o], lead, books, gap)
        keep = set.intersection(*(set(v) for v in fair.values()))
        if not keep:
            m.flag = m.flag or "no two books agree"
            return m
        ts = min(raw.ts[o, b] for o in want for b in keep)
        sharps = len(keep & set(sharp))
        for o in want:
            here = {b: fair[o][b] for b in keep}
            ahead = {b: p for b, p in here.items() if b in lead}
            m.outcomes[o] = Rung(_average(here, books), _average(ahead or here, books), 1.0, ts, sharps)
        return m

    power: dict[str, list[float]] = {}
    fair_at: dict[float, dict[str, float]] = {}
    for line, by_book in raw.at.items():
        for b, s in by_book.items():
            if len(s) == 2:
                (p, _), k = devig((s["yes"], s["no"]), feed["devig"])
                fair_at.setdefault(line, {})[b] = p
                power.setdefault(b, []).append(k)
    for line, by_book in raw.at.items():
        if line in fair_at:
            continue                                 # somebody shows both sides here: better evidence
        for b, s in by_book.items():
            if "yes" in s:
                ks = sorted(power.get(b, [1.0]))
                fair_at.setdefault(line, {})[b] = s["yes"] ** max(ks[len(ks) // 2], feed["one_sided_power"])
    lines = []
    for line in sorted(fair_at):
        here = fair_at[line]
        why = _agree(here, lead, books, gap)
        if why:
            m.disputed[line] = why
            continue
        ahead = {b: p for b, p in here.items() if b in lead}
        lines.append((line, Rung(_average(here, books), _average(ahead or here, books),
                                 sum(books[b]["weight"] for b in here), min(raw.ts[line, b] for b in here),
                                 len(set(here) & set(sharp)))))
    if m.disputed:
        main = min(fair_at, key=lambda x: abs(_average(fair_at[x], books) - .5))
        if main in m.disputed or len(m.disputed) > len(fair_at) / 3:
            line = main if main in m.disputed else next(iter(m.disputed))
            m.flag = f"{m.disputed[line]} at {line:g}"
    fixed = isotonic_decreasing([r.p for _, r in lines])
    worst = max((abs(r.p - p) for (_, r), p in zip(lines, fixed)), default=0)
    if worst > cfg["pricing"]["max_ladder_fix_cents"] / 100:
        m.flag = m.flag or f"lines out of order by {worst * 100:.1f}c"
    for (line, r), p in zip(lines, fixed):
        r.p = p
        m.ladder[line] = r
    return m


def read_game(ev: dict, wanted: set[tuple], cfg: dict, now: float) -> Game | None:
    """wanted: (stat, who, kind) with who one of all/home/away/player. None if it can't be used."""
    status = ev.get("status") or {}
    if not status.get("startsAt") or status.get("cancelled"):
        return None
    teams, books = ev.get("teams") or {}, cfg["feed"]["books"]
    start = dt.datetime.fromisoformat(status["startsAt"].replace("Z", "+00:00")).timestamp()
    people: dict[str, str] = {}
    for pid, p in (ev.get("players") or {}).items():
        name = norm(p.get("name") or "")
        people[name] = "" if name in people else pid             # two people, one name: neither
    g = Game(ev.get("eventID", ""), ev.get("leagueID", ""), kalshi_game_date(status["startsAt"]), start,
             bool(status.get("started") or status.get("live") or status.get("ended") or status.get("completed")),
             status.get("oddsAvailable", True), {s: (teams.get(s) or {}).get("names") or {} for s in SIDES}, people)
    raw: dict[tuple, Raw] = {}
    for odd in (ev.get("odds") or {}).values():
        stat, ent, side, bet = (odd.get(k) for k in ("statID", "statEntityID", "sideID", "betTypeID"))
        three = bet == "ml3way"
        if odd.get("started") or odd.get("periodID") != ("reg" if three else "game"):
            continue
        if bet in ("ml", "ml3way"):
            if side not in ("home", "away", "draw"):
                continue                             # "home or draw" and the like
            key = (stat, "all", "winner3" if three else "winner")
        elif bet == "sp" and ent in SIDES:
            key = (stat, "all", "spread")
        elif bet in ("ou", "yn"):
            key = (stat, ent, "total")
        else:
            continue
        who = ent if key[1] in ("all", *SIDES) else "player"
        if (key[0], "all" if key[2] != "total" else who, key[2]) not in wanted:
            continue
        for sgo_book, entry in (odd.get("byBookmaker") or {}).items():
            book = BOOK_MAP.get(sgo_book, sgo_book)
            if book not in books:
                continue
            for e in [entry] + list(entry.get("altLines") or []):
                odds = _american(e.get("odds"))
                if odds is None or not e.get("available", True):
                    continue
                ts = _confirmed_at(e if e.get("lastUpdatedAt") else entry, now)
                if now - ts > cfg["feed"]["max_quote_age_s"]:
                    continue
                try:
                    if key[2].startswith("winner"):
                        point, yes = side, "yes"
                    elif bet == "sp":                # home -6.5 is "home wins by over 6.5"
                        point = -float(e["spread"]) if side == "home" else float(e["spread"])
                        yes = "yes" if side == "home" else "no"
                    elif bet == "yn":
                        point, yes = 0.5, side
                    else:
                        point, yes = float(e["overUnder"]), {"over": "yes", "under": "no"}.get(side)
                except (KeyError, TypeError, ValueError):
                    continue
                if yes not in ("yes", "no") or (not isinstance(point, str) and point * 2 % 1):
                    continue                         # quarter lines split the bet in two
                raw.setdefault(key, Raw()).add(point, book, yes, odds, ts)
                vid = f"sgo:{g.id}:{stat}:{ent if key[2] == 'total' else 'all'}:{key[2]}:{point}"
                was = g.quotes.setdefault(vid, {}).get(book) or BookQuote(book, None, None, ts=ts)
                g.quotes[vid][book] = BookQuote(book, odds if yes == "yes" else was.yes_american,
                                                odds if yes == "no" else was.no_american, ts=min(ts, was.ts))
    for key, r in raw.items():
        g.markets[key] = _settle(r, "winner" if key[2].startswith("winner") else "ladder", cfg)
    return g
