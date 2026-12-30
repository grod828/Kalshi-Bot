"""Live Kalshi market discovery -> MarketKey objects (read-only, no API key).

Kalshi's market data endpoints are public, so this needs no account and places
nothing. It pulls open events (with their markets nested) for every series in
config.KALSHI_SERIES and converts them to the same MarketKey shape the mock
uses, so mapping/audit code doesn't change.

Kalshi conventions handled here (verified against the live API, Nov 2026):
  corners  "9+ total corners", strike_type=greater_or_equal, floor_strike=9
           -> line 8.5, i.e. the sportsbook "Over 8.5" equivalent
  mlb_hr   "Sal Frelick: 1+ home runs?", strike_type=greater, floor_strike=0.5
           -> line None (the yes/no HR prop). 2+ HR markets are skipped:
              the strategy only quotes the 1+ prop.
  yards    "Jonathan Taylor: 25+ rushing yards", strike_type=greater,
           floor_strike=24.5 -> line 24.5 (player = entity; ladders.py prices it)
  1st TD   "Nico Collins: 1st Touchdown" -> entity "Nico Collins", one market
           per outcome incl. "HOU Texans D/ST" and "No Touchdown". Kalshi lists
           only likely scorers: an unlisted scorer resolves every market No.
  ATTD     KXNFLTD "Nico Collins: 1+ touchdowns" (greater 0.5) -> anytime TD;
           2+ TD markets skipped. Includes D/STs ("HOU Texans D/ST").
  goals    KXEPLGOAL "Ruben Dias: 1+ goals" (greater 0.5): the same shape as KXNFLTD
  date     taken from the event ticker (KXEPLCORNERS-26NOV23BREEVE -> 2026-11-23),
           which is the "originally scheduled" date in Kalshi's rules text.

Pure stdlib (urllib) to keep the zero-install promise.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import book
import config
import tape
from fees import WORST_CASE, FeeSchedule, schedule_from_api
from mapping import MarketKey

BASES = {
    "prod": "https://api.elections.kalshi.com/trade-api/v2",
    "demo": "https://demo-api.kalshi.co/trade-api/v2",
}
MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], start=1)}
EVENT_DATE = re.compile(r"-(\d{2})([A-Z]{3})(\d{2})")
TRADEABLE_STATUSES = {"active", "open"}
_EMPTY: dict[tuple[str, str], float] = {}      # (base, series) -> when we last saw no games in it
_SERIES_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}   # (base, ticker) -> (ts, series)


# ---------------------------------------------------------------- parsing
def parse_event_date(event_ticker: str) -> str | None:
    """'KXMLBHR-26OCT282000MILTB' -> '2026-10-28'. None if no date code."""
    m = EVENT_DATE.search(event_ticker)
    if not m or m.group(2) not in MONTHS:
        return None
    yy, mon, dd = m.groups()
    return f"20{yy}-{MONTHS[mon]:02d}-{dd}"


def corners_line(market: dict) -> float | None:
    """Kalshi 'N+' (>= N) is the same bet as 'Over N-0.5'."""
    strike, kind = market.get("floor_strike"), market.get("strike_type")
    if strike is None:
        return None
    if kind == "greater_or_equal":
        return float(strike) - 0.5
    if kind == "greater":
        return float(strike)
    return None


def kickoff_ts(market: dict) -> float | None:
    """Kalshi gives an expected END, 3 hours after the scheduled start. Checked Dec 24
    2026 against ESPN's schedule for EPL, La Liga and NFL games: all matched. The audit
    uses the earlier of this and the vendor's kickoff."""
    try:
        end = dt.datetime.fromisoformat(market["occurrence_datetime"].replace("Z", "+00:00"))
        return end.timestamp() - 3 * 3600
    except (KeyError, AttributeError, ValueError):
        return None


def event_to_keys(market_type: str, event: dict) -> dict[str, MarketKey]:
    """One Kalshi event (with nested markets) -> {ticker: MarketKey}."""
    out = _event_to_keys(market_type, event)
    starts = {m["ticker"]: kickoff_ts(m) for m in event.get("markets", [])}
    return {t: dataclasses.replace(k, start_ts=starts[t]) for t, k in out.items()}


def _event_to_keys(market_type: str, event: dict) -> dict[str, MarketKey]:
    date = parse_event_date(event.get("event_ticker", ""))
    if not date:
        return {}
    out = {}
    for mkt in event.get("markets", []):
        if mkt.get("status") not in TRADEABLE_STATUSES:
            continue
        if market_type == "corners":
            line = corners_line(mkt)
            matchup = event.get("title", "").split(":")[0].strip()
            if line is None or not matchup:
                continue
            out[mkt["ticker"]] = MarketKey("corners", matchup, line, date,
                                           event_id=event.get("event_ticker", ""))
        elif market_type in config.LADDER_TYPES:
            # "Jonathan Taylor: 25+ rushing yards", strike_type greater, 24.5
            if mkt.get("strike_type") != "greater" or mkt.get("floor_strike") is None:
                continue
            if market_type in config.MULTI_TYPES and mkt["floor_strike"] < 1:
                continue                                # 1+ is "nfl_attd" or "soccer_goal"
            player = mkt.get("title", "").split(":")[0].strip()
            if player:
                out[mkt["ticker"]] = MarketKey(market_type, player, float(mkt["floor_strike"]),
                                               date, event_id=event.get("event_ticker", ""))
        elif market_type in config.FIELD_TYPES:
            # "Nico Collins: 1st Touchdown", "HOU Texans D/ST: 1st Touchdown",
            # "No Touchdown: 1st Touchdown" (strike_type "structured")
            outcome = mkt.get("title", "").split(":")[0].strip()
            if outcome:
                out[mkt["ticker"]] = MarketKey(market_type, outcome, None, date,
                                               event_id=event.get("event_ticker", ""))
        elif market_type in ("mlb_hr", "nfl_attd", "soccer_goal"):
            # 1+ only (HR / anytime TD / anytime goal): floor_strike 0.5, strike_type "greater";
            # "Sal Frelick: 1+ home runs?", "Nico Collins: 1+ touchdowns"
            if (mkt.get("strike_type"), mkt.get("floor_strike")) != ("greater", 0.5):
                continue
            player = mkt.get("title", "").split(":")[0].strip()
            if player:
                out[mkt["ticker"]] = MarketKey(market_type, player, None, date,
                                               event_id=event.get("event_ticker", ""))
    return out


# ---------------------------------------------------------------- HTTP
FAILED = None                    # webhooks.Watcher.api_failed, while a run wants to hear about it


def _missed(url: str, e: Exception) -> None:
    code, kind = getattr(e, "code", 0), tape.source(url)[0]
    # Kalshi turning away one trade lookup is normal; turning away listings or odds isn't
    if FAILED and (code in (401, 403) or code == 429 and kind in ("odds", "list")):
        FAILED("The odds feed" if kind == "odds" else "Kalshi", code)
    if tape.CURRENT and getattr(e, "code", 0) != 400:            # 400: a book our plan lacks, asked again without
        tape.CURRENT.failed(url, e)


def _get(url: str, retries: int = 4, timeout: float = 30,
         headers: dict | None = None) -> dict:
    """GET JSON; back off on 429/5xx (Kalshi rate-limits bursts of reads).
    Shared by the odds vendor adapter, which passes its API-key header."""
    began = time.monotonic()
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                       **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                reply = json.load(r)
            if tape.CURRENT:
                tape.CURRENT.heard(url, reply, time.monotonic() - began)
            return reply
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == retries:
                _missed(url, e)
                raise
            wait = float(e.headers.get("Retry-After") or 2 ** attempt)
        except urllib.error.URLError as e:
            if attempt == retries:
                _missed(url, e)
                raise
            wait = 2 ** attempt
        time.sleep(wait)
    raise RuntimeError("unreachable")


class LiveKalshiMarkets:
    """Drop-in for MockKalshiMarkets: .fetch() -> {ticker: MarketKey}.
    After fetch(), .fees maps each ticker to its Kalshi FeeSchedule
    (series fee_type/fee_multiplier, with event overrides applied) and .books
    maps it to Kalshi's best bid/ask (same response, no extra request)."""

    def __init__(self, env: str = "", series: dict[str, list[str]] | None = None,
                 pause_s: float = 0.25, verbose: bool = True):
        self.base = BASES[env or config.KALSHI_DATA_ENV]
        self.series = series or config.KALSHI_SERIES
        self.pause_s, self.verbose = pause_s, verbose
        self.fees: dict[str, FeeSchedule] = {}
        self.books: dict[str, book.Book] = {}      # ticker -> top of book

    def series_info(self, series_ticker: str) -> dict:
        """GET /series/{t}, cached for config.SERIES_INFO_TTL_S (fees rarely change
        and the loop runs every few seconds); {} on failure -> worst-case fees."""
        key = (self.base, series_ticker)
        hit = _SERIES_CACHE.get(key)
        if hit and time.time() - hit[0] < config.SERIES_INFO_TTL_S:
            return hit[1]
        try:
            info = _get(f"{self.base}/series/{series_ticker}").get("series", {})
            _SERIES_CACHE[key] = (time.time(), info)
            return info
        except (urllib.error.URLError, ValueError) as e:
            if self.verbose:
                print(f"  kalshi {series_ticker}: series lookup failed ({e}); "
                      f"assuming worst-case fees")
            return {}

    def events(self, series_ticker: str):
        cursor = ""
        while True:
            q = {"series_ticker": series_ticker, "status": "open",
                 "with_nested_markets": "true", "limit": 200}
            if cursor:
                q["cursor"] = cursor
            data = _get(f"{self.base}/events?{urllib.parse.urlencode(q)}")
            yield from data.get("events", [])
            cursor = data.get("cursor") or ""
            time.sleep(self.pause_s)
            if not cursor:
                return

    def read_all(self) -> dict[str, list]:
        """Every series' open events, each type's first league first. If Kalshi says we ask
        too fast, keep what we have and leave the rest for the next pass: a line we didn't
        read simply has no order."""
        read: dict[str, list] = {}
        places = sorted({(i, n, st) for n, ts in enumerate(self.series.values()) for i, st in enumerate(ts)})
        for _, _, st in places:
            key = (self.base, st)
            if st in read:
                continue
            read[st] = []
            if time.time() - _EMPTY.get(key, 0) < config.EMPTY_SERIES_S:
                continue
            time.sleep(self.pause_s)
            try:
                read[st] = list(self.events(st))
            except urllib.error.HTTPError as e:
                if e.code != 429 or not any(read.values()):
                    raise
                print(f"        Kalshi is limiting us: {st} and later leagues wait for the next pass")
                return {**{s: [] for *_, s in places}, **read}
            if read[st]:
                _EMPTY.pop(key, None)
            else:
                _EMPTY[key] = time.time()
        return read

    def fetch(self) -> dict[str, MarketKey]:
        out: dict[str, MarketKey] = {}
        read = self.read_all()                       # two bet types can share a series
        for mtype, tickers in self.series.items():
            for st in tickers:
                # no games, no need to spend a request on its fees
                series = self.series_info(st) if read[st] else {}
                n_events, before = 0, len(out)
                for ev in read[st]:
                    n_events += 1
                    keys = event_to_keys(mtype, ev)
                    sched = schedule_from_api(series, ev) if series else WORST_CASE
                    out.update(keys)
                    self.fees.update({t: sched for t in keys})
                    self.books.update({m["ticker"]: book.from_market(m)
                                       for m in ev.get("markets", []) if m["ticker"] in keys})
                if self.verbose:
                    fee = (f"fees {series.get('fee_type')} x{series.get('fee_multiplier')}"
                           if series else "fees unknown")
                    print(f"  kalshi {st}: {n_events} open events, "
                          f"{len(out) - before} {mtype} lines, {fee}")
        return out


if __name__ == "__main__":
    # Quick look at what's live right now: python kalshi_markets.py
    mk = LiveKalshiMarkets().fetch()
    print(f"\n{len(mk)} lines total")
    for t, k in list(mk.items())[:15]:
        print(f"  {t:45s} {k.key()}")
