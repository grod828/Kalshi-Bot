"""Records everything the bot hears in a session, so replay.py can run it again.

One file per session in tapes/, one JSON row per line, gzipped: what changed, and when.
  odds      a league's games from SportsGameOdds, exactly as sent
  list      a Kalshi series' events and markets
  series    its fees
  book      Kalshi order books, as changed price levels
  trades    real Kalshi trades
  fail      a request that got no answer: a replay has to live through the same outage
  result    how a market settled (added later by replay.py)

It listens where every reply comes in (kalshi_markets._get), so a new market or league is
recorded without new code. Headers are never seen here, so no key can end up in a file.
Recording never stops trading: if the disk is full it says so once and goes on without.
"""
from __future__ import annotations

import gzip
import json
import os
import threading
import time
import urllib.parse
import zlib

MAX_BYTES = 1_000_000_000        # stop recording, not trading, once a session's file is this big
CURRENT: "Tape | None" = None    # the session being recorded


# ----------------------------------------------------------------- what changed
def diff(a, b):
    """The smallest note that turns a into b; None if they're the same.
    ["r", new] replace, ["d", {key: note}, [gone]] dict, ["l", {index: note}] list."""
    if type(a) is type(b):
        if a == b:
            return None
        if isinstance(a, dict):
            return ["d", {k: diff(a[k], v) if k in a else ["r", v] for k, v in b.items() if k not in a or a[k] != v},
                    [k for k in a if k not in b]]
        if isinstance(a, list) and len(a) == len(b) and isinstance(a[0], dict):
            return ["l", {str(i): diff(x, y) for i, (x, y) in enumerate(zip(a, b)) if x != y}]
    return ["r", b]


def patch(a, note):
    if note is None:
        return a
    if note[0] == "r":
        return note[1]
    if note[0] == "l":
        for i, n in note[1].items():
            a[int(i)] = patch(a[int(i)], n)
        return a
    for k, n in note[1].items():
        a[k] = patch(a.get(k), n)
    for k in note[2]:
        a.pop(k, None)
    return a


def levels(book: dict) -> dict:
    """Kalshi's orderbook_fp -> {"yes": {price: size}, "no": {...}}, so one level can change alone."""
    return {s: {p: n for p, n in book.get(f"{s}_dollars") or []} for s in ("yes", "no")}


def source(url: str) -> tuple[str, str, dict]:
    """(kind, id, query) of a request."""
    u = urllib.parse.urlsplit(url)
    q = dict(urllib.parse.parse_qsl(u.query))
    if "leagueID" in q:
        return "odds", q["leagueID"], q
    if u.path.endswith("/events"):
        return "list", q.get("series_ticker", ""), q
    if "/series/" in u.path:
        return "series", u.path.rsplit("/", 1)[1], q
    if u.path.endswith("/markets/orderbooks"):
        return "book", "", dict(q, tickers=urllib.parse.parse_qs(u.query).get("tickers", []))
    if u.path.endswith("/markets/trades"):
        return "trades", q.get("ticker", ""), q
    return ("markets" if u.path.endswith("/markets") else ""), "", q


AFTER = ("trades", "result", "full", "volumes")      # rows added late: not what the bot saw at that time


def volumes(tickers, get, base: str) -> dict[str, float]:
    """Contracts each line has traded so far, 100 lines per request."""
    tickers, out = sorted(tickers), {}
    for i in range(0, len(tickers), 100):
        found = get(f"{base}/markets?tickers={','.join(tickers[i:i + 100])}&limit=100")
        out.update({m["ticker"]: float(m.get("volume_fp") or 0) for m in found["markets"]})
    return out


class Tape:
    def __init__(self, path: str, about: dict, clock=time.time, log=print):
        self.path, self.clock, self.log = path, clock, log
        self.lock = threading.Lock()                 # leagues are read at the same time
        self.was: dict[tuple, object] = {}           # (kind, id) -> what we last wrote
        self.pages: dict[tuple, list] = {}           # a reply that comes in several pages
        self.sets: dict[tuple, int] = {}             # groups of tickers read together
        self.trades: set[str] = set()
        self.flushed = 0.0
        self.file = None
        self._safely(self._open, about)

    def _open(self, about: dict) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.file = gzip.open(self.path, "ab", compresslevel=6)
        self._row("about", v=about)

    def _safely(self, work, *a) -> None:
        with self.lock:
            try:
                work(*a)
            except Exception as e:                   # whatever it is, it isn't worth a missed order
                self.log(f"        not recording this session any more ({type(e).__name__}: {e}); trading goes on")
                self.file = None

    def _row(self, kind: str, **row) -> None:
        now = self.clock()
        self.file.write((json.dumps({"t": round(now, 3), "k": kind, **row}, separators=(",", ":")) + "\n").encode())
        if now - self.flushed > 10:                  # a crash can lose seconds, not the session
            self.file.flush(zlib.Z_SYNC_FLUSH)
            self.flushed = now
            if os.path.getsize(self.path) > MAX_BYTES:
                raise OSError(f"{self.path} has reached {MAX_BYTES / 1e9:g} GB")

    def _items(self, kind: str, name: str, items: dict, **more) -> None:
        """A list of things with ids: which are there now, and what changed in each."""
        notes = {}
        for i, v in items.items():
            note = diff(self.was.get((kind, i)), v)
            if note:
                notes[i] = note
                self.was[kind, i] = json.loads(json.dumps(v))
        self._row(kind, id=name, ids=list(items), p=notes, **more)

    # ------------------------------------------------------------ what we hear
    def heard(self, url: str, reply: dict, took: float = 0.0) -> None:
        if self.file:
            self._safely(self._heard, url, reply, took)

    def _heard(self, url: str, reply: dict, took: float) -> None:
        kind, name, q = source(url)
        if kind in ("odds", "list"):
            field, key = ("data", "eventID") if kind == "odds" else ("events", "event_ticker")
            if not q.get("cursor"):
                self.pages[kind, name] = []
            page = self.pages.setdefault((kind, name), [])
            page += reply.get(field) or []
            if not (reply.get("nextCursor") if kind == "odds" else reply.get("cursor")):
                self._items(kind, name, {e[key]: e for e in self.pages.pop((kind, name))}, took=round(took, 2))
        elif kind == "series":
            note = diff(self.was.get((kind, name)), reply.get("series"))
            if note:
                self._row(kind, id=name, p=note)
                self.was[kind, name] = reply["series"]
        elif kind == "book":
            self._books({b["ticker"]: b["orderbook_fp"] for b in reply.get("orderbooks") or []})
        elif kind == "trades":
            self._new_trades(name, reply.get("trades") or [])

    def last_volumes(self, get, base: str) -> None:
        """At the end: how much each line has traded, so a first replay needn't ask about the ones
        that didn't."""
        if self.file:
            now = volumes({t for group in self.sets for t in group}, get, base)
            self._safely(lambda: self._row("volumes", v=now))

    def books(self, books: dict) -> None:
        """Books that came over the live stream: ticker -> orderbook_fp."""
        if self.file and books:
            self._safely(self._books, books)

    def _books(self, books: dict) -> None:
        group = tuple(sorted(books))
        if group not in self.sets:
            self.sets[group] = len(self.sets)
            self._row("set", id=self.sets[group], v=list(group))
        notes = {}
        for t, b in books.items():
            now = levels(b)
            note = diff(self.was.get(("book", t)), now)
            if note:
                notes[t], self.was["book", t] = note, now
        self._row("book", s=self.sets[group], p=notes)

    def _new_trades(self, ticker: str, trades: list[dict]) -> None:
        new = [t for t in trades if t["trade_id"] not in self.trades]
        if new:
            self.trades.update(t["trade_id"] for t in new)
            self._row("trades", id=ticker, v=new)

    def failed(self, url: str, error) -> None:
        kind, name, _ = source(url)
        if self.file and kind in ("odds", "list"):
            self._safely(lambda: (self.pages.pop((kind, name), None),
                                  self._row("fail", of=kind, id=name, e=f"{type(error).__name__}: {error}"[:200])))

    def close(self) -> None:
        if self.file:
            self._safely(self.file.close)
        self.file = None


def start(folder: str, name: str, about: dict, clock=time.time) -> Tape:
    global CURRENT
    stamp = time.strftime("%Y-%m-%d-%H%M%S", time.localtime(clock()))
    CURRENT = Tape(os.path.join(folder, f"{stamp}-{name}.jsonl.gz"), about, clock)
    return CURRENT


def stop() -> None:
    global CURRENT
    if CURRENT:
        CURRENT.close()
    CURRENT = None


def rows(path: str):
    """Every row of a session. A file cut short by a crash is read up to the cut."""
    with gzip.open(path, "rb") as f:
        while True:
            try:
                line = f.readline()
            except (EOFError, zlib.error):
                return
            if not line.endswith(b"\n"):
                return
            yield json.loads(line)


def add(path: str, new: list[dict]) -> None:
    """Rows learned afterwards. Added as a second gzip part: the recording itself isn't touched.
    A recording cut short can't be added to, so it is first saved again without the broken end."""
    try:
        with gzip.open(path, "rb") as f:
            while f.read(1 << 20):
                pass
    except (EOFError, zlib.error):
        whole = path + ".part"
        with gzip.open(whole, "wb") as f:
            for r in rows(path):
                f.write((json.dumps(r, separators=(",", ":")) + "\n").encode())
        os.replace(whole, path)
    with gzip.open(path, "ab") as f:
        for r in new:
            f.write((json.dumps(r, separators=(",", ":")) + "\n").encode())
