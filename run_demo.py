"""Run the bot with real order handling on Kalshi's DEMO site (mock money).

  python run_demo.py --dry --practice     show what it would do; no key, sends nothing
  python run_demo.py --practice           trade corners on the demo site, made-up odds
  python run_demo.py --practice --nfl     the same on NFL anytime touchdowns
  python run_demo.py                      real odds (set ODDS_VENDOR=sportsgameodds)

  python run_demo.py --paper              real prices, simulated fills, no key needed;
                                          add --nfl for player markets, or --soccer
                                          for goalscorers and corners
  python run_demo.py --paper --soccer --kalshi-only     no sportsbook odds needed: priced
                                          from Kalshi's own middle price
  python run_demo.py --universal          paper trading on every sport and market in
                                          config.yaml; narrow it with --leagues NFL,NBA
  python run_demo.py --report             what paper trading has made so far

  --min-edge C      least edge after fees, in cents (default 0.25 on anytime touchdowns, 1 elsewhere)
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
import hashlib
import json
import os
import signal
import tempfile
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

try:
    import fcntl
except ImportError:                                  # Windows has no fcntl
    fcntl = None

import alerts
import config
import kalshi_client
import kalshi_markets
import paper
import recorder
import stream
import tape
import webhooks
from audit import open_db, run_audit_pass
from book import depth_from_api
from guard import Guard, cap_account
from kalshi_markets import BASES, LiveKalshiMarkets, _get
from mapping import match_markets
from order_manager import OrderManager, Snapshot, ticker_game
from quoting import Config as StratConfig
import top_of_book
from vendor_adapter import get_vendor_adapter


# the choices replay.py needs to run a recorded session the same way
RUN_ARGS = ("nfl", "soccer", "kalshi_only", "universal", "leagues", "interval", "open_hours", "max", "min_edge")


class Stop(Exception):
    """A reason to pull everything and exit."""


def strategy() -> StratConfig:
    return StratConfig(min_edge=config.TOP_MIN_EDGE, blend=True)


def in_line(places: dict) -> str:
    return (f"{places['first']} first in line, {places['tied']} tied for first"
            + (f", {places['out']} left out (no room to be first within our limits)" if places["out"] else "")
            + (f", {places['unfunded']} more good lines the game's limit can't cover" if places.get("unfunded") else ""))


def why_nothing(by_type: dict) -> str:
    """The commonest reason lines weren't priced, from audit.run_audit_pass's counts."""
    why: dict[str, int] = {}
    for st in by_type.values():
        for reason, n in st["skipped"].items():
            why[reason] = why.get(reason, 0) + n
    top = max(why, key=why.get, default="")
    return f"{top} ({why[top]} lines)" if top else "no line has enough edge"


def only_copy(account: str):
    """Refuse to start while another copy trades the same account on this computer: each
    would cancel the other's orders. The lock goes away by itself if a copy crashes."""
    if fcntl is None:                                # Windows
        return None
    name = hashlib.sha256(account.encode()).hexdigest()[:16]
    f = open(os.path.join(tempfile.gettempdir(), f"kalshi-bot-{name}.lock"), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise SystemExit("Another copy of the bot is already running on this account. Stop it "
                         "first (Ctrl-C in its window), then start again.")
    return f                                         # keep it: closing the file lets go


def plan(vendor, snap: Snapshot, con, env: str = "demo", keep=None) -> tuple[list, dict]:
    """One pricing pass on the demo (paper: real) site's markets -> (the orders we want, before
    top_of_book.py moves them to the front of the line; every line's odds, for guard.py).
    keep: a recorder.Recorder to save the raw prices with."""
    demo = LiveKalshiMarkets(env=env, verbose=False)
    if getattr(vendor, "uses_kalshi", False):        # kalshi_only.py: no second site to ask
        kalshi = demo.fetch()
        markets, quotes = vendor.quotes_from(kalshi, demo.books)
    else:
        with ThreadPoolExecutor(2) as pool:          # two different sites: no need to queue
            k, v = pool.submit(demo.fetch), pool.submit(vendor.fetch)
            kalshi, (markets, quotes) = k.result(), v.result()
    if keep:
        keep.tops(kalshi, demo.books)
        keep.odds(markets, quotes)
    desired: list = []
    odds: dict = {}
    st = run_audit_pass(match_markets(kalshi, markets), kalshi, quotes, strategy(), con,
                   fees_by_ticker=demo.fees, vendor_markets=markets, books=demo.books,
                   filled=snap.filled, risk_used=snap.risk, desired=desired, odds=odds)
    if getattr(vendor, "uses_kalshi", False):
        desired = vendor.make_room(desired)
    if not desired:
        print("        nothing to post: " + why_nothing(st))
    return desired, odds


def public_depths(tickers: list[str]) -> dict:
    """Demo order books without a key, for --dry."""
    out = {}
    for i in range(0, len(tickers), 100):
        q = urllib.parse.urlencode({"tickers": tickers[i:i + 100]}, doseq=True)
        for b in _get(f"{BASES['demo']}/markets/orderbooks?{q}")["orderbooks"]:
            out[b["ticker"]] = depth_from_api(b["orderbook_fp"])
    return out


def which_books(base: list, snap: Snapshot, looked: dict[str, float]) -> list[str]:
    """The books to read on a quick check. Kalshi gives 100 per request, and a busy Sunday
    has 600 lines worth quoting: reading them all takes longer than the gap between checks.
    So: every line we have an order on, every time, and the rest in turns, longest wait first."""
    ours = [d.ticker for d in base if d.ticker in snap.resting]
    rest = sorted((d.ticker for d in base if d.ticker not in snap.resting), key=lambda t: looked.get(t, 0))
    room = -len(ours) % 100
    return ours + rest[:room if room >= 25 else room + 100]


def dropped(om: OrderManager, before: list, after: list, code: str) -> list:
    left = {d.ticker for d in after}
    om.why.update({d.ticker: code for d in before if d.ticker not in left})
    return after


def step(om: OrderManager, guard: Guard, base: list, filled_at_plan: dict,
         max_contracts: int | None = None, looked: dict[str, float] | None = None):
    """One quick check: read fills and order books, pull any game that looks like news
    just broke, then put the rest where they should be now.
    looked: ticker -> when its book was last read; given, only which_books() are read, and
    a line whose book wasn't read gets no new order this time."""
    snap = om.sync()
    ask = [d.ticker for d in base] if looked is None else which_books(base, snap, looked)
    depths = om.client.depths(ask) if ask else {}
    if looked is not None:
        looked.update(dict.fromkeys(ask, om.clock()))
    for game, why in om.pulled_by_kalshi.items():
        guard.pause(game, why, code="KALSHI_PULLED")
    om.pulled_by_kalshi.clear()
    guard.watch_fills(snap, ticker_game)
    guard.watch_books(base, depths, snap)
    if om.pull(guard.alarms() | set(om.halted), snap, guard.code | om.codes):
        snap = om.sync()                             # it may have filled on the way out
        guard.watch_fills(snap, ticker_game)
    ok, back = guard.allowed(base)
    for game in back:
        om.reset_group(game)
    may = {d.ticker for d in ok}
    om.why = om.unpriced | {d.ticker: guard.reason(d) for d in base if d.ticker not in may}
    if looked is not None:
        ok = [d for d in ok if d.ticker in depths]
    if config.MIN_LIFE_S:                            # it would be pulled again before it could reach the front
        oldest = om.clock() - config.MAX_QUOTE_AGE_S + config.MIN_LIFE_S
        ok = dropped(om, ok, [d for d in ok if d.ticker in snap.resting or d.odds_ts >= oldest], "STALE_FEED")
    want, places = top_of_book.target(ok, filled_at_plan, snap, depths, max_contracts, om.budget, om.shares, om.why)
    if om.check:                                     # no line priced against its neighbours
        want = dropped(om, want, om.check(want), "LADDER_ORDER")
    want = dropped(om, want, cap_account(want, snap.in_use, om.account_cap), "ACCOUNT_LIMIT")
    return snap, om.reconcile(want, snap, depths), places


def trade(om: OrderManager, make_plan, passes: int | None, interval: float,
          sleep=time.sleep, stop_file: str = "", max_contracts: int | None = None, live=None, phone=None, watcher=None) -> str:
    """A pricing pass every `interval` seconds, and a quick check (step) every
    config.BOOK_SECONDS in between, or with live order books (a stream.BookStream) as soon
    as something moves. Always ends by cancelling our orders.
    make_plan(snap) -> (orders, odds), see plan(). phone: alerts.Alerts.
    watcher: webhooks.Watcher."""
    stop_file = stop_file or config.STOP_FILE
    cfg = StratConfig()
    guard = Guard(om.budget, om.clock, om._event)
    phone = phone or alerts.Alerts()
    failed, n, start_equity, why, base, wanted = 0, 0, 0.0, "finished", [], True
    try:
        while passes is None or n < passes:
            n += 1
            if os.path.exists(stop_file):
                raise Stop(f"found {stop_file} file")
            started, looked = om.clock(), {}
            try:
                equity = om.client.equity()
                start_equity = max(om.day_start(equity), start_equity or equity)
                if equity < start_equity * (1 - config.MAX_DAILY_LOSS):
                    raise Stop(f"equity fell from ${start_equity:,.2f} to ${equity:,.2f} today; "
                               f"the daily limit is {config.MAX_DAILY_LOSS:.0%}")
                om.account_cap = min(min(cfg.bankroll, equity) * (1 - cfg.reserve_frac), om.max_deployed)
                snap = om.sync()
                filled_at_plan = snap.filled
                last, (base, odds) = base, make_plan(snap)
                guard.watch_odds(odds, last)
                snap, did, places = step(om, guard, base, filled_at_plan, max_contracts)
                phone.alive()
                if watcher:
                    watcher.look(guard)
                om.log(f"pass {n}: equity ${equity:,.2f}, " + ", ".join(f"{v} {k}" for k, v in did.items()))
                if base:
                    om.log("        " + in_line(places)
                           + (f"; paused: {guard.summary()}" if guard.paused else ""))
                if snap.filled:
                    om.log(f"        holding {sum(snap.filled.values()):g} contracts on {len(snap.filled)} "
                           f"lines; most at risk in one game ${max(snap.risk.values(), default=0):,.2f}, "
                           f"${snap.in_use:,.2f} in all (limit ${om.account_cap:,.2f})")
                if passes is None or n < passes:
                    due = started + interval                     # slow checks don't delay fresh odds
                    checked = om.clock()
                    while live and om.clock() < due and not os.path.exists(stop_file):
                        moved = live.wait(min(1.0, max(0.0, due - om.clock())))
                        if base and (moved or om.clock() - checked >= config.BOOK_SECONDS):
                            step(om, guard, base, filled_at_plan, max_contracts)
                            checked = om.clock()
                            sleep(config.STREAM_GAP_S)
                    for second in range(1, 0 if live else max(1, int(interval)) + 1):
                        if os.path.exists(stop_file) or om.clock() >= due:
                            break                                # notices STOP within a second
                        sleep(1)
                        if base and second % config.BOOK_SECONDS == 0 and second < interval:
                            step(om, guard, base, filled_at_plan, max_contracts, looked)
                failed = 0
            except Stop:
                raise
            except Exception as e:                   # odds or exchange trouble: go flat, retry
                failed += 1
                om.log(f"pass {n} failed ({type(e).__name__}: {e}); pulling all orders")
                om.cancel_all(sleep=sleep, reason="PASS_FAILED")
                if failed >= config.MAX_FAILED_PASSES:
                    raise Stop(f"{failed} failed passes in a row")
                sleep(min(interval, 10))
    except Stop as e:
        why = str(e)
        wanted = why == f"found {stop_file} file"
    except KeyboardInterrupt:
        why = "Ctrl-C"
    finally:
        om.log(f"stopping: {why}. Cancelling our orders...")
        left = om.cancel_all(sleep=sleep)
        om.drop_groups()
        om.log("all our orders are gone" if not left else
               f"WARNING: {left} may still be resting. They expire within "
               f"{config.ORDER_TTL_S // 60} minutes; check https://demo.kalshi.co")
        phone.stopped(why, wanted, left)
        if watcher:
            watcher.stopped(why, wanted, left)
    return why


def phone_alerts(log=print) -> alerts.Alerts:
    name = alerts.channel()
    log("Phone alert if this stops: on." if name else
        "Phone alert if this stops: off. Turn it on with: python alerts.py")
    return alerts.Alerts(name)


def terminate(*_):
    raise KeyboardInterrupt


def settings_code(*extra) -> str:
    """Short code for every setting that changes what we trade."""
    values = {k: getattr(config, k) for k in config.POLICY_SETTINGS}
    text = json.dumps([values, dataclasses.asdict(strategy()), extra], sort_keys=True,
                      default=lambda v: sorted(v) if isinstance(v, (set, frozenset)) else str(v))
    return hashlib.sha256(text.encode()).hexdigest()[:6]


def rules(a) -> str:
    """What paper results are filed under, so different pricing rules never mix."""
    if a.practice:
        return "practice"
    return f"{market_rules(a)}, settings {settings_code(a.max)}"


def market_rules(a) -> str:
    if a.universal:
        return f"any-sport engine ({', '.join(a.leagues or ['all leagues'])}), config.yaml {a.settings_code}"
    if a.kalshi_only:
        return f"Kalshi's own prices only, soccer goalscorers and corners, {config.BLEND_MIN_EDGE * 100:g}c floor"
    if a.soccer:
        return (f"{config.VENDOR}, goalscorers half Kalshi half FanDuel, {config.BLEND_MIN_EDGE * 100:g}c floor; "
                f"corners FanDuel, {config.TOP_MIN_EDGE * 100:g}c floor")
    if a.nfl:
        return f"{config.VENDOR}, NFL player markets, half Kalshi half FanDuel, {config.BLEND_MIN_EDGE * 100:g}c floor"
    return f"{config.VENDOR}, corners, {config.TOP_MIN_EDGE * 100:g}c floor, sized by edge"


def paper_parts(vendor, con, a, ledger, orders_db: str, clock=time.time, sleep=time.sleep, log=print, **ex_args):
    """Everything a paper run is made of: (exchange, order manager, make_plan). replay.py builds
    the same parts around a recorded session and its clock."""
    cfg = StratConfig()
    ex = paper.PaperExchange(ledger, cfg.bankroll, rules(a), clock=clock, **ex_args)
    om = OrderManager(kalshi_client.DemoClient("paper", "", transport=ex, sleep=sleep), orders_db, clock=clock,
                      budget=cfg.event_budget, log=log)
    quit_on = paper.given_up(ledger, rules(a))
    for s, why in quit_on.items():
        log(f"Not trading {s} any more: {why} (config.QUIT_GAMES)")
    if a.universal:
        money = vendor.cfg["capital"]
        om.check, om.book_risk = vendor.hold_together, vendor.book_risk
        om.budget, om.max_deployed = money["max_event_worst_case_loss"], money["max_total_capital_deployed"]

    def make_plan(snap):
        if a.universal:
            base, odds = vendor.plan(keep=ex.recorder)
            om.halted, om.codes, om.unpriced, om.shares = vendor.halted, vendor.codes, vendor.why, vendor.shares
            om.record_states(vendor.changes)
            vendor.changes.clear()
            log("        " + vendor.summary())
        else:
            base, odds = plan(vendor, snap, con, env="prod", keep=ex.recorder)
        base = [d for d in base if d.ticker.split("-")[0] not in quit_on]
        ex.note(base, odds, vendor.tags if a.universal else None)
        return base, odds
    return ex, om, make_plan


def start_tape(vendor, a) -> None:
    """Record the session, unless it's switched off or its odds are made up."""
    cfg = vendor.cfg if a.universal else {}
    if config.TAPE_DIR == "off" or a.practice or cfg and not cfg["execution"]["record"]:
        return
    name = "universal" if a.universal else "nfl" if a.nfl else "soccer" if a.soccer else "corners"
    saved = tape.start(config.TAPE_DIR, name, {
        "args": {k: v for k, v in vars(a).items() if k in RUN_ARGS}, "config": cfg, "vendor": config.VENDOR,
        "settings": settings_code(a.max)})
    print(f"Recording this session to {saved.path}. Run it again later with: python replay.py {saved.path}")


def run_paper(vendor, con, a) -> None:
    """The same loop on Kalshi's real market data, filling from its real trades."""
    lock = only_copy("paper " + os.getcwd())         # noqa: F841  held until we exit
    ledger, cfg = paper.Ledger(), StratConfig()
    ex, om, make_plan = paper_parts(vendor, con, a, ledger, "paper_orders.sqlite")
    if config.RECORD_FILE != "off":
        ex.recorder = recorder.Recorder()
    start_tape(vendor, a)
    watcher = webhooks.Watcher(webhooks.Webhooks(), om, ledger)
    kalshi_markets.FAILED = watcher.api_failed
    print(f"PAPER TRADING: real prices, a pretend ${cfg.bankroll:,.0f}. Nothing is sent to Kalshi. "
          f"Ctrl-C or a {config.STOP_FILE} file stops it.")
    ex.stream = stream.connect("prod", config.KALSHI_READ_KEY_ID, config.KALSHI_READ_KEY_PATH)
    signal.signal(signal.SIGTERM, terminate)
    trade(om, make_plan, a.passes, a.interval, max_contracts=a.max, live=ex.stream, phone=phone_alerts(),
          watcher=watcher)
    print("Reading the last real trades (up to a minute; Ctrl-C to skip)...")
    try:
        complete = ex.finish()
        if tape.CURRENT:
            tape.CURRENT.last_volumes(_get, BASES["prod"])
    except KeyboardInterrupt:
        complete = False
    except OSError:                                  # only the volumes can raise it: a first replay asks again
        pass
    tape.stop()
    if not complete:
        print("Couldn't read the last few trades, so a fill or two may be missing.")
    print("\n" + paper.report(ledger) + "\n\nWhere the fills came from and how they aged: python markout.py")


def choose(a, cfg: dict | None = None):
    """The odds source these options ask for, with config set up to match. cfg: config.yaml's
    settings, if not the file's."""
    if a.min_edge is not None:
        config.TOP_MIN_EDGE = config.BLEND_MIN_EDGE = a.min_edge / 100
    if a.open_hours:
        config.QUOTE_OPEN_HOURS_BEFORE_START = a.open_hours
    config.VENDOR_HOURS_AHEAD = config.QUOTE_OPEN_HOURS_BEFORE_START
    if a.nfl:
        config.KALSHI_SERIES = {t: config.ALL_SERIES[t] for t in config.NFL_TYPES}
    elif a.soccer:
        config.KALSHI_SERIES = {t: config.ALL_SERIES[t] for t in config.SOCCER_TYPES}
    if a.universal:
        import settings
        import universal
        cfg = cfg or settings.load()
        a.settings_code = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:6]
        if a.open_hours:
            cfg["safety"]["open_hours"] = a.open_hours
        vendor = universal.Universal(cfg, a.leagues, clock=time.time)    # named here so replay.py's clock is used
    elif a.practice:
        import practice
        vendor = practice.PracticeOdds(nfl=a.nfl)
        if a.nfl:
            config.KALSHI_SERIES = practice.NFL_SERIES
            config.FD_JUICE = {"nfl_attd": practice.NFL_JUICE}
            config.KALSHI_WEIGHT = {}                # made-up odds: nothing to mix
        print("PRACTICE ODDS: made up from Kalshi's own prices. Results say nothing about profit.")
    elif a.kalshi_only:
        import kalshi_only
        vendor = kalshi_only.KalshiOnly()
        config.KALSHI_WEIGHT = dict.fromkeys(config.SOCCER_TYPES, 1.0)
        print("KALSHI PRICES ONLY: no sportsbook to check them against.")
    elif config.VENDOR == "mock":
        raise SystemExit("Choose odds: --practice, or set ODDS_VENDOR=sportsgameodds")
    else:
        vendor = get_vendor_adapter(config.VENDOR)
    return vendor


def main() -> None:
    ap = argparse.ArgumentParser(description="Kalshi DEMO order runner",
                                 epilog="Stop with Ctrl-C or a file called STOP.")
    ap.add_argument("--dry", action="store_true", help="plan only: no key, sends nothing")
    ap.add_argument("--practice", action="store_true", help="made-up FanDuel odds")
    ap.add_argument("--paper", action="store_true", help="real market data, simulated fills")
    ap.add_argument("--report", action="store_true", help="show paper trading results")
    ap.add_argument("--nfl", action="store_true", help="NFL player markets (touchdowns, catches, yards) instead of soccer corners")
    ap.add_argument("--soccer", action="store_true", help="soccer goalscorers and corners")
    ap.add_argument("--kalshi-only", action="store_true",
                    help="with --paper --soccer: price from Kalshi alone, no sportsbook odds")
    ap.add_argument("--universal", action="store_true",
                    help="with --paper: every sport and market listed in config.yaml")
    ap.add_argument("--leagues", type=lambda s: s.upper().split(","), help="with --universal: only these, e.g. NBA,NHL")
    ap.add_argument("--passes", type=int)
    ap.add_argument("--interval", type=float, default=config.DEMO_LOOP_SECONDS)
    ap.add_argument("--open-hours", type=float)
    ap.add_argument("--max", type=int, help="most contracts per line, filled ones included")
    ap.add_argument("--min-edge", type=float, metavar="CENTS",
                    help=f"least edge after fees (default {config.BLEND_MIN_EDGE * 100:g} on anytime "
                         f"touchdowns, {config.TOP_MIN_EDGE * 100:g} elsewhere)")
    a = ap.parse_args()
    if a.dry and a.paper:
        ap.error("--dry shows the plan once, --paper keeps trading: choose one")
    if a.nfl and a.soccer:
        ap.error("--nfl and --soccer are separate runs: choose one")
    if a.kalshi_only and not (a.soccer and (a.paper or a.dry)) or a.kalshi_only and a.practice:
        ap.error("--kalshi-only goes with --paper --soccer")
    if a.universal and (a.dry or a.practice or a.nfl or a.soccer or a.kalshi_only):
        ap.error("--universal goes with --paper alone (add --leagues to narrow it)")
    a.paper = a.paper or a.universal                 # config.yaml's execution.mode: only shadow exists
    if a.leagues and not a.universal:
        ap.error("--leagues goes with --universal")
    if a.soccer and a.practice:
        ap.error("--practice covers corners or --nfl; for goalscorers use --paper --soccer")
    if a.report:
        ledger = paper.Ledger()
        try:
            paper.PaperExchange(ledger, 0).settle_finished(force=True)
        except OSError as e:
            print(f"Couldn't look up new results ({e}); showing what's saved.")
        print(paper.report(ledger))
        return
    vendor = choose(a)
    con = open_db("paper_audit.sqlite" if a.paper else "demo_audit.sqlite")

    if a.dry:
        try:
            base, _ = plan(vendor, Snapshot(), con)
            depths = public_depths([d.ticker for d in base])
        except OSError as e:                         # includes HTTP errors and no internet
            raise SystemExit(f"Couldn't read prices ({e}). Wait a minute and run it again.")
        want, places = top_of_book.target(base, {}, Snapshot(), depths, a.max,
                                          StratConfig().event_budget)
        normal = {d.ticker: d for d in base}
        for d in sorted(want, key=lambda d: d.ticker):
            top, was = depths[d.ticker].side(d.side), normal[d.ticker]
            print(f"  would rest {d.side.upper()} {d.price_cents}c x{d.contracts:<5d} {d.ticker}  risk "
                  f"${d.risk:,.0f}, book {top.bid}/{top.ask}, our range {was.price_cents}-"
                  f"{max(was.max_price_cents, was.price_cents)}c: {d.note}")
        print(f"{len(want)} orders on {len({d.game for d in want})} games: "
              + in_line(places) + ". Nothing was sent.")
        return
    if a.paper:
        run_paper(vendor, con, a)
        return
    if not config.KALSHI_DEMO_KEY_ID:
        raise SystemExit("Set KALSHI_DEMO_KEY_ID and KALSHI_DEMO_KEY_PATH first (see README), or use --dry")
    lock = only_copy("demo " + config.KALSHI_DEMO_KEY_ID)    # noqa: F841  held until we exit
    client = kalshi_client.DemoClient(config.KALSHI_DEMO_KEY_ID, config.KALSHI_DEMO_KEY_PATH)
    om = OrderManager(client, budget=StratConfig().event_budget)
    print(f"DEMO site only: {kalshi_client.DEMO_HOST}. Ctrl-C or a {config.STOP_FILE} file stops it.")

    client.stream = stream.connect("demo", config.KALSHI_DEMO_KEY_ID, config.KALSHI_DEMO_KEY_PATH)
    signal.signal(signal.SIGTERM, terminate)
    trade(om, lambda snap: plan(vendor, snap, con), a.passes, a.interval, max_contracts=a.max,
          live=client.stream, phone=phone_alerts(), watcher=webhooks.Watcher(webhooks.Webhooks(), om))


if __name__ == "__main__":
    main()
