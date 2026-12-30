"""Measure what Kalshi's liquidity rewards would pay us. Read-only: places nothing.

    python rewards.py                      # measure for 30 minutes with a pretend $5,000
    python rewards.py --minutes 240 --cash 5000
    python rewards.py --report             # every run so far

Kalshi pays people for resting orders near the best price on chosen markets
(Liquidity Incentive Program). Each second it scores the order book:

  - Each side counts bids from the best price down until the target size (1,000
    contracts) is reached. Both sides must reach it, or that second pays nothing.
  - The reference price is where the running total first reaches a fifth of the
    target. Bids there or better count in full; each step below multiplies the
    score by the discount (0.5).
  - Your share of each side's score, averaged over both sides, is your share of
    the reward.

It picks pretend orders from the first look at the books, then scores the same
orders on every later look, so the result isn't picked with hindsight. Then it
replays the last two days of real trades to estimate what being filled would
have cost, because that is how reward money is lost.

What it can't know: how rivals would react to us. Being one step ahead takes
most of a side's reward only until someone steps ahead of us.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import sqlite3
import time
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from kalshi_markets import BASES, _get

DB = "rewards.sqlite"
BASE = BASES["prod"]
SIZES = (1000, 5000, 20000)      # contracts to try; the big ones only where a side is cheap
CHEAP = 0.03                     # "cheap" side: this price or less
MAX_EVENT_SHARE = 0.20           # most of the cash in one event (its markets move together)
MIN_PAYOUT = 1.00                # Kalshi pays nothing under $1 per market per period
MIN_HOURS_LEFT = 6               # skip markets about to close: their result may be known


def ts(s: str) -> float:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


# ------------------------------------------------------------- the formula
def score(levels, target, discount, tick, mine=None):
    """(reaches the target?, our share of this side). levels: {price: contracts}."""
    lv = dict(levels)
    if mine:
        lv[mine[0]] = lv.get(mine[0], 0) + mine[1]
    total, ref, q = 0.0, None, []
    for p in sorted(lv, reverse=True):
        total += lv[p]
        q.append(p)
        if ref is None and total >= target / 5:
            ref = p
        if total >= target:
            break
    else:
        return False, 0.0
    pts = {p: discount ** max(0, round((ref - p) / tick)) * lv[p] for p in q}
    if not mine or mine[0] not in pts:
        return True, 0.0
    return True, pts[mine[0]] / sum(pts.values()) * mine[1] / lv[mine[0]]


def pays(book, target, discount, tick, orders):
    """Share of the market's reward for our orders {"yes": (price, size), "no": ...}."""
    (a, x), (b, y) = (score(book[s], target, discount, tick, orders.get(s)) for s in ("yes", "no"))
    return (x + y) / 2 if a and b else 0.0


def plans(book, target, discount, tick):
    """Every plan worth trying: join the best price or go one step ahead, one side or both."""
    best = {s: max(book[s]) if book[s] else None for s in book}
    choices = {}
    for s, o in (("yes", "no"), ("no", "yes")):
        c = [None]
        if best[s] is not None:
            for px in (best[s], round(best[s] + tick, 4)):
                if px + (best[o] or 0) >= 1 - 1e-9:
                    continue                          # would trade right away, not rest
                c += [(px, n) for n in SIZES if n == SIZES[0] or px <= CHEAP]
        choices[s] = c
    got = {s: [(c, *score(book[s], target, discount, tick, c)) for c in choices[s]] for s in book}
    for y, ok_y, share_y in got["yes"]:
        for n, ok_n, share_n in got["no"]:
            if ok_y and ok_n and share_y + share_n > 0 and (not y or not n or y[0] + n[0] < 1 - 1e-9):
                o = {k: v for k, v in (("yes", y), ("no", n)) if v}
                yield o, (share_y + share_n) / 2, sum(p * q for p, q in o.values())


def pick(offers, cash):
    """Best reward per dollar first, one plan per market, limited cash per event."""
    used, left, seen, out = collections.Counter(), cash, set(), []
    for o in sorted(offers, key=lambda o: -o["day"] / max(o["cost"], 1)):
        if o["ticker"] in seen or o["cost"] > left or used[o["event"]] + o["cost"] > cash * MAX_EVENT_SHARE:
            continue
        seen.add(o["ticker"])
        used[o["event"]] += o["cost"]
        left -= o["cost"]
        out.append(o)
    return out


def fill_cost(trades, orders, book, mark):
    """(dollars made or lost, contracts filled, cash spent) if we had rested at the best
    price through these trades and re-posted after each fill, valued at the price now.
    A trade that hits our side happens at that side's best price at the time."""
    pnl = n = cash = 0.0
    for side, (px, size) in orders.items():
        share = size / (size + book[side].get(px, 0))
        now = mark if side == "yes" else 1 - mark
        for taker, yes_px, c, *_ in trades:
            if taker != side:
                q, paid = min(size, c * share), yes_px if side == "yes" else 1 - yes_px
                n += q
                cash += q * paid
                pnl += q * (now - paid)
    return pnl, n, cash


# -------------------------------------------------------------------- data
def chunks(x, n=100):
    return (x[i:i + n] for i in range(0, len(x), n))


def fetch(urls):
    """Several at once, gently: Kalshi limits how fast one address may ask."""
    with ThreadPoolExecutor(2) as pool:
        return list(pool.map(patient, urls))


def patient(url):
    """Kalshi turns away an address that asks too fast; wait it out rather than lose the run."""
    for wait in (15, 30, 60, None):
        try:
            return _get(url)
        except urllib.error.HTTPError as e:
            if e.code != 429 or wait is None:
                raise
            time.sleep(wait)


def books(tickers):
    out = {}
    for d in fetch([BASE + "/markets/orderbooks?" + urllib.parse.urlencode({"tickers": c}, doseq=True)
                    for c in chunks(tickers)]):
        for o in d.get("orderbooks", []):
            b = o.get("orderbook_fp") or {}
            out[o["ticker"]] = {s: {float(p): float(q) for p, q in b.get(f"{s}_dollars") or []}
                                for s in ("yes", "no")}
    return out


def programs():
    out = []
    now = time.time()
    for p in _get(BASE + "/incentive_programs?status=active&type=liquidity&limit=10000")["incentive_programs"]:
        a, b = ts(p["start_date"]), ts(p["end_date"])
        if a <= now < b:
            out.append({"ticker": p["market_ticker"], "event": p.get("event_ticker") or p["market_ticker"],
                        "rate": p["period_reward"] / 1e4 / ((b - a) / 86400),
                        "left": p["period_reward"] / 1e4 * (b - now) / (b - a),
                        "target": float(p["target_size_fp"]), "discount": p["discount_factor_bps"] / 1e4,
                        "end": b})
    return out


def details(tickers):
    out = {}
    for d in fetch([BASE + "/markets?limit=1000&tickers=" + ",".join(c) for c in chunks(tickers)]):
        for m in d.get("markets", []):
            r = m.get("price_ranges") or [{}]
            out[m["ticker"]] = {"title": m.get("title", ""), "close": ts(m["close_time"]),
                                "tick": min(float(x.get("step") or .01) for x in r),
                                "open": m.get("status") in ("active", "open")}
    return out


def recent_trades(ticker, days=2.0):
    out, cur = [], ""
    for _ in range(3):
        d = patient(f"{BASE}/markets/trades?ticker={ticker}&limit=1000&min_ts={int(time.time() - days * 86400)}"
                 + (f"&cursor={cur}" if cur else ""))
        out += [(t.get("taker_outcome_side") or t.get("taker_side"), float(t["yes_price_dollars"]),
                 float(t["count_fp"]), ts(t["created_time"])) for t in d.get("trades", [])]
        cur = d.get("cursor") or ""
        if not cur:
            break
    return out


# --------------------------------------------------------------------- run
def measure(cash, minutes, every, say=print):
    P = programs()
    M = details([p["ticker"] for p in P])
    B = books([p["ticker"] for p in P])
    say(f"{len(P):,} markets pay ${sum(p['rate'] for p in P):,.0f} a day between them. "
        f"Rewards listed now end by {dt.datetime.fromtimestamp(max(p['end'] for p in P)):%b %d %I:%M%p}.")
    offers = {"join": [], "ahead": []}
    live = 0
    for p in P:
        m, b = M.get(p["ticker"]), B.get(p["ticker"])
        if not m or not b or not m["open"] or m["close"] < time.time() + MIN_HOURS_LEFT * 3600:
            continue
        live += all(score(b[s], p["target"], p["discount"], m["tick"])[0] for s in b)
        best = {s: max(b[s], default=0) for s in b}
        for o, share, cost in plans(b, p["target"], p["discount"], m["tick"]):
            if share * p["left"] < MIN_PAYOUT:
                continue
            kind = "ahead" if any(o[s][0] > best[s] + 1e-9 for s in o) else "join"
            row = {**p, **m, "orders": o, "share": share, "cost": cost, "day": share * p["rate"], "book": b}
            offers["ahead"].append(row)
            if kind == "join":
                offers["join"].append(row)
    say(f"{live:,} of them have enough orders on both sides to be paying right now.")
    chosen = {k: pick(v, cash) for k, v in offers.items()}
    tickers = sorted({o["ticker"] for v in chosen.values() for o in v})
    marks = {k: [] for k in chosen}
    start = time.time()
    end, last = start + minutes * 60, B
    while True:
        for k, v in chosen.items():
            marks[k].append(sum(pays(last[o["ticker"]], o["target"], o["discount"], o["tick"], o["orders"])
                                * o["rate"] for o in v if o["ticker"] in last))
        say(f"  {dt.datetime.now():%I:%M%p}  " + "   ".join(f"{k} ${m[-1]:,.0f}/day" for k, m in marks.items()))
        if time.time() + every > end:
            break
        time.sleep(every)
        try:
            last = books(tickers)
        except Exception as e:                        # a missed look is only a missed look
            say(f"  skipped one look ({e})")
    with ThreadPoolExecutor(2) as pool:
        trades = dict(zip(tickers, pool.map(recent_trades, tickers)))
    out = {}
    for k, v in chosen.items():
        pnl = filled = spent = after = after_n = 0.0
        for o in v:
            b = last[o["ticker"]]
            if b["yes"] and b["no"]:
                o["pnl"], o["filled"], c = fill_cost(trades[o["ticker"]], o["orders"], o["book"],
                                                  (max(b["yes"]) + 1 - max(b["no"])) / 2)
                a, n, _ = fill_cost([t for t in trades[o["ticker"]] if t[3] >= start], o["orders"], o["book"],
                                    (max(b["yes"]) + 1 - max(b["no"])) / 2)
                after, after_n = after + a, after_n + n
                pnl += o["pnl"]
                filled += o["filled"]
                spent += c
        later = marks[k][1:] or marks[k]
        out[k] = {"markets": len(v), "cash": sum(o["cost"] for o in v), "first": marks[k][0],
                  "day": sum(later) / len(later), "low": min(later), "looks": len(marks[k]), "hours": (time.time() - start) / 3600,
                  "after": after, "after_contracts": after_n, "each_look": marks[k],
                  "fills_day": pnl / 2, "contracts_day": filled / 2, "spent_day": spent / 2,
                  "top": [{x: o.get(x) for x in ("ticker", "title", "orders", "cost", "day", "pnl", "filled")}
                          for o in sorted(v, key=lambda o: -o["day"])[:12]]}
    return out


def show(r, say=print):
    names = {"join": "Join the best price", "ahead": "Go one step ahead when there's room"}
    for k, x in r.items():
        say(f"\n{names[k]}: {x['markets']} markets, ${x['cash']:,.0f} tied up")
        say(f"  rewards        ${x['day']:8,.2f} a day over {x['looks']} looks "
            f"(first look ${x['first']:,.2f}, lowest ${x['low']:,.2f})")
        say(f"  cost of fills  ${x['fills_day']:8,.2f} a day, {x['contracts_day']:,.0f} contracts "
            f"costing ${x['spent_day']:,.0f} a day (last two days of trades, at today's prices)")
        say(f"  this run       ${x['day'] * x['hours'] / 24:8,.2f} rewards, ${x['after']:,.2f} on "
            f"{x['after_contracts']:,.0f} contracts filled in {x['hours']:.1f} hours")
        say(f"  together       ${x['day'] + x['fills_day']:8,.2f} a day")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cash", type=float, default=5000)
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--every", type=float, default=60, help="seconds between looks")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    db = sqlite3.connect(DB)
    db.execute("create table if not exists runs(at real, cash real, result text)")
    if a.report:
        for at, cash, r in db.execute("select * from runs order by at"):
            print(f"\n=== {dt.datetime.fromtimestamp(at):%b %d %I:%M%p}, pretend ${cash:,.0f}")
            show(json.loads(r))
        return
    print("Measuring only. Nothing is sent to Kalshi.")
    r = measure(a.cash, a.minutes, a.every)
    db.execute("insert into runs values(?,?,?)", (time.time(), a.cash, json.dumps(r)))
    db.commit()
    show(r)


if __name__ == "__main__":
    main()
