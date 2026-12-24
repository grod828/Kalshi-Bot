"""Phase 1 entry point: map markets, audit coverage + band frequency.

  python run_phase1.py            one pass (mock data, no keys needed)
  python run_phase1.py --live     same, but real Kalshi markets (public API, no key)
  python run_phase1.py --loop     a pass every config.LOOP_SECONDS (10s); --loop N overrides
  python run_phase1.py --report   print gate report from accumulated DB

  python run_phase1.py --any-time price games outside the quoting window too (research)
  python run_phase1.py --today    only games on today's US Eastern date (saves vendor quota)

--live is the same as KALSHI_MARKETS=live and writes to phase1_audit_live.sqlite
(add --live to --report/--loop too). ODDS_VENDOR=sportsgameodds uses real odds;
the default is the mock vendor. KALSHI_MARKET_SET=nfl scans first TD + anytime TD.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import time

if "--live" in sys.argv:          # must happen before config is imported
    os.environ["KALSHI_MARKETS"] = "live"
if "--today" in sys.argv:
    os.environ["TODAY_ONLY"] = "1"

import config
from audit import book_report, gate_report, open_db, run_audit_pass
from mapping import kalshi_game_date, match_markets, report
from quoting import Config as StratConfig
from vendor_adapter import MockKalshiMarkets, get_vendor_adapter


def kalshi_markets():
    """Kalshi side of the mapping: fixture, or live public market data.
    Returns (markets, fees_by_ticker, books); mock markets get no fee info, so
    the audit assumes worst-case fees for them, and have no order book."""
    if config.KALSHI_MARKETS == "live":
        from kalshi_markets import LiveKalshiMarkets
        print(f"Kalshi markets: LIVE ({config.KALSHI_DATA_ENV}), "
              f"odds vendor: {config.VENDOR}  -> {config.AUDIT_DB}")
        live = LiveKalshiMarkets()
        return live.fetch(), live.fees, live.books
    return MockKalshiMarkets().fetch(), {}, {}


def one_pass(con) -> None:
    kalshi, fees, books = kalshi_markets()
    if config.TODAY_ONLY:
        today = kalshi_game_date(dt.datetime.now(dt.timezone.utc))
        kalshi = {t: k for t, k in kalshi.items() if k.game_date == today}
    vendor_markets, vendor_quotes = get_vendor_adapter(config.VENDOR).fetch()
    mappings = match_markets(kalshi, vendor_markets)
    print(report(mappings))
    stats = run_audit_pass(mappings, kalshi, vendor_quotes,
                           StratConfig(), con, fees_by_ticker=fees,
                           vendor_markets=vendor_markets, books=books,
                           enforce_window="--any-time" not in sys.argv)
    for mtype, st in stats.items():
        print(f"  {mtype}: {st['mapped']}/{st['kalshi_lines']} mapped, "
              f"{st['sharp']} with fair value"
              + (f" ({st['modeled']} from ladder model)" if st["modeled"] else "")
              + f", {st['retail']} with DK/FD quotes")
        for why, n in st["skipped"].items():
            print(f"    {n} not priced: {why}")
        if st["regimes"]:
            print("    volatility: " + ", ".join(f"{n} {r}" for r, n in st["regimes"].items()))
    vs_book = book_report(con)
    if vs_book:
        print("\n" + vs_book)


def run_loop(con, interval: float, passes: int | None = None,
             clock=time.monotonic, sleep=time.sleep, do_pass=None) -> list[float]:
    """Start a pass every `interval` seconds on a fixed schedule: the sleep is
    whatever is left of the interval after the pass. A pass that overruns starts
    the next one immediately (no catch-up burst). Returns each pass's duration."""
    do_pass = do_pass or one_pass
    durations, next_start, n = [], clock(), 0
    while passes is None or n < passes:
        start = clock()
        do_pass(con)
        took = clock() - start
        durations.append(took)
        n += 1
        next_start = max(next_start + interval, clock())
        wait = next_start - clock()
        if took > interval:
            print(f"-- pass took {took:.1f}s, longer than the {interval:g}s interval --")
        if passes is None or n < passes:
            print(f"-- pass {took:.1f}s, next in {wait:.1f}s --\n")
            sleep(max(0.0, wait))
    return durations


if __name__ == "__main__":
    con = open_db()
    if "--report" in sys.argv:
        print(gate_report(con))
    elif "--loop" in sys.argv:
        i = sys.argv.index("--loop")
        arg = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        run_loop(con, float(arg) if arg.replace(".", "", 1).isdigit() else config.LOOP_SECONDS)
    else:
        one_pass(con)
        print()
        print(gate_report(con))
