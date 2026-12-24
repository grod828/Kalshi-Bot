"""Run the bot with real order handling on Kalshi's DEMO site (mock money).

  python run_demo.py --dry --practice     show what it would do; no key, sends nothing
  python run_demo.py --practice           trade corners on the demo site, made-up odds
  python run_demo.py --practice --nfl     the same on NFL anytime touchdowns
  python run_demo.py                      real odds (set ODDS_VENDOR=sportsgameodds)

  --passes N        stop after N passes        --interval S    seconds between passes
  --open-hours H    quote games up to H hours away (default 12); the kickoff pull
                    can't be changed           --max N         most contracts per line,
                    counting what's already filled

Setup: pip install cryptography, then set KALSHI_DEMO_KEY_ID and
KALSHI_DEMO_KEY_PATH (a key from https://demo.kalshi.co). See README.

To stop: Ctrl-C, or create a file called STOP in this folder. Either way it cancels
every order it placed and checks they're gone. If it crashes or loses its
connection instead, each order expires by itself within 10 minutes.
"""
from __future__ import annotations

import argparse
import dataclasses
import os
import signal
import time
from concurrent.futures import ThreadPoolExecutor

import config
import kalshi_client
from audit import open_db, run_audit_pass
from kalshi_markets import LiveKalshiMarkets
from mapping import match_markets
from order_manager import OrderManager, Snapshot
from quoting import Config as StratConfig
from vendor_adapter import get_vendor_adapter


class Stop(Exception):
    """A reason to pull everything and exit."""


def plan(vendor, snap: Snapshot, con, max_contracts: int | None = None):
    """One pricing pass on the DEMO site's markets -> (orders we want, demo books)."""
    demo = LiveKalshiMarkets(env="demo", verbose=False)
    with ThreadPoolExecutor(2) as pool:              # two different sites: no need to queue
        k, v = pool.submit(demo.fetch), pool.submit(vendor.fetch)
        kalshi, (markets, quotes) = k.result(), v.result()
    desired: list = []
    run_audit_pass(match_markets(kalshi, markets), kalshi, quotes, StratConfig(), con,
                   fees_by_ticker=demo.fees, vendor_markets=markets, books=demo.books,
                   filled=snap.filled, risk_used=snap.risk, desired=desired)
    if max_contracts:
        room = {d.ticker: int(max_contracts - snap.filled.get(d.ticker, 0)) for d in desired}
        desired = [dataclasses.replace(d, contracts=min(d.contracts, room[d.ticker]))
                   for d in desired if room[d.ticker] > 0]
    return desired, demo.books


def trade(om: OrderManager, make_plan, passes: int | None, interval: float,
          sleep=time.sleep, stop_file: str = "") -> str:
    """Loop until told to stop. Always ends by cancelling our orders."""
    stop_file = stop_file or config.STOP_FILE
    failed, n, start_equity, why = 0, 0, None, "finished"
    try:
        while passes is None or n < passes:
            n += 1
            if os.path.exists(stop_file):
                raise Stop(f"found {stop_file} file")
            try:
                equity = om.client.equity()
                start_equity = start_equity or equity
                if equity < start_equity * (1 - config.MAX_DRAWDOWN):
                    raise Stop(f"equity fell from ${start_equity:,.2f} to ${equity:,.2f}")
                snap = om.sync()
                desired, books = make_plan(snap)
                did = om.reconcile(desired, snap, books)
                failed = 0
                om.log(f"pass {n}: equity ${equity:,.2f}, " + ", ".join(f"{v} {k}" for k, v in did.items()))
                if snap.filled:
                    om.log(f"        holding {sum(snap.filled.values()):g} contracts on {len(snap.filled)} "
                           f"lines; most at risk in one game ${max(snap.risk.values(), default=0):,.2f}")
            except Stop:
                raise
            except Exception as e:                   # odds or exchange trouble: go flat, retry
                failed += 1
                om.log(f"pass {n} failed ({type(e).__name__}: {e}); pulling all orders")
                om.cancel_all(sleep=sleep)
                if failed >= config.MAX_FAILED_PASSES:
                    raise Stop(f"{failed} failed passes in a row")
            if passes is None or n < passes:
                for _ in range(max(1, int(interval))):       # notice STOP within a second
                    if os.path.exists(stop_file):
                        break
                    sleep(1)
    except Stop as e:
        why = str(e)
    except KeyboardInterrupt:
        why = "Ctrl-C"
    finally:
        om.log(f"stopping: {why}. Cancelling our orders...")
        left = om.cancel_all(sleep=sleep)
        om.log("all our orders are gone" if not left else
               f"WARNING: {left} may still be resting. They expire within "
               f"{config.ORDER_TTL_S // 60} minutes; check https://demo.kalshi.co")
    return why


def main() -> None:
    ap = argparse.ArgumentParser(description="Kalshi DEMO order runner",
                                 epilog="Stop with Ctrl-C or a file called STOP.")
    ap.add_argument("--dry", action="store_true", help="plan only: no key, sends nothing")
    ap.add_argument("--practice", action="store_true", help="made-up FanDuel odds")
    ap.add_argument("--nfl", action="store_true", help="NFL touchdowns instead of soccer corners")
    ap.add_argument("--passes", type=int)
    ap.add_argument("--interval", type=float, default=config.DEMO_LOOP_SECONDS)
    ap.add_argument("--open-hours", type=float)
    ap.add_argument("--max", type=int, help="most contracts per line, filled ones included")
    a = ap.parse_args()
    if a.open_hours:
        config.QUOTE_OPEN_HOURS_BEFORE_START = a.open_hours
    if a.nfl:
        config.KALSHI_SERIES = {t: config.ALL_SERIES[t] for t in config.NFL_TYPES}
    if a.practice:
        import practice
        vendor = practice.PracticeOdds(nfl=a.nfl)
        if a.nfl:
            config.KALSHI_SERIES = practice.NFL_SERIES
            config.FD_ASSUMED_JUICE = practice.NFL_JUICE
        print("PRACTICE ODDS: made up from Kalshi's own prices. Results say nothing about profit.")
    elif config.VENDOR == "mock":
        raise SystemExit("Choose odds: --practice, or set ODDS_VENDOR=sportsgameodds")
    else:
        vendor = get_vendor_adapter(config.VENDOR)
    con = open_db("demo_audit.sqlite")

    if a.dry:
        try:
            desired, books = plan(vendor, Snapshot(), con, a.max)
        except OSError as e:                         # includes HTTP errors and no internet
            raise SystemExit(f"Couldn't read prices ({e}). Wait a minute and run it again.")
        for d in sorted(desired, key=lambda d: d.ticker):
            top = books[d.ticker].side(d.side)
            print(f"  would rest {d.side.upper()} {d.price_cents}c x{d.contracts:<5d} {d.ticker}  "
                  f"risk ${d.risk:,.0f}, demo book {top.bid}/{top.ask}")
        print(f"{len(desired)} orders on {len({d.game for d in desired})} games. Nothing was sent.")
        return
    if not config.KALSHI_DEMO_KEY_ID:
        raise SystemExit("Set KALSHI_DEMO_KEY_ID and KALSHI_DEMO_KEY_PATH first (see README), or use --dry")
    client = kalshi_client.DemoClient(config.KALSHI_DEMO_KEY_ID, config.KALSHI_DEMO_KEY_PATH)
    om = OrderManager(client, budget=StratConfig().event_budget)
    print(f"DEMO site only: {kalshi_client.DEMO_HOST}. Ctrl-C or a {config.STOP_FILE} file stops it.")

    def terminate(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)
    trade(om, lambda snap: plan(vendor, snap, con, a.max), a.passes, a.interval)


if __name__ == "__main__":
    main()
