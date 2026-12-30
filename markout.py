"""Did we get filled at good prices, or by people who knew more? Run after any session.

  python markout.py                          every breakdown
  python markout.py --by sport,kind          one breakdown
  python markout.py --hours 24               only the last day's fills
  python markout.py --rules universal        only runs whose rules contain this word

For each fill (paper.sqlite), after fees, in cents a contract:
  at fill    what the sportsbooks said it was worth, minus what it cost: the edge we thought we had
  +1m ...    the same with the price that long afterwards, and at kickoff: the edge that was left
  decay      kickoff minus at fill. Well below zero: the people filling us knew something
"kalshi" is the same at kickoff by Kalshi's own middle price: a check that isn't our odds feed.

Then why orders were cancelled and what state games were in (paper_orders.sqlite).
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import time
from collections import Counter, defaultdict

import paper

BUCKETS = ((0, "under 15 min"), (15, "15 to 60 min"), (60, "1 to 3 hours"), (180, "3 to 12 hours"),
           (720, "over 12 hours"))
FEW = 10                         # games. Fewer prove nothing: marked with *


def bucket(r) -> str:
    left = (r["pull_ts"] - r["ts"]) / 60
    return [name for low, name in BUCKETS if left >= low or not low][-1]


BY = {"sport": lambda r: r["sport"] or "?", "kind": lambda r: r["kind"] or "?", "time": bucket,
      "sharps": lambda r: "?" if r["sharps"] is None else f"{r['sharps']} sharp",
      "series": lambda r: r["ticker"].split("-")[0]}
TITLES = {"sport": "sport", "kind": "market type", "time": "time before orders are pulled",
          "sharps": "sharp books behind the price", "series": "Kalshi series"}


def average(rows: list, value) -> float | None:
    """Cents a contract, weighted by contracts."""
    got = [(value(r), r["n"]) for r in rows]
    got = [(v, n) for v, n in got if v is not None]
    return 100 * sum(v * n for v, n in got) / sum(n for _, n in got) if got else None


def numbers(rows: list, marks: dict, minutes: list[float]) -> dict:
    cost = lambda r: r["price"] + r["fee"] / r["n"]
    less = lambda v, r: None if v is None else v - cost(r)
    both = [r for r in rows if None not in (r["fair"], r["close_fair"])]
    return {"fills": len(rows), "contracts": sum(r["n"] for r in rows), "games": len({r["game"] for r in rows}),
            "at fill": average(rows, lambda r: less(r["fair"], r)),
            **{f"+{m:g}m": average(rows, lambda r, m=m: less(marks.get((r["id"], m)), r)) for m in minutes},
            "kickoff": average(rows, lambda r: less(r["close_fair"], r)),
            "decay": average(both, lambda r: r["close_fair"] - r["fair"]),
            "kalshi": average(rows, lambda r: less(r["close_mid"], r))}


def table(groups: dict[str, list], marks: dict, minutes: list[float]) -> list[str]:
    cols = ["at fill", *(f"+{m:g}m" for m in minutes), "kickoff", "decay", "kalshi"]
    out = [f"  {'':26s}{'fills':>6s}{'contracts':>11s}{'games':>7s}" + "".join(f"{c:>9s}" for c in cols)]
    for name, rows in groups.items():
        v = numbers(rows, marks, minutes)
        out.append(f"  {name + ('*' if v['games'] < FEW else ''):26s}{v['fills']:6d}{v['contracts']:11,.0f}{v['games']:7d}"
                   + "".join("        -" if v[c] is None else f"{v[c]:+9.2f}" for c in cols))
    return out


def report(ledger: paper.Ledger, by: list[str], since: float = 0.0, rules: str = "") -> str:
    rows = [r for r in ledger.rows() if r["ts"] >= since and rules in r["odds"] and not r["odds"].startswith("practice")]
    if not rows:
        return "No fills to look at yet."
    marks = {(m["fill"], m["minutes"]): m["fair"] for m in ledger.con.execute("SELECT * FROM marks")}
    minutes = sorted({m for _, m in marks})
    out = ["FILLS: cents a contract after fees, by the sportsbooks' fair price"]
    out += table({"all": rows}, marks, minutes)
    for name in by:
        groups: dict[str, list] = defaultdict(list)
        for r in rows:
            groups[BY[name](r)].append(r)
        order = [n for _, n in BUCKETS] if name == "time" else sorted(groups)
        out += [f"By {TITLES[name]}:"] + table({g: groups[g] for g in order if g in groups}, marks, minutes)
    out.append(f"  * fewer than {FEW} games: too few to mean anything")
    out.append("  decay: how far the sportsbooks' price went from the fill to kickoff, below 0 is against us. "
               "kalshi: what's left by Kalshi's own middle price at kickoff")
    early = sum(r["pull_ts"] > time.time() for r in rows)
    if early:
        out.append(f"  {early} fill{'s' if early > 1 else ''} in games that haven't started: kickoff there means the latest price so far")
    return "\n".join(out)


def orders(path: str, since: float = 0.0) -> str:
    if not os.path.exists(path):
        return ""
    con = sqlite3.connect(path)
    try:
        why = Counter(dict(con.execute("SELECT reason, COUNT(*) FROM order_events WHERE reason != '' AND ts >= ? "
                                       "AND what IN ('cancelled', 'expired') GROUP BY reason", (since,))))
        states = con.execute("SELECT state, COUNT(*), COUNT(DISTINCT game) FROM states WHERE ts >= ? "
                             "GROUP BY state ORDER BY 2 DESC", (since,)).fetchall()
        placed = con.execute("SELECT COUNT(*) FROM order_events WHERE what='placed' AND ts >= ?", (since,)).fetchone()[0]
    except sqlite3.OperationalError:
        return "The order records are from an older version; they fill in from the next run on."
    finally:
        con.close()
    out = [f"ORDERS: {placed:,} placed. Why they came down:"]
    out += [f"  {code:20s}{n:7,}" for code, n in why.most_common()] or ["  none cancelled yet"]
    if states:
        out += ["GAME STATES:"] + [f"  {s:20s}entered {n:,} times, {g:,} games" for s, n, g in states]
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description="Fill quality after a session")
    ap.add_argument("--by", default="sport,kind,time,sharps", help=f"any of {', '.join(BY)}, separated by commas")
    ap.add_argument("--hours", type=float, help="only the last H hours")
    ap.add_argument("--rules", default="", help="only runs whose rules contain this")
    ap.add_argument("--fills", default="paper.sqlite")
    ap.add_argument("--orders", default="paper_orders.sqlite")
    a = ap.parse_args()
    by = [x.strip() for x in a.by.split(",") if x.strip()]
    if set(by) - set(BY):
        ap.error(f"--by takes {', '.join(BY)}")
    since = time.time() - a.hours * 3600 if a.hours else 0.0
    print(report(paper.Ledger(a.fills), by, since, a.rules) if os.path.exists(a.fills) else "No paper fills yet.")
    text = orders(a.orders, since)
    if text:
        print("\n" + text)


if __name__ == "__main__":
    main()
