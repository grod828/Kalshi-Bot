"""Live order books: the copy is right, and never used when it might not be."""
import json
import threading
import time
import unittest

import stream
from book import depth_from_api
from kalshi_client import DemoClient

try:
    from websockets.sync.server import serve
except ImportError:                                  # optional, like the stream itself
    serve = None

T = "KXNFLREC-26DEC31BALCIN-CINCHASE1-4"


def snapshot(seq, ticker=T, yes=(("0.4000", "10.00"),), no=(("0.5800", "5.00"),)):
    return {"type": "orderbook_snapshot", "sid": 7, "seq": seq, "msg": {
        "market_ticker": ticker, "yes_dollars_fp": [list(x) for x in yes], "no_dollars_fp": [list(x) for x in no]}}


def delta(seq, price, by, side="yes", ticker=T):
    return {"type": "orderbook_delta", "sid": 7, "seq": seq, "msg": {
        "market_ticker": ticker, "price_dollars": price, "delta_fp": by, "side": side}}


class Copy(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.s = stream.BookStream(None, log=lambda m: None, clock=lambda: self.now)
        self.s.heard = self.now
        self.s.apply({"type": "subscribed", "id": 3, "msg": {"channel": "orderbook_delta", "sid": 7}})

    def test_changes_are_applied(self):
        self.s.apply(snapshot(1))
        self.s.apply(delta(2, "0.4100", "3.00"))
        self.s.apply(delta(3, "0.4000", "-10.00"))
        self.s.apply(delta(4, "0.5800", "2.50", "no"))
        d = depth_from_api(self.s.books([T])[T])
        self.assertEqual((d.yes, d.no), (((41.0, 3.0),), ((58.0, 7.5),)))

    def test_a_missed_message_is_fatal(self):
        self.s.apply(snapshot(1))
        with self.assertRaises(stream.Broken):
            self.s.apply(delta(3, "0.4100", "3.00"))

    def test_other_replies_count_in_the_sequence(self):
        self.s.apply(snapshot(1))
        self.s.apply({"type": "ok", "id": 4, "sid": 7, "seq": 2, "msg": {}})
        self.s.apply(delta(3, "0.4100", "3.00"))
        self.assertIn(["0.4100", "3.00"], self.s.books([T])[T]["yes_dollars"])

    def test_no_answer_unless_every_book_is_here_and_current(self):
        self.s.apply(snapshot(1))
        self.assertIsNone(self.s.books([T, "OTHER"]))
        self.assertIn("OTHER", self.s.want)
        self.assertIsNotNone(self.s.books([T]))
        self.now += stream.STALE_S + 1
        self.assertIsNone(self.s.books([T]))

    def test_a_read_only_key_still_gets_books(self):
        self.s.apply({"type": "error", "id": 1, "msg": {"code": 9, "msg": "no fills for you"}})
        with self.assertRaises(stream.Broken):
            self.s.apply({"type": "error", "id": 3, "msg": {"code": 27, "msg": "too many requests"}})

    def test_the_client_falls_back_to_asking(self):
        asked = []

        def rest(method, path, params, body):
            asked.append(params["tickers"])
            return 200, {"orderbooks": [{"ticker": t, "orderbook_fp": {"yes_dollars": [["0.3000", "1.00"]]}}
                                        for t in params["tickers"]]}
        c = DemoClient("k", "", transport=rest)
        c.stream = self.s
        self.assertEqual(c.depths([T])[T].yes, ((30.0, 1.0),))
        self.s.apply(snapshot(1))
        self.assertEqual(c.depths([T])[T].yes, ((40.0, 10.0),))
        self.assertEqual(asked, [[T]])

    def test_without_a_key_there_is_no_stream(self):
        self.assertIsNone(stream.connect("demo", "", "missing.key", log=lambda m: None))


@unittest.skipUnless(serve, "needs `pip install websockets`")
class Server(unittest.TestCase):
    """The real thread against a small stand-in for Kalshi's server."""

    def setUp(self):
        self.said, self.visits, self.skip = [], 0, threading.Event()
        self.server = serve(self.kalshi, "127.0.0.1", 0)
        port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        from websockets.sync.client import connect
        self.s = stream.BookStream(lambda: connect(f"ws://127.0.0.1:{port}", ping_interval=None, proxy=None),
                                   log=self.said.append)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.s.stop)

    def kalshi(self, ws):
        self.visits += 1
        seq = 0
        for raw in ws:
            m = json.loads(raw)
            p = m["params"]
            if p.get("channels") == ["fill"]:
                ws.send(json.dumps({"type": "error", "id": m["id"], "msg": {"code": 9, "msg": "no"}}))
                continue
            if m["cmd"] == "subscribe":
                ws.send(json.dumps({"type": "subscribed", "id": m["id"],
                                    "msg": {"channel": "orderbook_delta", "sid": 7}}))
            for t in p["market_tickers"]:
                seq += 1
                ws.send(json.dumps(snapshot(seq, t)))
            if self.visits == 1 and "SECOND" in p["market_tickers"]:
                self.skip.wait(5)
                ws.send(json.dumps(delta(seq + 2, "0.4100", "1.00")))        # one message lost

    def until(self, what):
        end = time.time() + 5
        while time.time() < end:
            got = what()
            if got:
                return got
            time.sleep(.01)
        self.fail("timed out")

    def test_connects_adds_markets_and_recovers_from_a_lost_message(self):
        self.s.start()
        self.assertIsNone(self.s.books([T]))
        self.until(lambda: self.s.books([T]))
        self.until(lambda: self.s.books([T, "SECOND"]))
        self.assertEqual(self.visits, 1)
        self.skip.set()
        self.until(lambda: self.visits == 2)
        self.until(lambda: self.s.books([T, "SECOND"]))
        self.assertTrue(any("missed a message" in x for x in self.said))
        self.assertTrue(self.s.wait(1))


if __name__ == "__main__":
    unittest.main()
