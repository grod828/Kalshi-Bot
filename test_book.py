"""Our price vs Kalshi's own order book. Run: python -m unittest -v"""
import sqlite3
import unittest

import audit
import book
from fees import FeeSchedule
from kalshi_markets import LiveKalshiMarkets
from mapping import MarketKey, match_markets
from pricing import BookQuote
from quoting import Config as StratConfig
from unittest import mock

# Real market, Dec 24 2026
AVL = {"ticker": "KXEPLCORNERS-26DEC26AVLLEE-8", "status": "active", "title": "8+ total corners",
       "strike_type": "greater_or_equal", "floor_strike": 8, "yes_bid_dollars": "0.7200",
       "yes_ask_dollars": "0.7800", "no_bid_dollars": "0.2200", "no_ask_dollars": "0.2800",
       "yes_bid_size_fp": "500.00", "yes_ask_size_fp": "3468.00", "volume_fp": "28.92"}
FREE = lambda p: 0.0


class BookTests(unittest.TestCase):
    def test_both_sides_from_a_real_market(self):
        b = book.from_market(AVL)
        self.assertEqual((b.yes.bid, b.yes.ask), (72, 78))
        self.assertEqual((b.no.bid, b.no.ask, b.no.bid_size), (22, 28, 3468))   # = Kalshi's no_*
        self.assertEqual(b.volume, 28.92)

    def test_empty_sides(self):
        b = book.from_market({"yes_bid_dollars": "0.0000", "yes_ask_dollars": "1.0000"})
        self.assertEqual((b.yes.bid, b.yes.ask, b.no.bid, b.no.ask), (None,) * 4)
        self.assertEqual(book.from_market({}).no.bid, None)

    def test_position_of_our_no_bid(self):
        b = book.from_market(AVL)                       # NO 22 / 28
        for ours, want in ((21, "behind"), (22, "joins"), (23, "best"), (27, "best"),
                           (28, "crosses"), (30, "crosses"), (None, "")):
            self.assertEqual(book.compare(b, "no", ours, .70, FREE).position, want, ours)

    def test_edge_to_lead_is_one_cent_over_the_best_order_after_fees(self):
        b = book.from_market(AVL)
        c = book.compare(b, "no", None, .72, FREE)      # NO fair 28c, lead at 23c
        self.assertAlmostEqual(c.edge_to_lead, .05)
        c = book.compare(b, "no", None, .72, lambda p: .01)
        self.assertAlmostEqual(c.edge_to_lead, .04)
        self.assertAlmostEqual(book.compare(b, "yes", None, .80, FREE).edge_to_lead, .07)

    def test_one_cent_gap_cannot_be_led(self):
        b = book.from_market({"yes_bid_dollars": "0.34", "yes_ask_dollars": "0.35"})
        self.assertIsNone(book.compare(b, "no", None, .36, FREE).edge_to_lead)

    def test_empty_book_anyone_leads(self):
        self.assertEqual(book.compare(book.from_market({}), "no", 5, .9, FREE).position, "best")

    def test_live_discovery_keeps_the_book(self):
        ev = {"event_ticker": "KXEPLCORNERS-26DEC26AVLLEE", "title": "Aston Villa vs Leeds United: "
              "Total Corners", "markets": [AVL, dict(AVL, ticker="closed", status="closed")]}
        live = LiveKalshiMarkets(series={"corners": ["KXEPLCORNERS"]}, pause_s=0, verbose=False)
        with mock.patch.object(live, "events", return_value=[ev]), \
                mock.patch.object(live, "series_info", return_value={}):
            live.fetch()
        self.assertEqual(set(live.books), {AVL["ticker"]})


class AuditBookTests(unittest.TestCase):
    def run_pass(self, books):
        con = sqlite3.connect(":memory:")
        con.executescript(audit.SCHEMA)
        kalshi = {AVL["ticker"]: MarketKey("corners", "Aston Villa vs Leeds United", 7.5,
                                           "2026-12-26", event_id="KXEPLCORNERS-26DEC26AVLLEE")}
        vendor = {"v": MarketKey("corners", "Aston Villa vs Leeds United", 7.5, "2026-12-26")}
        quotes = {"v": {"fanduel": BookQuote("fanduel", -320, 240, ts=1000.0)}}
        audit.run_audit_pass(match_markets(kalshi, vendor, overrides={}), kalshi, quotes,
                             StratConfig(), con, enforce_window=False, vendor_markets=vendor, ts=1000.0, books=books,
                             fees_by_ticker={AVL["ticker"]: FeeSchedule("quadratic", 1.0, "s")})
        return con

    def test_logged_and_reported(self):
        con = self.run_pass({AVL["ticker"]: book.from_market(AVL)})
        side, ours, bid, ask, pos, edge = con.execute(
            "SELECT side, our_price, best_bid, best_ask, position, edge_to_lead FROM book_log").fetchone()
        self.assertEqual((side, ours, bid, ask, pos), ("no", 24, 22, 28, "best"))
        self.assertAlmostEqual(edge, 1 - BookQuote("f", -320, 240).fair_yes() - .23)
        r = audit.book_report(con)
        self.assertIn("we'd bid NO on 1: 1 best", r)
        self.assertIn("keep our minimum edge: 1 of 1", r)
        self.assertIn("median 6c", r)

    def test_no_book_no_section(self):
        self.assertEqual(audit.book_report(self.run_pass({})), "")


if __name__ == "__main__":
    unittest.main()
