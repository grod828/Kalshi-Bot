"""SportsGameOdds (SGO) adapter: GET /v2/events -> the vendor_adapter contract.

    markets: {vendor_id: MarketKey}
    quotes:  {vendor_id: {book: BookQuote}}

Docs: https://sportsgameodds.com/docs (full text: /docs/llms-full.txt).
Each event's `odds` is keyed by oddID = {statID}-{statEntityID}-{periodID}-
{betTypeID}-{sideID}; per-book prices live in odds[oddID].byBookmaker[book]
as American-odds STRINGS, with `overUnder` for O/U lines and `altLines` for
alternates (only with includeAltLines=true). SGO bills per EVENT returned,
not per market, so we ask for every market we need in one request per league.

Coverage per SGO's own market table (Nov 2026), sharps = Pinnacle/Circa/BookMaker:
  MLB HR        batting_homeRuns yn: Circa + Pinnacle; DK/FD
  NFL yardage   rushing/receiving_yards ou: Pinnacle, Circa, BookMaker; DK/FD
  NFL anytime TD  touchdowns yn: Circa + Pinnacle; DK/FD (FanDuel yes-only).
  NFL first TD  firstTouchdown yn: Circa only; DK/FD. No D/ST or "no TD"
                outcome is offered, so Kalshi's D/ST and No Touchdown markets
                stay unmatched and the devigged field slightly overstates players.
  Corners       cornerKicks-all ou: NO sharp book in any league -> corners
                can't get a fair value from SGO (they map, but never price).
  Goalscorers   points-PLAYER_ID yn (1+) and ou (2+, 3+): FanDuel and DraftKings in
                every league we trade; no Pinnacle, Circa or BookMaker (Dec 30, 2026).

Freshness: BookQuote.ts is SGO's per-book `lastUpdatedAt` (the older side of a
two-sided line). Live check, Dec 24 2026: all 130 available FanDuel prices in two
NFL games had the same age (9s), so it means "last confirmed", not "last changed".

Plans: a request naming a book or league outside the plan fails whole (HTTP 400).
The adapter drops that book, or skips that league, and remembers it for the run,
so upgrading needs no code change. The free plan (Dec 2026) has FanDuel and
DraftKings but not Pinnacle, Circa or BookMaker; Champions League and MLS but
not EPL, La Liga, Serie A, Bundesliga or Ligue 1.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
import urllib.error
import urllib.parse

import config
from kalshi_markets import _get
from mapping import MarketKey, eastern_day_end_utc, kalshi_game_date
from pricing import BookQuote

# Request names follow SportsGameOdds' OpenAPI spec (v2.0.0, shipped in their
# Python SDK: github.com/SportsGameOdds/sports-odds-api-python, scripts/mock):
# oddID + includeOpposingOdds. Some doc pages say oddIDs/includeOpposingOddIDs,
# which the spec doesn't define. Check with: python tools/sgo_spec.py --check
# SGO bookmakerID -> the book names used in config.SHARP_BOOKS / RETAIL_BOOKS
BOOK_MAP = {"bookmakereu": "bookmaker"}
SGO_BOOK = {v: k for k, v in BOOK_MAP.items()}

SOCCER = ["EPL", "LA_LIGA", "IT_SERIE_A", "BUNDESLIGA", "FR_LIGUE_1", "UEFA_CHAMPIONS_LEAGUE"]
# market type -> (SGO leagues, oddIDs to request; opposing sides come along)
MARKETS = {
    "mlb_hr": (["MLB"], ["batting_homeRuns-PLAYER_ID-game-yn-yes"]),
    "nfl_rush_yds": (["NFL"], ["rushing_yards-PLAYER_ID-game-ou-over"]),
    "nfl_rec_yds": (["NFL"], ["receiving_yards-PLAYER_ID-game-ou-over"]),
    "nfl_first_td": (["NFL"], ["firstTouchdown-PLAYER_ID-game-yn-yes"]),
    "nfl_attd": (["NFL"], ["touchdowns-PLAYER_ID-game-yn-yes"]),
    "nfl_multi_td": (["NFL"], ["touchdowns-PLAYER_ID-game-ou-over"]),
    "nfl_rec": (["NFL"], ["receiving_receptions-PLAYER_ID-game-ou-over"]),
    "corners": (SOCCER, ["cornerKicks-all-game-ou-over"]),
    "soccer_goal": (SOCCER + ["MLS"], ["points-PLAYER_ID-game-yn-yes"]),        # "points" are goals
    "soccer_multi_goal": (SOCCER + ["MLS"], ["points-PLAYER_ID-game-ou-over"]),
}
# (statID, betTypeID) -> market type; first TD only uses the yes side
STAT_TYPE = {
    ("batting_homeRuns", "yn"): "mlb_hr",
    ("rushing_yards", "ou"): "nfl_rush_yds",
    ("receiving_yards", "ou"): "nfl_rec_yds",
    ("firstTouchdown", "yn"): "nfl_first_td",
    ("touchdowns", "yn"): "nfl_attd",
    ("touchdowns", "ou"): "nfl_multi_td",
    ("receiving_receptions", "ou"): "nfl_rec",
    ("cornerKicks", "ou"): "corners",
    ("points", "yn"): "soccer_goal",             # soccer only, see parse_events
    ("points", "ou"): "soccer_multi_goal",
}
YES_SIDES, NO_SIDES = {"yes", "over"}, {"no", "under"}

# What this adapter relies on in SGO's API, checked against the OpenAPI spec by
# tools/sgo_spec.py --check. Keep in step with events() and parse_events().
REQUEST_PARAMS = ("leagueID", "oddsAvailable", "started", "oddID", "includeOpposingOdds",
                  "bookmakerID", "includeAltLines", "startsAfter", "startsBefore", "limit", "cursor")
RESPONSE_FIELDS = (            # path inside one event; {} = any key, [] = any item
    ("eventID",), ("leagueID",), ("status", "startsAt"), ("status", "started"), ("status", "cancelled"),
    ("teams", "home", "names", "long"), ("teams", "away", "names", "long"),
    ("players", "{}", "name"),
    ("odds", "{}", "statID"), ("odds", "{}", "statEntityID"), ("odds", "{}", "periodID"),
    ("odds", "{}", "betTypeID"), ("odds", "{}", "sideID"), ("odds", "{}", "started"),
    ("odds", "{}", "byBookmaker", "{}", "odds"),
    ("odds", "{}", "byBookmaker", "{}", "overUnder"),
    ("odds", "{}", "byBookmaker", "{}", "available"),
    ("odds", "{}", "byBookmaker", "{}", "altLines", "[]", "odds"),
    ("odds", "{}", "byBookmaker", "{}", "altLines", "[]", "overUnder"),
    ("odds", "{}", "byBookmaker", "{}", "altLines", "[]", "available"),
)


def _american(s) -> int | None:
    try:
        return int(str(s).replace("+", "").strip())
    except (TypeError, ValueError):
        return None   # "even", "", missing: skip rather than guess


def _confirmed_at(entry: dict, fetched_at: float) -> float:
    """When SGO last confirmed this price; never later than our own fetch."""
    try:
        t = dt.datetime.fromisoformat(entry["lastUpdatedAt"].replace("Z", "+00:00"))
        return min(t.timestamp(), fetched_at)
    except (KeyError, AttributeError, ValueError):
        return fetched_at


# Not in this API key's plan, learned from 400 responses; and games billed so far.
_PLAN = {"books": set(), "leagues": set(), "games": 0}
_NOT_IN_PLAN = re.compile(r"The (bookmakerID|leagueID) (\S+) is unavailable at your current")


def _line(entry: dict) -> float | None:
    try:
        return float(entry["overUnder"]) if entry.get("overUnder") not in (None, "") else None
    except (TypeError, ValueError):
        return None


def parse_events(events: list[dict], fetched_at: float | None = None,
                 books: set[str] | None = None) -> tuple[dict, dict]:
    """SGO event objects -> (markets, quotes). Pure: no network."""
    fetched_at = fetched_at if fetched_at is not None else time.time()
    books = books or set(config.SHARP_BOOKS + config.RETAIL_BOOKS + config.RECORD_BOOKS)
    markets: dict[str, MarketKey] = {}
    sides: dict[str, dict[str, dict[str, int]]] = {}   # vid -> book -> {yes/no: odds}
    seen: dict[tuple[str, str], float] = {}            # (vid, book) -> oldest confirmation

    for ev in events:
        status = ev.get("status") or {}
        if status.get("started") or status.get("live") or status.get("cancelled") or not status.get("startsAt"):
            continue                                    # pre-game only
        date = kalshi_game_date(status["startsAt"])
        start = dt.datetime.fromisoformat(status["startsAt"].replace("Z", "+00:00")).timestamp()
        eid = ev.get("eventID", "")
        teams = ev.get("teams") or {}
        name_of = lambda side: ((teams.get(side) or {}).get("names") or {}).get("long", "")
        matchup = f"{name_of('home')} vs {name_of('away')}"
        players = ev.get("players") or {}

        for odd in (ev.get("odds") or {}).values():
            mtype = STAT_TYPE.get((odd.get("statID"), odd.get("betTypeID")))
            side = odd.get("sideID")
            if mtype in config.GOAL_TYPES and ev.get("leagueID") not in SOCCER + ["MLS"]:
                continue                                # points in other sports aren't goals
            if not mtype or odd.get("periodID") != "game" or odd.get("started"):
                continue
            if mtype == "nfl_first_td" and side != "yes":
                continue                                # priced as a whole field, yes prices only
            yes_only = mtype == "nfl_attd" and side != "yes"
            ent = odd.get("statEntityID", "")
            if mtype == "corners":
                if ent != "all":
                    continue                            # team corners: not ours
                entity = matchup
            else:
                entity = (players.get(ent) or {}).get("name") or ""
                if not entity:
                    continue
            ladder = odd.get("betTypeID") == "ou"
            for sgo_book, entry in (odd.get("byBookmaker") or {}).items():
                book = BOOK_MAP.get(sgo_book, sgo_book)
                if book not in books or (yes_only and book not in config.SHARP_BOOKS):
                    continue                            # FanDuel quotes touchdowns yes-only
                for e in [entry] + list(entry.get("altLines") or []):
                    if not e.get("available", True):
                        continue
                    odds = _american(e.get("odds"))
                    line = _line(e) if ladder else None
                    if odds is None or (ladder and line is None):
                        continue
                    if mtype in config.MULTI_TYPES and line < 1:
                        continue                        # the same bet as the 1+ line
                    vid = f"sgo:{eid}:{mtype}:{ent}:{line}"
                    markets.setdefault(vid, MarketKey(mtype, entity, line, date, event_id=eid,
                                                       start_ts=start))
                    key = "yes" if side in YES_SIDES else "no" if side in NO_SIDES else None
                    if key:
                        sides.setdefault(vid, {}).setdefault(book, {})[key] = odds
                        at = _confirmed_at(e, fetched_at)
                        seen[vid, book] = min(at, seen.get((vid, book), at))

    quotes = {vid: {book: BookQuote(book, s.get("yes"), s.get("no"), ts=seen[vid, book])
                    for book, s in by_book.items() if "yes" in s or "no" in s}
              for vid, by_book in sides.items()}
    return markets, quotes


class SportsGameOddsAdapter:
    """.fetch() -> (markets, quotes) for config.KALSHI_SERIES' market types.

    API key: env ODDS_VENDOR_KEY, sent as x-api-key. If it's empty no header is
    sent, which works when the session's network proxy injects the key."""

    def __init__(self, api_key: str = "", market_types=None, limit: int = 50,
                 verbose: bool = True):
        self.api_key = api_key or config.VENDOR_API_KEY
        self.market_types = list(market_types or config.KALSHI_SERIES)
        self.limit, self.verbose = limit, verbose
        self.events_fetched = 0

    def _leagues(self) -> dict[str, list[str]]:
        """league -> oddIDs, so each league is one paginated request."""
        out: dict[str, list[str]] = {}
        for mt in self.market_types:
            leagues, odd_ids = MARKETS.get(mt, ([], []))
            for lg in leagues:
                out.setdefault(lg, []).extend(o for o in odd_ids if o not in out.get(lg, []))
        return out

    def params(self, league: str, odd_ids: list[str]) -> dict:
        wanted = sorted({SGO_BOOK.get(b, b) for b in config.SHARP_BOOKS + config.RETAIL_BOOKS
                         + config.RECORD_BOOKS} - _PLAN["books"])
        params = {"leagueID": league, "oddsAvailable": "true", "started": "false",
                  "oddID": ",".join(odd_ids), "includeOpposingOdds": "true",
                  "bookmakerID": ",".join(wanted), "limit": self.limit}
        if any(o.split("-")[3] == "ou" for o in odd_ids):
            params["includeAltLines"] = "true"          # ladders + corners need alternates
        if config.TODAY_ONLY:
            params["startsBefore"] = eastern_day_end_utc().strftime("%Y-%m-%dT%H:%M:%SZ")
        if config.VENDOR_HOURS_AHEAD:
            end = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=config.VENDOR_HOURS_AHEAD)
            params["startsBefore"] = min(params.get("startsBefore", "9999"), end.strftime("%Y-%m-%dT%H:%M:%SZ"))
        return params

    def events(self, league: str, odd_ids: list[str]) -> list[dict]:
        if league in _PLAN["leagues"]:
            return []
        params = self.params(league, odd_ids)
        assert set(params) <= set(REQUEST_PARAMS), "add new params to REQUEST_PARAMS"
        headers = {"x-api-key": self.api_key} if self.api_key else {}
        out, cursor = [], ""
        while True:
            if _PLAN["games"] >= config.SGO_MAX_GAMES:
                raise RuntimeError(f"stopped: {_PLAN['games']} SportsGameOdds games used this run "
                                   f"(SGO_MAX_GAMES={config.SGO_MAX_GAMES})")
            q = dict(params, **({"cursor": cursor} if cursor else {}))
            try:
                data = _get(f"{config.SGO_BASE_URL}/events?{urllib.parse.urlencode(q)}", headers=headers)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise RuntimeError(
                        f"SportsGameOdds rejected the request ({e.code}): set ODDS_VENDOR_KEY "
                        f"to your API key (sportsgameodds.com/pricing)") from e
                if e.code != 400 or not self._drop_unavailable(e, params):
                    raise
                if league in _PLAN["leagues"]:
                    return []
                continue                                # retry without that book
            page = data.get("data") or []
            _PLAN["games"] += len(page)
            out.extend(page)
            cursor = data.get("nextCursor") or ""
            if not cursor or not page:
                return out

    def _drop_unavailable(self, err, params: dict) -> bool:
        """Handle 'The bookmakerID X is unavailable at your current subscription
        tier': remember it and fix params. False if the 400 is about anything else."""
        try:
            msg = json.loads(err.read()).get("error") or ""
        except (ValueError, AttributeError):
            return False
        m = _NOT_IN_PLAN.search(msg)
        if not m:
            return False
        kind, name = m.groups()
        if kind == "leagueID":
            _PLAN["leagues"].add(name)
        else:
            books = params["bookmakerID"].split(",")
            if name not in books or len(books) == 1:
                return False                            # nothing left to ask for
            _PLAN["books"].add(name)
            params["bookmakerID"] = ",".join(b for b in books if b != name)
        if self.verbose:
            print(f"  sgo: {name} is not in this plan, skipping it")
        return True

    def fetch(self) -> tuple[dict, dict]:
        events = []
        for league, odd_ids in self._leagues().items():
            got = self.events(league, odd_ids)
            events.extend(got)
            if self.verbose:
                print(f"  sgo {league}: {len(got)} upcoming events")
        self.events_fetched = len(events)
        return parse_events(events)
