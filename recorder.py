"""Keeps the raw prices the bot sees, so new ideas can be tested on past games.

  market_data.sqlite, times in epoch seconds, prices in dollars, odds American:
    lines   every Kalshi line and every sportsbook line: what it is, and when it kicks off
    tops    Kalshi's best YES bid and ask, and contracts traded so far, for every line
    books   Kalshi's full order book, for the lines worth quoting
    odds    each sportsbook's price on each line, and when it was last confirmed
    trades  real Kalshi trades on lines we had an order on
    seen    when each source was read: a price with no newer row was still the same then

Only CHANGES are written. Recording never stops trading: if the disk is full or the file is
locked it says so once and goes on without.

  python recorder.py      what has been saved
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS lines (id INTEGER PRIMARY KEY, name TEXT UNIQUE, venue TEXT, market_type TEXT,
  entity TEXT, line REAL, game_date TEXT, event TEXT, start_ts REAL);
CREATE TABLE IF NOT EXISTS tops (ts REAL, line INT, bid REAL, ask REAL, volume REAL);
CREATE TABLE IF NOT EXISTS books (ts REAL, line INT, yes TEXT, no TEXT);
CREATE TABLE IF NOT EXISTS odds (ts REAL, line INT, book TEXT, yes INT, no INT, confirmed REAL);
CREATE TABLE IF NOT EXISTS trades (id TEXT PRIMARY KEY, ts REAL, line INT, yes_price REAL, n REAL, taker TEXT);
CREATE TABLE IF NOT EXISTS seen (ts REAL, source TEXT, n INT);
CREATE INDEX IF NOT EXISTS tops_line ON tops (line, ts);
CREATE INDEX IF NOT EXISTS books_line ON books (line, ts);
CREATE INDEX IF NOT EXISTS odds_line ON odds (line, ts);
"""
MAX_BYTES = 5_000_000_000        # stop recording, not trading, once the file is this big


class Recorder:
    def __init__(self, path: str = "", clock=time.time, log=print):
        self.path, self.clock, self.log = path or config.RECORD_FILE, clock, log
        self.ids: dict[str, int] = {}
        self.starts: dict[str, float | None] = {}
        self.last: dict[tuple, tuple] = {}           # what we last wrote, to spot changes
        self.con = None
        self._safely(self._open)

    def _open(self) -> None:
        self.con = sqlite3.connect(self.path, timeout=2)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=NORMAL")    # a power cut can lose seconds, not the file
        self.con.executescript(SCHEMA)
        for i, name, start in self.con.execute("SELECT id, name, start_ts FROM lines"):
            self.ids[name], self.starts[name] = i, start

    def _safely(self, work, *a) -> None:
        try:
            work(*a)
        except Exception as e:                       # whatever it is, it isn't worth a missed order
            self.log(f"        not saving raw prices any more ({type(e).__name__}: {e}); trading goes on")
            self.con = None

    def _run(self, work, *a) -> None:
        if self.con is not None:
            def all_or_nothing():
                with self.con:
                    work(self.clock(), *a)
            self._safely(all_or_nothing)

    def _id(self, name: str, venue: str = "kalshi", key=None) -> int:
        start = getattr(key, "start_ts", None)
        if name not in self.ids:
            cur = self.con.execute(
                "INSERT INTO lines (name, venue, market_type, entity, line, game_date, event, start_ts) "
                "VALUES (?,?,?,?,?,?,?,?)", (name, venue, getattr(key, "market_type", None),
                                             getattr(key, "entity", None), getattr(key, "line", None),
                                             getattr(key, "game_date", None), getattr(key, "event_id", None), start))
            self.ids[name], self.starts[name] = cur.lastrowid, start
        elif start is not None and self.starts[name] != start:       # moved kickoff, or seen first as a trade
            self.con.execute("UPDATE lines SET start_ts=?, market_type=?, entity=?, line=?, game_date=?, event=? "
                             "WHERE id=?", (start, key.market_type, key.entity, key.line, key.game_date,
                                            key.event_id, self.ids[name]))
            self.starts[name] = start
        return self.ids[name]

    def _new(self, table: str, key, value: tuple) -> bool:
        if self.last.get((table, key)) == value:
            return False
        self.last[table, key] = value
        return True

    # ------------------------------------------------------------- what we save
    def tops(self, markets: dict, books: dict) -> None:
        """markets: ticker -> MarketKey, books: ticker -> book.Book, from one pricing pass."""
        self._run(self._tops, markets, books)

    def _tops(self, now, markets, books) -> None:
        self.con.execute("INSERT INTO seen VALUES (?,?,?)", (now, "kalshi", len(markets)))
        self.con.executemany("INSERT INTO tops VALUES (?,?,?,?,?)", [
            (now, self._id(t, "kalshi", k), b.yes.bid, b.yes.ask, b.volume)
            for t, k in markets.items() if (b := books.get(t))
            and self._new("tops", t, (b.yes.bid, b.yes.ask, b.volume))])
        size = sum(os.path.getsize(p) for p in (self.path, self.path + "-wal") if os.path.exists(p))
        if size > MAX_BYTES:
            raise OSError(f"{self.path} has reached {MAX_BYTES / 1e9:g} GB")

    def odds(self, markets: dict, quotes: dict) -> None:
        """A vendor adapter's (markets, quotes)."""
        self._run(self._odds, markets, quotes)

    def _odds(self, now, markets, quotes) -> None:
        self.con.execute("INSERT INTO seen VALUES (?,?,?)", (now, "odds", len(quotes)))
        self.con.executemany("INSERT INTO odds VALUES (?,?,?,?,?,?)", [
            (now, self._id(vid, "odds", markets.get(vid)), name, q.yes_american, q.no_american, q.ts)
            for vid, by_book in quotes.items() for name, q in by_book.items()
            if self._new("odds", (vid, name), (q.yes_american, q.no_american))])
        gone = [k for k, v in self.last.items() if k[0] == "odds" and v != (None, None)
                and k[1][1] not in quotes.get(k[1][0], {})]
        for k in gone:                               # a book taking its price down is news too
            self.last[k] = (None, None)
        self.con.executemany("INSERT INTO odds VALUES (?,?,?,NULL,NULL,NULL)",
                             [(now, self._id(k[1][0], "odds"), k[1][1]) for k in gone])

    def depths(self, depths: dict) -> None:
        """ticker -> book.Depth: the real books, without a paper run's pretend orders."""
        self._run(self._depths, depths)

    def _depths(self, now, depths) -> None:
        self.con.executemany("INSERT INTO books VALUES (?,?,?,?)", [
            (now, self._id(t), json.dumps(d.yes, separators=(",", ":")), json.dumps(d.no, separators=(",", ":")))
            for t, d in depths.items() if self._new("books", t, (d.yes, d.no))])

    def trades(self, ticker: str, trades: list[dict]) -> None:
        """As Kalshi's /markets/trades returns them; ones we have are skipped."""
        if trades:
            self._run(self._trades, ticker, trades)

    def _trades(self, now, ticker, trades) -> None:
        from paper import trade_time
        self.con.executemany("INSERT OR IGNORE INTO trades VALUES (?,?,?,?,?,?)", [
            (t["trade_id"], trade_time(t), self._id(ticker), float(t["yes_price_dollars"]), float(t["count_fp"]),
             t["taker_outcome_side"]) for t in trades])


def summary(path: str = "") -> str:
    path = path or config.RECORD_FILE
    if not os.path.exists(path):
        return "Nothing saved yet. Paper and demo runs save prices by themselves."
    con = sqlite3.connect(path)
    n = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("tops", "books", "odds", "trades")}
    first, last, passes = con.execute("SELECT MIN(ts), MAX(ts), COUNT(*) FROM seen WHERE source='kalshi'").fetchone()
    games = con.execute("SELECT COUNT(DISTINCT event) FROM lines WHERE venue='odds'").fetchone()[0]
    names = [r[0] for r in con.execute("SELECT DISTINCT book FROM odds ORDER BY 1")]
    con.close()
    day = lambda t: time.strftime("%b %d %H:%M", time.localtime(t)) if t else "-"
    return (f"{path}: {os.path.getsize(path) / 1e6:,.1f} MB, {day(first)} to {day(last)}, {passes:,} passes, "
            f"{games} games\n  {n['odds']:,} sportsbook prices from {', '.join(names) or 'no books'}\n"
            f"  {n['tops']:,} Kalshi best prices, {n['books']:,} full order books, {n['trades']:,} trades")


if __name__ == "__main__":
    print(summary())
