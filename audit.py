"""Phase 1 audit: coverage stats + band-frequency study, persisted to SQLite.

Run this on a cron/loop for 3-4 days. It answers the Phase 1 gate:
  - how many Kalshi lines exist and how many map cleanly to the vendor?
  - on mapped lines, how often is the quote band non-empty (i.e. tradeable)?
No orders are placed. Would-be quotes are logged so you can later check them
against settlement (the poor man's markout).
"""
from __future__ import annotations

import dataclasses
import math
import re
import datetime as dt
import sqlite3
import time
from collections import defaultdict

import book
import config
from ladders import fit_ladder
from mapping import Mapping, MarketKey, ladder_group
from pricing import BookQuote, american_to_prob, consensus_fair, field_consensus, sharp_spread
import volatility
from quoting import Config as StratConfig
from quoting import Desired, cap_game_risk, compute_quote, quiet_start, quote_window

SCHEMA = """
CREATE TABLE IF NOT EXISTS coverage (
  ts REAL, market_type TEXT, kalshi_lines INT, mapped INT, fuzzy INT,
  unmatched INT, with_sharp_quotes INT, with_retail_quotes INT
);
CREATE TABLE IF NOT EXISTS event_log (
  ts REAL, market_type TEXT, event_id TEXT, game_date TEXT,
  kalshi_lines INT, mapped INT, quotable INT
);
CREATE TABLE IF NOT EXISTS fair_history (ts REAL, kalshi_ticker TEXT, fair REAL);
CREATE INDEX IF NOT EXISTS fair_history_ticker ON fair_history (kalshi_ticker, ts);
CREATE TABLE IF NOT EXISTS vol_log (
  ts REAL, kalshi_ticker TEXT, regime TEXT, indicator TEXT, value REAL,
  extra_edge REAL, bars INT
);
CREATE TABLE IF NOT EXISTS book_log (
  ts REAL, kalshi_ticker TEXT, market_type TEXT, side TEXT, our_price INT,
  best_bid REAL, best_ask REAL, position TEXT, edge_to_lead REAL, min_edge REAL,
  volume REAL
);
CREATE TABLE IF NOT EXISTS band_log (
  ts REAL, kalshi_ticker TEXT, vendor_id TEXT, market_type TEXT,
  fair REAL, band_lo INT, band_hi INT, quotable INT,
  would_quote_price INT, would_quote_contracts INT, reason TEXT
);
"""


def open_db(path: str = "") -> sqlite3.Connection:
    con = sqlite3.connect(path or config.AUDIT_DB)
    con.executescript(SCHEMA)
    return con


def _split_books(books: dict[str, BookQuote]) -> tuple[list[BookQuote], list[BookQuote]]:
    return ([q for b, q in books.items() if b in config.SHARP_BOOKS],
            [q for b, q in books.items() if b in config.RETAIL_BOOKS])


def _ladder_inputs(kmk: MarketKey, vendor_id: str, vendor_markets: dict,
                   vendor_quotes: dict, cache: dict):
    """Fair value for one ladder rung from the player's whole sharp ladder.
    Returns (fair, sharps_for_spread_check, retail_at_rung, extra_edge, skip_reason)."""
    vmk = vendor_markets.get(vendor_id)
    if vmk is None:
        return None, [], [], 0.0, "vendor market missing"
    grp = ladder_group(vmk)
    if grp not in cache:
        points, sharps_at, retail_at = [], {}, {}
        for vid, mk in vendor_markets.items():
            if mk.market_type != vmk.market_type or ladder_group(mk) != grp:
                continue
            sharps, retail = _split_books(vendor_quotes.get(vid, {}))
            p = consensus_fair(sharps, max_age_s=config.MAX_QUOTE_AGE_S) if sharps else None
            if p is not None:
                points.append((mk.line, p))
                sharps_at[mk.line] = sharps
            if retail:
                retail_at[mk.line] = retail
        fit = fit_ladder(points, config.LADDER_SIGMA.get(vmk.market_type, 0.7))
        cache[grp] = (fit, sharps_at, retail_at)
    fit, sharps_at, retail_at = cache[grp]
    retail = retail_at.get(kmk.line, [])
    if kmk.line in sharps_at:                       # sharps quote this exact rung
        sh = sharps_at[kmk.line]
        return consensus_fair(sh, max_age_s=config.MAX_QUOTE_AGE_S), sh, retail, 0.0, ""
    if fit is None:
        return None, [], retail, 0.0, "no fresh sharp line for this player"
    dist = fit.distance_sd(kmk.line)
    if dist > config.LADDER_MAX_MODEL_SD:
        return None, [], retail, 0.0, (f"rung {dist:.1f} SD from nearest sharp line "
                                       f"(max {config.LADDER_MAX_MODEL_SD})")
    nearest = min(fit.anchors, key=lambda a: abs(a - kmk.line))
    return (fit.p_over(kmk.line), sharps_at.get(nearest, []), retail,
            config.LADDER_MODEL_EXTRA_EDGE, "")


def ladder_fair(p: float) -> float:
    """Take FanDuel's padding off an over it quotes without an under (config.FD_CURVE)."""
    return min(p ** config.FD_CURVE, p / config.FD_CURVE_MIN)


def _fanduel_inputs(books: dict[str, BookQuote], now: float, two_sided: bool = False,
                    juice: float | None = None, ladder: bool = False):
    """Fair value from FanDuel, which is also the price Kalshi users are compared
    against. two_sided (corners): FanDuel's own over/under, vig removed; a line
    without both sides is skipped (the under is also what our YES bid must beat).
    ladder: both sides if FanDuel has them, else ladder_fair() of the over.
    Otherwise: FanDuel's yes price / (1 + juice).
    Returns (fair, retail, skip_reason)."""
    fd = books.get("fanduel")
    if fd is None or (fd.yes_american is None and fd.no_american is None):
        return None, [], "no FanDuel price"
    if now - fd.ts > config.MAX_QUOTE_AGE_S:
        return None, [], "stale FanDuel price"
    if two_sided:
        if not fd.two_sided:
            return None, [], "FanDuel has only one side at this line"
        return fd.fair_yes(), [fd], ""
    if fd.yes_american is None:
        return None, [], "no FanDuel price"
    if ladder:
        return (fd.fair_yes() if fd.two_sided else ladder_fair(american_to_prob(fd.yes_american))), [fd], ""
    return american_to_prob(fd.yes_american) / (1 + (config.FD_ASSUMED_JUICE if juice is None else juice)), [fd], ""


def _second_opinion(books: dict[str, BookQuote], now: float, two_sided: bool,
                    juice: float | None = None, ladder: bool = False) -> float | None:
    """How far DraftKings' fair price is from FanDuel's, worked out the same way. None
    if DraftKings has no fresh price here: then FanDuel stands alone."""
    dk = books.get("draftkings")
    if dk is None:
        return None
    one, *_ = _fanduel_inputs({"fanduel": dk}, now, two_sided, juice, ladder)
    two, *_ = _fanduel_inputs(books, now, two_sided, juice, ladder)
    return abs(one - two) if one is not None and two is not None else None


def _volatility(con: sqlite3.Connection, ticker: str, fair: float, ts: float):
    """Judge the market's regime on its fair-value history. Only CHANGES are
    stored (at a 10s loop most passes repeat the last value): the window starts
    from the last known price, and this pass's price closes it, so bars still
    run up to now with nothing lost."""
    start = ts - volatility.history_seconds()
    rows = con.execute("SELECT ts, fair FROM fair_history WHERE kalshi_ticker = ? "
                       "AND ts > ? ORDER BY ts", (ticker, start)).fetchall()
    prior = con.execute("SELECT fair FROM fair_history WHERE kalshi_ticker = ? "
                        "AND ts <= ? ORDER BY ts DESC LIMIT 1", (ticker, start)).fetchone()
    if prior:
        rows = [(start, prior[0])] + rows
    if not rows or abs(rows[-1][1] - fair) > 1e-12:
        con.execute("INSERT INTO fair_history VALUES (?,?,?)", (ts, ticker, fair))
    vol = volatility.assess(rows + [(ts, fair)])
    con.execute("INSERT INTO vol_log VALUES (?,?,?,?,?,?,?)",
                (ts, ticker, vol.regime, vol.indicator, vol.value, vol.extra_edge, vol.bars))
    return vol


def _field_inputs(vendor_id: str, vendor_markets: dict, vendor_quotes: dict, cache: dict):
    """Fair value for one outcome of a field market (first TD scorer): each
    sharp book's whole field for the game is devigged, then averaged.
    Returns (fair, spread_across_books, retail, skip_reason)."""
    vmk = vendor_markets.get(vendor_id)
    if vmk is None:
        return None, None, [], "vendor market missing"
    _, retail = _split_books(vendor_quotes.get(vendor_id, {}))
    if not vmk.event_id:
        return None, None, retail, "vendor market has no event_id to group its field"
    key = (vmk.market_type, vmk.event_id)
    if key not in cache:
        field = {}   # outcome -> {sharp book: quote}, for every outcome in this game
        for vid, mk in vendor_markets.items():
            if mk.market_type == vmk.market_type and mk.event_id == vmk.event_id:
                field[vid] = {b: q for b, q in vendor_quotes.get(vid, {}).items()
                              if b in config.SHARP_BOOKS}
        cache[key] = field_consensus(field, max_age_s=config.MAX_QUOTE_AGE_S,
                                     method=config.FIELD_DEVIG,
                                     min_overround=config.FIELD_MIN_OVERROUND)
    if vendor_id not in cache[key]:
        return None, None, retail, "no sharp field price (stale, or book's field incomplete)"
    fair, spread = cache[key][vendor_id]
    return fair, spread, retail, ""


def kickoff(kmk: MarketKey, vmk: MarketKey | None) -> float | None:
    """The earlier of Kalshi's and the vendor's start time; None if neither has one."""
    known = [k.start_ts for k in (kmk, vmk) if k is not None and k.start_ts is not None]
    return min(known) if known else None


def m_filled(row: tuple, filled: dict) -> int:
    return math.ceil(filled.get(row[0].kalshi_ticker, 0))


def run_audit_pass(
    mappings: list[Mapping],
    kalshi_markets: dict,                       # ticker -> MarketKey
    vendor_quotes: dict[str, dict[str, BookQuote]],
    strat: StratConfig,
    con: sqlite3.Connection,
    side: str = "yes",
    fees_by_ticker: dict | None = None,         # ticker -> fees.FeeSchedule
    vendor_markets: dict | None = None,         # vendor_id -> MarketKey (ladders)
    ts: float | None = None,                    # pass time (tests replay history)
    books: dict | None = None,                  # ticker -> book.Book (live runs)
    enforce_window: bool = True,                # False: research only, price any game
    filled: dict | None = None,                 # ticker -> contracts we already hold
    risk_used: dict | None = None,              # game_id -> dollars already at risk
    desired: list | None = None,                # filled with quoting.Desired orders
    odds: dict | None = None,                   # filled: ticker -> (game, fair, odds time)
) -> dict:
    """fees_by_ticker: real Kalshi fee schedules (live runs). Tickers without
    one use strat.fees, the worst-case assumption.
    vendor_markets: needed to price ladder rungs (config.LADDER_TYPES) from
    the player's whole sharp ladder; without it ladders price line-by-line.
    side: default; config.QUOTE_SIDE overrides it per market type.
    Every priced line's fair value is recorded; volatility.assess() then either
    pulls the line (Chaikin spike) or adds an ATR/Bollinger amount to min_edge."""
    fees_by_ticker = fees_by_ticker or {}
    ladder_cache: dict = {}
    field_cache: dict = {}
    odds_ts: dict[str, float] = {}
    need: dict[str, float] = {}      # ticker -> least edge, for lines priced on the blend
    # Field markets: only one outcome's NO can lose, so each outcome may use a
    # share of the whole event budget (see config.FIELD_OUTCOME_BUDGET_FRAC).
    field_budget = strat.event_budget * config.FIELD_OUTCOME_BUDGET_FRAC
    ts = ts if ts is not None else time.time()
    by_type: dict[str, dict] = {}
    priced: list[tuple] = []         # lines with a quote decision, sized per game below
    events: dict[str, dict] = {}     # game -> per-pass counts, for events/day
    line_budget = strat.event_budget / strat.lines_per_event_hr

    for m in mappings:
        kmk = kalshi_markets[m.kalshi_ticker]
        mtype = kmk.market_type
        st = by_type.setdefault(mtype, dict(kalshi_lines=0, mapped=0, fuzzy=0,
                                            unmatched=0, sharp=0, retail=0,
                                            modeled=0, skipped={}, regimes={}))
        ev = events.setdefault(kmk.event(), dict(mtype=mtype, date=kmk.game_date,
                                                 lines=0, mapped=0, quotable=0))
        st["kalshi_lines"] += 1
        ev["lines"] += 1
        if m.status == "unmatched":
            st["unmatched"] += 1
            continue
        st["mapped"] += 1
        ev["mapped"] += 1
        if m.status == "fuzzy":
            st["fuzzy"] += 1

        extra, skip, budget = 0.0, "", line_budget
        line_cfg = dataclasses.replace(strat, **config.QUOTE_RULES.get(mtype, {}))
        # run_demo.py prices player ladders straight from FanDuel; research uses ladders.py
        fd_ladder = strat.blend and mtype in config.FD_LADDER_TYPES
        if mtype in config.FAIR_FROM_FANDUEL or fd_ladder:
            line_quotes = vendor_quotes.get(m.vendor_id, {})
            vmk = (vendor_markets or {}).get(m.vendor_id)
            if fd_ladder and (vmk is None or vmk.line != kmk.line):
                line_quotes = {}             # mapping.py offers the nearest number: not the same bet
            how = (ts, mtype in config.FD_TWO_SIDED, config.FD_JUICE.get(mtype), fd_ladder)
            fair, retail, skip = _fanduel_inputs(line_quotes, *how)
            spread = _second_opinion(line_quotes, *how)
            sharps = [q for b, q in line_quotes.items() if b in config.SHARP_BOOKS]
            sharp = consensus_fair(sharps, max_age_s=config.MAX_QUOTE_AGE_S, now=ts, method=config.DEVIG)
            if config.SHARP_FIRST and fair is not None and sharp is not None:
                fair = sharp
                spread = sharp_spread(sharps, max_age_s=config.MAX_QUOTE_AGE_S, now=ts, method=config.DEVIG)
            if mtype in config.FIELD_TYPES:
                budget = field_budget
        elif mtype in config.LADDER_TYPES and vendor_markets is not None:
            fair, sharps, retail, extra, skip = _ladder_inputs(
                kmk, m.vendor_id, vendor_markets, vendor_quotes, ladder_cache)
            spread = sharp_spread(sharps, max_age_s=config.MAX_QUOTE_AGE_S)
            st["modeled"] += int(fair is not None and extra > 0)
        elif mtype in config.FIELD_TYPES and vendor_markets is not None:
            fair, spread, retail, skip = _field_inputs(
                m.vendor_id, vendor_markets, vendor_quotes, field_cache)
            budget = field_budget
        else:
            sharps, retail = _split_books(vendor_quotes.get(m.vendor_id, {}))
            fair = consensus_fair(sharps, max_age_s=config.MAX_QUOTE_AGE_S) if sharps else None
            spread = sharp_spread(sharps, max_age_s=config.MAX_QUOTE_AGE_S)
        if skip:
            why = skip.split(" (")[0]
            st["skipped"][why] = st["skipped"].get(why, 0) + 1
        st["sharp"] += int(fair is not None)
        if retail:
            st["retail"] += 1
        if fair is None or not retail:
            continue

        used = [q.ts for b, q in vendor_quotes.get(m.vendor_id, {}).items()
                if ts - q.ts <= config.MAX_QUOTE_AGE_S
                and (b == "fanduel" or b in config.SHARP_BOOKS
                     or not (fd_ladder or mtype in config.FAIR_FROM_FANDUEL))]
        odds_ts[m.kalshi_ticker] = min(used, default=0.0)
        if odds is not None:
            odds[m.kalshi_ticker] = (game_id(config.SPORT_OF.get(mtype, mtype), kmk.event()), fair,
                                     odds_ts[m.kalshi_ticker])
        vol = _volatility(con, m.kalshi_ticker, fair, ts)
        st["regimes"][vol.regime] = st["regimes"].get(vol.regime, 0) + 1
        if vol.pull:
            why = "volatility spike: pulled"
            st["skipped"][why] = st["skipped"].get(why, 0) + 1
            con.execute("INSERT INTO band_log VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (ts, m.kalshi_ticker, m.vendor_id, mtype, fair, 0, 0, 0, 0, 0,
                         f"NO QUOTE: Chaikin volatility +{vol.value:.0f}%: pulled"))
            continue
        if enforce_window:
            start = kickoff(kmk, (vendor_markets or {}).get(m.vendor_id))
            closed, lineup_extra = quote_window(start, ts, mtype)
            if closed:                       # history above still warms up volatility
                st["skipped"][closed] = st["skipped"].get(closed, 0) + 1
                continue
            extra += lineup_extra
        weight = config.KALSHI_WEIGHT.get(mtype, 0.0) if strat.blend else 0.0
        if weight:
            # Let through anything the blend could still make worth it; top_of_book.py has
            # Kalshi's live middle price and decides. That price is also a better guide to a
            # restless market than the ATR/Bollinger amount, so only the pull above applies.
            need[m.kalshi_ticker] = config.BLEND_MIN_EDGE + extra
            line_cfg = dataclasses.replace(line_cfg, min_edge=-weight * config.BLEND_MAX_GAP)
            extra = 0.0
        else:
            extra += vol.extra_edge
        if extra:
            line_cfg = dataclasses.replace(line_cfg, min_edge=line_cfg.min_edge + extra)
        q = compute_quote(fair, retail, config.QUOTE_SIDE.get(mtype, side), budget, line_cfg,
                          sharp_spread=spread, fees=fees_by_ticker.get(m.kalshi_ticker))
        priced.append((m, mtype, kmk, ev, fair, q, line_cfg))

    # Cap each GAME's worst case across all its lines and markets, then log.
    by_game: dict[str, list[int]] = defaultdict(list)
    for i, (_, mtype, kmk, _, _, q, _) in enumerate(priced):
        if q is not None and filled and m_filled(priced[i], filled):
            priced[i] = priced[i][:5] + (dataclasses.replace(
                q, contracts=max(0, q.contracts - m_filled(priced[i], filled))),) + priced[i][6:]
            q = priced[i][5]
        if q is not None and q.contracts > 0:
            by_game[game_id(config.SPORT_OF.get(mtype, mtype), kmk.event())].append(i)
    contracts = [q.contracts if q else 0 for *_, q, _ in priced]
    for game, idx in by_game.items():
        orders = [(priced[i][5].contracts, priced[i][5].price_cents / 100 + priced[i][5].fee,
                   priced[i][1] in config.FIELD_TYPES) for i in idx]
        for i, n in zip(idx, cap_game_risk(
                orders, max(0.0, strat.event_budget - (risk_used or {}).get(game, 0.0)))):
            contracts[i] = n
            if desired is not None and n > 0:
                m, mtype, kmk, _, fair, q, _ = priced[i]
                start = kickoff(kmk, (vendor_markets or {}).get(m.vendor_id))
                desired.append(Desired(
                    m.kalshi_ticker, q.side, q.price_cents, n, q.price_cents / 100 + q.fee, game,
                    start - config.QUOTE_PULL_MIN_BEFORE_START * 60 if start else 0.0,
                    max_price_cents=q.max_cents,
                    until=quiet_start(start, ts, mtype),
                    fair=fair if q.side == "yes" else 1 - fair,
                    size=q.contracts,
                    volume=(books or {})[m.kalshi_ticker].volume or 0.0 if m.kalshi_ticker in (books or {}) else 0.0,
                    weight=config.KALSHI_WEIGHT.get(mtype, 0.0) if strat.blend else 0.0,
                    min_edge=need.get(m.kalshi_ticker, 0.0),
                    fees=fees_by_ticker.get(m.kalshi_ticker) or strat.fees,
                    odds_ts=odds_ts[m.kalshi_ticker]))

    for (m, mtype, kmk, ev, fair, q, line_cfg), n in zip(priced, contracts):
        quotable = int(n > 0)
        ev["quotable"] += quotable
        reason = q.reason if q else "no retail/sharp data"
        if q and reason.startswith("quote "):        # size after fills and the game cap
            cut = n < q.contracts
            reason = (re.sub(r"x\d+ \|", f"x{n} |", reason) + (" | cut by the per-game cap" if cut else "")
                      if n else "NO QUOTE: " + ("per-game cap leaves no room" if cut
                                                else "already filled to full size"))
        kbook = (books or {}).get(m.kalshi_ticker)
        if kbook:
            our_side = config.QUOTE_SIDE.get(mtype, side)
            sched = fees_by_ticker.get(m.kalshi_ticker) or strat.fees
            cmp = book.compare(kbook, our_side, q.price_cents if quotable else None, fair,
                               lambda p: sched.per_contract(p, strat.fee_role))
            con.execute("INSERT INTO book_log VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (ts, m.kalshi_ticker, mtype, our_side, q.price_cents if quotable else None,
                         cmp.bid, cmp.ask, cmp.position, cmp.edge_to_lead, line_cfg.min_edge,
                         kbook.volume))
        con.execute(
            "INSERT INTO band_log VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (ts, m.kalshi_ticker, m.vendor_id, mtype, fair,
             q.price_cents if q else 0, 0, quotable,
             q.price_cents if quotable else 0, n, reason))

    for eid, ev in events.items():
        con.execute("INSERT INTO event_log VALUES (?,?,?,?,?,?,?)",
                    (ts, ev["mtype"], eid, ev["date"], ev["lines"], ev["mapped"],
                     ev["quotable"]))
    for mtype, st in by_type.items():
        con.execute("INSERT INTO coverage VALUES (?,?,?,?,?,?,?,?)",
                    (ts, mtype, st["kalshi_lines"], st["mapped"], st["fuzzy"],
                     st["unmatched"], st["sharp"], st["retail"]))
    con.commit()
    return by_type


def book_report(con: sqlite3.Connection, max_lines: int = 8) -> str:
    """Latest pass vs Kalshi's own book: would our orders lead, and where is
    there room to lead and still keep the minimum edge?"""
    rows = con.execute(
        "SELECT market_type, kalshi_ticker, side, our_price, best_bid, best_ask, position, "
        "edge_to_lead, min_edge, volume FROM book_log "
        "WHERE ts = (SELECT MAX(ts) FROM coverage)").fetchall()
    if not rows:
        return ""
    cents = lambda c: "none" if c is None else f"{c:g}c"
    out = ["--- VS KALSHI'S BOOK (latest pass) ---"]
    for mt in sorted({r[0] for r in rows}):
        rs = [r for r in rows if r[0] == mt]
        side = rs[0][2].upper()
        pos = {p: sum(r[6] == p for r in rs) for p in book.POSITIONS}
        posted = sum(pos.values())
        gaps = sorted(r[5] - r[4] for r in rs if None not in (r[4], r[5]))
        room = [r for r in rs if r[7] is not None and r[7] >= r[8] - 1e-9]
        out.append(f"{mt}: {len(rs)} priced lines, we'd bid {side} on {posted}"
                   + (": " + ", ".join(f"{n} {p}" for p, n in pos.items() if n) if posted else ""))
        if gaps:
            out.append(f"  Kalshi bid-ask gap: median {gaps[len(gaps) // 2]:g}c, "
                       f"widest {gaps[-1]:g}c")
        out.append(f"  could be first in line and keep our minimum edge: {len(room)} of {len(rs)}")
        show = sorted((r for r in rs if r[7] is not None), key=lambda r: -r[7])[:max_lines]
        for _, t, _, ours, bid, ask, p, edge, _, vol in show:
            out.append(f"    {t:46s} Kalshi {side} {cents(bid)}/{cents(ask)}  "
                       f"ours {cents(ours)}{' (' + p + ')' if p else ''}  "
                       f"edge if first {edge * 100:+.1f}c  volume {vol:,.0f}")
    return "\n".join(out)


def period_start(game_date: str, per: str) -> str:
    """Bucket a game date: itself ('day') or the Tuesday starting its week
    ('week', Tue-Mon: one NFL week Thu-Mon, one soccer round Fri-Mon)."""
    d = dt.date.fromisoformat(game_date)
    if per == "week":
        d -= dt.timedelta(days=(d.weekday() - 1) % 7)
    return d.isoformat()


def game_id(sport: str, event_id: str) -> str:
    """Same game across series: KXNFLRSHYDS-26NOV19INDHOU and
    KXNFLRECYDS-26NOV19INDHOU are one game -> 'nfl|26NOV19INDHOU'."""
    if event_id.startswith("KX") and "-" in event_id:
        event_id = event_id.split("-", 1)[1]
    return f"{sport}|{event_id}"


def gate_report(con: sqlite3.Connection, max_periods: int = 6) -> str:
    """Phase 1 gate, judged PER SPORT (config.SPORT_OF / GATE_EVENTS); a sport
    is ready only if both parts pass:
      1. avg distinct games per day/week with >= 1 mapped line >= threshold
         (each game counted once per period, however many passes/series saw it)
      2. band non-empty on >= GATE_MIN_QUOTABLE_FRAC of priced lines
    Periods at the edges of the collection window can be partial, so run the
    audit across several days / a full week."""
    sport_of = lambda mt: config.SPORT_OF.get(mt, mt)
    cov = con.execute(
        "SELECT market_type, AVG(kalshi_lines), AVG(mapped), AVG(unmatched) "
        "FROM coverage GROUP BY market_type").fetchall()
    band = con.execute(
        "SELECT market_type, COUNT(*), SUM(quotable) FROM band_log "
        "GROUP BY market_type").fetchall()
    ev_rows = con.execute(
        "SELECT market_type, event_id, game_date, MAX(mapped > 0), MAX(quotable > 0) "
        "FROM event_log GROUP BY market_type, event_id, game_date").fetchall()

    lines = ["--- PHASE 1 GATE REPORT (per sport) ---"]
    for mt, n, mapped, unm in cov:
        lines.append(f"{mt}: avg {n:.0f} Kalshi lines/pass, {mapped:.0f} mapped, {unm:.0f} unmatched")

    # period -> game -> (mapped, quotable), per sport
    games: dict[str, dict[str, dict[str, list[int]]]] = defaultdict(lambda: defaultdict(dict))
    for mt, eid, gdate, mapped, quot in ev_rows:
        sp = sport_of(mt)
        per = config.GATE_EVENTS.get(sp, ("day", 0))[0]
        g = games[sp][period_start(gdate, per)].setdefault(game_id(sp, eid), [0, 0])
        g[0], g[1] = max(g[0], mapped), max(g[1], quot)
    priced: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for mt, n, quot in band:
        priced[sport_of(mt)][0] += n
        priced[sport_of(mt)][1] += quot or 0

    verdicts = {}
    for sp in sorted(set(games) | set(priced)):
        per, min_ev = config.GATE_EVENTS.get(sp, ("day", 0))
        lines.append(f"[{sp}]")
        periods = games.get(sp, {})
        if periods and any(g[0] for p in periods.values() for g in p.values()):
            lines.append(f"  games by {per} (listed / mappable / quotable):")
            for start in sorted(periods)[-max_periods:]:
                gs = periods[start].values()
                lines.append(f"    {start}: {len(gs)} / {sum(g[0] for g in gs)} / "
                             f"{sum(g[1] for g in gs)}")
            avg = sum(sum(g[0] for g in p.values()) for p in periods.values()) / len(periods)
            g1 = "PASS" if avg >= min_ev else "FAIL"
            lines.append(f"  part 1 games/{per}: avg {avg:.1f} mappable over {len(periods)} "
                         f"{per}s ({g1} vs {min_ev})")
        else:
            g1 = None
            listed = sum(len(p) for p in periods.values())
            lines.append(f"  part 1 games/{per}: no data — {listed} games listed, "
                         f"none mapped yet (mock odds vendor?)")
        n, quot = priced.get(sp, (0, 0))
        if n:
            pct = quot / n
            g2 = "PASS" if pct >= config.GATE_MIN_QUOTABLE_FRAC else "FAIL"
            lines.append(f"  part 2 quotable: {quot}/{n} = {pct:.0%} of priced lines "
                         f"({g2} vs {config.GATE_MIN_QUOTABLE_FRAC:.0%})")
        else:
            g2 = None
            lines.append("  part 2 quotable: no data — no line has a sharp fair value "
                         "and a DK/FD price yet")
        verdicts[sp] = ("FAIL" if "FAIL" in (g1, g2) else
                        "PASS" if g1 == g2 == "PASS" else "no verdict")
        lines.append(f"  {sp.upper()}: {verdicts[sp]}")

    ready = [sp for sp, v in verdicts.items() if v == "PASS"]
    lines.append("OVERALL: " + (f"ready to trade: {', '.join(ready)}" if ready
                                else "no sport has passed yet")
                 + "".join(f"; {sp} {v}" for sp, v in verdicts.items() if v != "PASS"))
    return "\n".join(lines)
