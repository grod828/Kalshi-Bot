"""Kalshi's order books pushed to us as they change, instead of asked for every 2 seconds.

A background thread keeps one WebSocket open and applies each change to its copy of the
books. The bot reads that copy, and wakes up as soon as something moves. It never relies
on the stream alone: books() answers only while the copy is provably current, and the
callers go back to asking Kalshi directly (REST) whenever it isn't.

What makes a copy unusable: a skipped message number, no sign of life for STALE_S, a
dropped connection, or a market whose first full book hasn't arrived.

Receives only: it can't place or cancel anything. Kalshi wants a key even for public
books, so it needs `pip install websockets` and:
  demo site   the demo key the bot already uses
  --paper     a READ-ONLY key from kalshi.com, in KALSHI_READ_KEY_ID and KALSHI_READ_KEY_PATH
Without them the bot works as before, just slower to notice.
"""
from __future__ import annotations

import json
import threading
import time

import kalshi_client

PATH = "/trade-api/ws/v2"
HOSTS = {"demo": "wss://external-api-ws.demo.kalshi.co", "prod": "wss://external-api-ws.kalshi.com"}
STALE_S = 5                      # nothing heard, not even an answer to our ping: don't trust it
PING_S = 2
RETRY_S = (1, 2, 5, 15, 30, 60)  # Kalshi turns away fast reconnects


class Broken(Exception):
    """The connection or our copy of the books is no good: start over."""


def headers(key_id: str, key) -> dict:
    ts = str(int(time.time() * 1000))
    return {"KALSHI-ACCESS-KEY": key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": kalshi_client.sign(key, (ts + "GET" + PATH).encode())}


def dial(env: str, key_id: str, key):
    from websockets.sync.client import connect
    return connect(HOSTS[env] + PATH, additional_headers=headers(key_id, key), open_timeout=10,
                   ping_interval=None, max_size=None)


class BookStream:
    def __init__(self, dial, log=print, clock=time.monotonic):
        self.dial, self.log, self.clock = dial, log, clock
        self.lock, self.moved, self.stopping = threading.Lock(), threading.Event(), threading.Event()
        self.want: set[str] = set()
        self.thread: threading.Thread | None = None
        self.up = False
        self._reset()

    def _reset(self) -> None:
        with self.lock:
            self.copy: dict[str, dict] = {}          # ticker -> {"yes": {"0.4200": 10.0}, "no": ...}
            self.asked: set[str] = set()
            self.sid, self.seq, self.heard = None, None, 0.0

    # ------------------------------------------------------- used by the bot
    def start(self) -> "BookStream":
        self.thread = threading.Thread(target=self._run, name="kalshi-books", daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        self.stopping.set()
        if self.thread:
            self.thread.join(5)

    def books(self, tickers: list[str]) -> dict[str, dict] | None:
        """ticker -> book, in the shape of Kalshi's REST orderbook_fp. None unless every one
        of them is current; asking also subscribes to the ones we don't have yet."""
        with self.lock:
            self.want.update(tickers)
            if self.clock() - self.heard > STALE_S or any(t not in self.copy for t in tickers):
                return None
            return {t: {f"{s}_dollars": sorted([p, f"{n:.2f}"] for p, n in self.copy[t][s].items())
                        for s in ("yes", "no")} for t in tickers}

    def wait(self, seconds: float) -> bool:
        """Sleep until a book moves or one of our orders fills. False: nothing happened."""
        moved = self.moved.wait(seconds)
        self.moved.clear()
        return moved

    # ----------------------------------------------------------- the thread
    def _run(self) -> None:
        fails = 0
        while not self.stopping.is_set():
            try:
                with self.dial() as ws:
                    self._listen(ws)
            except Exception as e:                   # whatever it is, REST carries on meanwhile
                if self.up:
                    fails = 0
                if self.up or fails == 0:
                    self.log(f"  live order books lost ({type(e).__name__}: {e}); asking every few seconds instead")
                self.up = False
                self._reset()
                self.moved.set()                     # look again now, the slow way
                self.stopping.wait(RETRY_S[min(fails, len(RETRY_S) - 1)])
                fails += 1

    def _listen(self, ws) -> None:
        self._reset()
        ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {"channels": ["fill"]}}))
        pong, pinged, n = None, 0.0, 2
        while not self.stopping.is_set():
            now = self.clock()
            if pong is not None and pong.is_set():
                self.heard, pong = now, None
            if pong is None and now - pinged >= PING_S:
                pong, pinged = ws.ping(), now
            if pong is not None and now - pinged > STALE_S:
                raise Broken("no answer from Kalshi")
            with self.lock:
                new = sorted(self.want - self.asked)
            if new and (self.sid is not None or not self.asked):
                n += 1
                self._ask(ws, n, new)
            try:
                raw = ws.recv(timeout=0.25)
            except TimeoutError:
                continue
            self.heard = self.clock()
            self.apply(json.loads(raw))

    def _ask(self, ws, n: int, new: list[str]) -> None:
        # use_yes_price is sent because Kalshi says its default will change
        body = ({"cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_tickers": new,
                                                "use_yes_price": False}} if self.sid is None else
                {"cmd": "update_subscription", "params": {"sid": self.sid, "action": "add_markets",
                                                          "market_tickers": new}})
        ws.send(json.dumps({"id": n, **body}))
        with self.lock:
            self.asked.update(new)

    def apply(self, d: dict) -> None:
        kind, m = d.get("type"), d.get("msg") or {}
        if kind == "fill":
            self.moved.set()
            return
        elif kind == "subscribed" and m.get("channel") == "orderbook_delta":
            self.sid = m["sid"]
            return
        elif kind == "error":
            if d.get("id") != 1:                     # 1: a read-only key has no fills to send
                raise Broken(f"Kalshi said {m.get('code')}: {m.get('msg')}")
            return
        if self.sid is None and kind == "orderbook_snapshot":
            self.sid = d["sid"]
        if self.sid is not None and d.get("sid") == self.sid and d.get("seq") is not None:
            if self.seq is not None and d["seq"] != self.seq + 1:
                raise Broken(f"missed a message ({self.seq} then {d['seq']})")
            self.seq = d["seq"]
            if kind == "orderbook_snapshot":
                with self.lock:
                    self.copy[m["market_ticker"]] = {
                        s: {p: float(n) for p, n in m.get(f"{s}_dollars_fp") or []} for s in ("yes", "no")}
                    if not self.up and self.want <= set(self.copy):
                        self.up = True
                        self.log(f"  live order books on: {len(self.copy)} markets")
                self.moved.set()
            elif kind == "orderbook_delta":
                with self.lock:
                    side = self.copy[m["market_ticker"]][m["side"]]
                    left = side.get(m["price_dollars"], 0.0) + float(m["delta_fp"])
                    if left > 0.005:
                        side[m["price_dollars"]] = left
                    else:
                        side.pop(m["price_dollars"], None)
                self.moved.set()


def connect(env: str, key_id: str, key_path: str, log=print) -> BookStream | None:
    """A running stream, or None (with the reason) if this computer can't have one."""
    if not key_id:
        return None
    try:
        import websockets.sync.client                # noqa: F401
        key = kalshi_client.load_key(key_path)
    except ImportError:
        log("No live order books: run `pip install websockets cryptography` to turn them on.")
        return None
    except (OSError, ValueError) as e:
        log(f"No live order books: couldn't read the key file ({e}).")
        return None
    return BookStream(lambda: dial(env, key_id, key), log).start()
