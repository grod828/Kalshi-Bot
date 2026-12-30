"""The any-sport engine: distributions, odds reading, game states, planning, config.yaml."""
import copy
import io
import math
import unittest
from contextlib import redirect_stdout
from unittest import mock

try:
    import yaml  # noqa: F401
except ImportError:
    raise unittest.SkipTest("the any-sport engine needs pyyaml") from None

import config
import dists
import oracle
import run_demo
import settings
import universal
from book import Depth
from order_manager import Snapshot
from quoting import Desired
from states import Watch

NOW = 1_800_000_000.0
KICK = NOW + 6 * 3600
CFG = settings.load()
WANT = {("points", "all", k) for k in ("winner", "winner3", "spread", "total")} | {
    ("points", "home", "total"), ("points", "away", "total"), ("points", "player", "total")}


def cfg(**changes):
    out = copy.deepcopy(CFG)
    for path, v in changes.items():
        a, b = path.split("__")
        out[a][b] = v
    return out


def iso(t):
    import datetime as dt
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def american(p):
    return f"{round(-100 * p / (1 - p)):+d}" if p >= .5 else f"{round(100 * (1 - p) / p):+d}"


def event(prices, start=KICK, **status):
    """prices: (stat, entity, bet, side) -> {book: [(line, chance with padding), ...]}"""
    odds = {}
    for (stat, ent, bet, side), books in prices.items():
        by = {}
        for book, lines in books.items():
            rows = [{"odds": american(p), "available": True, "lastUpdatedAt": iso(NOW),
                     **({} if line is None else {"spread" if bet == "sp" else "overUnder": str(line)})}
                    for line, p in lines]
            by[book] = {**rows[0], "altLines": rows[1:]}
        period = "reg" if bet == "ml3way" else "game"
        odds[f"{stat}-{ent}-{period}-{bet}-{side}"] = dict(
            statID=stat, statEntityID=ent, periodID=period, betTypeID=bet, sideID=side, byBookmaker=by)
    return {"eventID": "E1", "leagueID": "NBA", "status": {"startsAt": iso(start), "oddsAvailable": True, **status},
            "teams": {"home": {"names": {"long": "Boston Celtics", "medium": "Celtics", "short": "BOS"}},
                      "away": {"names": {"long": "Chicago Bulls", "medium": "Bulls", "short": "CHI"}}},
            "players": {"P1": {"name": "Jayson Tatum"}}, "odds": odds}


def pair_of(line, over, *books, pad=.025, stat="points", ent="all", bet="ou"):
    return {(stat, ent, bet, "over"): {b: [(line, over + pad)] for b in books},
            (stat, ent, bet, "under"): {b: [(line, 1 - over + pad)] for b in books}}


def read(prices, c=CFG, **status):
    return oracle.read_game(event(prices, **status), WANT, c, NOW)


class Dists(unittest.TestCase):
    def test_known_values(self):
        self.assertAlmostEqual(dists.t_cdf(2.015, 5), .95, places=3)
        self.assertAlmostEqual(dists.t_inv(.975, 10), 2.228, places=3)
        self.assertAlmostEqual(dists.count_over(2.5, 2.5, None), .4562, places=4)
        self.assertAlmostEqual(dists.count_over(2.5, 2.5, 1e7), .4562, places=4)
        p = [math.exp(-3) * 3 ** k / math.factorial(k) for k in range(40)]
        self.assertAlmostEqual(dists.count_over(3, 3, None), sum(p[4:]) / (1 - p[3]))   # 3 is a push

    def test_every_shape_returns_quotes_exactly_and_never_goes_up(self):
        for shape in CFG["shapes"].values():
            shape = {k: v for k, v in shape.items() if k != "model"}
            quotes = [(3.5, .8, 1), (5.5, .55, 1), (9.5, .15, .5)]
            c = dists.fit(quotes, shape)
            for line, p, _ in quotes:
                self.assertAlmostEqual(c.p_over(line), p, places=5, msg=shape)
            ps = [c.p_over(x / 2) for x in range(5, 25)]
            self.assertTrue(all(a >= b - 1e-9 for a, b in zip(ps, ps[1:])), shape)

    def test_fills_in_a_hidden_line(self):
        true = lambda x: 1 - dists.N.cdf((x - 44) / 13)
        c = dists.fit([(x, true(x), 1) for x in (37.5, 41.5, 50.5)], {"dist": "normal", "sd": 9})
        self.assertAlmostEqual(c.p_over(46.5), true(46.5), delta=.003)

    def test_two_books_half_a_point_apart_do_not_set_the_spread(self):
        c = dists.fit([(143.5, .52, 1), (142.5, .50, 1)], {"dist": "normal", "sd": 15})
        self.assertFalse(c.wide)
        self.assertAlmostEqual(c.sd, 15)

    def test_nothing_usable(self):
        self.assertIsNone(dists.fit([], {"dist": "poisson"}))


class Oracle(unittest.TestCase):
    def test_power_devig_two_and_three_ways(self):
        for implied in ((.55, .50), (.95, .10), (.45, .30, .32)):
            ps, k = oracle.devig(implied)
            self.assertAlmostEqual(sum(ps), 1)
            self.assertAlmostEqual(sum(p ** k for p in implied), 1, places=6)
        self.assertAlmostEqual(sum(oracle.devig((.45, .30, .32), "multiplicative")[0]), 1)
        self.assertLess(oracle.devig((.95, .10))[0][1], .10 / 1.05)     # longshots give up more

    def test_books_are_weighted(self):
        g = read({**pair_of(210.5, .50, "pinnacle"), })
        both = pair_of(210.5, .50, "pinnacle")
        for side, p in (("over", .53), ("under", .47)):
            both["points", "all", "ou", side]["fanduel"] = [(210.5, p + .025)]
        mixed = read(both).markets["points", "all", "total"].ladder[210.5]
        self.assertAlmostEqual(g.markets["points", "all", "total"].ladder[210.5].p, .5, places=2)
        self.assertAlmostEqual(mixed.p, (1.0 * .5 + .35 * .53) / 1.35, delta=.003)
        self.assertAlmostEqual(mixed.lead, .5, places=2)                 # sharp books alone

    def test_spread_becomes_the_home_margin(self):
        g = read({("points", "home", "sp", "home"): {"pinnacle": [(-6.5, .525)]},
                  ("points", "away", "sp", "away"): {"pinnacle": [(6.5, .525)]}})
        self.assertAlmostEqual(g.markets["points", "all", "spread"].ladder[6.5].p, .5, places=3)

    def test_draw_makes_three_outcomes(self):
        g = read({("points", ent, "ml3way", side): {"pinnacle": [(None, p)]}
                  for ent, side, p in (("home", "home", .47), ("away", "away", .30), ("all", "draw", .28))})
        out = g.markets["points", "all", "winner3"].outcomes
        self.assertAlmostEqual(sum(r.p for r in out.values()), 1)

    def test_one_sharp_book_off_from_the_rest_stops_the_market(self):
        odds = pair_of(210.5, .50, "pinnacle", "circa")
        odds["points", "all", "ou", "over"]["bookmaker"] = [(210.5, .625)]
        odds["points", "all", "ou", "under"]["bookmaker"] = [(210.5, .425)]
        self.assertIn("bookmaker", read(odds).markets["points", "all", "total"].flag)

    def test_a_retail_book_off_from_the_sharp_ones_is_left_out(self):
        odds = pair_of(210.5, .50, "pinnacle", "circa")
        odds["points", "all", "ou", "over"]["fanduel"] = [(210.5, .625)]
        odds["points", "all", "ou", "under"]["fanduel"] = [(210.5, .425)]
        m = read(odds).markets["points", "all", "total"]
        self.assertEqual(m.flag, "")
        self.assertAlmostEqual(m.ladder[210.5].p, .5, places=2)

    def test_one_disputed_far_line_only_stops_that_line(self):
        ladder = [(x, .5 - (x - 210.5) / 40) for x in (200.5, 205.5, 210.5, 215.5, 220.5)]
        odds = {}
        for side in ("over", "under"):
            fair = lambda p: (p if side == "over" else 1 - p) + .02
            odds["points", "all", "ou", side] = {"fanduel": [(x, fair(p)) for x, p in ladder[2:] + ladder[:2]],
                                                 "draftkings": [(x, fair(p + (.09 if x == 220.5 else 0)))
                                                                for x, p in ladder[2:] + ladder[:2]]}
        m = read(odds).markets["points", "all", "total"]
        self.assertEqual((m.flag, set(m.disputed)), ("", {220.5}))

    def test_one_sided_overs_come_down_by_at_least_the_floor(self):
        g = read({("points", "P1", "ou", "over"): {"fanduel": [(24.5, .5), (29.5, .3)]}})
        m = g.markets["points", "P1", "total"]
        self.assertAlmostEqual(m.ladder[29.5].p, .3 ** CFG["feed"]["one_sided_power"], places=2)

    def test_old_prices_started_lines_and_quarter_lines_are_ignored(self):
        self.assertFalse(oracle.read_game(event(pair_of(210.5, .5, "pinnacle")), WANT, CFG, NOW + 91).markets)
        self.assertFalse(read(pair_of(2.25, .5, "pinnacle")).markets)
        self.assertTrue(read({}, live=True).started)
        self.assertIsNone(read({}, cancelled=True))


class States(unittest.TestCase):
    def setUp(self):
        self.w = Watch(CFG, CFG["bands"]["default"])
        self.good = read({**pair_of(210.5, .5, "pinnacle", "circa"), **pair_of(105.5, .5, "pinnacle", "circa", ent="home"),
                          **pair_of(24.5, .5, "pinnacle", "circa", ent="P1")})

    def test_time_bands(self):
        for minutes, state, size in ((900, "ACTIVE", .33), (300, "ACTIVE", 1), (45, "LINEUP_CAUTION", .5), (10, "ACTIVE", 1)):
            self.assertEqual(self.w.update(self.good, NOW + minutes * 60, NOW), state)
            self.assertEqual(self.w.band["size"], size)

    def test_sharp_books_pulling_prices_suspends_until_calm(self):
        self.w.update(self.good, KICK, NOW)
        gone = read(pair_of(210.5, .5, "pinnacle"))
        self.assertEqual(self.w.update(gone, KICK, NOW + 60), "NEWS_SUSPENDED")
        self.assertEqual([self.w.update(self.good, KICK, NOW + 120 + i) for i in range(3)],
                         ["NEWS_SUSPENDED", "NEWS_SUSPENDED", "ACTIVE"])

    def test_a_hiccup_starts_the_calm_count_again(self):
        self.w.update(self.good, KICK, NOW)
        self.w.update(None, KICK, NOW + 1)
        self.w.update(self.good, KICK, NOW + 2)
        self.w.update(None, KICK, NOW + 3)
        self.assertEqual([self.w.update(self.good, KICK, NOW + 4 + i) for i in range(3)][:2], ["NEWS_SUSPENDED"] * 2)

    def test_a_main_market_gone_everywhere_suspends(self):
        many = {**pair_of(210.5, .5, "pinnacle")}
        for i in range(8):
            many.update(pair_of(20.5, .5, "pinnacle", ent=f"P{i}"))
        self.w.update(read(many), KICK, NOW)
        del many["points", "all", "ou", "over"], many["points", "all", "ou", "under"]
        self.assertEqual(self.w.update(read(many), KICK, NOW + 60), "NEWS_SUSPENDED")
        self.assertIn("total", self.w.why)

    def test_closed_is_final(self):
        self.assertEqual(self.w.update(self.good, NOW + 120, NOW), "PRE_MATCH_CLOSED")
        self.assertEqual(self.w.update(self.good, NOW + 9e4, NOW + 60), "PRE_MATCH_CLOSED")
        other = Watch(CFG, CFG["bands"]["default"])
        self.assertEqual(other.update(read({}, started=True), KICK, NOW), "PRE_MATCH_CLOSED")
        self.assertEqual(other.update(self.good, KICK, NOW + 60), "PRE_MATCH_CLOSED")

    def test_feed_trouble_halts_and_recovers_at_once(self):
        self.w.update(self.good, KICK, NOW)
        self.assertEqual(self.w.update(None, KICK, NOW + 60, "down"), "STALE_HALTED")
        self.assertEqual(self.w.update(self.good, KICK, NOW + 120), "ACTIVE")

    def test_steam_sits_out_one_read(self):
        at = lambda p: read(pair_of(210.5, p, "pinnacle"))
        self.assertFalse(self.w.steam(at(.500), NOW))
        self.assertFalse(self.w.steam(at(.508), NOW + 60))
        self.assertTrue(self.w.steam(at(.517), NOW + 110))              # 1.7c in under two minutes
        self.assertFalse(self.w.steam(at(.517), NOW + 170))
        self.assertFalse(self.w.steam(at(.530), NOW + 400))             # slow drift


def listing(series, code, title, sub, markets):
    return {"event_ticker": f"{series}-{code}", "title": title, "sub_title": sub, "markets": [
        {"ticker": f"{series}-{code}-{end}", "status": "active", "strike_type": kind, "floor_strike": line,
         "title": name, "occurrence_datetime": iso(KICK + 3 * 3600), "yes_bid_dollars": "0.48",
         "yes_ask_dollars": "0.52", "volume_fp": "100"} for end, kind, line, name in markets]}


CODE = "27JAN15CHIBOS"
TITLE = ("Chicago vs Boston", "CHI vs BOS (Jan 15)")
LISTINGS = {
    "KXNBAGAME": listing("KXNBAGAME", CODE, *TITLE, [("CHI", "structured", None, "Chicago wins"),
                                                    ("BOS", "structured", None, "Boston wins")]),
    "KXNBASPREAD": listing("KXNBASPREAD", CODE, *TITLE, [("BOS6", "greater", 6.5, ""), ("CHI6", "greater", 6.5, "")]),
    "KXNBATOTAL": listing("KXNBATOTAL", CODE, *TITLE, [(str(n), "greater", n + .5, "") for n in (205, 210, 213, 260)]),
    "KXNBAPTS": listing("KXNBAPTS", CODE, TITLE[0] + ": Points", TITLE[1],
                        [("BOSJTATUM0-25", "greater", 24.5, "Jayson Tatum: 25+ points"),
                         ("BOSJBROWN7-25", "greater", 24.5, "Jaylen Brown: 25+ points")]),
}


class Kalshi:
    pause_s = 0

    def __init__(self):
        self.asked, self.limited = [], False

    def events(self, t):
        import urllib.error
        if self.limited:
            raise urllib.error.HTTPError("", 429, "slow down", {}, None)
        self.asked.append(t)
        return [LISTINGS[t]] if t in LISTINGS else []

    def series_info(self, t):
        return {"fee_type": "quadratic", "fee_multiplier": 1}


def prices(p=.5):
    pad = .025
    out = {("points", s, "ml", s): {"pinnacle": [(None, q)]} for s, q in (("home", .725), ("away", .325))}
    out["points", "home", "sp", "home"] = {"pinnacle": [(-6.5, .5 + pad), (6.5, .85 + pad)]}
    out["points", "away", "sp", "away"] = {"pinnacle": [(6.5, .5 + pad), (-6.5, .15 + pad)]}
    out["points", "all", "ou", "over"] = {"pinnacle": [(210.5, p + pad), (205.5, p + .12 + pad), (215.5, p - .12 + pad)]}
    out["points", "all", "ou", "under"] = {"pinnacle": [(210.5, 1 - p + pad), (205.5, .88 - p + pad), (215.5, 1.12 - p + pad)]}
    return {**out, **pair_of(24.5, .55, "pinnacle", ent="P1")}


class Planner(unittest.TestCase):
    def setUp(self):
        self.now, self.events, self.took, self.asked = NOW, [event(prices())], 0.0, []
        keep = {k: mock.patch.object(config, k, copy.copy(getattr(config, k))) for k in (
            "ALL_SERIES", "SPORT_OF", "PLAYER_SERIES", "EVENT_CORRELATION", "INVENTORY_AVERSION", "LEAD_SLACK_CENTS",
            "QUOTE_OPEN_HOURS_BEFORE_START", "MAX_QUOTE_AGE_S", "PENNY", "MIN_NET_EDGE", "TOXIC_TICKS", "HOLD_TICKS", "MIN_LIFE_S",
            "MARKOUT_MINUTES", "WEBHOOKS_ON", "WEBHOOK_HOURLY", "WEBHOOK_QUIET_MIN", "DAILY_SUMMARY", "EVENT_LOSS_ALERT")}
        for p in keep.values():
            p.start()
            self.addCleanup(p.stop)

    def make(self, **changes):
        c, self.kalshi = cfg(**changes), Kalshi()
        test = self

        class Feed(universal.Feed):
            def events(self, league, ids):
                test.asked.append(league)
                if isinstance(test.events, Exception):
                    raise test.events
                return test.events

            def read(self, leagues):
                with mock.patch("time.time", lambda: test.now):
                    out = super().read(leagues)
                self.took = test.took
                return out
        leagues = {"NBA": c["leagues"]["NBA"]}
        return universal.Universal(c, ["NBA"], feed=Feed(c, leagues), kalshi=self.kalshi, clock=lambda: self.now)

    def plan(self, u):
        with redirect_stdout(io.StringIO()):
            out, odds = u.plan()
        return {d.ticker.split("-", 2)[0][5:] + "-" + d.ticker.split("-", 2)[2]: d for d in out}, odds

    def test_prices_every_kind_of_market(self):
        out, odds = self.plan(self.make())
        fair = {t.split("-", 1)[0][5:] + "-" + t.split("-", 2)[2]: 1 - p for t, (_, p, _) in odds.items()}
        self.assertAlmostEqual(fair["GAME-BOS"] + fair["GAME-CHI"], 1)
        self.assertGreater(fair["GAME-CHI"], .65)
        self.assertAlmostEqual(fair["SPREAD-BOS6"], .5, places=2)
        self.assertAlmostEqual(fair["SPREAD-CHI6"], .85, delta=.02)      # Chicago by over 6.5
        self.assertAlmostEqual(fair["TOTAL-210"], .5, places=2)
        self.assertTrue(fair["TOTAL-210"] < fair["TOTAL-213"] < .62)     # nobody quotes 213.5
        self.assertNotIn("TOTAL-260", fair)
        self.assertAlmostEqual(fair["PTS-BOSJTATUM0-25"], .45, places=2)
        self.assertNotIn("PTS-BOSJBROWN7-25", fair)                      # not in the feed: no guess
        self.assertTrue(all(d.side == "no" for d in out.values()))

    def test_correlated_positions_count_once(self):
        u = self.make()
        self.plan(u)
        g, held = "nba|" + CODE, lambda *legs: u.book_risk({(f"{s}-{CODE}-{end}", "no"): [100, c] for s, end, c in legs})
        both = [("KXNBAGAME", "BOS", 40), ("KXNBAGAME", "CHI", 70)]
        self.assertEqual(held(*both), ({g: 10}, 110))            # one always pays, but Kalshi keeps all the cash...
        u.cfg["capital"]["collateral_return"] = True
        self.assertEqual(held(*both), ({g: 10}, 10))             # ...unless its collateral return is on
        # Boston by over 6.5 and Chicago winning can't both happen
        self.assertEqual(held(("KXNBASPREAD", "BOS6", 50), ("KXNBAGAME", "CHI", 70)), ({g: 20}, 120))
        self.assertEqual(held(("KXNBATOTAL", "205", 40), ("KXNBATOTAL", "210", 50))[0], {g: 90})
        self.assertEqual(held(("KXNBATOTAL", "999", 40), ("KXNBATOTAL", "210", 50))[0], {g: 90})     # unknown line

    def test_busy_lines_are_sized_up_and_quiet_ones_down(self):
        with mock.patch.dict(LISTINGS["KXNBATOTAL"]["markets"][1], volume_24h_fp="50000"):
            u = self.make()
            out, _ = self.plan(u)
            flat, _ = self.plan(self.make(capital__min_share=1))
        self.assertEqual(out["TOTAL-210"].contracts, flat["TOTAL-210"].contracts)
        self.assertAlmostEqual(out["TOTAL-205"].contracts / flat["TOTAL-205"].contracts, .25, delta=.01)
        self.assertEqual(u.shares, {"nba|" + CODE: 1})
        self.assertTrue(all(out[k].price_cents == flat[k].price_cents for k in flat))       # size only, never price

    def test_reasons_and_states_are_kept(self):
        u = self.make()
        self.plan(u)
        self.assertEqual(u.why["KXNBAPTS-" + CODE + "-BOSJBROWN7-25"], "NOT_IN_FEED")
        self.assertEqual([c[1:4] for c in u.changes], [("nba|" + CODE, "", "ACTIVE")])
        self.events = OSError("down")
        self.plan(u)
        self.assertEqual((u.codes["nba|" + CODE], u.changes[-1][2:4]), ("STALE_FEED", ("ACTIVE", "STALE_HALTED")))
        self.assertEqual(u.tags["KXNBATOTAL-" + CODE + "-210"], ("nba", "total", 1))

    def test_edge_covers_fee_buffer_and_target(self):
        out, _ = self.plan(self.make())
        for name, d in out.items():
            self.assertGreaterEqual(d.fair - d.loss_at(d.max_price_cents), .01 - 1e-9, name)
        self.assertAlmostEqual(out["TOTAL-213"].min_edge - out["TOTAL-210"].min_edge, .005)

    def test_far_out_is_wider_and_smaller(self):
        near, _ = self.plan(self.make())
        self.now = KICK - 13 * 3600
        with mock.patch.dict(globals(), NOW=self.now):
            self.events = [event(prices())]
        far, _ = self.plan(self.make(safety__open_hours=24))
        a, b = near["TOTAL-210"], far["TOTAL-210"]
        self.assertGreater(b.min_edge, a.min_edge)
        self.assertLess(b.contracts, a.contracts / 2)

    def test_the_earliest_start_time_counts(self):
        u = self.make()
        self.events = [event(prices(), start=KICK - 3600)]               # Kalshi's is an hour late
        out, _ = self.plan(u)
        self.assertEqual({d.pull_ts for d in out.values()}, {KICK - 3600 - 120})

    def test_feed_failure_pulls_everything_then_recovers(self):
        u = self.make()
        self.plan(u)
        good, self.events = self.events, OSError("no route")
        out, _ = self.plan(u)
        self.assertEqual((out, set(u.halted)), ({}, {"nba|" + CODE}))
        self.events = good
        self.assertTrue(self.plan(u)[0])
        self.took = 21
        self.assertEqual(self.plan(u)[0], {})

    def test_a_tolerated_failure_keeps_only_fresh_prices(self):
        u = self.make(safety__failures_to_halt=2)
        first, _ = self.plan(u)
        self.events = OSError("no route")
        self.assertEqual(self.plan(u)[0], first)
        u.failures, self.now = 0, NOW + 91
        self.assertEqual(self.plan(u)[0], {})

    def test_a_dead_feed_ends_the_run(self):
        u, self.events = self.make(safety__failures_to_quit=3), OSError("no route")
        self.plan(u), self.plan(u)
        with self.assertRaises(RuntimeError):
            self.plan(u)

    def test_game_dropped_by_the_feed_is_pulled_not_forgotten(self):
        u = self.make()
        self.plan(u)
        self.events = []
        self.assertEqual(self.plan(u)[0], {})
        self.assertIn("nba|" + CODE, u.halted)

    def test_sharp_move_pulls_that_market_only(self):
        u = self.make()
        self.plan(u)
        self.events = [event(prices(.53))]
        out, _ = self.plan(u)
        self.assertNotIn("TOTAL-210", out)
        self.assertIn("SPREAD-BOS6", out)
        self.assertIn("TOTAL-210", self.plan(u)[0])

    def test_kalshi_rate_limit_keeps_earlier_listings(self):
        u = self.make()
        first, _ = self.plan(u)
        self.now += 60
        self.kalshi.limited = True
        self.assertEqual(set(self.plan(u)[0]), set(first))
        self.now += 60 * 20
        self.assertEqual(self.plan(u)[0], {})

    def test_no_odds_are_bought_for_leagues_without_games(self):
        u = self.make()
        with mock.patch.dict(LISTINGS, clear=True):
            self.plan(u)
        self.assertEqual(self.asked, [])

    def test_quiet_time_ends_orders_by_itself(self):
        u = self.make()
        u.leagues["NBA"] = {**u.leagues["NBA"], "bands": "football"}
        out, _ = self.plan(u)
        self.assertEqual({d.until for d in out.values()}, {KICK - 100 * 60})
        self.now = KICK - 80 * 60
        with mock.patch.dict(globals(), NOW=self.now):
            self.events = [event(prices())]
        self.assertEqual(self.plan(u)[0], {})

    def order(self, name, cents, fair):
        series, end = name.split("-", 1)
        return Desired(f"KXNBA{series}-{CODE}-{end}", "no", cents, 10, cents / 100, "g", KICK, fair=fair, min_edge=.01)

    def test_prices_that_contradict_each_other_are_dropped(self):
        u = self.make()
        self.plan(u)
        left = lambda *ds: [d.ticker.split("-")[-1] for d in u.hold_together(list(ds))]
        self.assertEqual(left(self.order("TOTAL-205", 40, .45), self.order("TOTAL-210", 38, .52)), ["205", "210"])
        self.assertEqual(left(self.order("TOTAL-205", 45, .50), self.order("TOTAL-210", 38, .42)), ["210"])
        self.assertEqual(left(self.order("GAME-BOS", 40, .45), self.order("GAME-CHI", 55, .58)), ["BOS", "CHI"])
        self.assertEqual(left(self.order("GAME-BOS", 45, .47), self.order("GAME-CHI", 55, .59)), ["CHI"])

    def test_unknown_league_is_refused(self):
        with self.assertRaises(SystemExit):
            universal.Universal(CFG, ["NBL"])


class Matching(unittest.TestCase):
    def game(self, home, away, date="2027-01-15"):
        name = lambda long, medium, short: {"long": long, "medium": medium, "short": short}
        return oracle.Game("E", "X", date, KICK, False, True, {"home": name(*home), "away": name(*away)}, {})

    def test_shared_initials_do_not_mix_up_colleges(self):
        lmd = ("Loyola Maryland Greyhounds", "Loyola Maryland", "L-MD")
        right = self.game(lmd, ("Boston University Terriers", "Boston University", "BU"))
        wrong = self.game(lmd, ("Baylor Bears", "Baylor", "BU"))
        teams = (("Boston University", "BU"), ("Loyola Maryland", "LMD"))
        self.assertEqual(universal.pair(teams, "2027-01-15", [wrong, right]), (right, {"BU": "away", "LMD": "home"}))
        self.assertIsNone(universal.pair(teams, "2027-01-15", [wrong]))
        self.assertIsNone(universal.pair(teams, "2027-01-16", [right]))

    def test_two_teams_from_one_city(self):
        islanders = self.game(("New York Islanders", "Islanders", "NYI"), ("Washington Capitals", "Capitals", "WSH"))
        rangers = self.game(("New York Rangers", "Rangers", "NYR"), ("Washington Capitals", "Capitals", "WSH"))
        teams = (("Washington", "WSH"), ("New York I", "NYI"))
        self.assertIs(universal.pair(teams, "2027-01-15", [rangers, islanders])[0], islanders)
        self.assertIsNone(universal.pair(teams, "2027-01-15", [rangers]))


class Settings(unittest.TestCase):
    def test_mistakes_are_named(self):
        for path, value, words in (("safety__cutof_s", 120, "cutof_s"), ("safety__cutoff_s", 5, "at least 60"),
                                   ("pricing__room_cents", "six", "room_cents"), ("feed__devig", "shin", "devig"),
                                   ("pricing__kalshi_weight", 2, "kalshi_weight"), ("size__max_line_dollars", -1, "max_line")):
            with self.assertRaisesRegex(settings.BadSettings, words):
                settings.check(cfg(**{path: value}))
        bad = cfg()
        del bad["safety"]["calm_polls"]
        with self.assertRaisesRegex(settings.BadSettings, "calm_polls"):
            settings.check(bad)
        bad = cfg()
        bad["leagues"]["NBA"]["series"]["KXNBAPTS"]["shape"] = "nope"
        with self.assertRaisesRegex(settings.BadSettings, "KXNBAPTS"):
            settings.check(bad)

    def test_there_is_no_real_money_mode(self):
        for mode in ("live", "real", ""):
            with self.assertRaisesRegex(settings.BadSettings, "no real-money mode"):
                settings.check(cfg(execution__mode=mode))
        with self.assertRaisesRegex(settings.BadSettings, "min_share"):
            settings.check(cfg(capital__min_share=0))

    def test_only_goes_with_paper(self):
        for flags in (["--universal", "--dry"], ["--universal", "--practice"], ["--paper", "--universal", "--nfl"], ["--paper", "--leagues", "NBA"]):
            with mock.patch("sys.argv", ["run_demo.py", *flags]), mock.patch("sys.stderr"), self.assertRaises(SystemExit):
                run_demo.main()


class Loop(unittest.TestCase):
    def test_halted_games_are_cancelled_and_the_set_is_checked(self):
        om = mock.Mock(pulled_by_kalshi={}, halted={"nba|G": "news"}, account_cap=1e9, budget=2000,
                       unpriced={}, codes={"nba|G": "NEWS_SUSPENDED"}, shares={})
        om.sync.return_value, om.pull.return_value = Snapshot(), 1
        om.client.depths.return_value = {"T": Depth()}
        guard = mock.Mock(code={})
        guard.alarms.return_value = set()
        guard.allowed.return_value = ([], [])
        om.check.side_effect = lambda want: want
        run_demo.step(om, guard, [], {})
        self.assertEqual(om.pull.call_args[0][0], {"nba|G"})
        om.check.assert_called_once()

    def test_holdings_elsewhere_in_the_game_ask_for_more(self):
        import top_of_book
        d = Desired("KXNBATOTAL-G1-210", "no", 30, 100, .3, "g", KICK, max_price_cents=49, fair=.5, size=100, min_edge=.01)
        snap = lambda held: Snapshot(filled=held)
        best = lambda held: top_of_book.reprice(d, Depth(), {}, held).max_price_cents
        self.assertLess(best(20_000), best(0))
        with mock.patch.object(config, "PLAYER_SERIES", {"KXNBAPTS"}), \
                mock.patch.object(config, "EVENT_CORRELATION", .5), \
                mock.patch("top_of_book.reprice", side_effect=top_of_book.reprice) as spy:
            top_of_book.target([d], {}, snap({"KXNBAPTS-G1-P1-25": 40, "KXNBATOTAL-G1-205": 10}), {})
        self.assertEqual(spy.call_args[0][3], 10 + .5 * 40)


if __name__ == "__main__":
    unittest.main()
