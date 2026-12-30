"""Learn which Kalshi sports markets pay whoever rests at the top of the book.

    python scout.py KXNBAPTS KXNHLTOTAL --games 30   # study these series
    python scout.py                                  # study every series in config.SCOUT_SERIES
    python scout.py --report                         # what we know so far

Read-only and needs no key. For each finished game it takes every real trade in the
last hour before the start and asks: what did the person whose resting order was hit
make or lose, against the middle price just before the start? That is the bot's whole
business, so a series where it is reliably above zero is one worth quoting.

Guards against fooling ourselves:
  - Lines are drawn by lot from all that traded, not picked for being busy: busy lines
    are often busy because of what happened later, which skews the answer.
  - The start time is checked: prices must move much more after it than before. If they
    don't, "before the start" may really be mid-game, and the game is thrown out.
  - The range comes from whole games, since lines in one game move together, and it is
    widened for how many series were tried (the best of 30 coins looks lucky).
"""
from __future__ import annotations

import argparse
import collections
import random
import sqlite3
import statistics
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor

import config
from kalshi_markets import BASES, _get, kickoff_ts

DB = "knowledge.sqlite"
BASE = BASES["prod"]
WINDOW_S = 3600            # study the last hour...
STOP_S = 120               # ...up to 2 minutes before the start, when the bot pulls out
AFTER_S = 1800             # and look half an hour past it, to check the start time
MAX_SPREAD = 0.10          # a closing price needs buyers and sellers this close
START_RATIO = 1.5          # prices must move this much more after the start than before
MAKER_RATE = 0.0175        # Kalshi's resting-order fee rate, where a series has one


def patient(url):
    """Wait out Kalshi's limit on how fast one address may ask."""
    for wait in (5, 15, 30, 60, None):
        try:
            return _get(url)
        except urllib.error.HTTPError as e:
            if e.code != 429 or wait is None:
                raise
            time.sleep(wait)


# ----------------------------------------------------------------- the maths
def mids(candles):
    """[(end time, middle, spread)] for the minutes with both a buyer and a seller."""
    out = []
    for c in candles:
        b = (c.get("yes_bid") or {}).get("close_dollars")
        a = (c.get("yes_ask") or {}).get("close_dollars")
        if a is not None and b is not None and 0 < float(b) < float(a) < 1:
            out.append((c["end_period_ts"], (float(a) + float(b)) / 2, float(a) - float(b)))
    return out


def closing(m, start):
    """The last clear middle price before we would pull out, or None."""
    before = [x for x in m if start - WINDOW_S - 60 <= x[0] <= start - STOP_S + 60 and x[2] <= MAX_SPREAD + 1e-9]
    return before[-1][1] if before else None


def restlessness(m, a, b):
    """(total price movement, minutes watched) between two times."""
    x = [v for t, v, _ in m if a <= t <= b]
    return sum(abs(q - p) for p, q in zip(x, x[1:])), len(x)


def maker_result(trades, close, result, rate):
    """Totals for whoever was resting, split by the side they were on.
    {"over": they sold the over (a buyer hit them), "under": they bought it}"""
    out = {s: [0.0, 0.0, 0.0] for s in ("over", "under")}     # contracts, edge $, final $
    for taker, yes_px, n in trades:
        sign, s = (1, "over") if taker == "yes" else (-1, "under")
        fee = rate * yes_px * (1 - yes_px)
        out[s][0] += n
        out[s][1] += n * (sign * (yes_px - close) - fee)
        if result in ("yes", "no"):
            out[s][2] += n * (sign * (yes_px - (result == "yes")) - fee)
    return out


def verdict(games, tried=1, seed=7):
    """games: [(contracts, edge $)]. (cents each, low, high, label). The range is widened
    for the number of series tried, so one lucky series among many doesn't pass."""
    q = sum(g[0] for g in games)
    if not q or len(games) < 2:
        return 0.0, 0.0, 0.0, "not enough games"
    rng = random.Random(seed)
    boots = []
    for _ in range(4000):
        s = rng.choices(games, k=len(games))
        n = sum(g[0] for g in s)
        boots.append(100 * sum(g[1] for g in s) / n if n else 0.0)
    boots.sort()
    tail = 0.025 / max(1, tried)
    lo, hi = boots[int(tail * 4000)], boots[min(3999, int((1 - tail) * 4000))]
    edge = 100 * sum(g[1] for g in games) / q
    label = ("not enough games" if len(games) < config.SCOUT_MIN_GAMES else
             "pays" if lo > 0 else "loses" if hi < 0 else "unproven")
    return edge, lo, hi, label


# --------------------------------------------------------------------- data
def study(event, rate, pool):
    """One finished game -> a row for the table, or None if there's nothing to learn."""
    ms = [m for m in event.get("markets", []) if float(m.get("volume_fp") or 0) > 0]
    starts = [k for k in map(kickoff_ts, ms) if k]
    if not starts:
        return None
    start = min(starts)
    candles = {}
    for i in range(0, len(ms), 100):
        d = patient(f"{BASE}/markets/candlesticks?period_interval=1&include_latest_before_start=true"
                    f"&start_ts={int(start - WINDOW_S)}&end_ts={int(start + AFTER_S)}"
                    "&market_tickers=" + ",".join(m["ticker"] for m in ms[i:i + 100]))
        candles.update({x["market_ticker"]: x.get("candlesticks") or [] for x in d.get("markets", [])})
    todo, before, after = [], [0.0, 0], [0.0, 0]
    for m in ms:
        c = candles.get(m["ticker"]) or []
        mm = mids(c)
        for box, a, b in ((before, start - WINDOW_S, start - STOP_S), (after, start + 300, start + AFTER_S)):
            moved, n = restlessness(mm, a, b)
            box[0] += moved
            box[1] += n
        close = closing(mm, start)
        traded = sum(float(x.get("volume_fp") or 0) for x in c
                     if start - WINDOW_S < x["end_period_ts"] <= start - STOP_S)
        if close is not None and traded > 0:
            todo.append((m, close))
    listed = len(todo)
    if listed > config.SCOUT_LINES:       # picked by lot, so what happened later can't steer it
        todo = random.Random(event["event_ticker"]).sample(todo, config.SCOUT_LINES)
    # movement per game, not per minute: quiet minutes have no candle at all
    calm = before[0] / (WINDOW_S - STOP_S)
    busy = after[0] / (AFTER_S - 300)
    good_start = busy > START_RATIO * calm

    def read(job):
        m, close = job
        d = patient(f"{BASE}/markets/trades?ticker={m['ticker']}&limit=1000"
                    f"&min_ts={int(start - WINDOW_S)}&max_ts={int(start - STOP_S)}")
        t = [(x.get("taker_outcome_side") or x.get("taker_side"), float(x["yes_price_dollars"]),
              float(x["count_fp"])) for x in d.get("trades", []) if not x.get("is_block_trade")]
        return maker_result(t, close, m.get("result"), rate)

    tot, lines = {s: [0.0, 0.0, 0.0] for s in ("over", "under")}, []
    for (m, close), r in zip(todo, pool.map(read, todo)):
        for s in tot:
            tot[s] = [a + b for a, b in zip(tot[s], r[s])]
        lines.append((event["event_ticker"], m["ticker"], m.get("floor_strike"), close, m.get("result"),
                      *r["over"], *r["under"]))
    return {"details": lines, "event": event["event_ticker"], "start": start, "lines": listed, "good_start": good_start,
            "calm": calm, "busy": busy, **{f"{s}_{k}": tot[s][i] for s in tot
                                           for i, k in enumerate(("n", "edge", "final"))}}


COLS = ("series", "event", "start", "lines", "good_start", "calm", "busy", "over_n", "over_edge",
        "over_final", "under_n", "under_edge", "under_final")


def open_db(path=DB):
    db = sqlite3.connect(path)
    db.execute(f"create table if not exists games({', '.join(COLS)}, primary key(series, event))")
    db.execute("create table if not exists lines(series, event, ticker primary key, strike real, close real, result, "
               "over_n, over_edge, over_final, under_n, under_edge, under_final)")
    db.execute("create table if not exists series(series primary key, title, fee_type, rate real)")
    return db


def learn(db, series, games, say=print, stop_at=None):
    """Study the newest finished games we haven't seen."""
    info = patient(f"{BASE}/series/{series}")["series"]
    rate = MAKER_RATE * float(info.get("fee_multiplier") or 1) if "maker" in (info.get("fee_type") or "") else 0.0
    db.execute("insert or replace into series values(?,?,?,?)", (series, info.get("title"), info.get("fee_type"), rate))
    seen = {e for e, in db.execute("select event from games where series=?", (series,))}
    ev = patient(f"{BASE}/events?series_ticker={series}&status=settled&limit={min(200, games)}"
                 "&with_nested_markets=true").get("events", [])
    with ThreadPoolExecutor(3) as pool:
        for e in ev:
            if stop_at and time.time() > stop_at:
                break
            if e["event_ticker"] in seen:
                continue
            row = study(e, rate, pool)
            if row:
                row["series"] = series
                db.execute(f"insert or replace into games values({','.join('?' * len(COLS))})",
                           [row[c] for c in COLS])
                db.executemany(f"insert or replace into lines values({','.join('?' * 12)})",
                               [(series, *x) for x in row["details"]])
                db.commit()
    db.commit()


def known(db, tried=None):
    """{series: what we know}, best first."""
    rows = collections.defaultdict(list)
    for r in db.execute(f"select {', '.join(COLS)} from games"):
        rows[r[0]].append(dict(zip(COLS, r)))
    names = {s: (t, rate) for s, t, _, rate in db.execute("select * from series")}
    out = {}
    for s, g in rows.items():
        ok = [x for x in g if x["good_start"] and x["over_n"] + x["under_n"] > 0]
        k = {"title": (names.get(s) or ("", 0))[0], "fee": (names.get(s) or ("", 0))[1],
             "games": len(ok), "bad_start": sum(not x["good_start"] for x in g)}
        for side, f in (("both", ("over", "under")), ("over", ("over",)), ("under", ("under",))):
            z = [(sum(x[a + "_n"] for a in f), sum(x[a + "_edge"] for a in f)) for x in ok]
            k[side] = verdict(z, tried or len(rows))
            k[side + "_n"] = statistics.mean([a for a, _ in z]) if z else 0.0
        out[s] = k
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["both"][1]))


def report(db, say=print):
    K = known(db)
    say(f"What resting at the top earned in the last hour before the start, after fees ({len(K)} series tried)\n")
    say(f"{'series':20s} {'games':>5s} {'contracts':>10s} {'both sides':>11s} {'likely range':>16s} "
        f"{'sell over':>10s} {'buy over':>9s}  verdict")
    for s, k in K.items():
        e, lo, hi, v = k["both"]
        say(f"{s:20s} {k['games']:5d} {k['both_n']:10,.0f} {e:+10.2f}c {lo:+7.2f} to {hi:+5.2f} "
            f"{k['over'][0]:+9.2f}c {k['under'][0]:+8.2f}c  {v}"
            + (f"  ({k['bad_start']} games skipped: start time looks wrong)" if k["bad_start"] else ""))
    return K


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("series", nargs="*")
    ap.add_argument("--games", type=int, default=30, help="newest finished games to study per series")
    ap.add_argument("--minutes", type=float, default=0, help="stop learning after this long (0 = no limit)")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    db = open_db()
    if not a.report:
        stop = time.time() + a.minutes * 60 if a.minutes else None
        for s in a.series or config.SCOUT_SERIES:
            if stop and time.time() > stop:
                break
            t = time.time()
            try:
                learn(db, s, a.games, stop_at=stop)
                print(f"  studied {s} in {time.time() - t:.0f}s", flush=True)
            except Exception as e:                    # one bad series shouldn't lose the rest
                print(f"  {s}: {e}", flush=True)
    report(db)


if __name__ == "__main__":
    main()
