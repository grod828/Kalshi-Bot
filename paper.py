"""Paper trading: the real bot against Kalshi's real market data, with nothing sent.

PaperExchange stands in for Kalshi behind kalshi_client.DemoClient, so pricing, news
protection, limits and repricing all run unchanged. It only ever READS public data.

When does a paper order fill? Only when real people really traded there:
  - a trade in our direction at a worse price than ours: they'd have hit us first
  - a trade at exactly our price: only what's left after everyone who was already in
    line when we joined (that line shrinks when they trade or cancel)
A trade counts if our order was resting when it happened, even if we've cancelled since
and only see the trade now. Skipping those would hide the fills that news causes.
It can't know how others would have reacted to our orders, so treat it as an estimate.

Ledger keeps every fill in paper.sqlite: fees, our fair value at the time, where the
price went after 1, 5 and 30 minutes and at the kickoff pull, and the final result.
  python run_demo.py --report
"""
from __future__ import annotations

import datetime as dt
import math
import sqlite3
import time
import urllib.error
import urllib.parse
from collections import defaultdict, deque

import config
import kalshi_client
import tape
from mapping import kalshi_game_date
from book import Depth, depth_from_api
from fees import WORST_CASE
from kalshi_markets import BASES, _get

HORIZONS = (("m1", 60, 60), ("m5", 300, 60), ("m30", 1800, 300))     # column, age, latest to record
TRADES_EVERY_S = 5
TRADE_READS = 8                  # lines read per round, longest-waiting first: Kalshi refuses bursts
TRADE_LAG_S = 2                  # leave the last seconds for next time: they may not be published yet
SETTLE_AFTER_S = 2 * 3600        # don't ask for a result sooner than this after kickoff
SETTLE_EVERY_S = 600
GROUP_WINDOW_S = 15              # Kalshi's order-group window on the real site
CANCEL_DELAY_S = 0.5             # a cancel takes time to arrive: trades can still hit us meanwhile
MIN_GAMES = 30                   # fewer settled games than this say nothing about profit

SCHEMA = """
CREATE TABLE IF NOT EXISTS fills (
  id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, game TEXT, side TEXT, price REAL, n REAL,
  fee REAL, fair REAL, mid REAL, odds TEXT, pull_ts REAL,
  m1 REAL, m5 REAL, m30 REAL, close_mid REAL, close_fair REAL,
  payout REAL, settled_ts REAL, sport TEXT, kind TEXT, sharps INT
);
CREATE TABLE IF NOT EXISTS marks (fill INT, minutes REAL, mid REAL, fair REAL, PRIMARY KEY (fill, minutes));
"""


BOOK_AGE_S = 15                  # a line we only hold, with no order on it: how old its price may get


def series_type(ticker: str) -> str:
    return next((k for k, s in config.ALL_SERIES.items() if ticker.split("-")[0] in s), "")


def trade_time(t: dict) -> float:
    return dt.datetime.fromisoformat(t["created_time"].replace("Z", "+00:00")).timestamp()


def maker_fee(schedule, price: float, n: float) -> float:
    """Dollars for one resting fill, rounded up to Kalshi's $0.0001."""
    return math.ceil(round(schedule.per_contract(price, "maker") * n * 1e4, 6)) / 1e4


class Ledger:
    """Prices are dollars per contract on OUR side."""

    def __init__(self, path: str = "paper.sqlite"):
        self.con = sqlite3.connect(path)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)
        have = {r["name"] for r in self.con.execute("PRAGMA table_info(fills)")}
        for col, kind in (("sport", "TEXT"), ("kind", "TEXT"), ("sharps", "INT")):
            if col not in have:                      # a file from before these were kept
                self.con.execute(f"ALTER TABLE fills ADD COLUMN {col} {kind}")

    def add(self, **row) -> None:
        self.con.execute(f"INSERT INTO fills ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                         tuple(row.values()))
        self.con.commit()

    def rows(self, where: str = "1") -> list[sqlite3.Row]:
        return self.con.execute(f"SELECT * FROM fills WHERE {where} ORDER BY ts, id").fetchall()

    def mark(self, now: float, mids: dict, fairs: dict) -> None:
        """mids, fairs: (ticker, side) -> dollars. Only before the kickoff pull: after
        that the price moves because of the game, not because we were wrong."""
        for r in self.rows(f"payout IS NULL AND pull_ts >= {now}"):
            key = (r["ticker"], r["side"])
            mid, fair = mids.get(key), fairs.get(key)
            for col, age, late in HORIZONS:
                if mid is not None and r[col] is None and age <= now - r["ts"] < age + late:
                    self.con.execute(f"UPDATE fills SET {col}=? WHERE id=?", (mid, r["id"]))
            for minutes in config.MARKOUT_MINUTES:
                if (mid is None and fair is None) or not 0 <= now - r["ts"] - minutes * 60 < max(60, minutes * 10):
                    continue
                self.con.execute("INSERT OR IGNORE INTO marks VALUES (?,?,?,?)", (r["id"], minutes, mid, fair))
            self.con.execute("UPDATE fills SET close_mid=COALESCE(?,close_mid), "
                             "close_fair=COALESCE(?,close_fair) WHERE id=?", (mid, fair, r["id"]))
        self.con.commit()

    def game_results(self) -> dict[str, float]:
        """game -> dollars made or lost: the result, or Kalshi's last middle price until then."""
        out: dict[str, float] = defaultdict(float)
        for r in self.rows():
            now = next((r[c] for c in ("payout", "close_mid", "mid") if r[c] is not None), r["price"])
            out[r["game"]] += r["n"] * (now - r["price"]) - r["fee"]
        return dict(out)

    def day_summary(self, day: str) -> str:
        """One line about fills and results of a US Eastern day ('2026-12-30'); "" if nothing happened."""
        on = lambda ts: ts and kalshi_game_date(dt.datetime.fromtimestamp(ts, dt.timezone.utc)) == day
        new = [r for r in self.rows() if on(r["ts"])]
        done = [r for r in self.rows("payout IS NOT NULL") if on(r["settled_ts"])]
        if not new and not done:
            return ""
        won = sum(r["n"] * (r["payout"] - r["price"]) - r["fee"] for r in done)
        still = sum(r["n"] * r["price"] + r["fee"] for r in self.rows("payout IS NULL"))
        return (f"{day} (paper): {len(new)} fills in {len({r['game'] for r in new})} games. "
                f"Settled today: {len({r['game'] for r in done})} games, ${won:+,.2f}. Still open: ${still:,.0f}.")

    def settle(self, ticker: str, yes_value: float, now: float) -> None:
        self.con.execute("UPDATE fills SET settled_ts=?, payout=CASE side WHEN 'yes' THEN ? ELSE ? END "
                         "WHERE ticker=? AND payout IS NULL", (now, yes_value, 1 - yes_value, ticker))
        self.con.commit()


class PaperExchange:
    """The transport for DemoClient: same requests and replies as Kalshi's order API."""

    def __init__(self, ledger: Ledger, bankroll: float, odds: str = "", clock=time.time, get=_get):
        self.ledger, self.bankroll, self.odds_name = ledger, bankroll, odds
        self.clock, self.get = clock, get
        self.stream = None                           # stream.BookStream, if there is one
        self.recorder = None                         # recorder.Recorder, if we keep raw prices
        self.orders: dict[str, dict] = {}
        self.groups: dict[str, dict] = {}
        self.depths: dict[str, Depth] = {}           # the real books, without us
        self.looked: dict[str, float] = {}           # ticker -> when we last read its book
        self.volume: dict[str, float] = {}             # ticker -> traded so far, to spot new trades
        self.again: set[str] = set()                 # look at these once more next time
        self.through: dict[str, float] = {}          # ticker -> all trades up to here are in
        self.read_at = 0.0
        self.seen: deque = deque(maxlen=20_000)      # trade ids already used
        self.info: dict[str, object] = {}            # ticker -> the latest quoting.Desired
        self.odds: dict[str, tuple] = {}             # ticker -> (game, fair yes, odds time)
        self.tags: dict[str, tuple] = {}             # ticker -> (sport, kind of market, sharp books)
        self.n, self.checked = 0, 0.0

    def note(self, base: list, odds: dict, tags: dict | None = None) -> None:
        """What the pricing pass knows; called once a pass."""
        self.tags = tags or self.tags
        self.info.update({d.ticker: d for d in base})
        self.odds = odds
        if not base:                                 # nobody will ask for books until we quote
            try:                                     # again, but earlier fills still need prices
                self.refresh([])
            except OSError:
                pass
        try:
            self.settle_finished()
        except OSError:
            pass                                     # results can wait for the next pass

    # -------------------------------------------------------- real market data
    def _public(self, path: str, retries: int = 2, **q) -> dict:
        return self.get(f"{BASES['prod']}{path}?{urllib.parse.urlencode(q, doseq=True)}", retries=retries)

    def refresh(self, tickers: list[str]) -> None:
        open_fills = self.ledger.rows(f"payout IS NULL AND pull_ts >= {self.clock()}")
        now, asked = self.clock(), set(tickers)
        due = sorted({r["ticker"] for r in open_fills} - asked, key=lambda t: self.looked.get(t, 0))
        due = [t for t in due if now - self.looked.get(t, 0) >= BOOK_AGE_S]
        # they fill up a request we make anyway, or take one more if it's full
        watch = sorted(asked | set(due[:-len(asked) % 100 or 100] if asked else due))
        self.looked.update(dict.fromkeys(watch, now))
        live = self.stream.books(watch) if self.stream and watch else None
        for t, b in (live or {}).items():
            self.depths[t] = depth_from_api(b)
        if live and tape.CURRENT:                    # books we ask for are recorded as they arrive
            tape.CURRENT.books(live)
        for i in range(0, 0 if live else len(watch), 100):
            for b in self._public("/markets/orderbooks", tickers=watch[i:i + 100])["orderbooks"]:
                self.depths[b["ticker"]] = depth_from_api(b["orderbook_fp"])
        if self.recorder:
            self.recorder.depths({t: self.depths[t] for t in watch if t in self.depths})
        now, watch = self.clock(), set(watch)
        for o in self.orders.values():
            if o["status"] == "resting" and o["ticker"] in watch:
                o["line"].append((now, self._level(o)))
        if now - self.read_at >= TRADES_EVERY_S:
            self.read_trades()
        for oid in [i for i, o in self.orders.items() if not self._unread(o)]:
            del self.orders[oid]                     # every trade it could have had is in
        self.ledger.mark(now, {(r["ticker"], r["side"]): self._mid(r["ticker"], r["side"])
                               for r in open_fills},
                         {(r["ticker"], r["side"]): self._fair(r["ticker"], r["side"]) for r in open_fills})

    def read_trades(self) -> None:
        """Catch up on real trades. If Kalshi turns a request away we don't wait: the trades
        keep, and orders are remembered until the trades from their time have been read."""
        self.read_at = now = self.clock()
        due = sorted({o["ticker"] for o in self.orders.values() if self._unread(o)},
                     key=lambda t: (self.through.get(t, 0), t))
        reads = 0
        for i in range(0, len(due), 100):
            try:
                found = self._public("/markets", retries=0, tickers=",".join(due[i:i + 100]), limit=100)
            except urllib.error.URLError:            # HTTPError (429) included
                continue
            for m in sorted(found["markets"], key=lambda m: due.index(m["ticker"])):
                t, moved = m["ticker"], self.volume.get(m["ticker"]) != float(m["volume_fp"])
                look = moved or t in self.again
                if look and reads >= TRADE_READS:
                    continue
                reads += look
                try:
                    trades = self._trades(t) if look else []
                except urllib.error.URLError:
                    reads = TRADE_READS              # asking too fast: leave the rest for later
                    continue
                if self.recorder:
                    self.recorder.trades(t, trades)
                self._replay(t, trades, now - TRADE_LAG_S)
                self.volume[t] = float(m["volume_fp"])
                (self.again.add if moved else self.again.discard)(t)         # its trade list can lag

    def _unread(self, o: dict) -> bool:
        return not o["end"] or self.through.get(o["ticker"], 0) <= o["end"]

    def finish(self, sleep=time.sleep, tries: int = 15) -> bool:
        """After the last cancel: read the trades from the run's final seconds."""
        for _ in range(tries):
            if not any(self._unread(o) for o in self.orders.values()):
                return True
            sleep(TRADE_LAG_S)
            self.read_trades()
        return not any(self._unread(o) for o in self.orders.values())

    def _level(self, o: dict) -> float:
        d = self.depths.get(o["ticker"], Depth())
        return dict(d.no if o["our_side"] == "no" else d.yes).get(o["cents"], 0.0)

    def _mid(self, ticker: str, side: str) -> float | None:
        top = self.depths.get(ticker, Depth()).side(side)
        return None if None in (top.bid, top.ask) else (top.bid + top.ask) / 200

    def _fair(self, ticker: str, side: str) -> float | None:
        o = self.odds.get(ticker)
        return None if o is None else o[1] if side == "yes" else 1 - o[1]

    def _trades(self, ticker: str) -> list[dict]:
        start = self.through.get(ticker) or min(o["created"] for o in self.orders.values()
                                                if o["ticker"] == ticker)
        trades, cursor = [], ""
        while True:
            page = self._public("/markets/trades", retries=0, ticker=ticker, min_ts=int(start - 30),
                                limit=1000, **({"cursor": cursor} if cursor else {}))
            trades += page["trades"]
            cursor = page.get("cursor") or ""
            if not cursor:
                return trades

    def _replay(self, ticker: str, trades: list[dict], upto: float) -> None:
        """Trades and changes in the line ahead of us, in the order they happened. Seeing
        the line shrink before the trade that shrank it would count that trade twice."""
        events = []
        for t in trades:
            at = trade_time(t)
            if at <= upto and t["trade_id"] not in self.seen and not t.get("is_block_trade"):
                self.seen.append(t["trade_id"])
                events.append((at, 1, t, None))
        for o in self.orders.values():
            if o["ticker"] == ticker:
                events += [(at, 0, size, o) for at, size in o["line"] if at <= upto]
                o["line"] = [x for x in o["line"] if x[0] > upto]
        for at, is_trade, what, o in sorted(events, key=lambda e: e[:2]):
            if is_trade:
                self._match(ticker, what, at)
            else:
                o["ahead"] = min(o["ahead"], what)
        self.through[ticker] = upto

    def _match(self, ticker: str, t: dict, at: float) -> None:
        for o in list(self.orders.values()):
            # a buyer of the other side fills us; our side's price of this trade:
            if (o["ticker"] != ticker or t["taker_outcome_side"] == o["our_side"] or o["left"] <= 0
                    or not o["created"] <= at < (o["end"] or min(o["expires"], math.inf))):
                continue
            size, paid = float(t["count_fp"]), float(t[f"{o['our_side']}_price_dollars"]) * 100
            if paid > o["cents"] + 1e-6:
                continue                             # someone better priced took it
            if paid > o["cents"] - 1e-6:
                wait = min(o["ahead"], size)
                o["ahead"] -= wait
                size -= wait
            if size > 0.005:
                self._fill(o, min(size, o["left"]), at)

    def _fill(self, o: dict, n: float, at: float) -> None:
        d = self.info.get(o["ticker"])
        price, mtype = o["cents"] / 100, series_type(o["ticker"])
        sport, kind, sharps = self.tags.get(o["ticker"], (config.SPORT_OF.get(mtype, mtype), mtype, None))
        o["fill"], o["left"] = o["fill"] + n, round(o["left"] - n, 2)
        if o["left"] <= 0 and o["status"] == "resting":
            o["status"], o["end"] = "executed", at
        self.ledger.add(ts=at, ticker=o["ticker"], game=d.game if d else "", side=o["our_side"],
                        price=price, n=n, fee=maker_fee((d and d.fees) or WORST_CASE, price, n),
                        fair=self._fair(o["ticker"], o["our_side"]), mid=self._mid(o["ticker"], o["our_side"]),
                        odds=self.odds_name, pull_ts=d.pull_ts if d else at, sport=sport, kind=kind, sharps=sharps)
        g = self.groups.get(o["order_group_id"])
        if g:
            g["fills"] = [f for f in g["fills"] if at - f[0] < GROUP_WINDOW_S] + [(at, n)]
            if sum(f[1] for f in g["fills"]) > g["limit"]:
                g["tripped"] = True
                for other in self.orders.values():
                    if other["order_group_id"] == o["order_group_id"]:
                        self._end(other, at)

    def _end(self, o: dict, at: float = 0.0) -> float:
        """Cancel. `left` stays, so a trade we learn about later can still fill it."""
        if o["status"] != "resting":
            return 0.0
        o["status"], o["end"] = "canceled", at or self.clock()
        return o["left"]

    def settle_finished(self, force: bool = False) -> int:
        """Look up results of finished games. Returns how many fills are still open."""
        now = self.clock()
        if force or now - self.checked >= SETTLE_EVERY_S:
            due = sorted({r["ticker"] for r in self.ledger.rows("payout IS NULL")
                          if now - r["pull_ts"] >= SETTLE_AFTER_S})
            for i in range(0, len(due), 100):
                for m in self._public("/markets", tickers=",".join(due[i:i + 100]), limit=100)["markets"]:
                    if m["status"] in ("determined", "finalized") and m.get("settlement_value_dollars"):
                        self.ledger.settle(m["ticker"], float(m["settlement_value_dollars"]), now)
            self.checked = now
        return len(self.ledger.rows("payout IS NULL"))

    # ---------------------------------------------------------- the order API
    def __call__(self, method: str, path: str, params: dict, body: dict | None):
        try:
            return self._answer(method, path, params, body)
        except urllib.error.HTTPError as e:
            return e.code, {}
        except OSError:
            return 0, {}

    def _answer(self, method: str, path: str, params: dict, body: dict | None):
        now, missing = self.clock(), (404, {"error": {"code": "not_found"}})
        for o in self.orders.values():
            if o["status"] == "resting" and now >= o["expires"]:
                o["status"], o["end"] = "canceled", o["expires"]
        if path == "/markets/orderbooks":
            self.refresh(params["tickers"])
            return 200, {"orderbooks": [{"ticker": t, "orderbook_fp": self._book(t)} for t in params["tickers"]]}
        if path == "/portfolio/balance":
            cash, value = self.bankroll, 0.0
            for r in self.ledger.rows():
                cash += r["n"] * ((r["payout"] or 0) - r["price"]) - r["fee"]
                if r["payout"] is None:
                    value += r["n"] * (r["close_mid"] or r["mid"] or r["price"])
            return 200, {"balance_dollars": f"{cash:.4f}", "portfolio_value_dollars": f"{value:.4f}"}
        if path == "/portfolio/positions":
            held: dict = defaultdict(lambda: [0.0, 0.0, 0.0])
            for r in self.ledger.rows("payout IS NULL"):
                h = held[r["ticker"]]
                h[0] += r["n"] if r["side"] == "yes" else -r["n"]
                h[1] += r["n"] * r["price"]
                h[2] += r["fee"]
            return 200, {"market_positions": [
                {"ticker": t, "position_fp": f"{n:.2f}", "market_exposure_dollars": f"{cost:.4f}",
                 "fees_paid_dollars": f"{fee:.4f}"} for t, (n, cost, fee) in held.items()], "cursor": ""}
        if path == "/portfolio/orders":
            return 200, {"cursor": "", "orders": [
                self._show(o) for o in self.orders.values()
                if params.get("ticker") in (None, o["ticker"]) and params.get("status") in (None, o["status"])]}
        if path.startswith(kalshi_client.GROUPS):
            return self._group(method, path, body, missing)
        if path == kalshi_client.ORDERS:
            return self._create(body, now)
        if path == f"{kalshi_client.ORDERS}/batched":
            out = []
            for want in body["orders"]:
                o = self.orders.get(want["order_id"])
                live = o is not None and o["status"] == "resting"
                out.append({"order_id": want["order_id"], "reduced_by": f"{self._end(o, now + CANCEL_DELAY_S) if live else 0:.2f}",
                            "error": None if live else {"code": "not_found"}})
            return 200, {"orders": out}
        parts = path.split("/")
        o = self.orders.get(parts[-2] if parts[-1] == "decrease" else parts[-1])
        if o is None or (method != "GET" and o["status"] != "resting"):
            return missing
        if method == "GET":
            return 200, {"order": self._show(o)}
        if method == "DELETE":
            return 200, {"order_id": o["id"], "reduced_by": f"{self._end(o, now + CANCEL_DELAY_S):.2f}"}
        o["left"] = min(o["left"], float(body["reduce_to"]))
        return 200, {"order_id": o["id"], "remaining_count": f"{o['left']:.2f}"}

    def _create(self, body: dict, now: float):
        side = "yes" if body["side"] == "bid" else "no"
        yes = round(float(body["price"]) * 100)
        cents = yes if side == "yes" else 100 - yes
        group = body.get("order_group_id") or ""
        if self.groups.get(group, {}).get("tripped"):
            return 400, {"error": {"code": "order_group_triggered"}}
        ask = self.depths.get(body["ticker"], Depth()).side(side).ask
        if ask is not None and cents >= ask:
            return 400, {"error": {"code": "invalid_order", "details": "post only cross"}}
        self.n += 1
        o = {"id": f"paper-{self.n}", "client_order_id": body["client_order_id"], "ticker": body["ticker"],
             "our_side": side, "cents": cents, "count": body["count"], "left": float(body["count"]),
             "fill": 0.0, "status": "resting", "created": now, "end": 0.0,
             "expires": float(body["expiration_time"]), "order_group_id": group, "line": []}
        o["ahead"] = self._level(o)
        self.orders[o["id"]] = o
        if body["ticker"] in self.info:              # nothing traded since pricing: nothing to read
            self.volume.setdefault(body["ticker"], self.info[body["ticker"]].volume)
        return 201, {"order_id": o["id"], "fill_count": "0.00", "remaining_count": body["count"]}

    def _group(self, method: str, path: str, body: dict | None, missing):
        gid = path.split("/")[3]
        if gid == "create":
            gid = f"paper-group-{len(self.groups) + 1}-{int(self.clock())}"
            self.groups[gid] = {"limit": body["contracts_limit"], "tripped": False, "fills": []}
            return 201, {"order_group_id": gid, "subaccount": 0}
        g = self.groups.get(gid)
        if g is None:
            return missing
        if method == "DELETE":
            for o in self.orders.values():
                if o["order_group_id"] == gid:
                    self._end(o)
            del self.groups[gid]
        elif path.endswith("/reset"):
            g.update(tripped=False, fills=[])
        elif path.endswith("/limit"):
            g["limit"] = body["contracts_limit"]
        return 200, {"is_auto_cancel_enabled": g["tripped"], "orders": []}

    def _book(self, ticker: str) -> dict:
        d = self.depths.get(ticker, Depth())
        sides = {"yes": dict(d.yes), "no": dict(d.no)}
        for o in self.orders.values():
            if o["ticker"] == ticker and o["status"] == "resting":
                s = sides[o["our_side"]]
                s[o["cents"]] = s.get(o["cents"], 0) + o["left"]
        return {f"{s}_dollars": [[f"{c / 100:.4f}", f"{n:.2f}"] for c, n in sorted(v.items())]
                for s, v in sides.items()}

    def _show(self, o: dict) -> dict:
        ours = o["cents"] / 100
        yes = ours if o["our_side"] == "yes" else 1 - ours
        return {"order_id": o["id"], "client_order_id": o["client_order_id"], "ticker": o["ticker"],
                "outcome_side": o["our_side"], "status": o["status"], "yes_price_dollars": f"{yes:.4f}",
                "no_price_dollars": f"{1 - yes:.4f}", "fill_count_fp": f"{o['fill']:.2f}",
                "remaining_count_fp": f"{o['left'] if o['status'] == 'resting' else 0:.2f}",
                "initial_count_fp": o["count"]}


# ------------------------------------------------------------------- report
def _average(rows, value) -> str:
    """Contract-weighted average in cents, over the fills where it's known."""
    got = [(value(r), r["n"]) for r in rows]
    got = [(v, n) for v, n in got if v is not None]
    if not got:
        return "no data yet"
    return f"{100 * sum(v * n for v, n in got) / sum(n for _, n in got):+.1f}c a contract ({len(got)} fills)"


WINDOWS = (("last hour before kickoff", 0, 3600), ("1 to 6 hours before", 3600, 6 * 3600),
           ("more than 6 hours before", 6 * 3600, float("inf")))


def verdict(rows: list, edge) -> str:
    """Do our fills beat Kalshi's last price before kickoff by more than luck? Each game
    counts once: its lines move together. Far quicker to show than profit does."""
    games: dict[str, list] = defaultdict(lambda: [0.0, 0.0])
    for r in rows:
        if edge(r) is not None:
            games[r["game"]][0] += r["n"] * edge(r)
            games[r["game"]][1] += r["n"]
    per = [100 * won / n for won, n in games.values()]
    if len(per) < MIN_GAMES:
        return f"NOT YET: {len(per)} of at least {MIN_GAMES} games."
    mean = sum(per) / len(per)
    luck = 2 * math.sqrt(sum((x - mean) ** 2 for x in per) / (len(per) - 1) / len(per))
    if mean > luck:
        return f"THE EDGE LOOKS REAL: {mean:+.2f}c a contract per game, luck is about {luck:.2f}c."
    return f"NO: {mean:+.2f}c a contract per game is not better than luck (about {luck:.2f}c)."


def series_of(row) -> str:
    return row["ticker"].split("-")[0]


def by_series(rows: list) -> dict[str, tuple]:
    """Bet type -> (games, average edge over Kalshi's last pre-game price, luck, contracts),
    in dollars a contract after fees. Each game counts once."""
    games: dict[str, dict] = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    for r in rows:
        if r["close_mid"] is not None:
            g = games[series_of(r)][r["game"]]
            g[0] += r["n"] * (r["close_mid"] - r["price"]) - r["fee"]
            g[1] += r["n"]
    out = {}
    for s, g in sorted(games.items()):
        per = [won / n for won, n in g.values()]
        mean = sum(per) / len(per)
        luck = (2 * math.sqrt(sum((x - mean) ** 2 for x in per) / (len(per) - 1) / len(per))
                if len(per) > 1 else math.inf)
        out[s] = len(per), mean, luck, sum(n for _, n in g.values())
    return out


def without_best_game(rows: list) -> str:
    """Is one lucky game carrying the result?"""
    games: dict[str, list] = defaultdict(lambda: [0.0, 0.0])
    for r in rows:
        if r["close_mid"] is not None:
            games[r["game"]][0] += r["n"] * (r["close_mid"] - r["price"]) - r["fee"]
            games[r["game"]][1] += r["n"]
    if len(games) < 3:
        return ""
    top = max(games, key=lambda g: games[g][0])
    rest = [v for g, v in games.items() if g != top]
    good = sum(v[0] > 0 for v in games.values())
    return (f"  Without the best game: {100 * sum(v[0] for v in rest) / sum(v[1] for v in rest):+.2f}c a contract. "
            f"{good} of {len(games)} games were above zero.")


def given_up(ledger: Ledger, odds: str) -> dict[str, str]:
    """Bet types our own fills say to stop trading -> why. See config.QUIT_GAMES."""
    if not config.QUIT_GAMES:
        return {}
    return {s: f"{100 * mean:+.2f}c a contract over {n} games, at best {100 * (mean + luck):+.2f}c"
            for s, (n, mean, luck, _) in by_series([r for r in ledger.rows() if r["odds"] == odds]).items()
            if n >= config.QUIT_GAMES and mean + luck < config.QUIT_EDGE}


def report(ledger: Ledger) -> str:
    out = []
    for odds in sorted({r["odds"] for r in ledger.rows()}):
        rows = [r for r in ledger.rows() if r["odds"] == odds]
        cost = lambda r: r["price"] + r["fee"] / r["n"]
        less = lambda col: lambda r: None if r[col] is None else r[col] - cost(r)
        done = [r for r in rows if r["payout"] is not None]
        still = [r for r in rows if r["payout"] is None]
        out.append(f"--- PAPER RESULTS: {odds} ---")
        if odds.startswith("practice"):
            out.append("PRACTICE ODDS are made up from Kalshi's own prices: this says nothing about profit.")
        out.append(f"{len(rows)} fills, {sum(r['n'] for r in rows):,.0f} contracts, "
                   f"${sum(r['n'] * r['price'] for r in rows):,.2f} paid, "
                   f"${sum(r['fee'] for r in rows):,.2f} in fees, {len({r['game'] for r in rows})} games")
        out.append("Edge after fees (what each fill was worth, minus what it cost):")
        out.append(f"  by the sportsbooks, when it filled    {_average(rows, less('fair'))}")
        out.append(f"  by the sportsbooks, last before pull  {_average(rows, less('close_fair'))}")
        out.append("By Kalshi's own middle price:")
        for col, label in (("m1", "1 minute later"), ("m5", "5 minutes later"),
                           ("m30", "30 minutes later"), ("close_mid", "last before pull")):
            out.append(f"  {label:36s}  {_average(rows, less(col))}")
        out.append("The same, last before pull, by when it filled:")
        for label, lo, hi in WINDOWS:
            part = [r for r in rows if lo <= r["pull_ts"] - r["ts"] < hi]
            if part:
                out.append(f"  {label:36s}  {_average(part, less('close_mid'))}")
        kinds = by_series(rows)
        if len(kinds) > 1:
            out.append("The same, last before pull, by bet type (each game counts once):")
            for s, (n, mean, luck, size) in kinds.items():
                out.append(f"  {s:36s}  {100 * mean:+.2f}c a contract, {size:,.0f} contracts, {n} game{'s' * (n != 1)}"
                           + (f", give or take {100 * luck:.2f}c" if n > 1 else ""))
        best = without_best_game(rows)
        if best:
            out.append(best)
        for s, why in given_up(ledger, odds).items():
            out.append(f"  STOPPED TRADING {s}: {why}")
        out.append("Ready for real money? " + verdict(rows, less("close_mid")))
        profit: dict[str, float] = defaultdict(float)
        for r in done:
            profit[r["game"]] += r["n"] * (r["payout"] - cost(r))
        if done:
            total, games = sum(profit.values()), len(profit)
            out.append(f"Settled: {len(done)} fills in {games} games, profit ${total:+,.2f}")
            for g, p in sorted(profit.items(), key=lambda x: x[1]):
                out.append(f"  {g:32s} ${p:+,.2f}")
            mean = total / games
            swing = 2 * math.sqrt(sum((p - mean) ** 2 for p in profit.values()) / max(1, games - 1) * games)
            if games < MIN_GAMES:
                out.append(f"  Too early to judge: {games} of at least {MIN_GAMES} games. Until then, trust "
                           f"the edge lines above more than the profit.")
            elif abs(total) < swing:
                out.append(f"  Could still be luck: results like these swing by about ${swing:,.0f} either way.")
            else:
                out.append("  Bigger than luck alone would usually explain.")
        if still:
            out.append(f"Not settled yet: {len(still)} fills, "
                       f"${sum(r['n'] * cost(r) for r in still):,.2f} at stake")
    return "\n".join(out) or "No paper fills yet."
