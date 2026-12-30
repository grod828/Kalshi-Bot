"""SportsGameOdds adapter: parsing (docs-format fixture), HTTP, end to end.
Run: python -m unittest -v"""
import io
import sqlite3
import unittest
import urllib.error
from unittest import mock

import audit
import sgo_adapter
from mapping import MarketKey, match_markets
from quoting import Config as StratConfig
from sgo_adapter import SportsGameOddsAdapter, parse_events

TAYLOR, COLLINS = "JONATHAN_TAYLOR_1_NFL", "NICO_COLLINS_1_NFL"


def odd(stat, ent, side, by_book, period="game", bet="ou"):
    return {f"{stat}-{ent}-{period}-{bet}-{side}": {
        "oddID": f"{stat}-{ent}-{period}-{bet}-{side}", "statID": stat, "statEntityID": ent,
        "periodID": period, "betTypeID": bet, "sideID": side, "started": False,
        "byBookmaker": by_book}}


def nfl_event(**overrides):
    ev = {
        "eventID": "EV1", "leagueID": "NFL",
        "teams": {"home": {"names": {"long": "Houston Texans"}},
                  "away": {"names": {"long": "Indianapolis Colts"}}},
        # Thursday 8:15 PM ET Nov 19 == 01:15 UTC Nov 20
        "status": {"started": False, "cancelled": False, "startsAt": "2026-11-20T01:15:00.000Z"},
        "players": {TAYLOR: {"name": "Jonathan Taylor"}, COLLINS: {"name": "Nico Collins"}},
        "odds": {
            **odd("rushing_yards", TAYLOR, "over", {
                "pinnacle": {"odds": "-110", "overUnder": "62.5", "available": True},
                "bookmakereu": {"odds": "-112", "overUnder": "62.5", "available": True},
                "draftkings": {"odds": "-115", "overUnder": "62.5", "available": True,
                               "altLines": [{"odds": "-500", "overUnder": "39.5", "available": True},
                                            {"odds": "+150", "overUnder": "79.5", "available": True}]},
                "fanduel": {"odds": "-120", "overUnder": "62.5", "available": False},
                "betmgm": {"odds": "-110", "overUnder": "62.5", "available": True}}),
            **odd("rushing_yards", TAYLOR, "under", {
                "pinnacle": {"odds": "-110", "overUnder": "62.5", "available": True},
                "bookmakereu": {"odds": "-108", "overUnder": "62.5", "available": True},
                "draftkings": {"odds": "-105", "overUnder": "62.5", "available": True}}),
            **odd("rushing_yards", TAYLOR, "over", {
                "pinnacle": {"odds": "-110", "overUnder": "30.5", "available": True}}, period="1h"),
            **odd("firstTouchdown", TAYLOR, "yes", {
                "circa": {"odds": "+600", "available": True},
                "draftkings": {"odds": "+450", "available": True}}, bet="yn"),
            **odd("firstTouchdown", TAYLOR, "no", {"circa": {"odds": "-1000", "available": True}},
                  bet="yn"),
            **odd("firstTouchdown", COLLINS, "yes", {
                "circa": {"odds": "even", "available": True}}, bet="yn"),
            **odd("passing_yards", TAYLOR, "over", {
                "pinnacle": {"odds": "-110", "overUnder": "0.5", "available": True}}),
        },
    }
    ev.update(overrides)
    return ev


SOCCER = {
    "eventID": "EV9", "leagueID": "EPL",
    "teams": {"home": {"names": {"long": "Manchester City"}}, "away": {"names": {"long": "Fulham"}}},
    "status": {"started": False, "startsAt": "2026-11-21T15:00:00.000Z"},
    "odds": {**odd("cornerKicks", "all", "over", {
        "draftkings": {"odds": "-110", "overUnder": "9.5", "available": True,
                       "altLines": [{"odds": "+130", "overUnder": "10.5", "available": True}]}}),
             **odd("cornerKicks", "HOME_TEAM_ID", "over", {
                 "draftkings": {"odds": "-110", "overUnder": "4.5", "available": True}})},
}


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.markets, self.quotes = parse_events(
            [nfl_event(), nfl_event(eventID="EV2", status={"started": True,
                                                            "startsAt": "2026-11-19T18:00:00Z"}),
             SOCCER], fetched_at=123.0)

    def by(self, mtype, line=None, entity=None):
        return {vid: mk for vid, mk in self.markets.items() if mk.market_type == mtype
                and (line is None or mk.line == line) and (entity is None or mk.entity == entity)}

    def test_dates_are_kalshi_eastern(self):
        self.assertTrue(all(mk.game_date == "2026-11-19" for mk in self.by("nfl_rush_yds").values()))

    def test_main_line_two_sided_and_bookmaker_renamed(self):
        (vid, mk), = self.by("nfl_rush_yds", 62.5).items()
        self.assertEqual((mk.entity, mk.event_id), ("Jonathan Taylor", "EV1"))
        q = self.quotes[vid]
        self.assertEqual((q["pinnacle"].yes_american, q["pinnacle"].no_american), (-110, -110))
        self.assertEqual((q["bookmaker"].yes_american, q["bookmaker"].no_american), (-112, -108))
        self.assertEqual(q["pinnacle"].ts, 123.0)
        self.assertNotIn("fanduel", q)          # available: false
        self.assertIn("betmgm", q)              # saved for study (config.RECORD_BOOKS)
        self.assertNotIn("hardrock", q)         # not a book we use

    def test_retail_alt_lines_are_yes_only_milestones(self):
        (vid, _), = self.by("nfl_rush_yds", 39.5).items()
        dk = self.quotes[vid]["draftkings"]
        self.assertEqual((dk.yes_american, dk.no_american), (-500, None))

    def test_other_periods_and_stats_ignored(self):
        self.assertFalse(self.by("nfl_rush_yds", 30.5))
        self.assertEqual({mk.market_type for mk in self.markets.values()},
                         {"nfl_rush_yds", "nfl_first_td", "corners"})

    def test_started_games_skipped(self):
        self.assertFalse(any(mk.event_id == "EV2" for mk in self.markets.values()))

    def test_first_td_yes_only_and_bad_odds_skipped(self):
        (vid, mk), = self.by("nfl_first_td", entity="Jonathan Taylor").items()
        self.assertEqual(mk.event_id, "EV1")
        self.assertEqual(set(self.quotes[vid]), {"circa", "draftkings"})
        self.assertIsNone(self.quotes[vid]["circa"].no_american)   # "no" side ignored
        self.assertFalse(self.by("nfl_first_td", entity="Nico Collins"))   # "even" unparsed

    def test_corners_total_only_with_matchup(self):
        lines = sorted(mk.line for mk in self.by("corners").values())
        self.assertEqual(lines, [9.5, 10.5])
        self.assertTrue(all(mk.entity == "Manchester City vs Fulham"
                            for mk in self.by("corners").values()))


class HttpTests(unittest.TestCase):
    def test_paginates_and_sends_key(self):
        pages = [{"data": [nfl_event()], "nextCursor": "c1"}, {"data": [SOCCER]}]
        calls = []

        def fake_get(url, headers=None, **_):
            calls.append((url, headers))
            return pages[len(calls) - 1]
        with mock.patch.object(sgo_adapter, "_get", fake_get):
            got = SportsGameOddsAdapter(api_key="KEY", verbose=False).events("NFL", ["x-PLAYER_ID-game-ou-over"])
        self.assertEqual(len(got), 2)
        self.assertNotIn("cursor=", calls[0][0])
        self.assertIn("cursor=c1", calls[1][0])
        self.assertEqual(calls[0][1], {"x-api-key": "KEY"})
        self.assertIn("includeAltLines=true", calls[0][0])
        self.assertIn("bookmakereu", calls[0][0])

    def test_no_key_sends_no_header(self):
        with mock.patch.object(sgo_adapter, "_get", return_value={"data": []}) as g, \
                mock.patch.object(sgo_adapter.config, "VENDOR_API_KEY", ""):
            SportsGameOddsAdapter(verbose=False).events("NFL", ["a-b-game-yn-yes"])
        self.assertEqual(g.call_args.kwargs["headers"], {})

    def test_bad_key_explained(self):
        err = urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b""))
        with mock.patch.object(sgo_adapter, "_get", side_effect=err):
            with self.assertRaisesRegex(RuntimeError, "ODDS_VENDOR_KEY"):
                SportsGameOddsAdapter(api_key="bad", verbose=False).events("NFL", ["a-b-game-yn-yes"])

    def test_one_request_per_league(self):
        a = SportsGameOddsAdapter(market_types=["nfl_rush_yds", "nfl_first_td", "mlb_hr"])
        self.assertEqual(sorted(a._leagues()), ["MLB", "NFL"])
        self.assertEqual(len(a._leagues()["NFL"]), 2)


class PlanLimitTests(unittest.TestCase):
    """Real 400 messages from the free plan, Dec 2026."""

    def setUp(self):
        p = mock.patch.dict(sgo_adapter._PLAN, {"books": set(), "leagues": set(), "games": 0})
        p.start()
        self.addCleanup(p.stop)
        self.urls = []

    def server(self, no_books=(), no_leagues=()):
        def fake_get(url, headers=None, **_):
            self.urls.append(url)
            q = dict(kv.split("=") for kv in url.split("?")[1].split("&"))
            bad = [("leagueID", q["leagueID"])] if q["leagueID"] in no_leagues else [
                ("bookmakerID", b) for b in q["bookmakerID"].split("%2C") if b in no_books]
            if bad:
                body = ('{"success":false,"error":"The %s %s is unavailable at your current '
                        'subscription tier. Upgrade to unlock"}' % bad[0]).encode()
                raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(body))
            return {"data": [nfl_event()]}
        return mock.patch.object(sgo_adapter, "_get", fake_get)

    def get(self, league="NFL"):
        return SportsGameOddsAdapter(verbose=False).events(league, ["a-b-game-yn-yes"])

    def test_books_outside_the_plan_are_dropped_and_remembered(self):
        with self.server(no_books=("bookmakereu", "circa", "pinnacle")):
            self.assertEqual(len(self.get()), 1)
            self.assertIn("bookmakerID=betmgm%2Cbovada%2Ccaesars%2Cdraftkings%2Cespnbet%2Cfanduel&", self.urls[-1])
            n = len(self.urls)
            self.get()
        self.assertEqual(len(self.urls), n + 1)         # no repeat of the failed tries

    def test_league_outside_the_plan_is_skipped_and_remembered(self):
        with self.server(no_leagues=("EPL",)):
            self.assertEqual((self.get("EPL"), self.get("EPL")), ([], []))
        self.assertEqual(len(self.urls), 1)

    def test_no_usable_book_is_an_error(self):
        with self.server(no_books=("bookmakereu", "circa", "pinnacle", "draftkings", "fanduel",
                                   "betmgm", "bovada", "caesars", "espnbet")):
            with self.assertRaises(urllib.error.HTTPError):
                self.get()

    def test_other_400s_are_not_swallowed(self):
        err = urllib.error.HTTPError("u", 400, "Bad", {}, io.BytesIO(b'{"error":"bad cursor"}'))
        with mock.patch.object(sgo_adapter, "_get", side_effect=err):
            with self.assertRaises(urllib.error.HTTPError):
                self.get()

    def test_stops_at_the_game_budget(self):
        with self.server(), mock.patch.object(sgo_adapter.config, "SGO_MAX_GAMES", 2):
            self.get()
            self.get()
            with self.assertRaisesRegex(RuntimeError, "SGO_MAX_GAMES"):
                self.get()


class FreshnessTests(unittest.TestCase):
    def test_quote_time_is_the_older_confirmation_never_after_fetch(self):
        ev = nfl_event()
        for side, at in (("over", "2026-11-19T20:00:10.000Z"), ("under", "2026-11-19T20:00:00.000Z")):
            ev["odds"][f"rushing_yards-{TAYLOR}-game-ou-{side}"]["byBookmaker"]["pinnacle"][
                "lastUpdatedAt"] = at
        base = 1795118400.0                             # 2026-11-19T20:00:00Z
        for fetched, want in ((base + 60, base), (base - 5, base - 5)):
            markets, quotes = parse_events([ev], fetched_at=fetched)
            vid, = [v for v, m in markets.items() if m.market_type == "nfl_rush_yds" and m.line == 62.5]
            self.assertEqual(quotes[vid]["pinnacle"].ts, want)


class EndToEndTests(unittest.TestCase):
    def test_kalshi_rung_priced_from_sgo_ladder(self):
        markets, quotes = parse_events([nfl_event()])
        kalshi = {"KXNFLRSHYDS-26NOV19INDHOU-INDJTAYLOR28-40":
                  MarketKey("nfl_rush_yds", "Jonathan Taylor", 39.5, "2026-11-19",
                            event_id="KXNFLRSHYDS-26NOV19INDHOU")}
        maps = match_markets(kalshi, markets, overrides={})
        self.assertEqual(maps[0].status, "exact")    # DK milestone exists at 39.5
        con = sqlite3.connect(":memory:")
        con.executescript(audit.SCHEMA)
        st = audit.run_audit_pass(maps, kalshi, quotes, StratConfig(), con, enforce_window=False,
                                  vendor_markets=markets)["nfl_rush_yds"]
        self.assertEqual((st["sharp"], st["modeled"], st["retail"]), (1, 1, 1))
        reason, = con.execute("SELECT reason FROM band_log").fetchone()
        self.assertIn("quote NO", reason)


if __name__ == "__main__":
    unittest.main()
