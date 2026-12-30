"""Runs a recorded session again, as often as you like, with any setting changed.

  python replay.py                                     what has been recorded
  python replay.py tapes/FILE                          run it again as it was
  python replay.py tapes/FILE --set safety.cutoff_s=900
  python replay.py tapes/*.gz --set pricing.target_edge_cents=0.25 --set size.inventory_aversion=3 capital.min_share=1

Each --set is one more run, printed next to the recorded settings: section.key=value is
config.yaml, CAPITALS=value is config.py, and several pairs after one --set go together.
Several recordings are added up.

It is the real bot: same loop, limits, news guard, queue and fee rules. Only the clock and the
network are swapped for the tape (tape.py). Same tape and settings, same result to the cent.
The first replay of a tape asks Kalshi once for every public trade in that window and for the
results, and adds them to the file, so lines we didn't have orders on then can fill now.

What a replay can't know:
  - how others would have answered orders we never placed
  - full order books of lines we weren't following: there it uses Kalshi's best bid and ask from
    the listings, and says how many lines that was
  - prices of leagues or markets that weren't being recorded
"""
from __future__ import annotations

import argparse
import copy
import glob
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
from bisect import bisect_left, bisect_right
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import config
import kalshi_markets
import tape

REAL_TIME, REAL_SLEEP = time.time, time.sleep
BOOK_WAIT_S = 1.5                # a book read just ahead on the tape is the one we're asking for
FRESH_BOOK_S = 30                # a book older than this gives way to a newer listing


# ------------------------------------------------------------------- the recorded world
class Clock:
    """Time that moves only when the bot sleeps or waits for an answer."""

    def __init__(self, start: float, end: float = math.inf):
        self.now, self.end = start, end

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)
        if self.now >= self.end:                     # the tape is over: stop as Ctrl-C would
            self.end = math.inf
            raise KeyboardInterrupt


class World:
    """Answers kalshi_markets._get from a tape, never showing anything before its time."""

    def __init__(self, path: str, clock: Clock, wait_s: float = 15.0):
        self.clock, self.wait_s = clock, wait_s
        self.rows, self.ahead = tape.rows(path), deque()
        self.state: dict[tuple, dict] = {}           # (kind, id) -> items, ids, at, took, fail
        self.items: dict[tuple, dict] = {}           # (kind, id of the thing) -> the thing
        self.books: dict[str, dict] = {}
        self.read: dict[str, float] = {}             # ticker -> when its book was last recorded
        self.sets: dict[int, list] = {}
        self.markets: dict[str, tuple] = {}          # ticker -> (its listing, its series)
        self.trades: dict[str, list] = {}
        self.results: dict[str, float] = {}
        self.missing: set[str] = set()
        self.guessed: set[str] = set()               # lines whose latest book is only the best bid and ask
        self.rough: set[str] = set()                 # ...while we had an order on them
        self.ours = lambda: ()                       # tickers we have orders on, set by run()
        seen: set[str] = set()
        for r in tape.rows(path):                    # what was learned afterwards sits at the end
            if r["k"] == "trades":
                new = [t for t in r["v"] if t["trade_id"] not in seen]
                seen.update(t["trade_id"] for t in new)
                self.trades.setdefault(r["id"], []).extend(new)
            elif r["k"] == "result":
                self.results[r["id"]] = r["v"]
        from paper import trade_time
        self.times, self.volumes = {}, {}
        for t, ts in self.trades.items():
            ts.sort(key=lambda x: (trade_time(x), x["trade_id"]))
            self.times[t] = [trade_time(x) for x in ts]
            total = 0.0
            self.volumes[t] = [0.0] + [total := total + float(x["count_fp"]) for x in ts]

    # ------------------------------------------------------------ the tape
    def _apply(self, r: dict) -> None:
        k, name = r["k"], r.get("id")
        if k in ("odds", "list"):
            for i, note in r["p"].items():
                self.items[k, i] = tape.patch(self.items.get((k, i)), note)
                if k == "list":
                    self.markets.update({m["ticker"]: (m, name) for m in self.items[k, i].get("markets") or []})
            self.state[k, name] = {"ids": r["ids"], "at": r["t"], "took": r.get("took", 0), "fail": ""}
        elif k == "series":
            self.items[k, name] = tape.patch(self.items.get((k, name)), r["p"])
            self.state[k, name] = {"at": r["t"], "fail": ""}
        elif k == "book":
            for t, note in r["p"].items():
                self.books[t] = tape.patch(self.books.get(t), note)
            self.read.update(dict.fromkeys(self.sets[r["s"]], r["t"]))
        elif k == "fail":
            was = self.state.get((r["of"], name), {"ids": [], "took": 0})
            self.state[r["of"], name] = dict(was, at=r["t"], fail=r["e"])

    def _read(self) -> dict | None:
        r = next(self.rows, None)
        if r and r["k"] == "set":                    # only names a group of lines, so knowing it early gives
            self.sets[r["id"]] = r["v"]              # nothing away, and its first reply is recognised
        return r

    def _until(self, when: float) -> None:
        while self.ahead and self.ahead[0]["t"] <= when:
            self._apply(self.ahead.popleft())
        while not self.ahead or self.ahead[-1]["t"] <= when:
            r = self._read()
            if r is None or r["k"] == "about" and self.state:
                return
            if r["k"] in (*tape.AFTER, "about"):
                continue
            if r["t"] <= when and not self.ahead:
                self._apply(r)
            else:
                self.ahead.append(r)

    def _next(self, wanted, window: float) -> dict | None:
        """The next row that fits, if it comes within `window` seconds."""
        limit = self.clock.now + window
        for r in self.ahead:
            if wanted(r):
                return r if r["t"] <= limit else None
        while not self.ahead or self.ahead[-1]["t"] <= limit:
            r = self._read()
            if r is None:
                return None
            if r["k"] in (*tape.AFTER, "about"):
                continue
            self.ahead.append(r)
            if wanted(r):
                return r if r["t"] <= limit else None
        return None

    def _answer(self, kind: str, name: str, window: float) -> dict | None:
        """What the tape says now. A reply that arrives a moment later is waited for, which also
        keeps a replay in step with the recording."""
        asked = self.clock.now
        self._until(asked)
        r = self._next(lambda r: r.get("id") == name and kind in (r["k"], r.get("of")), window)
        if r:
            self._until(r["t"])
        s = self.state.get((kind, name))
        if s is None:
            self.missing.add(f"{kind} {name}")
            return None
        self.clock.now = max(self.clock.now, s["at"], asked + (s.get("took", 0) if s.get("took", 0) > 5 else 0))
        if s["fail"]:
            code = re.search(r"HTTP Error (\d+)", s["fail"])
            raise (urllib.error.HTTPError("", int(code[1]), s["fail"], {}, None) if code
                   else urllib.error.URLError(s["fail"]))
        return s

    # -------------------------------------------------------- the network
    def get(self, url: str, retries: int = 0, timeout: float = 0, headers: dict | None = None) -> dict:
        kind, name, q = tape.source(url)
        if kind in ("odds", "list"):
            s = self._answer(kind, name, self.wait_s)
            things = [self.items[kind, i] for i in s["ids"]] if s else []
            return {"data": things} if kind == "odds" else {"events": things, "cursor": ""}
        if kind == "series":
            if self._answer(kind, name, self.wait_s) is None:
                raise urllib.error.URLError("not recorded")
            return {"series": self.items[kind, name]}
        if kind == "book":
            now = self.clock.now
            self._until(now)
            want = set(q["tickers"])
            r = self._next(lambda r: r["k"] == "book" and not want.isdisjoint(self.sets.get(r["s"], ())), BOOK_WAIT_S)
            if r:
                self._until(r["t"])
                self.clock.now = max(self.clock.now, r["t"])
            out = [{"ticker": t, "orderbook_fp": self._book(t)} for t in q["tickers"]]
            self.rough |= self.guessed & set(self.ours())
            return {"orderbooks": out}
        self._until(self.clock.now)
        if kind == "markets":
            return {"markets": [{"ticker": t, "volume_fp": self._volume(t), "status": "active"}
                                for t in q["tickers"].split(",")]}
        if kind == "trades":
            times = self.times.get(name, [])
            a, b = bisect_left(times, float(q.get("min_ts", 0))), bisect_right(times, self.clock.now)
            return {"trades": self.trades.get(name, [])[a:b], "cursor": ""}
        raise urllib.error.URLError(f"not recorded: {urllib.parse.urlsplit(url).path}")

    def _volume(self, ticker: str) -> float:
        times = self.times.get(ticker, [])
        return self.volumes.get(ticker, [0.0])[bisect_right(times, self.clock.now)]

    def _book(self, ticker: str) -> dict:
        m, series = self.markets.get(ticker, (None, ""))
        listed = self.state.get(("list", series), {}).get("at", 0)
        read, full = self.read.get(ticker, -math.inf), self.books.get(ticker) or {"yes": {}, "no": {}}
        if m and (ticker not in self.books or self.clock.now - read > FRESH_BOOK_S and listed > read):
            num = lambda k: float(m.get(k) or 0)
            yes, ask = num("yes_bid_dollars"), num("yes_ask_dollars")
            no = round(1 - ask, 4) if 0 < ask < 1 else 0.0
            if ticker not in self.books or [yes, no] != [max(map(float, full[s]), default=0.0) for s in ("yes", "no")]:
                self.guessed.add(ticker)             # the best price has moved since we saw the whole book
                return {"yes_dollars": [[yes, num("yes_bid_size_fp")]] if yes else [],
                        "no_dollars": [[no, num("yes_ask_size_fp")]] if no else []}
        self.guessed.discard(ticker)
        return {f"{s}_dollars": list(full[s].items()) for s in ("yes", "no")}


class OneByOne:
    """A thread pool without threads: each job starts when the first did, and we go on when the
    slowest is done. Real threads would make two replays differ."""
    clock: Clock

    def __init__(self, max_workers: int = 1):
        self.workers = max_workers

    def __enter__(self):
        self.start = self.latest = self.clock.now
        return self

    def __exit__(self, *a):
        self.clock.now = max(self.clock.now, self.latest)

    def submit(self, fn, *a):
        if self.workers > 1:
            self.clock.now = self.start
        value = fn(*a)
        self.latest = max(self.latest, self.clock.now)
        return type("Done", (), {"result": lambda me: value})()

    def map(self, fn, things):
        return [self.submit(fn, x).result() for x in things]


@contextmanager
def instead(clock: Clock, world: World):
    """The whole program on the tape's clock and network, then back to normal."""
    import paper                                     # noqa: F401  all loaded now: a module imported later
    import run_demo                                  # noqa: F401  would keep the real network and threads
    import sgo_adapter
    try:
        import universal                             # noqa: F401
    except ImportError:
        pass                                         # no pyyaml: only the other modes can be replayed
    OneByOne.clock = clock
    was, real_get = [], kalshi_markets._get

    def put(owner, name, value):
        was.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)
    try:
        for name, value in (("time", clock.time), ("monotonic", clock.time), ("sleep", clock.sleep)):
            put(time, name, value)
        for m in list(sys.modules.values()):
            if getattr(m, "_get", None) is real_get:
                put(m, "_get", world.get)
            if getattr(m, "ThreadPoolExecutor", None) is ThreadPoolExecutor and m.__name__ in ("run_demo", "universal"):
                put(m, "ThreadPoolExecutor", OneByOne)
        put(config, "SGO_MAX_GAMES", math.inf)
        put(kalshi_markets, "_SERIES_CACHE", {})
        put(kalshi_markets, "_EMPTY", {})
        put(sgo_adapter, "_PLAN", {"leagues": set(), "books": set(), "games": 0})
        yield
    finally:
        for owner, name, value in reversed(was):
            setattr(owner, name, value)


# ------------------------------------------------------------------------ one run
def about(path: str) -> tuple[dict, float, float]:
    """(what the tape says about itself, first moment, last moment)."""
    first, last = None, 0.0
    for r in tape.rows(path):
        first = first or r
        if r["k"] not in tape.AFTER:
            last = r["t"]
    if first is None or first["k"] != "about":
        raise SystemExit(f"{path} is not a recording")
    return first["v"], first["t"], last


def with_defaults(old: dict, new: dict) -> dict:
    """The recording's settings, plus today's value for any that didn't exist then."""
    return {**{k: copy.deepcopy(v) for k, v in new.items() if k not in old},
            **{k: with_defaults(v, new[k]) if isinstance(v, dict) and isinstance(new.get(k), dict) else v
               for k, v in old.items()}}


def change(cfg: dict, key: str, text: str) -> None:
    """Apply 'section.key' = value to cfg, or 'NAME' = value to config.py."""
    try:
        value = json.loads(text)
    except ValueError:
        value = text
    if key.isupper():
        if not hasattr(config, key):
            raise SystemExit(f"config.py has no {key}")
        setattr(config, key, type(getattr(config, key))(value))
        return
    at, *path = cfg, *key.split(".")
    try:
        for part in path[:-1]:
            at = at[int(part)] if isinstance(at, list) else at[part]
        old = at[path[-1]]
    except (KeyError, IndexError, ValueError, TypeError):
        raise SystemExit(f"config.yaml has no setting {key}") from None
    at[path[-1]] = float(value) if isinstance(old, float) and isinstance(value, int) else value


def run(path: str, changes: dict[str, str] | None = None, log=lambda *a: None) -> dict:
    """The session on this tape, once, with these settings."""
    import paper
    import run_demo
    import settings
    from audit import open_db
    said, start, end = about(path)
    a = argparse.Namespace(**{k: None for k in run_demo.RUN_ARGS} | said["args"], paper=True, practice=False)
    cfg = with_defaults(said["config"], settings.load()) if a.universal else {}
    config.VENDOR = said.get("vendor") or config.VENDOR
    config.VENDOR_API_KEY = ""
    for k, v in (changes or {}).items():
        change(cfg, k, v)
    if a.universal:
        try:
            settings.check(cfg)
        except settings.BadSettings as e:
            raise SystemExit(f"That setting can't work: {e}") from None
    clock = Clock(start, end)
    world = World(path, clock, wait_s=min(15.0, max(2.0, a.interval / 4)))
    with instead(clock, world), open(os.devnull, "w") as quiet:
        real, sys.stdout = sys.stdout, quiet
        try:
            ledger = paper.Ledger(":memory:")
            vendor = run_demo.choose(a, cfg)
            now_code = run_demo.settings_code(a.max)     # after choose(), as when it was recorded
            ex, om, make_plan = run_demo.paper_parts(vendor, open_db(":memory:"), a, ledger, ":memory:",
                                                     clock=clock.time, sleep=clock.sleep, log=log, get=world.get)
            world.ours = lambda: [o["ticker"] for o in ex.orders.values() if o["status"] == "resting"]
            why = run_demo.trade(om, make_plan, None, a.interval, sleep=clock.sleep,
                                 stop_file=os.path.join(tempfile.gettempdir(), "no-such-file"), max_contracts=a.max)
            clock.end = math.inf
            ex.finish(sleep=clock.sleep)
        finally:
            sys.stdout = real
        for t, value in world.results.items():
            ledger.settle(t, value, clock.now)
    events = om.con.execute("SELECT what, reason FROM order_events").fetchall()
    marks = {}
    for m in ledger.con.execute("SELECT * FROM marks"):
        marks.setdefault(m["fill"], {})[f"{m['minutes']:g}"] = [m["mid"], m["fair"]]
    orders = om.con.execute("SELECT COUNT(*) n, SUM(count) size, SUM(filled > 0) hit FROM orders "
                            "WHERE order_id IS NOT NULL").fetchone()
    return {"fills": [dict(r) | {"marks": marks.get(r["id"], {})} for r in ledger.rows()],
            "orders": orders["n"], "size": orders["size"] or 0, "hit": orders["hit"] or 0,
            "reasons": Counter(e["reason"] for e in events if e["what"] in ("cancelled", "expired")),
            "seconds": end - start, "ended": why, "missing": sorted(world.missing), "rough": len(world.rough),
            "same_code": said["settings"] == now_code, "open": sorted({r["ticker"] for r in ledger.rows("payout IS NULL")})}


# ------------------------------------------------------------- finishing a tape
def complete(path: str, say=print) -> None:
    """Ask Kalshi for what the recording couldn't have: every trade in its window, and results."""
    from kalshi_markets import BASES, _get
    said, start, end = about(path)
    if REAL_TIME() - end < 60:
        raise SystemExit("That session is still being recorded, or ended just now. Try again in a minute.")
    first: dict[str, float] = {}
    last: dict[str, float] = {}
    items: dict = {}
    want, full, settled, ended = set(), set(), set(), {}
    for r in tape.rows(path):
        if r["k"] == "list":
            for i, note in r["p"].items():
                items[i] = tape.patch(items.get(i), note)
                for m in items[i].get("markets") or []:
                    last[m["ticker"]] = float(m.get("volume_fp") or 0)
                    first.setdefault(m["ticker"], last[m["ticker"]])
        elif r["k"] == "set":
            want.update(r["v"])
        elif r["k"] == "full":
            full.update(r["v"])
        elif r["k"] == "volumes":
            ended.update(r["v"])
        elif r["k"] == "result":
            settled.add(r["id"])
    want |= {t for t in last if last[t] > first[t]}
    todo = sorted(want - full)
    if todo and not ended:                           # stopped before it could save them: today's will do
        ended = tape.volumes(todo, _get, BASES["prod"])
        tape.add(path, [{"t": end, "k": "volumes", "v": ended}])
    todo = [t for t in todo if t not in ended or ended[t] != first.get(t)]        # the rest never traded
    if todo:
        say(f"First replay of {os.path.basename(path)}: reading Kalshi's trades on {len(todo)} lines "
            f"(about {len(todo) * .2 / 60:.0f} min)...")
    for i in range(0, len(todo), 20):
        new = []
        for t in todo[i:i + 20]:
            cursor = ""
            while True:
                page = _get(f"{BASES['prod']}/markets/trades?" + urllib.parse.urlencode(
                    {"ticker": t, "min_ts": int(start - 30), "max_ts": int(end + 30), "limit": 1000,
                     **({"cursor": cursor} if cursor else {})}))
                if page["trades"]:
                    new.append({"t": end, "k": "trades", "id": t, "v": page["trades"]})
                cursor = page.get("cursor") or ""
                REAL_SLEEP(.1)
                if not cursor:
                    break
        tape.add(path, new + [{"t": end, "k": "full", "v": todo[i:i + 20]}])       # a stop keeps what we have
    left, new = sorted(want - settled), []
    for i in range(0, len(left), 100):
        for m in _get(f"{BASES['prod']}/markets?tickers={','.join(left[i:i + 100])}&limit=100")["markets"]:
            if m["status"] in ("determined", "finalized") and m.get("settlement_value_dollars"):
                new.append({"t": end, "k": "result", "id": m["ticker"], "v": float(m["settlement_value_dollars"])})
        REAL_SLEEP(.1)
    if new:
        tape.add(path, new)


# ------------------------------------------------------------------------ results
def numbers(runs: list[dict]) -> list[tuple[str, str]]:
    fills = [f for r in runs for f in r["fills"]]
    n = sum(f["n"] for f in fills)
    placed, size, hit = (sum(r[k] for r in runs) for k in ("orders", "size", "hit"))

    def avg(value) -> str:
        got = [(value(f), f["n"]) for f in fills]
        got = [(v, k) for v, k in got if v is not None]
        return f"{100 * sum(v * k for v, k in got) / sum(k for _, k in got):+.2f}c" if got else "-"
    minus = lambda x, y: None if None in (x, y) else x - y
    cost = lambda f: f["price"] + f["fee"] / f["n"]
    worth = lambda f: next((f[c] for c in ("payout", "close_mid", "mid") if f[c] is not None), f["price"])
    done = [f for f in fills if f["payout"] is not None]
    return [("Orders placed", f"{placed:,}"),
            ("Orders that got a fill", f"{hit / placed:.1%}" if placed else "-"),
            ("Contracts filled", f"{n:,.0f}"),
            ("  of all contracts offered", f"{n / size:.1%}" if size else "-"),
            ("Paid", f"${sum(f['n'] * cost(f) for f in fills):,.0f}"),
            ("Edge when filled", avg(lambda f: minus(f["fair"], cost(f)))),
            ("Edge at kickoff, sportsbooks", avg(lambda f: minus(f["close_fair"], cost(f)))),
            ("Edge at kickoff, Kalshi", avg(lambda f: minus(f["close_mid"], cost(f)))),
            ("Price against us, 5 min on", avg(lambda f: minus(f["mid"], f["marks"].get("5", [None])[0]))),
            ("Price against us, at kickoff", avg(lambda f: minus(f["mid"], f["close_mid"]))),
            ("Profit at Kalshi's last price", f"${sum(f['n'] * (minus(f['close_mid'] or f['mid'], cost(f)) or 0) for f in fills):+,.2f}"),
            ("Profit, settled games", f"${sum(f['n'] * (worth(f) - cost(f)) for f in done):+,.2f}" if done else "-"),
            ("Fills not settled yet", f"{len(fills) - len(done)}")]


def compare(names: list[str], runs: dict[str, list[dict]]) -> str:
    cols = [numbers(runs[n]) for n in names]
    wide = [max(len(n), 12, *(len(v) for _, v in c)) + 2 for n, c in zip(names, cols)]
    out = [" " * 32 + "".join(f"{n:>{w}s}" for n, w in zip(names, wide))]
    out += [f"{cols[0][i][0]:32s}" + "".join(f"{c[i][1]:>{w}s}" for c, w in zip(cols, wide)) for i in range(len(cols[0]))]
    reasons = [sum((Counter(r["reasons"]) for r in runs[n]), Counter()) for n in names]
    out.append("Orders taken down, by reason:")
    for code, _ in sum(reasons, Counter()).most_common(12):
        out.append(f"  {code or '?':30s}" + "".join(f"{c[code]:>{w},d}" for c, w in zip(reasons, wide)))
    return "\n".join(out)


def recordings() -> str:
    paths = sorted(glob.glob(os.path.join(config.TAPE_DIR, "*.jsonl.gz")))
    out = []
    for p in paths:
        said, start, end = about(p)
        what = ", ".join(said["args"].get("leagues") or []) or "all leagues"
        out.append(f"  {p}  {(end - start) / 60:,.0f} min, {os.path.getsize(p) / 1e6:,.1f} MB"
                   + (f", {what}" if said["args"].get("universal") else ""))
    return "\n".join(["Recorded sessions:"] + out) if out else "Nothing recorded yet. Every paper run records itself."


def _child(path: str, changes: dict) -> dict:
    """A run in its own process: settings and the clock are changed for the whole program."""
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "out.json")
        p = subprocess.run([sys.executable, "-W", "ignore", os.path.abspath(__file__), path, "--one", out,
                            *(["--set", *(f"{k}={v}" for k, v in changes.items())] if changes else [])],
                           env=os.environ | {"PYTHONHASHSEED": "0"}, capture_output=True, text=True)
        if p.returncode:
            raise SystemExit((p.stderr.strip() or p.stdout.strip()).splitlines()[-1])
        with open(out) as f:
            return json.load(f)


def main() -> None:
    ap = argparse.ArgumentParser(description="Run recorded sessions again with other settings")
    ap.add_argument("tapes", nargs="*")
    ap.add_argument("--set", nargs="+", action="append", default=[], metavar="KEY=VALUE")
    ap.add_argument("--offline", action="store_true", help="don't ask Kalshi for missing trades and results")
    ap.add_argument("--one", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if not a.tapes:
        print(recordings())
        return
    if any("=" not in x for group in a.set for x in group):
        ap.error("--set takes KEY=VALUE, and the recordings go before it")
    tries = [dict(x.split("=", 1) for x in group) for group in a.set]
    for p in a.tapes:
        if not os.path.exists(p):
            ap.error(f"no file called {p}")
    if a.one:
        with open(a.one, "w") as f:
            json.dump(run(a.tapes[0], tries[0] if tries else {}), f)
        return
    if not a.offline:
        try:
            for p in a.tapes:
                complete(p)
        except OSError as e:
            raise SystemExit(f"Kalshi isn't answering right now ({e}). What was read so far is saved: run this again "
                             "in a few minutes, or add --offline to go ahead without the rest.") from None
    names = ["as recorded"] + [", ".join(f"{k.split('.')[-1]}={v}" for k, v in t.items()) for t in tries]
    jobs = [(name, p, t) for name, t in zip(names, [{}] + tries) for p in a.tapes]
    with ThreadPoolExecutor(max(1, (os.cpu_count() or 2) - 1)) as pool:
        got = list(pool.map(lambda j: _child(j[1], j[2]), jobs))
    runs: dict[str, list[dict]] = {n: [] for n in names}
    for (name, _, _), r in zip(jobs, got):
        runs[name].append(r)
    first = runs[names[0]]
    print(f"{len(a.tapes)} recording{'s' * (len(a.tapes) > 1)}, {sum(r['seconds'] for r in first) / 60:,.0f} minutes\n")
    print(compare(names, runs))
    every = [r for rs in runs.values() for r in rs]
    if any(not r["same_code"] for r in first):       # with tweaks it differs anyway
        print("\nconfig.py has changed since the recording: these runs use today's.")
    if any(r["rough"] for r in every):
        print(f"\n{max(r['rough'] for r in every)} lines we had orders on had, for part of the time, only Kalshi's best "
              "prices on the tape, not the full order book: treat their fills as rougher.")
    miss = sorted({m for r in every for m in r["missing"]})
    if miss:
        print(f"\nNot on the tape, so left out: {', '.join(miss[:8])}{' and more' if len(miss) > 8 else ''}")
    games = len({f["game"] for r in first for f in r["fills"]})
    if games < 30:
        print(f"\n{games} games with fills: far too few to choose settings by profit. Look at the edge lines.")


if __name__ == "__main__":
    main()
