"""Pilot: anytime TD + first TD priced from FanDuel, and the volatility layer.
Run: python -m unittest -v"""
import math
import sqlite3
import unittest
from unittest import mock

import audit
import config
import volatility as v
from fees import FeeSchedule
from kalshi_markets import event_to_keys
from mapping import MarketKey, match_markets
from pricing import BookQuote, american_to_prob
from quoting import Config as StratConfig
from sgo_adapter import parse_events

BAR = config.VOL_BAR_SECONDS
NO_MAKER_FEE = FeeSchedule("quadratic", 1.0, "series")


def series(prices, start=0.0, step=BAR):
    return [(start + i * step, p) for i, p in enumerate(prices)]


class IndicatorTests(unittest.TestCase):
    def test_bars_fill_gaps_with_last_close(self):
        bars = v.make_bars([(0, .30), (100, .32), (3 * BAR + 1, .31)], BAR)
        self.assertEqual(bars[0], (.30, .32, .30, .32))
        self.assertEqual(bars[1], bars[2])
        self.assertEqual(bars[1], (.32, .32, .32, .32))
        self.assertEqual(len(bars), 4)

    def test_true_range_uses_gaps(self):
        bars = [(.30, .30, .30, .30), (.35, .36, .35, .36)]   # gapped up 5c
        self.assertAlmostEqual(v.true_ranges(bars)[1], .06)

    def test_atr_wilder(self):
        # each bar: low .1i, high .1i+.02, close .1i+.01 -> true ranges .02, .11, .11, .11
        bars = [(0, .1 * i + .02, .1 * i, .1 * i + .01) for i in range(4)]
        self.assertEqual([round(x, 9) for x in v.true_ranges(bars)], [.02, .11, .11, .11])
        # n=2: seed (.02+.11)/2 = .065, then (.065+.11)/2 = .0875, then (.0875+.11)/2 = .09875
        self.assertAlmostEqual(v.atr(bars, 2), .09875)
        self.assertAlmostEqual(v.atr(bars, 4), (.02 + .11 * 3) / 4)

    def test_efficiency_ratio(self):
        straight = v.make_bars(series([.30, .31, .32, .33]), BAR)
        chop = v.make_bars(series([.30, .32, .30, .32, .30]), BAR)
        self.assertAlmostEqual(v.efficiency_ratio(straight, 3), 1.0)
        self.assertAlmostEqual(v.efficiency_ratio(chop, 4), 0.0)

    def test_bollinger_half_width(self):
        bars = v.make_bars(series([.30, .32] * 5), BAR)
        self.assertAlmostEqual(v.bollinger_half_width(bars, 10, 2.0), 2 * .01)

    def test_chaikin_needs_history_then_measures_range_growth(self):
        quiet = [(0, .30 + .002, .30, .30)] * 6
        busy = [(0, .30 + .010, .30, .30)] * 4
        self.assertIsNone(v.chaikin_volatility(quiet[:5], 5, 5))
        pct, ema = v.chaikin_volatility(quiet + busy, 5, 5)
        self.assertGreater(pct, 100)
        self.assertGreater(ema, .005)


class RegimeTests(unittest.TestCase):
    def test_warming_up(self):
        s = v.assess(series([.30] * (config.VOL_MIN_BARS - 1)))
        self.assertEqual((s.regime, s.extra_edge), ("warming up", 0.0))

    def test_flat_is_ranging_with_no_add_on(self):
        s = v.assess(series([.30] * 12))
        self.assertEqual((s.regime, s.indicator, s.extra_edge), ("ranging", "bollinger", 0.0))

    def test_steady_move_is_trending_and_uses_atr(self):
        s = v.assess(series([.30 + .004 * i for i in range(12)]))
        self.assertEqual((s.regime, s.indicator), ("trending", "atr"))
        self.assertAlmostEqual(s.extra_edge, config.ATR_EDGE_MULT * s.value)

    def test_chop_is_ranging_and_uses_bollinger(self):
        s = v.assess(series([.30, .306] * 6))
        self.assertEqual((s.regime, s.indicator), ("ranging", "bollinger"))
        self.assertAlmostEqual(s.extra_edge, config.BOLL_EDGE_MULT * s.value)

    def test_sudden_range_is_expanding_and_pulls(self):
        snaps = series([.30] * 10) + [(10 * BAR + 300, .36), (11 * BAR, .40), (11 * BAR + 300, .33)]
        s = v.assess(snaps)
        self.assertTrue(s.pull)
        self.assertEqual(s.indicator, "chaikin")

    def test_tiny_wobble_after_flat_does_not_pull(self):
        snaps = series([.30] * 10) + [(10 * BAR + 300, .302)]
        self.assertFalse(v.assess(snaps).pull)

    def test_add_on_is_capped(self):
        s = v.assess(series([.20 + .05 * i for i in range(12)]))   # 5c a bar
        self.assertEqual(s.extra_edge, config.VOL_MAX_EXTRA_EDGE)


class DiscoveryTests(unittest.TestCase):
    def test_pilot_scope_is_the_default(self):
        self.assertEqual(set(config.KALSHI_SERIES), set(config.PILOT_TYPES))

    def test_kalshi_attd_keeps_1plus_only(self):
        ev = {"event_ticker": "KXNFLTD-26NOV19INDHOU", "title": "Indianapolis vs Houston: Touchdowns",
              "markets": [{"ticker": "A", "status": "active", "strike_type": "greater", "floor_strike": 0.5,
                           "title": "Nico Collins: 1+ touchdowns"},
                          {"ticker": "B", "status": "active", "strike_type": "greater", "floor_strike": 1.5,
                           "title": "Nico Collins: 2+ touchdowns"}]}
        keys = event_to_keys("nfl_attd", ev)
        self.assertEqual(list(keys), ["A"])
        self.assertEqual((keys["A"].entity, keys["A"].line), ("Nico Collins", None))

    def test_sgo_attd_yes_side(self):
        ev = {"eventID": "E", "status": {"startsAt": "2026-11-20T01:15:00Z"},
              "players": {"P": {"name": "Nico Collins"}},
              "odds": {f"touchdowns-P-game-yn-{side}": {
                  "statID": "touchdowns", "statEntityID": "P", "periodID": "game", "betTypeID": "yn",
                  "sideID": side, "byBookmaker": {"fanduel": {"odds": odds, "available": True}}}
                  for side, odds in (("yes", "+125"), ("no", "-160"))}}
        markets, quotes = parse_events([ev], fetched_at=1.0)
        (vid, mk), = markets.items()
        self.assertEqual((mk.market_type, mk.entity, mk.game_date), ("nfl_attd", "Nico Collins", "2026-11-19"))
        self.assertEqual((quotes[vid]["fanduel"].yes_american, quotes[vid]["fanduel"].no_american), (125, None))


class FanDuelPricingTests(unittest.TestCase):
    T0 = 1_000_000.0

    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.executescript(audit.SCHEMA)
        self.kalshi = {"KXNFLTD-26NOV19INDHOU-HOUNCOLLINS12-1":
                       MarketKey("nfl_attd", "Nico Collins", None, "2026-11-19",
                                 event_id="KXNFLTD-26NOV19INDHOU")}
        self.vendor = {"v1": MarketKey("nfl_attd", "Nico Collins", None, "2026-11-19", event_id="E")}

    def run_pass(self, fd_odds=125, ts=None, dk_odds=None):
        ts = ts or self.T0
        books = {"fanduel": BookQuote("fanduel", fd_odds, None, ts=ts)} if fd_odds else {}
        if dk_odds:
            books["draftkings"] = BookQuote("draftkings", dk_odds, None, ts=ts)
        maps = match_markets(self.kalshi, self.vendor, overrides={})
        fees = {t: NO_MAKER_FEE for t in self.kalshi}
        st = audit.run_audit_pass(maps, self.kalshi, {"v1": books}, StratConfig(), self.con, enforce_window=False,
                                  fees_by_ticker=fees, vendor_markets=self.vendor, ts=ts)
        row = self.con.execute("SELECT fair, quotable, reason FROM band_log WHERE ts = ?",
                               (ts,)).fetchone()
        return st["nfl_attd"], row

    def test_fair_is_fanduel_over_its_measured_juice(self):
        _, (fair, _, _) = self.run_pass(125)
        self.assertAlmostEqual(fair, american_to_prob(125) / (1 + config.FD_JUICE["nfl_attd"]))
        with mock.patch.object(config, "FD_JUICE", {}):             # not measured: the assumption
            _, (fair, _, _) = self.run_pass(125, ts=self.T0 + 1)
        self.assertAlmostEqual(fair, american_to_prob(125) / 1.05)

    def test_quotes_at_fanduels_price(self):
        _, (_, quotable, reason) = self.run_pass(-150)   # FanDuel 60%
        self.assertEqual(quotable, 1)
        self.assertIn("quote NO 40c", reason)            # Kalshi buyer pays 60c
        edge = float(reason.split("edge ")[1].split()[0])
        self.assertGreaterEqual(edge, StratConfig().min_edge)

    def test_two_cent_floor_refuses_thin_lines(self):
        # +275 (26.7%): FanDuel's 8% juice is only ~2.0c, minus rounding -> under 2c
        _, (_, quotable, reason) = self.run_pass(275)
        self.assertEqual(quotable, 0)
        self.assertIn("band empty", reason)

    def test_draftkings_is_not_the_anchor(self):
        _, (_, _, reason) = self.run_pass(-150, dk_odds=-140)
        self.assertIn("quote NO 40c", reason)

    def test_no_quote_when_draftkings_strongly_disagrees(self):
        _, (_, quotable, reason) = self.run_pass(-150, dk_odds=-120)     # 5c apart
        self.assertEqual(quotable, 0)
        self.assertIn("books disagree", reason)

    def sharp_pass(self, **sharps):
        """FanDuel over -150 / under +120, plus the given sharp books, on one corners line."""
        k = {"KXEPLCORNERS-26NOV19AVLLEE-9": MarketKey("corners", "Leeds vs Aston Villa", 8.5, "2026-11-19",
                                                       event_id="KXEPLCORNERS-26NOV19AVLLEE")}
        v = {"v1": MarketKey("corners", "Leeds vs Aston Villa", 8.5, "2026-11-19", event_id="E")}
        books = {"fanduel": BookQuote("fanduel", -150, 120, ts=self.T0)}
        books.update({b: BookQuote(b, *odds, ts=self.T0 - age) for b, (*odds, age) in sharps.items()})
        audit.run_audit_pass(match_markets(k, v, overrides={}), k, {"v1": books}, StratConfig(), self.con,
                             enforce_window=False, vendor_markets=v, ts=self.T0)
        return self.con.execute("SELECT fair, quotable, reason FROM band_log").fetchone()

    def test_sharp_books_set_fair_value_when_the_plan_has_them(self):
        power = lambda *o: BookQuote("x", *o).fair_yes("power")
        self.assertAlmostEqual(self.sharp_pass(pinnacle=(-120, 105, 0), circa=(-125, 105, 0))[0],
                               (.5 * power(-120, 105) + .3 * power(-125, 105)) / .8)

    def test_stale_or_one_sided_sharp_falls_back_to_fanduel(self):
        self.assertAlmostEqual(self.sharp_pass(pinnacle=(-120, 105, 500), circa=(-125, None, 0))[0],
                               BookQuote("x", -150, 120).fair_yes())

    def test_sharps_that_disagree_are_not_trusted(self):
        _, quotable, reason = self.sharp_pass(pinnacle=(-120, 105, 0), circa=(-160, 140, 0))
        self.assertEqual(quotable, 0)
        self.assertIn("books disagree", reason)

    def test_no_or_stale_fanduel_not_priced(self):
        st, row = self.run_pass(fd_odds=None)
        self.assertIsNone(row)
        self.assertIn("no FanDuel price", st["skipped"])
        ts = self.T0 + 10_000
        self.kalshi = dict(self.kalshi)
        books = {"v1": {"fanduel": BookQuote("fanduel", 125, None, ts=ts - 500)}}
        maps = match_markets(self.kalshi, self.vendor, overrides={})
        st = audit.run_audit_pass(maps, self.kalshi, books, StratConfig(), self.con, enforce_window=False,
                                  vendor_markets=self.vendor, ts=ts)["nfl_attd"]
        self.assertIn("stale FanDuel price", st["skipped"])

    def test_spike_pulls_the_quote(self):
        for i in range(10):
            self.run_pass(125, ts=self.T0 + i * BAR)
        self.run_pass(125, ts=self.T0 + 10 * BAR)
        st, (_, quotable, reason) = self.run_pass(-150, ts=self.T0 + 10 * BAR + 300)  # 44% -> 60%
        self.assertEqual(quotable, 0)
        self.assertIn("pulled", reason)
        self.assertIn("volatility spike: pulled", st["skipped"])

    def test_trend_widens_the_required_edge(self):
        odds = [-200, -214, -229, -243, -257, -271, -286, -300]   # FanDuel drifting shorter
        for i, o in enumerate(odds):
            st, (_, _, reason) = self.run_pass(o, ts=self.T0 + i * BAR)
        regime, extra = self.con.execute(
            "SELECT regime, extra_edge FROM vol_log ORDER BY ts DESC LIMIT 1").fetchone()
        self.assertEqual(regime, "trending")
        self.assertGreater(extra, 0)
        self.assertIn("quote NO", reason)
        edge = float(reason.split("edge ")[1].split()[0])
        self.assertGreaterEqual(edge, StratConfig().min_edge + extra - 1e-9)


class CornersPilotTests(unittest.TestCase):
    """Soccer total corners: we SELL the over with resting NO bids; Kalshi over-
    buyers (YES) fill them at FanDuel's over odds + 3 points; fair from FanDuel's
    own over/under; 2c floor."""
    T0 = 2_000_000.0

    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.executescript(audit.SCHEMA)
        self.kalshi = {"KXEPLCORNERS-26DEC14MCIFUL-10":
                       MarketKey("corners", "Manchester City vs Fulham", 9.5, "2026-12-14",
                                 event_id="KXEPLCORNERS-26DEC14MCIFUL")}
        self.vendor = {"v": MarketKey("corners", "Fulham @ Man City", 9.5, "2026-12-14", event_id="E")}

    def run_pass(self, over, under):
        books = {"v": {"fanduel": BookQuote("fanduel", over, under, ts=self.T0)}}
        maps = match_markets(self.kalshi, self.vendor, overrides={})
        st = audit.run_audit_pass(maps, self.kalshi, books, StratConfig(), self.con, enforce_window=False,
                                  fees_by_ticker={t: NO_MAKER_FEE for t in self.kalshi},
                                  vendor_markets=self.vendor, ts=self.T0)["corners"]
        return st, self.con.execute("SELECT fair, quotable, reason FROM band_log").fetchone()

    def test_pilot_defaults(self):
        self.assertEqual(config.PILOT_TYPES, ("corners",))
        self.assertEqual(config.QUOTE_SIDE["corners"], "no")
        self.assertEqual(config.QUOTE_RULES["corners"]["improvement_odds"], 3)
        self.assertEqual(StratConfig().min_edge, 0.02)
        self.assertTrue(all("min_edge" not in r for r in config.QUOTE_RULES.values()))

    def test_fair_is_fanduel_two_sided_devig(self):
        _, (fair, _, _) = self.run_pass(-115, -115)
        self.assertAlmostEqual(fair, 0.5)

    def test_over_buyer_gets_fanduel_over_odds_plus_3(self):
        _, (_, quotable, reason) = self.run_pass(-125, -125)   # FanDuel over -125
        self.assertEqual(quotable, 1)
        self.assertIn("quote NO 46c", reason)                 # over-buyer pays 54c (-117)
        over_paid = 1 - 0.46
        self.assertLessEqual(over_paid, american_to_prob(-122) + 1e-9)    # at least -122
        edge = float(reason.split("edge ")[1].split()[0])
        self.assertGreaterEqual(edge, 0.02)

    def test_big_over_favorite_posts(self):
        # -320 over: FanDuel's vig sits on the over -> NO 24c, over-buyer pays 76c (-317)
        _, (_, quotable, reason) = self.run_pass(-320, 240)
        self.assertEqual(quotable, 1)
        self.assertIn("quote NO 24c", reason)

    def test_longshot_over_does_not_post(self):
        _, (_, quotable, _) = self.run_pass(230, -320)
        self.assertEqual(quotable, 0)

    def test_typical_line_quotes_at_3_points(self):
        # -115/-115: over-buyer must get -112 or better (52.8c) -> our NO 48c, edge 2.0c
        _, (_, quotable, reason) = self.run_pass(-115, -115)
        self.assertEqual(quotable, 1)
        self.assertIn("quote NO 48c", reason)

    def test_one_sided_fanduel_line_skipped(self):
        st, row = self.run_pass(-115, None)
        self.assertIsNone(row)
        self.assertIn("FanDuel has only one side at this line", st["skipped"])


class RefreshLoopTests(unittest.TestCase):
    def test_default_is_10_seconds(self):
        self.assertEqual(config.LOOP_SECONDS, 10)

    def fake_clock(self, pass_times):
        """A clock that advances by each pass's duration and by each sleep."""
        t = {"now": 0.0}
        durations = iter(pass_times)
        sleeps = []

        def do_pass(_con):
            t["now"] += next(durations)

        def sleep(sec):
            sleeps.append(sec)
            t["now"] += sec
        return (lambda: t["now"]), sleep, do_pass, sleeps, t

    def test_passes_start_every_interval(self):
        import run_phase1
        clock, sleep, do_pass, sleeps, t = self.fake_clock([1.8, 2.0, 1.7])
        took = run_phase1.run_loop(None, 10, passes=3, clock=clock, sleep=sleep, do_pass=do_pass)
        self.assertEqual([round(x, 6) for x in took], [1.8, 2.0, 1.7])
        self.assertEqual([round(x, 6) for x in sleeps], [8.2, 8.0])   # starts at 0, 10, 20
        self.assertAlmostEqual(t["now"], 21.7)

    def test_overrun_starts_next_pass_immediately(self):
        import run_phase1
        clock, sleep, do_pass, sleeps, _ = self.fake_clock([12.0, 1.0])
        run_phase1.run_loop(None, 10, passes=2, clock=clock, sleep=sleep, do_pass=do_pass)
        self.assertEqual(sleeps, [0.0])

    def test_series_fee_lookup_cached(self):
        from unittest import mock
        import kalshi_markets
        kalshi_markets._SERIES_CACHE.clear()
        live = kalshi_markets.LiveKalshiMarkets(verbose=False)
        with mock.patch.object(kalshi_markets, "_get",
                               return_value={"series": {"fee_type": "quadratic"}}) as g:
            live.series_info("KXNFLTD")
            live.series_info("KXNFLTD")
        self.assertEqual(g.call_count, 1)
        kalshi_markets._SERIES_CACHE.clear()


class ChangeOnlyStorageTests(unittest.TestCase):
    def test_bar_opens_at_previous_close(self):
        bars = v.make_bars([(0, .30), (BAR + 5, .36)], BAR)
        self.assertEqual(bars[1], (.30, .36, .30, .36))       # the jump is inside bar 2

    def test_unchanged_fair_not_stored_but_bars_reach_now(self):
        con = sqlite3.connect(":memory:")
        con.executescript(audit.SCHEMA)
        for i in range(60):                                    # 10 minutes at 10s
            vol = audit._volatility(con, "T", .30, 1_000_000 + 10 * i)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM fair_history").fetchone()[0], 1)
        audit._volatility(con, "T", .31, 1_000_600)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM fair_history").fetchone()[0], 2)
        vol = audit._volatility(con, "T", .31, 1_000_000 + 6 * BAR)
        self.assertEqual(vol.bars, 7)                          # history reaches this pass

    def test_window_starts_from_last_known_price(self):
        con = sqlite3.connect(":memory:")
        con.executescript(audit.SCHEMA)
        audit._volatility(con, "T", .30, 0.0)
        later = v.history_seconds() + 10 * BAR                 # flat for longer than the window
        vol = audit._volatility(con, "T", .30, later)
        self.assertEqual(vol.regime, "ranging")                # not "warming up"
        self.assertEqual(con.execute("SELECT COUNT(*) FROM fair_history").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
