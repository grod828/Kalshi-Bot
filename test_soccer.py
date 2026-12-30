"""Soccer goalscorers (Kalshi's KXEPLGOAL and friends) and pricing from Kalshi alone."""
import contextlib
import io
import sqlite3
import time
import unittest
import urllib.error
from unittest import mock

import config
import kalshi_markets
import run_demo
from audit import SCHEMA, run_audit_pass
from book import Book, Top
from guard import player_of
from kalshi_markets import LiveKalshiMarkets, event_to_keys
from kalshi_only import KalshiOnly
from mapping import MarketKey, match_markets
from order_manager import ticker_game
from pricing import BookQuote
from quoting import Config as StratConfig
from top_of_book import measured
from sgo_adapter import MARKETS, parse_events

D = "2026-12-30"
GAME = "26DEC30FULARS"
SAKA = f"KXEPLGOAL-{GAME}-ARSBSAKA7-1"


def event(*strikes):
    return {"event_ticker": f"KXEPLGOAL-{GAME}", "title": "Fulham vs Arsenal: Goalscorer", "markets": [
        {"ticker": f"KXEPLGOAL-{GAME}-ARSBSAKA7-{int(s + .5)}", "status": "active", "strike_type": "greater",
         "title": f"Bukayo Saka: {int(s + .5)}+ goals", "floor_strike": s,
         "occurrence_datetime": "2026-12-30T22:30:00Z"} for s in strikes]}


def odd(line=None, league="EPL", over="+210", side="yes"):
    entry = {"odds": over, "available": True, **({"overUnder": line} if line else {})}
    return {"eventID": "E", "leagueID": league, "status": {"startsAt": "2026-12-30T19:30:00Z"},
            "players": {"S": {"name": "Bukayo Saka"}},
            "odds": {"a": {"statID": "points", "betTypeID": "ou" if line else "yn",
                           "sideID": "over" if line else side, "periodID": "game", "statEntityID": "S",
                           "byBookmaker": {"fanduel": entry}}}}


class Listings(unittest.TestCase):
    def test_one_goal_and_more_goals_are_separate_types(self):
        ev = event(.5, 1.5, 2.5)
        one, more = event_to_keys("soccer_goal", ev), event_to_keys("soccer_multi_goal", ev)
        self.assertEqual([(k.entity, k.line, k.game_date) for k in one.values()], [("Bukayo Saka", None, D)])
        self.assertEqual([k.line for k in more.values()], [1.5, 2.5])

    def test_goals_and_corners_share_one_game_and_its_limit(self):
        self.assertEqual(ticker_game(SAKA), ticker_game(f"KXEPLCORNERS-{GAME}-9"))
        self.assertTrue(ticker_game(SAKA).startswith("soccer|"))

    def test_news_on_a_scorer_pauses_the_player_not_the_game(self):
        self.assertEqual(player_of(SAKA), "ARSBSAKA7")
        self.assertIsNone(player_of(f"KXEPLCORNERS-{GAME}-9"))
        self.assertEqual(player_of("KXNFLREC-26DEC28NYGDET-DETSLAPORTA87-4"), "DETSLAPORTA87")


class VendorOdds(unittest.TestCase):
    def test_soccer_points_are_goals(self):
        for ev, want in ((odd(), ("soccer_goal", None)), (odd("1.5"), ("soccer_multi_goal", 1.5))):
            (mk,), _ = parse_events([ev])[0].values(), None
            self.assertEqual((mk.market_type, mk.line, mk.entity), (*want, "Bukayo Saka"))

    def test_other_sports_points_are_not(self):
        self.assertEqual(parse_events([odd(league="NBA")])[0], {})
        self.assertEqual(parse_events([odd("0.5")])[0], {})          # the same bet as 1+

    def test_the_premier_league_is_asked_for(self):
        for t in config.SOCCER_TYPES:
            self.assertIn("EPL", MARKETS[t][0])

    def test_fanduels_price_reaches_kalshis_market(self):
        kalshi = event_to_keys("soccer_goal", event(.5))
        markets, quotes = parse_events([odd()])
        now = time.time()
        quotes = {v: {b: BookQuote(b, q.yes_american, None, ts=now) for b, q in qs.items()} for v, qs in quotes.items()}
        con, odds = sqlite3.connect(":memory:"), {}
        con.executescript(SCHEMA)
        run_audit_pass(match_markets(kalshi, markets), kalshi, quotes, StratConfig(blend=True), con,
                       vendor_markets=markets, odds=odds)
        self.assertAlmostEqual(odds[SAKA][1], min((100 / 310) ** config.FD_CURVE, 100 / 310 / config.FD_CURVE_MIN))


class FromKalshiAlone(unittest.TestCase):
    def fair(self, bid, ask, ticker=SAKA, mtype="soccer_goal", line=None):
        now = time.time()
        k = {ticker: MarketKey(mtype, "Bukayo Saka", line, D, event_id=f"KXEPLGOAL-{GAME}", start_ts=now + 3000)}
        books = {ticker: Book(Top(bid, ask), Top(100 - ask if ask else None, 100 - bid if bid else None))}
        markets, quotes = KalshiOnly().quotes_from(k, books)
        con, odds, want = sqlite3.connect(":memory:"), {}, []
        con.executescript(SCHEMA)
        with mock.patch.object(config, "KALSHI_WEIGHT", dict.fromkeys(config.SOCCER_TYPES, 1.0)):
            run_audit_pass(match_markets(k, markets), k, quotes, StratConfig(blend=True, min_edge=.01), con,
                           vendor_markets=markets, odds=odds, desired=want, books=books)
        return odds.get(ticker, (0, None))[1], KalshiOnly.make_room(want)

    def test_fair_value_is_the_middle(self):
        for bid, ask in ((29, 31), (2, 3), (6, 7), (55, 56), (84, 86)):
            fair, want = self.fair(bid, ask)
            self.assertAlmostEqual(fair, (bid + ask) / 200, delta=.002)
            self.assertEqual([(d.side, d.weight) for d in want], [("no", 1.0)])
            self.assertLessEqual(want[0].price_cents, 100 - ask)     # room to be level with the best offer

    def test_corners_work_the_same_way(self):
        fair, want = self.fair(49, 50, f"KXEPLCORNERS-{GAME}-11", "corners", 10.5)
        self.assertAlmostEqual(fair, .495, delta=.002)
        self.assertEqual(len(want), 1)

    def test_no_clear_price_no_order(self):
        for bid, ask in ((None, 5), (1, 2), (95, 97)):
            self.assertEqual(self.fair(bid, ask), (None, []))


class FewerRequests(unittest.TestCase):
    def test_leagues_with_no_games_are_left_alone_for_a_while(self):
        asked, info, clock = [], [], [1000.0]
        games = {"KXEPLGOAL": [event(.5)]}
        live = LiveKalshiMarkets(series={"soccer_goal": ["KXEPLGOAL", "KXUCLGOAL"]}, pause_s=0, verbose=False)
        read = lambda s: asked.append(s) or iter(games.get(s, []))
        with mock.patch.dict(kalshi_markets._EMPTY, clear=True), mock.patch.object(live, "events", read), \
                mock.patch.object(live, "series_info", lambda s: info.append(s) or {}), \
                mock.patch("kalshi_markets.time.time", lambda: clock[0]):
            self.assertEqual(list(live.fetch()), [SAKA])
            live.fetch()
            self.assertEqual(asked, ["KXEPLGOAL", "KXUCLGOAL", "KXEPLGOAL"])
            self.assertEqual(set(info), {"KXEPLGOAL"})
            games["KXUCLGOAL"] = [event(1.5)]                # listed an hour before kickoff
            clock[0] += config.EMPTY_SERIES_S + 1
            live.fetch()
            self.assertEqual(asked[-1], "KXUCLGOAL")


    def test_a_refusal_keeps_what_we_already_read(self):
        order = []
        def read(s):
            order.append(s)
            if len(order) > allowed:
                raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
            return iter([event(.5)] if s == "KXEPLGOAL" else [])
        live = LiveKalshiMarkets(series={"corners": ["KXEPLCORNERS", "KXUCLCORNERS"],
                                         "soccer_goal": ["KXEPLGOAL", "KXUCLGOAL"]}, pause_s=0, verbose=False)
        with mock.patch.dict(kalshi_markets._EMPTY, clear=True), mock.patch.object(live, "events", read), \
                mock.patch.object(live, "series_info", return_value={}), contextlib.redirect_stdout(io.StringIO()):
            allowed = 2
            self.assertEqual(list(live.fetch()), [SAKA])
            self.assertEqual(order, ["KXEPLCORNERS", "KXEPLGOAL", "KXUCLCORNERS"])      # Premier League first
            allowed = 0
            with self.assertRaises(urllib.error.HTTPError):                              # nothing read: a failed pass
                live.fetch()


class WhereTheMoneyGoes(unittest.TestCase):
    def test_longshots_first(self):
        paid = [measured(mock.Mock(ticker=SAKA, side="no", fair=1 - over), .009) for over in (.05, .2, .5)]
        self.assertEqual(paid, sorted(paid, reverse=True))
        self.assertGreater(paid[0], paid[1])

    def test_other_bet_types_are_unchanged(self):
        d = lambda t: mock.Mock(ticker=t, side="no", fair=.5)
        self.assertEqual(measured(d("KXNFLREC-26DEC31BALCIN-X-4"), .009), config.MEASURED_EDGE["KXNFLREC"])
        self.assertEqual(measured(d("KXSERIEACORNERS-26DEC31A-9"), .009), .009)


class Flags(unittest.TestCase):
    def test_kalshi_only_is_paper_only(self):
        for argv in (["--soccer", "--kalshi-only"], ["--paper", "--kalshi-only"], ["--paper", "--nfl", "--soccer"],
                     ["--soccer", "--practice"], ["--paper", "--soccer", "--kalshi-only", "--practice"]):
            with mock.patch("sys.argv", ["run_demo.py", *argv]), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as e:
                run_demo.main()
            self.assertEqual(e.exception.code, 2, argv)

    def test_results_are_filed_apart(self):
        names = {run_demo.rules(mock.Mock(practice=False, universal=False, nfl=n, soccer=s, kalshi_only=k, max=None))
                 for n, s, k in ((1, 0, 0), (0, 0, 0), (0, 1, 0), (0, 1, 1))}
        self.assertEqual(len(names), 4)


if __name__ == "__main__":
    unittest.main()
