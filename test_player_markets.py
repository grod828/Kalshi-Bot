"""Pricing NFL catches, yards and 2+ touchdowns straight from FanDuel at Kalshi's number."""
import sqlite3
import time
import unittest

import config
from audit import SCHEMA, ladder_fair, run_audit_pass
from kalshi_markets import event_to_keys
from mapping import MarketKey, match_markets
from pricing import BookQuote, american_to_prob
from quoting import Config as StratConfig
from sgo_adapter import parse_events

D = "2026-12-31"


def kalshi(series, title, strike):
    return {"event_ticker": f"{series}-26DEC31BALCIN", "title": "x", "markets": [
        {"ticker": f"{series}-26DEC31BALCIN-CINCHASE1-{strike}", "status": "active", "title": title,
         "strike_type": "greater", "floor_strike": strike}]}


class Listings(unittest.TestCase):
    def test_kalshi_lines_get_the_right_type(self):
        k, = event_to_keys("nfl_rec", kalshi("KXNFLREC", "Ja'Marr Chase: 4+ receptions", 3.5)).values()
        self.assertEqual((k.entity, k.line), ("Ja'Marr Chase", 3.5))
        one = kalshi("KXNFLTD", "Ja'Marr Chase: 1+ touchdowns", .5)
        two = kalshi("KXNFLTD", "Ja'Marr Chase: 2+ touchdowns", 1.5)
        self.assertEqual([len(event_to_keys(t, e)) for t in ("nfl_attd", "nfl_multi_td") for e in (one, two)],
                         [1, 0, 0, 1])

    def test_fanduel_alternate_lines_are_read(self):
        odd = lambda stat, line, alts: {
            "statID": stat, "betTypeID": "ou", "sideID": "over", "periodID": "game", "statEntityID": "JC",
            "byBookmaker": {"fanduel": {"odds": "-158", "overUnder": line, "available": True, "altLines": [
                {"odds": o, "overUnder": x, "available": True} for x, o in alts]}}}
        ev = {"eventID": "E", "status": {"startsAt": "2027-01-01T01:15:00Z"},
              "players": {"JC": {"name": "Ja'Marr Chase"}},
              "odds": {"a": odd("receiving_receptions", "6.5", [("7.5", "+116")]),
                       "b": odd("touchdowns", "0.5", [("1.5", "+600")])}}
        markets, _ = parse_events([ev])
        self.assertEqual(sorted((m.market_type, m.line) for m in markets.values()),
                         [("nfl_multi_td", 1.5), ("nfl_rec", 6.5), ("nfl_rec", 7.5)])


class Pricing(unittest.TestCase):
    def price(self, vendor_line, quote, blend=True):
        now = time.time()
        k = {"K": MarketKey("nfl_rec", "Ja'Marr Chase", 7.5, D, event_id="KXNFLREC-26DEC31BALCIN",
                            start_ts=now + 1800)}
        v = {"V": MarketKey("nfl_rec", "Ja'Marr Chase", vendor_line, D, event_id="E", start_ts=now + 1800)}
        con = sqlite3.connect(":memory:")
        con.executescript(SCHEMA)
        odds = {}
        run_audit_pass(match_markets(k, v), k, {"V": {"fanduel": BookQuote("fanduel", *quote, ts=now)}},
                       StratConfig(blend=blend), con, vendor_markets=v, odds=odds)
        return odds["K"][1] if odds else None

    def test_both_sides_are_devigged(self):
        self.assertAlmostEqual(self.price(7.5, (100, -120)), .5 / (.5 + 120 / 220), places=6)

    def test_an_over_alone_loses_its_padding(self):
        self.assertAlmostEqual(self.price(7.5, (300, None)), .25 ** config.FD_CURVE, places=6)

    def test_a_nearby_number_is_not_the_same_bet(self):
        self.assertIsNone(self.price(6.5, (-158, 118)))

    def test_the_curve_pads_longshots_most(self):
        ratio = lambda odds: american_to_prob(odds) / ladder_fair(american_to_prob(odds))
        self.assertGreater(ratio(1500), ratio(300))
        self.assertGreater(ratio(300), ratio(-200) - 1e-9)
        self.assertGreaterEqual(ratio(-600), config.FD_CURVE_MIN - 1e-9)


if __name__ == "__main__":
    unittest.main()
