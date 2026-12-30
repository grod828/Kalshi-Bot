"""Queue-aware repricing, capital, reason codes, tapes, replays, fill reports and messages."""
import copy
import dataclasses
import gzip
import json
import math
import os
import random
import sqlite3
import tempfile
import unittest
import urllib.error
from unittest import mock

import capital
import config
import kalshi_markets
import markout
import paper
import run_demo
import tape
import test_orders
import top_of_book
import webhooks
from book import Depth
from capital import Leg, Turnover, route, worst_case
from guard import Guard
from order_manager import OrderManager, Snapshot
from quoting import Desired

NOW = 1_800_000_000.0
T = "KXNFLTD-26DEC31BALCIN-CINCHASE1-1"


def line(fair=.50, price=30, high=48, **kw):
    d = Desired(T, "no", price, 100, price / 100, "nfl|26DEC31BALCIN", NOW + 7200, max_price_cents=high, fair=fair,
                size=100, odds_ts=NOW)
    return dataclasses.replace(d, **kw)


class Queue(unittest.TestCase):
    """Fair value falling is urgent; rising a little isn't worth our place in line."""

    def setUp(self):
        for k, v in (("TOXIC_TICKS", 1), ("HOLD_TICKS", 1)):
            p = mock.patch.object(config, k, v)
            p.start()
            self.addCleanup(p.stop)

    def best(self, rival, mine, moved, **kw):
        no = tuple(sorted(({rival: 500} | {}).items())) if rival else ()
        book = Depth(((30, 500),), tuple((c, n + mine.get(c, 0)) for c, n in no) or tuple(mine.items()))
        return top_of_book.best_price(line(**kw), book, mine, moved)

    def test_tied_order_stays_when_fair_rises_a_little(self):
        self.assertEqual(self.best(45, {45: 100}, .8), (45, "tied"))
        self.assertEqual(self.best(45, {45: 100}, 1.5), (46, "first"))       # now it's worth moving

    def test_off_by_default_so_other_modes_are_unchanged(self):
        with mock.patch.object(config, "HOLD_TICKS", 0):
            self.assertEqual(self.best(45, {45: 100}, .8), (46, "first"))

    def test_outbid_orders_still_move_up(self):
        self.assertEqual(self.best(46, {45: 100}, .5), (47, "first"))

    def test_leeway_ends_once_fair_has_fallen_a_cent(self):
        held = dict(high=44, hold_price_cents=45)                # 45c is only allowed for an order in line
        self.assertEqual(self.best(45, {45: 100}, -.5, **held), (45, "tied"))
        self.assertEqual(self.best(45, {45: 100}, -1.0, **held)[1], "out")

    def test_an_order_still_within_our_limit_is_not_cancelled_for_nothing(self):
        self.assertEqual(self.best(40, {41: 100}, -2, high=44), (41, "first"))

    def test_profit_floor(self):
        with mock.patch.object(config, "MIN_NET_EDGE", .05):
            self.assertEqual(self.best(46, {}, None)[1], "out")  # 47c would leave 3c
            self.assertEqual(self.best(44, {}, None), (45, "first"))

    def test_without_pennying_we_match_the_best_bid(self):
        with mock.patch.object(config, "PENNY", False):
            self.assertEqual(self.best(45, {}, None), (45, "tied"))

    def test_target_compares_with_fair_value_when_the_order_was_placed(self):
        snap = Snapshot(resting={T: [dict(ticker=T, side="no", price=45, remaining=100, fair=.52)]})
        book = {T: Depth(((30, 500),), ((45, 600),))}
        why = {}
        want, _ = top_of_book.target([line(fair=.50, high=44, hold_price_cents=45)], {}, snap, book, why=why)
        self.assertEqual((want, why), ([], {T: "TOXIC_QUOTE"}))
        snap.resting[T][0]["fair"] = .50
        self.assertEqual(top_of_book.target([line(fair=.50, high=44, hold_price_cents=45)], {}, snap, book)[0][0].price_cents, 45)

    def test_a_game_with_a_small_share_gets_a_small_budget(self):
        want, _ = top_of_book.target([line()], {}, Snapshot(), {}, budget=100, shares={"nfl|26DEC31BALCIN": .25})
        self.assertLessEqual(sum(d.risk for d in want), 25)


class KeepingOurPlace(test_orders.Base):
    def test_growing_is_only_worth_it_if_the_extra_would_fill(self):
        d = test_orders.want(n=50)
        self.go(d)
        first = list(self.ex.orders)
        self.go(dataclasses.replace(d, contracts=200, enough=60))        # 50 of the 60 we can hope for
        self.assertEqual(list(self.ex.orders), first)
        did = self.go(dataclasses.replace(d, contracts=200, enough=150))
        self.assertEqual((did["placed"], did["cancelled"]), (1, 1))

    def test_no_new_order_on_odds_about_to_expire(self):
        guard, step = Guard(1e9, lambda: self.now), lambda d: run_demo.step(self.om, guard, [d], {})[1]
        old = line(odds_ts=NOW - 70)
        with mock.patch.object(config, "MIN_LIFE_S", 30), mock.patch.object(config, "MAX_QUOTE_AGE_S", 90):
            self.assertEqual(step(old)["placed"], 0)
            self.assertEqual(self.om.why[T], "STALE_FEED")
            self.assertEqual(step(line())["placed"], 1)
            self.now += 70                                       # one already in line stays until they expire
            self.assertEqual(step(line())["kept"], 1)
            self.now += 21
            self.assertEqual(step(line())["cancelled"], 1)


class Money(unittest.TestCase):
    def test_no_on_both_teams_cannot_lose_twice(self):
        legs = [Leg(("margin",), "over", 0, "no", 100, 48), Leg(("margin",), "under", 0, "no", 100, 50)]
        self.assertEqual(worst_case(legs), 0)                    # paid $98, always get $100 back
        self.assertEqual(worst_case(legs[:1]), 48)

    def test_an_nfl_tie_pays_half(self):
        legs = [Leg(("margin",), "over", 0, "no", 100, 60, .5), Leg(("margin",), "under", 0, "no", 100, 60, .5)]
        self.assertEqual(worst_case(legs), 20)

    def test_a_ladder_can_lose_every_rung(self):
        legs = [Leg(("total",), "over", x, "no", 10, 5) for x in (40.5, 44.5, 48.5)]
        self.assertEqual(worst_case(legs), 15)

    def test_bought_low_and_sold_high_on_a_ladder(self):
        # YES over 40.5 at 40c and NO over 44.5 at 54c: one of them always pays
        legs = [Leg(("total",), "over", 40.5, "yes", 100, 40), Leg(("total",), "over", 44.5, "no", 100, 54)]
        self.assertEqual(worst_case(legs), 0)
        same = [Leg(("total",), "over", 40.5, "yes", 100, 40), Leg(("total",), "over", 40.5, "no", 100, 54)]
        self.assertEqual(worst_case(same), 0)

    def test_different_things_add_up(self):
        legs = [Leg(("margin",), "over", 0, "no", 100, 50), Leg(("total",), "over", 44.5, "no", 100, 50)]
        self.assertEqual(worst_case(legs), 100)

    def test_never_less_than_every_outcome_says(self):
        rng = random.Random(1)
        for _ in range(300):
            legs = [Leg((rng.choice("ab"),), rng.choice(("over", "under")), rng.randint(-3, 3) + .5,
                        rng.choice(("yes", "no")), rng.randint(1, 9), rng.random() * 9) for _ in range(rng.randint(1, 6))]
            true = max(sum(g.cost - g.pays({"a": a, "b": b}[g.what[0]]) for g in legs)
                       for a in range(-5, 6) for b in range(-5, 6))
            self.assertAlmostEqual(worst_case(legs), max(0, true))

    def test_turnover_uses_the_last_half_hour_once_we_have_watched(self):
        t = Turnover(1800)
        self.assertEqual(t.rate("x", 2400), 100)                 # yesterday's average an hour
        for m in range(0, 61, 5):
            t.note("x", NOW + m * 60, 1000 + (m > 30) * (m - 30) * 10)
        self.assertAlmostEqual(t.rate("x", 0), 600)

    def test_busy_lines_get_full_size_and_quiet_ones_the_floor(self):
        lines, games = route({"a": 10, "b": 1, "c": 0, "d": 5}, {"a": "g", "b": "h", "c": "h", "d": "g"}, .25)
        self.assertEqual((lines["a"], lines["c"], games["g"], games["h"]), (1, .25, 1, .25))
        self.assertTrue(lines["b"] < lines["d"] < lines["a"])
        self.assertEqual(route({"a": 0}, {"a": "g"}, .25), ({"a": .25}, {"g": .25}))
        self.assertEqual(set(route({"a": 3, "b": 0}, {"a": "g", "b": "h"}, 1)[0].values()), {1})


class Records(unittest.TestCase):
    def test_old_order_files_get_the_reason_column(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "o.sqlite")
            con = sqlite3.connect(path)
            con.execute("CREATE TABLE order_events (ts REAL, ticker TEXT, what TEXT, detail TEXT)")
            con.execute("INSERT INTO order_events VALUES (1, 'x', 'placed', '')")
            con.commit()
            con.close()
            om = OrderManager(mock.Mock(), path, log=lambda *a: None)
            om._event("y", "cancelled", "", "STEAM_MOVE")
            self.assertEqual([r["reason"] for r in om.con.execute("SELECT reason FROM order_events")], [None, "STEAM_MOVE"])
            om.con.close()

    def test_why_an_order_comes_down(self):
        om = OrderManager(mock.Mock(), ":memory:", log=lambda *a: None)
        om.why = {T: "STEAM_MOVE"}
        o, why = dict(ticker=T, side="no", price=45, fair=.52), om._reason
        self.assertEqual(why(o, None, False, NOW), "STEAM_MOVE")
        self.assertEqual(why(o, line(price=44, fair=.50), False, NOW), "TOXIC_QUOTE")
        self.assertEqual(why(o, line(price=46, fair=.52), False, NOW), "REPRICED")
        self.assertEqual(why(o, line(price=45), True, NOW), "RENEWED")
        self.assertEqual(why(o, line(price=45), False, NOW + 7200), "PRE_MATCH_CUTOFF")
        self.assertEqual(why(o, line(price=45), False, NOW), "RESIZED")

    def test_fills_are_marked_later_and_reported(self):
        led = paper.Ledger(":memory:")
        led.add(ts=NOW, ticker=T, game="g", side="no", price=.50, n=100, fee=.5, fair=.52, mid=.51, odds="r",
                pull_ts=NOW + 7200, sport="nfl", kind="player", sharps=2)
        for after, mid, fair in ((61, .50, .515), (301, .49, .51), (1801, .48, .50), (7100, .47, .49)):
            led.mark(NOW + after, {(T, "no"): mid}, {(T, "no"): fair})
        marks = {m["minutes"]: (m["mid"], m["fair"]) for m in led.con.execute("SELECT * FROM marks")}
        self.assertEqual(marks, {1: (.50, .515), 5: (.49, .51), 30: (.48, .50)})
        v = markout.numbers(led.rows(), {(1, m): x[1] for m, x in marks.items()}, [1, 5, 30])
        self.assertAlmostEqual(v["at fill"], 1.5)
        self.assertAlmostEqual(v["+5m"], .5)
        self.assertAlmostEqual(v["decay"], -3)
        self.assertAlmostEqual(v["kalshi"], -3.5)
        with mock.patch("time.time", lambda: NOW + 60):
            text = markout.report(led, ["sport", "kind", "time", "sharps"])
        for word in ("nfl*", "player*", "1 to 3 hours*", "2 sharp*", "1 fill in games that haven't started"):
            self.assertIn(word, text)

    def test_old_fill_files_still_open(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "p.sqlite")
            con = sqlite3.connect(path)
            con.executescript(paper.SCHEMA.replace(", sport TEXT, kind TEXT, sharps INT", ""))
            con.close()
            led = paper.Ledger(path)
            led.add(ts=NOW, ticker=T, game="g", side="no", price=.5, n=1, fee=0, pull_ts=NOW, odds="r")
            self.assertEqual(led.rows()[0]["sharps"], None)
            self.assertIn("?", markout.report(led, ["sport"]))
            led.con.close()


class Messages(unittest.TestCase):
    D = "https://discord.com/api/webhooks/1/secret"

    def hooks(self, urls=(D,), **kw):
        self.now, self.out, self.log = NOW, [], []
        return webhooks.Webhooks(list(urls), send=lambda u, t: self.out.append((u, t)), clock=lambda: self.now,
                                 log=self.log.append, background=False, **kw)

    def test_each_service_gets_its_own_shape(self):
        self.assertEqual(webhooks.field(self.D), "content")
        self.assertEqual(webhooks.field("https://hooks.slack.com/services/x"), "text")
        self.assertEqual(webhooks.field("https://api.telegram.org/bot1:x/sendMessage?chat_id=5"), "text")
        for bad in ("http://discord.com/x", "https://example.com/x", "https://api.telegram.org/bot1/sendMessage"):
            with self.assertRaises(webhooks.BadAddress):
                webhooks.field(bad)

    def test_repeats_wait_and_are_counted(self):
        h = self.hooks()
        self.assertTrue(h.tell("paused", "a"))
        self.assertFalse(h.tell("paused", "b"))
        self.assertTrue(h.tell("api", "c"))                      # another kind isn't held up
        self.now += config.WEBHOOK_QUIET_MIN * 60
        h.tell("paused", "d")
        self.assertIn("and 1 more", self.out[-1][1])

    def test_hourly_limit_never_holds_back_a_stop(self):
        h = self.hooks()
        with mock.patch.object(config, "WEBHOOK_HOURLY", 1):
            h.tell("paused", "a")
            self.assertFalse(h.tell("api", "b"))
            self.assertTrue(h.tell("stopped", "c"))

    def test_a_failure_never_prints_the_address(self):
        h = self.hooks()

        def broken(url, text):
            raise urllib.error.HTTPError(url, 404, f"no {url}", {}, None)
        h.send = broken
        h.tell("stopped", "x")
        h.tell("stopped", "y")
        self.assertEqual(len(self.log), 1)                       # said once
        self.assertNotIn("secret", self.log[0])

    def test_what_is_worth_a_message(self):
        h, led = self.hooks(), paper.Ledger(":memory:")
        om = mock.Mock(halted={"nba|A": "sharp books took down 9 of 12 markets", "nba|B": "too close to the start"},
                       codes={"nba|A": "NEWS_SUSPENDED", "nba|B": "PRE_MATCH_CUTOFF"})
        w = webhooks.Watcher(h, om, led, clock=lambda: self.now)
        guard = mock.Mock(code={})
        guard.games.return_value = set()
        w.look(guard)
        self.assertEqual(len(self.out), 1)
        self.assertIn("1 game pulled: A", self.out[0][1])        # B closing before its start is normal
        led.add(ts=NOW, ticker=T, game="nfl|X", side="no", price=.9, n=2000, fee=0, mid=.3, pull_ts=NOW, odds="r")
        w.look(guard)
        w.look(guard)
        self.assertEqual(sum("X is down $1,200" in t for _, t in self.out), 1)
        self.assertEqual(webhooks.Watcher(h, om, led, clock=lambda: self.now).lost, {"nfl|X"})     # not again tomorrow
        self.now += 86400
        w.look(guard)
        self.assertIn("1 fills in 1 games", self.out[-1][1])

    def test_api_trouble_is_reported_but_not_every_busy_signal(self):
        got = []
        err = lambda code: urllib.error.HTTPError("", code, "", {}, None)
        with mock.patch.object(kalshi_markets, "FAILED", lambda *a: got.append(a)):
            kalshi_markets._missed("https://k/markets/trades?ticker=x", err(429))
            kalshi_markets._missed("https://k/events?series_ticker=x", err(429))
            kalshi_markets._missed("https://k/events?leagueID=NBA", err(401))
        self.assertEqual(got, [("Kalshi", 429), ("The odds feed", 401)])


class Tapes(unittest.TestCase):
    def test_diff_and_patch_undo_each_other(self):
        rng = random.Random(3)

        def thing(depth=0):
            k = rng.random()
            if depth > 2 or k < .4:
                return rng.choice([1, 2.5, "a", None, "b"])
            if k < .7:
                return {c: thing(depth + 1) for c in rng.sample("abcd", rng.randint(0, 4))}
            return [thing(depth + 1) for _ in range(rng.randint(0, 3))]
        for _ in range(3000):
            a, b = thing(), thing()
            note = json.loads(json.dumps(tape.diff(a, b)))
            self.assertEqual(json.dumps(tape.patch(copy.deepcopy(a), note), sort_keys=True), json.dumps(b, sort_keys=True))

    def tape(self, d):
        self.now, self.log = NOW, []
        return tape.Tape(os.path.join(d, "x.jsonl.gz"), {"args": {}}, clock=lambda: self.now, log=self.log.append)

    def test_pages_are_joined_and_only_changes_are_kept(self):
        with tempfile.TemporaryDirectory() as d:
            t, url = self.tape(d), "https://k/events?series_ticker=S"
            ev = lambda n, v: {"event_ticker": n, "markets": [{"ticker": n + "-1", "volume_fp": v}]}
            t.heard(url, {"events": [ev("A", "1")], "cursor": "p2"})
            t.heard(url + "&cursor=p2", {"events": [ev("B", "1")], "cursor": ""})
            t.heard(url, {"events": [ev("A", "2"), ev("B", "1")], "cursor": ""})
            t.close()
            _, one, two = tape.rows(t.path)
            self.assertEqual((one["ids"], set(one["p"])), (["A", "B"], {"A", "B"}))
            self.assertEqual(two["p"], {"A": ["d", {"markets": ["l", {"0": ["d", {"volume_fp": ["r", "2"]}, []]}]}, []]})

    def test_a_cut_off_file_is_read_up_to_the_cut_and_can_be_added_to(self):
        with tempfile.TemporaryDirectory() as d:
            t = self.tape(d)
            for i in range(200):
                self.now += 11                                   # each row is written out
                t.books({"X": {"yes_dollars": [["0.4000", str(i)]], "no_dollars": []}})
            with open(t.path, "rb") as f:
                part = f.read()[:-40]
            with open(t.path, "wb") as f:
                f.write(part)
            n = len(list(tape.rows(t.path)))
            self.assertGreater(n, 150)
            tape.add(t.path, [{"t": 1, "k": "result", "id": "X", "v": 1.0}])
            tape.add(t.path, [{"t": 1, "k": "result", "id": "Y", "v": 1.0}])
            rows = list(tape.rows(t.path))
            self.assertEqual((len(rows), rows[-1]["id"]), (n + 2, "Y"))

    def test_trouble_writing_never_reaches_the_bot(self):
        with tempfile.TemporaryDirectory() as d:
            t = self.tape(d)
            t.file.close()
            t.books({"X": {}})
            t.books({"X": {}})
            self.assertEqual(len(self.log), 1)

    def test_no_key_is_ever_recorded(self):
        with tempfile.TemporaryDirectory() as d:
            t = self.tape(d)
            reply = mock.MagicMock()
            reply.__enter__.return_value.read.return_value = b'{"data": [{"eventID": "E"}]}'
            with mock.patch.object(tape, "CURRENT", t), mock.patch("urllib.request.urlopen", return_value=reply):
                kalshi_markets._get("https://sgo/events?leagueID=NBA", headers={"x-api-key": "SECRET-KEY"})
            t.close()
            with gzip.open(t.path) as f:
                text = f.read()
            self.assertIn(b'"E"', text)
            self.assertNotIn(b"SECRET", text)


if __name__ == "__main__":
    unittest.main()
