"""Per-game loss cap and pre-game quoting window. Run: python -m unittest -v"""
import re
import sqlite3
import unittest

import audit
import config
from fees import FeeSchedule
from mapping import MarketKey, match_markets
from pricing import BookQuote
from quoting import Config as StratConfig
from quoting import cap_game_risk, quiet_start, quote_window
from sgo_adapter import parse_events
from test_sgo_adapter import nfl_event

NOW = 2_000_000.0
H = 3600
FREE = FeeSchedule("quadratic", 1.0, "series")
CAP = StratConfig().event_budget


class CapTests(unittest.TestCase):
    def test_cap_is_one_percent_of_200k(self):
        self.assertEqual((StratConfig().bankroll, CAP), (200_000, 2_000))

    def test_within_budget_untouched(self):
        self.assertEqual(cap_game_risk([(100, .5, False), (100, .4, False)], 100), [100, 100])

    def test_over_budget_scaled_evenly_and_fits(self):
        ns = cap_game_risk([(1000, .5, False), (1000, .3, False), (1000, .4, False)], 600)
        self.assertEqual(ns, [500, 500, 500])

    def test_field_market_counts_only_its_largest(self):
        orders = [(1000, .8, True), (1000, .9, True), (1000, .1, False)]   # worst 900 + 100
        self.assertEqual(cap_game_risk(orders, 1000), [1000, 1000, 1000])
        self.assertEqual(cap_game_risk(orders, 500), [500, 500, 500])


class WindowTests(unittest.TestCase):
    def state(self, hours, mtype="corners"):
        return quote_window(NOW + hours * H, NOW, mtype)

    def test_opens_12h_before(self):
        self.assertIn("not open yet", self.state(12.01)[0])
        self.assertEqual(self.state(12), ("", 0.0))

    def test_pulled_before_kickoff_and_after(self):
        cushion = config.QUOTE_PULL_MIN_BEFORE_START / 60
        self.assertEqual(self.state(cushion + .01)[0], "")
        for h in (cushion, 0, -1):
            self.assertIn("pulled", self.state(h)[0])
        self.assertGreater(cushion, config.LOOP_SECONDS / H)      # longer than one pass

    def test_unknown_start_never_quotes(self):
        self.assertIn("unknown", quote_window(None, NOW, "corners")[0])

    def test_lineup_edge_on_player_props_only(self):
        self.assertEqual(self.state(3, "mlb_hr"), ("", 0.01))
        self.assertEqual(self.state(5, "mlb_hr"), ("", 0.0))
        self.assertEqual(self.state(3, "corners"), ("", 0.0))


    def test_nfl_props_stay_out_around_the_inactives_list(self):
        for h, want in ((11, ("", .01)), (101 / 60, ("", .01)), (1, ("", 0.0)), (.5, ("", 0.0))):
            self.assertEqual(self.state(h, "nfl_attd"), want, h)
        for h in (100 / 60, 1.5, 61 / 60):
            self.assertIn("inactives", self.state(h, "nfl_attd")[0], h)
            self.assertEqual(self.state(h, "corners")[0], "")
        start = NOW + 3 * H
        self.assertEqual(quiet_start(start, NOW, "nfl_attd"), start - 100 * 60)     # orders expire then
        self.assertEqual(quiet_start(start, start - 50 * 60, "nfl_attd"), 0)
        self.assertEqual(quiet_start(start, NOW, "corners"), 0)


class AuditLimitTests(unittest.TestCase):
    ODDS = {6.5: (-500, 350), 7.5: (-320, 240), 8.5: (-200, 150), 9.5: (-125, -125), 10.5: (-110, -125)}

    def run_games(self, starts, extra=()):
        """starts: {game code: kickoff ts}; each game gets five corners lines."""
        con = sqlite3.connect(":memory:")
        con.executescript(audit.SCHEMA)
        kalshi, vendor, quotes = {}, {}, {}
        for g, start in starts.items():
            for line, (o, u) in self.ODDS.items():
                kalshi[f"K{g}-{line}"] = MarketKey("corners", f"{g} vs Rest", line, "2026-12-26",
                                                   event_id=f"KXEPLCORNERS-26DEC26{g}")
                vendor[f"v{g}{line}"] = MarketKey("corners", f"{g} vs Rest", line, "2026-12-26",
                                                  start_ts=start)
                quotes[f"v{g}{line}"] = {"fanduel": BookQuote("fanduel", o, u, ts=NOW)}
        st = audit.run_audit_pass(match_markets(kalshi, vendor, overrides={}), kalshi, quotes,
                                  StratConfig(), con, vendor_markets=vendor, ts=NOW,
                                  fees_by_ticker={t: FREE for t in kalshi})
        rows = con.execute("SELECT kalshi_ticker, would_quote_price, would_quote_contracts, reason "
                           "FROM band_log WHERE quotable").fetchall()
        return st["corners"], rows

    def risk(self, rows, game):
        return sum(p / 100 * n for t, p, n, _ in rows if t.startswith(f"K{game}-"))

    def test_five_corners_lines_stay_under_the_cap(self):
        _, rows = self.run_games({"AAA": NOW + 6 * H})
        self.assertEqual(len(rows), 5)
        self.assertLessEqual(self.risk(rows, "AAA"), CAP)
        self.assertGreater(self.risk(rows, "AAA"), CAP * .97)     # used, not wasted
        for _, _, n, reason in rows:
            self.assertEqual(int(re.search(r"x(\d+)", reason)[1]), n)   # log says what we'd send

    def test_each_game_has_its_own_cap(self):
        _, rows = self.run_games({"AAA": NOW + 6 * H, "BBB": NOW + 6 * H})
        for g in ("AAA", "BBB"):
            self.assertGreater(self.risk(rows, g), CAP * .97)
            self.assertLessEqual(self.risk(rows, g), CAP)

    def test_only_games_inside_the_window_quote(self):
        st, rows = self.run_games({"FAR": NOW + 30 * H, "NOW": NOW + 6 * H, "OLD": NOW - 60, "TBD": None})
        self.assertEqual({t[1:4] for t, *_ in rows}, {"NOW"})
        self.assertEqual({k.split(": ")[1]: n for k, n in st["skipped"].items()},
                         {"not open yet": 5, "pulled for game start": 5, "start time unknown": 5})

    def test_cap_spans_markets_on_the_same_game(self):
        con = sqlite3.connect(":memory:")
        con.executescript(audit.SCHEMA)
        kalshi, vendor, quotes = {}, {}, {}
        for i in range(12):                                       # 12 x $500 = $6,000 uncapped
            series, mt = (("KXNFLTD", "nfl_attd"), ("KXNFLFIRSTTD", "nfl_first_td"))[i % 2]
            kalshi[f"K{i}"] = MarketKey(mt, f"Player {'abcdefghijkl'[i]}", None, "2026-12-24",
                                        event_id=f"{series}-26DEC24HOUPHI")
            vendor[f"v{i}"] = MarketKey(mt, f"Player {'abcdefghijkl'[i]}", None, "2026-12-24",
                                        event_id="E", start_ts=NOW + .9 * H)
            quotes[f"v{i}"] = {"fanduel": BookQuote("fanduel", -200, None, ts=NOW)}
        audit.run_audit_pass(match_markets(kalshi, vendor, overrides={}), kalshi, quotes,
                             StratConfig(), con, vendor_markets=vendor, ts=NOW,
                             fees_by_ticker={t: FREE for t in kalshi})
        rows = con.execute("SELECT market_type, would_quote_price / 100.0 * would_quote_contracts "
                           "FROM band_log WHERE quotable").fetchall()
        self.assertEqual(len(rows), 12)
        worst = (sum(r for m, r in rows if m == "nfl_attd")
                 + max(r for m, r in rows if m == "nfl_first_td"))
        self.assertLessEqual(worst, CAP)
        self.assertGreater(worst, CAP * .97)


class StartTimeTests(unittest.TestCase):
    def test_vendor_kickoff_reaches_the_market_key(self):
        markets, _ = parse_events([nfl_event()], fetched_at=1.0)
        self.assertEqual({m.start_ts for m in markets.values()}, {1795137300.0})   # 01:15 UTC Nov 20


if __name__ == "__main__":
    unittest.main()
