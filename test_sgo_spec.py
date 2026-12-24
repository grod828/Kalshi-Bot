"""The SportsGameOdds adapter against SGO's own spec and example data.

fixtures/sgo_spec_examples.json is trimmed from the example responses in the
OpenAPI spec that ships in SGO's Python SDK (see tools/sgo_spec.py). It's the
real response shape, so it catches drift that hand-written fixtures can't.
Run: python -m unittest -v"""
import copy
import json
import os
import sqlite3
import unittest
from unittest import mock

import audit
import config
import sgo_adapter
from fees import FeeSchedule
from mapping import MarketKey, match_markets
from pricing import BookQuote
from quoting import Config as StratConfig
from sgo_adapter import SportsGameOddsAdapter, parse_events

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = json.load(open(os.path.join(HERE, "fixtures", "sgo_spec_examples.json")))
FUTURE, PAST = (copy.deepcopy(e) for e in FIXTURE["events"])
# Total touchdowns (whole game, over/under, two-sided) has the same shape as
# total corners, which the spec's examples don't include.
AS_CORNERS = {("touchdowns", "ou"): "corners"}


class RequestTests(unittest.TestCase):
    def test_param_names_follow_the_spec(self):
        with mock.patch.object(sgo_adapter, "_get", return_value={"data": []}) as g:
            SportsGameOddsAdapter(api_key="k", verbose=False).events(
                "EPL", ["cornerKicks-all-game-ou-over"])
        url = g.call_args.args[0]
        self.assertIn("oddID=cornerKicks-all-game-ou-over", url)
        self.assertIn("includeOpposingOdds=true", url)
        self.assertNotIn("oddIDs=", url)
        self.assertNotIn("includeOpposingOddIDs", url)

    def test_base_url_is_configurable_for_a_mock_server(self):
        with mock.patch.object(sgo_adapter, "_get", return_value={"data": []}) as g, \
                mock.patch.object(config, "SGO_BASE_URL", "http://127.0.0.1:4010"):
            SportsGameOddsAdapter(api_key="k", verbose=False).events("EPL", ["a-all-game-ou-over"])
        self.assertTrue(g.call_args.args[0].startswith("http://127.0.0.1:4010/events?"))

    def test_only_spec_params_are_sent(self):
        with mock.patch.object(sgo_adapter, "_get", return_value={"data": []}) as g:
            SportsGameOddsAdapter(api_key="k", verbose=False).events("EPL", ["a-all-game-ou-over"])
        sent = {kv.split("=")[0] for kv in g.call_args.args[0].split("?", 1)[1].split("&")}
        self.assertLessEqual(sent, set(sgo_adapter.REQUEST_PARAMS))


class SpecExampleParseTests(unittest.TestCase):
    def parse(self, events):
        with mock.patch.dict(sgo_adapter.STAT_TYPE, AS_CORNERS):
            return parse_events(events, fetched_at=7.0)

    def test_upcoming_game_parses_two_sided_fanduel(self):
        markets, quotes = self.parse([FUTURE])
        (vid, mk), = markets.items()
        self.assertEqual((mk.market_type, mk.entity, mk.line), ("corners",
                         "Houston Texans vs Indianapolis Colts", 4.5))
        self.assertEqual(mk.game_date, "2026-11-19")      # 01:15 UTC Nov 20 = 8:15 PM ET Nov 19
        fd = quotes[vid]["fanduel"]
        self.assertEqual((fd.yes_american, fd.no_american, fd.ts), (-146, 116, 7.0))
        self.assertEqual(set(quotes[vid]), {"fanduel", "draftkings"})   # no pinnacle on this one

    def test_started_game_skipped(self):
        markets, _ = self.parse([PAST])
        self.assertEqual(markets, {})

    def test_unavailable_alt_lines_skipped(self):
        ev = copy.deepcopy(PAST)
        ev["status"]["started"] = False
        for o in ev["odds"].values():
            o["started"] = False
        markets, _ = self.parse([ev])
        self.assertEqual(markets, {})    # every price in this snapshot is available: false

    def test_alt_lines_pair_over_and_under(self):
        # same snapshot with availability switched on, to exercise altLines parsing
        ev = copy.deepcopy(PAST)
        ev["status"]["started"] = False
        for o in ev["odds"].values():
            o["started"] = False
            for b in o["byBookmaker"].values():
                b["available"] = True
                for a in b.get("altLines") or []:
                    a["available"] = True
        with mock.patch.dict(sgo_adapter.STAT_TYPE, {("points", "ou"): "corners"}):
            markets, quotes = parse_events([ev], fetched_at=7.0)
        fd_lines = {mk.line: quotes[v]["fanduel"] for v, mk in markets.items()
                    if "fanduel" in quotes[v]}
        self.assertIn(46.5, fd_lines)                     # an alternate, not the 48.5 main line
        self.assertEqual((fd_lines[46.5].yes_american, fd_lines[46.5].no_american), (-102, -130))
        self.assertTrue(all(q.two_sided for q in fd_lines.values()))


class SpecExampleEndToEndTests(unittest.TestCase):
    def test_kalshi_corners_rung_priced_from_spec_shaped_fanduel(self):
        with mock.patch.dict(sgo_adapter.STAT_TYPE, AS_CORNERS):
            markets, quotes = parse_events([FUTURE], fetched_at=1_000.0)
        kalshi = {"KXEPLCORNERS-26NOV19HOUIND-5": MarketKey(
            "corners", "Houston Texans vs Indianapolis Colts", 4.5, "2026-11-19",
            event_id="KXEPLCORNERS-26NOV19HOUIND")}
        maps = match_markets(kalshi, markets, overrides={})
        self.assertEqual(maps[0].status, "exact")
        con = sqlite3.connect(":memory:")
        con.executescript(audit.SCHEMA)
        fees = {t: FeeSchedule("quadratic", 1.0, "series") for t in kalshi}
        st = audit.run_audit_pass(maps, kalshi, quotes, StratConfig(), con, enforce_window=False, fees_by_ticker=fees,
                                  vendor_markets=markets, ts=1_000.0)["corners"]
        self.assertEqual((st["sharp"], st["retail"]), (1, 1))
        fair, reason = con.execute("SELECT fair, reason FROM band_log").fetchone()
        self.assertAlmostEqual(fair, BookQuote("fanduel", -146, 116).fair_yes())
        self.assertTrue(reason)


if __name__ == "__main__":
    unittest.main()
