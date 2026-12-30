"""Saving raw prices, the phone alert, and staying quick with a full Sunday of lines."""
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

import alerts
import config
import recorder
import run_demo
from book import Book, Depth, Top
from kalshi_client import DemoClient
from mapping import MarketKey, match_markets
from order_manager import OrderManager, Snapshot
from pricing import BookQuote
from quoting import Desired
import paper


class Alert(unittest.TestCase):
    def setUp(self):
        self.now, self.sent, self.lines = 1000.0, [], []
        self.a = alerts.Alerts("chan", lambda *m: self.sent.append(m), lambda: self.now,
                               self.lines.append, background=False)

    def test_pushes_the_alarm_back_while_alive(self):
        for _ in range(60):                          # ten minutes of passes, 10 seconds apart
            self.a.alive()
            self.now += 10
        self.assertEqual([m[:2] for m in self.sent], [("POST", "chan/alive")] * 3)
        self.assertEqual(self.sent[0][3]["In"], "480s")
        self.assertLess(alerts.BEAT_S * 1.5, alerts.LATE_S)          # one missed push is no alarm
        self.assertLess(24 * 3600 / alerts.BEAT_S * .6, 250)         # 14 hours fit ntfy's daily limit

    def test_stopping_it_yourself_cancels_the_alarm_quietly(self):
        self.a.alive()
        self.a.stopped("Ctrl-C", wanted=True)
        self.assertEqual([m[:2] for m in self.sent[1:]], [("DELETE", "chan/alive")])

    def test_stopping_itself_says_why(self):
        self.a.alive()
        self.a.stopped("3 failed passes in a row", wanted=False)
        self.assertIn("3 failed passes", self.sent[1][2])

    def test_orders_left_behind_are_always_worth_a_message(self):
        self.a.stopped("Ctrl-C", wanted=True, left=2)
        self.assertIn("2 orders", self.sent[0][2])

    def test_says_when_it_is_back(self):
        self.a.alive()
        self.now += 3600                             # the Mac slept for an hour
        self.a.alive()
        self.assertIn("running again", self.sent[1][2])

    def test_a_broken_ntfy_never_reaches_the_bot(self):
        def down(*_):
            raise OSError("no internet")
        self.a.send = down
        for _ in range(3):
            self.a.alive()
            self.now += 300
        self.a.stopped("Ctrl-C", wanted=True)
        self.assertEqual(len(self.lines), 1)         # said once

    def test_off_without_a_channel(self):
        a = alerts.Alerts("", lambda *m: self.fail("sent"), background=False)
        a.alive()
        a.stopped("x", wanted=False)


def key(kind="nfl_rec", who="Nico Collins", line=4.5, start=5000.0):
    return MarketKey(kind, who, line, "2027-01-03", event_id="G", start_ts=start)


class Saving(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path, self.now, self.lines = os.path.join(d.name, "m.sqlite"), 100.0, []
        self.r = self.open()

    def open(self):
        r = recorder.Recorder(self.path, lambda: self.now, self.lines.append)
        self.addCleanup(lambda: r.con and r.con.close())
        return r

    def rows(self, sql):
        con = sqlite3.connect(self.path)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def test_writes_changes_only(self):
        m = {"v": key()}
        for yes in (-110, -110, -115):
            self.r.odds(m, {"v": {"fanduel": BookQuote("fanduel", yes, -110, ts=self.now)}})
            self.now += 60
        self.r.odds(m, {})                           # taken down
        self.r.odds(m, {})
        self.assertEqual(self.rows("SELECT ts, yes FROM odds ORDER BY ts"), [(100, -110), (220, -115), (280, None)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM seen"), [(5,)])
        self.assertEqual(self.rows("SELECT market_type, entity, line, start_ts FROM lines"),
                         [("nfl_rec", "Nico Collins", 4.5, 5000.0)])

    def test_kalshi_prices_books_and_trades(self):
        t = "KXNFLREC-27JAN03X-NCOLLINS-5"
        b = Book(Top(40, 44), Top(56, 60), 900)
        self.r.tops({t: key()}, {t: b})
        for _ in range(2):
            self.r.depths({t: Depth(((40, 10.0),), ((56, 5.0),))})
        trade = {"trade_id": "a", "created_time": "2027-01-03T17:00:00Z", "yes_price_dollars": "0.4400",
                 "count_fp": "7.00", "taker_outcome_side": "yes"}
        self.r.trades(t, [trade, trade])
        self.assertEqual(self.rows("SELECT bid, ask, volume FROM tops"), [(40, 44, 900)])
        self.assertEqual(self.rows("SELECT yes, no FROM books"), [("[[40,10.0]]", "[[56,5.0]]")])
        self.assertEqual(self.rows("SELECT yes_price, n, taker FROM trades"), [(.44, 7, "yes")])
        self.assertIn("1 trades", recorder.summary(self.path))

    def test_a_restart_adds_to_the_same_lines(self):
        self.r.odds({"v": key()}, {"v": {"fanduel": BookQuote("fanduel", -110, None)}})
        self.open().odds({"v": key(start=6000.0)}, {"v": {"fanduel": BookQuote("fanduel", -120, None)}})
        self.assertEqual(self.rows("SELECT id, start_ts FROM lines"), [(1, 6000.0)])

    def test_no_trouble_here_ever_stops_trading(self):
        self.r.tops({"t": key()}, {"t": "not a book"})               # any bug
        self.r.tops({"t": key()}, {})
        self.assertEqual(len(self.lines), 1)
        self.assertIn("trading goes on", self.lines[0])
        with mock.patch.object(recorder, "MAX_BYTES", 10):           # file too big
            self.open().tops({}, {})
        self.assertEqual(len(self.lines), 2)
        recorder.Recorder("/no/such/folder/x.sqlite", log=self.lines.append).tops({}, {})
        self.assertEqual(len(self.lines), 3)


class Sunday(unittest.TestCase):
    """Twelve games, 573 lines worth quoting, 160 orders: what Jan 3, 2027 looks like."""

    def base(self, n):
        return [Desired(f"KXNFLREC-G-P{i:03d}-5", "no", 40, 10, .4, "g", 9e9) for i in range(n)]

    def test_our_lines_every_time_the_rest_in_turns(self):
        base, looked = self.base(573), {}
        snap = Snapshot(resting={f"KXNFLREC-G-P{i:03d}-5": [] for i in range(160)})
        seen = set()
        for check in range(12):
            ask = run_demo.which_books(base, snap, looked)
            self.assertLessEqual(len(ask), 300)                      # three requests, not six
            self.assertLessEqual({*snap.resting}, set(ask))
            looked.update(dict.fromkeys(ask, check + 1))
            seen |= set(ask)
        self.assertEqual(len(seen), 573)

    def test_a_small_night_reads_everything(self):
        self.assertEqual(len(run_demo.which_books(self.base(90), Snapshot(), {})), 90)

    def test_no_new_order_on_a_line_we_did_not_look_at(self):
        base, asked = self.base(250), []

        class Ex:
            stream = None

            def depths(self, tickers):
                asked.append(set(tickers))
                return {t: Depth() for t in tickers}
        om = mock.Mock(client=Ex(), pulled_by_kalshi={}, clock=time.time, budget=2000, account_cap=1e9,
                       halted={}, check=None, unpriced={}, codes={}, shares={})
        om.sync.return_value, om.pull.return_value = Snapshot(), 0
        guard = mock.Mock(paused={}, code={})
        guard.allowed.side_effect = lambda b: (b, [])
        guard.alarms.return_value = set()
        run_demo.step(om, guard, base, {}, None, {})
        placed = {d.ticker for d in om.reconcile.call_args[0][0]}
        self.assertEqual(len(asked[0]), 100)
        self.assertLessEqual(placed, asked[0])
        self.assertTrue(placed)

    def test_paper_books_take_one_request_per_hundred_and_one_for_held_lines(self):
        calls = []

        def get(url, retries=0):
            calls.append(url)
            return {"orderbooks": [], "markets": []}
        ledger = paper.Ledger(":memory:")
        self.addCleanup(ledger.con.close)
        now = time.time()
        for i in range(40):                          # held lines need prices too
            ledger.add(ts=now, ticker=f"H{i}", side="no", price=.4, n=1, fee=0, pull_ts=now + 999)
        ex = paper.PaperExchange(ledger, 1000, get=get)
        client = DemoClient("p", "", transport=ex)
        client.depths([f"T{i}" for i in range(260)])
        self.assertEqual(sum("orderbooks" in u for u in calls), 4)
        self.assertEqual(sum(f"tickers=H{i}&" in u + "&" for u in calls for i in range(40)), 40)
        calls.clear()
        client.depths([f"T{i}" for i in range(260)])                 # held ones are fresh enough
        self.assertEqual(sum("orderbooks" in u for u in calls), 3)

    def test_matching_a_full_sunday_is_quick(self):
        kalshi = {f"K{p}-{n}": key(who=f"Player Number{p} Smith", line=n + .5) for p in range(360) for n in range(8)}
        vendor = {f"V{p}-{n}": key(who=f"Player Numbr{p} Smith" if p % 3 else f"Someone Else{p}", line=n + .5)
                  for p in range(360) for n in range(8)}
        began = time.process_time()
        got = match_markets(kalshi, vendor, overrides={})
        self.assertLess(time.process_time() - began, 20)             # it was minutes
        self.assertEqual(len(got), 2880)


class Loop(unittest.TestCase):
    def test_the_loop_reports_each_good_pass_and_the_end(self):
        client = mock.Mock(stream=None)
        client.equity.return_value = 1000.0
        client.resting_orders.return_value = client.positions.return_value = []
        om = OrderManager(client, ":memory:", log=lambda *_: None)
        self.addCleanup(om.con.close)
        phone = mock.Mock()
        run_demo.trade(om, lambda snap: ([], {}), 2, 1, sleep=lambda s: None, stop_file="no-such-file", phone=phone)
        self.assertEqual(phone.alive.call_count, 2)
        phone.stopped.assert_called_once_with("finished", True, 0)

        def broken(snap):
            raise ValueError("no odds")
        phone.reset_mock()
        run_demo.trade(om, broken, None, 1, sleep=lambda s: None, stop_file="no-such-file", phone=phone)
        phone.alive.assert_not_called()
        self.assertFalse(phone.stopped.call_args[0][1])


if __name__ == "__main__":
    unittest.main()
