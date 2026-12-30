"""Paper trading: fills only from real trades, honest place in line, settlement."""
import dataclasses
import datetime as dt
import os
import tempfile
import urllib.error
import unittest

import config
import paper
import run_demo
from fees import FeeSchedule
from kalshi_client import DemoClient
from order_manager import OrderManager, ticker_game
from quoting import Desired
from sgo_adapter import SportsGameOddsAdapter
from unittest import mock

T = "KXEPLCORNERS-26DEC26AVLLEE-9"
GAME = ticker_game(T)
NOW = 1_800_000_000.0
KICK = NOW + 3600


class Kalshi:
    """Kalshi's public market data. Any other request is an error."""

    def __init__(self):
        self.no, self.yes = {39: 50.0}, {59: 50.0}
        self.trades, self.result, self.busy = [], None, False

    def trade(self, at, no_cents, n, taker="yes", **kw):
        self.trades.append({"trade_id": f"t{len(self.trades)}", "count_fp": f"{n:.2f}", "taker_outcome_side": taker,
                            "no_price_dollars": f"{no_cents / 100:.4f}",
                            "yes_price_dollars": f"{1 - no_cents / 100:.4f}", "is_block_trade": False,
                            "created_time": dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat(), **kw})

    def __call__(self, url, retries=0):
        if self.busy and "orderbooks" not in url:
            raise urllib.error.HTTPError(url, 429, "busy", {}, None)
        path = url.split("trade-api/v2")[1].split("?")[0]
        if path == "/markets/orderbooks":
            show = lambda side: [[f"{c / 100:.4f}", f"{n:.2f}"] for c, n in sorted(side.items())]
            return {"orderbooks": [{"ticker": T, "orderbook_fp": {"yes_dollars": show(self.yes),
                                                                  "no_dollars": show(self.no)}}]}
        if path == "/markets":
            return {"markets": [{"ticker": T, "volume_fp": str(len(self.trades)),
                                 "status": "finalized" if self.result else "active",
                                 "settlement_value_dollars": self.result}]}
        if path == "/markets/trades":
            return {"trades": self.trades[::-1], "cursor": ""}
        raise AssertionError(url)


class Base(unittest.TestCase):
    LAG = EVERY = CANCEL = 0                         # most tests: trades and cancels are instant

    def setUp(self):
        for name, value in (("TRADE_LAG_S", self.LAG), ("TRADES_EVERY_S", self.EVERY),
                            ("CANCEL_DELAY_S", self.CANCEL)):
            p = mock.patch.object(paper, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.now, self.k, self.lines = NOW, Kalshi(), []
        self.ledger = paper.Ledger(":memory:")
        self.addCleanup(self.ledger.con.close)
        self.ex = self.exchange()
        self.om = self.manager()

    def exchange(self):
        return paper.PaperExchange(self.ledger, 200_000, "sgo", clock=lambda: self.now, get=self.k)

    def manager(self):
        om = OrderManager(DemoClient("p", "", transport=self.ex, sleep=lambda s: None), ":memory:",
                          clock=lambda: self.now, log=self.lines.append)
        self.addCleanup(om.con.close)
        return om

    def want(self, price=39, n=100, **kw):
        fees = FeeSchedule("quadratic", 1.0, "test")
        return Desired(T, "no", price, n, price / 100, GAME, KICK, max_price_cents=price, fees=fees,
                       odds_ts=self.now, **kw)

    def rest(self, *orders, dt=2):
        """One quick check of the real loop, without the news guard."""
        self.now += dt
        snap = self.om.sync()
        depths = self.om.client.depths([T])
        self.om.reconcile(list(orders), snap, depths)

    def start(self, d=None, fair_yes=.57):
        d = d or self.want()
        self.ex.note([d], {T: (GAME, fair_yes, NOW)})
        self.rest(d)
        return d

    def filled(self):
        return sum(r["n"] for r in self.ledger.rows())


class Fills(Base):
    def test_waits_behind_everyone_already_in_line(self):
        d = self.start()                                            # 50 ahead of us at 39c
        self.k.trade(self.now + 1, 39, 30)
        self.k.no[39] = 20
        self.rest(d)
        self.assertEqual(self.filled(), 0)
        self.k.trade(self.now + 1, 39, 30)                          # 20 for them, 10 for us
        self.k.no[39] = 0
        self.rest(d)
        self.assertEqual(self.filled(), 10)

    def test_line_shrinks_when_others_cancel(self):
        d = self.start()
        self.k.no[39] = 5
        self.rest(d)
        self.k.trade(self.now + 1, 39, 25)
        self.rest(d)
        self.assertEqual(self.filled(), 20)

    def test_people_joining_later_are_behind_us(self):
        d = self.start()
        self.k.no[39] = 5_000
        self.rest(d)
        self.k.trade(self.now + 1, 39, 60)
        self.rest(d)
        self.assertEqual(self.filled(), 10)

    def test_better_priced_than_the_trade_fills_first_at_our_price(self):
        d = self.start(self.want(price=40))
        self.k.trade(self.now + 1, 39, 70)
        self.rest(d)
        (r,) = self.ledger.rows()
        self.assertEqual((r["n"], r["price"]), (70, .40))

    def test_trades_that_would_not_reach_us(self):
        d = self.start()
        self.k.trade(self.now + 1, 41, 500)                         # someone paid more than us
        self.k.trade(self.now + 1, 38, 500, taker="no")             # the wrong direction
        self.k.trade(self.now + 1, 30, 500, is_block_trade=True)    # arranged privately
        self.k.trade(NOW - 5, 30, 500)                              # before our order
        self.rest(d)
        self.assertEqual(self.filled(), 0)

    def test_a_trade_counts_once_and_never_overfills(self):
        d = self.start()
        self.k.trade(self.now + 1, 30, 500)
        for _ in range(4):
            self.rest()
        self.assertEqual(self.filled(), 100)

    def test_fill_just_before_a_cancel_is_not_hidden(self):
        self.start()
        late = self.now + 1
        self.rest()                                                 # cancelled
        self.assertEqual(self.filled(), 0)
        self.k.trade(late, 35, 40)                                  # published after the cancel
        self.k.trade(self.now + 1, 35, 40)                          # and one that missed us
        self.rest()
        self.assertEqual(self.filled(), 40)
        self.assertEqual(self.om.sync().filled, {T: 40})            # limits see it too

    def test_expired_orders_do_not_fill(self):
        self.start()
        self.k.trade(self.now + config.ORDER_TTL_S + 5, 30, 40)
        self.rest(dt=config.ORDER_TTL_S + 10)
        self.assertEqual(self.filled(), 0)

    def test_post_only(self):
        self.start(self.want(price=41))                             # NO ask is 41
        self.assertEqual(self.ex.orders, {})

    def test_burst_trips_the_fill_limit(self):
        self.start(self.want(n=100))
        gid = next(iter(self.ex.groups))
        self.ex.groups[gid]["limit"] = 50
        self.k.trade(self.now + 1, 30, 60)
        self.now += 2
        self.om.client.depths([T])
        self.assertTrue(self.ex.groups[gid]["tripped"])
        self.assertEqual([o for o in self.ex.orders.values() if o["status"] == "resting"], [])


class ManyLines(Base):
    def test_trades_are_read_a_few_lines_at_a_time(self):
        asked, refuse = [], [False]

        def kalshi(url, retries=0):
            if "/markets/trades" in url:
                asked.append(url.split("ticker=")[1].split("&")[0])
                if refuse[0]:
                    raise urllib.error.HTTPError(url, 429, "busy", {}, None)
                return {"trades": [], "cursor": ""}
            return {"markets": [{"ticker": f"L{i:02d}", "volume_fp": "5"} for i in range(20)]}
        self.ex.get = kalshi
        for i in range(20):
            self.ex.orders[i] = {"ticker": f"L{i:02d}", "end": 0.0, "created": NOW, "line": []}
        refuse[0] = True
        self.ex.read_trades()
        self.assertEqual(len(asked), 1)                      # refused once: stop asking
        refuse[0] = False
        asked.clear()
        for _ in range(3):
            self.now += 5
            self.ex.read_trades()
            self.assertLessEqual(len(asked), 3 * paper.TRADE_READS)
        self.assertEqual(set(asked), {f"L{i:02d}" for i in range(20)})       # nobody is starved

    def test_no_trades_since_pricing_means_nothing_to_read(self):
        base = Desired(T, "no", 40, 100, .40, GAME, KICK)
        for known, reads in ((3.0, 0), (2.0, 1)):
            self.ex, asked = self.exchange(), []
            self.k.trades = []
            for _ in range(3):
                self.k.trade(NOW - 100, 39, 1)
            self.ex.get = lambda url, retries=0: asked.append(url) or self.k(url)
            self.ex.note([dataclasses.replace(base, volume=known)], {})
            self.manager().reconcile([base], self.om.sync())
            self.now += 10
            self.ex.read_trades()
            self.assertEqual(sum("/markets/trades" in u for u in asked), reads)


class SlowCancels(Base):
    CANCEL = .5

    def test_a_trade_can_beat_our_cancel(self):
        self.om.reconcile([Desired(T, "no", 40, 100, .40, GAME, KICK)], self.om.sync())
        self.now += 10
        self.om.cancel_all(sleep=lambda s: None)
        gone = self.now
        self.k.trade(gone + .3, 35, 40)                             # the cancel is still on its way
        self.k.trade(gone + .7, 35, 40)                             # and now it has arrived
        self.now += 5
        self.ex.read_trades()
        self.assertEqual(sum(r["n"] for r in self.ledger.rows()), 40)

    def test_the_final_read_waits_for_slow_cancels(self):
        self.om.reconcile([Desired(T, "no", 40, 100, .40, GAME, KICK)], self.om.sync())
        self.now += 10
        self.om.cancel_all(sleep=lambda s: None)
        self.k.trade(self.now + .3, 35, 40)
        with mock.patch.object(paper, "TRADE_LAG_S", 2):
            self.assertTrue(self.ex.finish(sleep=lambda s: setattr(self, "now", self.now + s)))
        self.assertEqual(sum(r["n"] for r in self.ledger.rows()), 40)


class LateTrades(Base):
    LAG, EVERY = 2, 5

    def test_line_seen_shrinking_before_the_trade_is_not_counted_twice(self):
        d = self.start()                                            # 50 ahead of us
        at = self.now + 1
        self.k.no[39] = 20                                          # 30 traded; the list is late
        self.k.busy = True
        for _ in range(10):
            self.rest(d)
        self.k.trade(at, 39, 30)
        self.k.busy = False
        for _ in range(5):
            self.rest(d)
        self.assertEqual(self.filled(), 0)
        self.assertEqual([o["ahead"] for o in self.ex.orders.values()], [20])

    def test_being_turned_away_loses_nothing(self):
        d = self.start()
        self.k.busy = True
        self.k.trade(self.now + 1, 35, 40)
        self.rest(d)
        self.rest()                                                 # cancelled meanwhile
        for _ in range(100):
            self.rest()
        self.assertEqual(self.filled(), 0)
        self.k.busy = False
        for _ in range(4):
            self.rest()
        self.assertEqual(self.filled(), 40)
        self.assertEqual(self.ex.orders, {})                        # and then it's forgotten

    def test_last_seconds_of_a_run_are_read_at_the_end(self):
        self.start()
        self.k.trade(self.now + 1, 35, 40)
        self.rest()

        def sleep(s):
            self.now += s
        self.assertTrue(self.ex.finish(sleep))
        self.assertEqual(self.filled(), 40)


class Money(Base):
    def fill(self, n=100, fees=None):
        d = self.start(dataclasses.replace(self.want(price=40), **({"fees": fees} if fees else {})))
        self.k.trade(self.now + 1, 39, n)
        self.rest(d)

    def balance(self):
        return self.om.client.equity()

    def test_win_loss_and_fair_market_settlement(self):
        for result, profit in (("0.0000", 60), ("1.0000", -40), ("0.3000", 30)):
            self.setUp()
            self.fill()
            self.now = KICK + 3 * 3600
            self.k.result = result
            self.assertEqual(self.ex.settle_finished(), 0)
            self.assertAlmostEqual(self.balance(), 200_000 + profit)
            self.assertEqual(self.om.client.positions(), [])
            self.assertIn(f"profit ${profit:+,.2f}", paper.report(self.ledger))

    def test_not_settled_until_kalshi_says_so(self):
        self.fill()
        self.now = KICK + 3 * 3600
        self.assertEqual(self.ex.settle_finished(), 1)
        self.assertIn("Not settled yet: 1 fills, $40.00", paper.report(self.ledger))

    def test_maker_fee_is_charged(self):
        self.fill(fees=FeeSchedule("quadratic_with_maker_fees", 1.0, "test"))
        self.assertAlmostEqual(self.ledger.rows()[0]["fee"], .0175 * .4 * .6 * 100)
        self.assertEqual(paper.maker_fee(FeeSchedule("quadratic_with_maker_fees", 1.0, "t"), .5, .01), .0001)

    def test_marks_after_the_fill_stop_at_the_pull(self):
        self.fill()
        r = self.ledger.rows()[0]
        self.assertAlmostEqual(r["fair"], .43)
        self.k.no, self.k.yes = {35: 50}, {63: 50}                  # moved against us: middle is 36c
        self.now = r["ts"] + 61
        self.ex.refresh([])
        self.ex.note([], {T: (GAME, .62, self.now)})
        self.now = r["ts"] + 310
        self.ex.refresh([])
        self.k.no, self.k.yes = {90: 50}, {9: 50}                   # the game itself
        self.now = KICK + 60
        self.ex.refresh([])
        r = self.ledger.rows()[0]
        got = [r[k] for k in ("m1", "m5", "m30", "close_mid", "close_fair")]
        self.assertEqual([None if g is None else round(g, 4) for g in got], [.36, .36, None, .36, .38])
        text = paper.report(self.ledger)
        self.assertRegex(text, r"when it filled +\+3.0c")
        self.assertRegex(text, r"last before pull +-2.0c")
        self.assertRegex(text, r"1 minute later +-4.0c")

    def test_restart_remembers_everything(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "p.sqlite")
            self.ledger = paper.Ledger(path)
            self.ex = self.exchange()
            self.om = self.manager()
            self.fill()
            self.ledger.con.close()
            self.ledger = paper.Ledger(path)
            self.addCleanup(self.ledger.con.close)
            self.ex = self.exchange()
            self.om = self.manager()
            self.assertEqual(self.om.sync().risk, {GAME: 40})

    def test_no_verdict_on_a_few_games(self):
        self.fill()
        self.now, self.k.result = KICK + 3 * 3600, "0.0000"
        self.ex.settle_finished()
        self.assertIn("Too early to judge: 1 of", paper.report(self.ledger))
        self.assertEqual(paper.report(paper.Ledger(":memory:")), "No paper fills yet.")

    def test_marks_go_on_while_we_have_no_orders(self):
        self.fill()
        self.k.no, self.k.yes = {35: 50}, {63: 50}
        self.now = self.ledger.rows()[0]["ts"] + 61
        self.ex.note([], {T: (GAME, .57, self.now)})                # e.g. waiting for inactives
        self.assertAlmostEqual(self.ledger.rows()[0]["m1"], .36)

    def log_fill(self, series, game, edge, odds="sgo"):
        self.ledger.add(ts=NOW, ticker=f"{series}-G{game}-X", game=f"nfl|G{game}", side="no", price=.50, n=100,
                        fee=0, odds=odds, pull_ts=KICK, close_mid=.50 + edge)

    def test_a_bet_type_that_keeps_losing_is_dropped(self):
        for g in range(config.QUIT_GAMES):
            self.log_fill("KXNFLREC", g, .01 + g % 2 / 1000)
            self.log_fill("KXNFLTD", g, -.01 + g % 2 / 1000)
            self.log_fill("KXNFLRSHYDS", g, -.001 + (-1) ** g * .05)         # loses, but it could be luck
        self.assertEqual(set(paper.given_up(self.ledger, "sgo")), {"KXNFLTD"})
        self.assertEqual(paper.given_up(self.ledger, "other rules"), {})
        text = paper.report(self.ledger)
        self.assertIn("by bet type", text)
        self.assertIn("STOPPED TRADING KXNFLTD", text)
        with mock.patch.object(config, "QUIT_GAMES", 0):
            self.assertEqual(paper.given_up(self.ledger, "sgo"), {})

    def test_one_lucky_game_is_called_out(self):
        for g, edge in enumerate((.10, -.01, -.01)):
            self.log_fill("KXNFLREC", g, edge)
        self.assertIn("Without the best game: -1.00c a contract. 1 of 3", paper.report(self.ledger))

    def test_changing_a_setting_starts_a_new_test(self):
        a = mock.Mock(practice=False, universal=False, nfl=True, max=None)
        now = run_demo.rules(a)
        self.assertEqual(run_demo.rules(a), now)
        for name, value in (("FD_CURVE", 1.2), ("KALSHI_WEIGHT", {}), ("QUOTE_OPEN_HOURS_BEFORE_START", 3)):
            with mock.patch.object(config, name, value):
                self.assertNotEqual(run_demo.rules(a), now)
        a.max = 5
        self.assertNotEqual(run_demo.rules(a), now)

    def test_a_bet_type_gets_enough_games_first(self):
        for g in range(config.QUIT_GAMES - 1):
            self.log_fill("KXNFLTD", g, -.01)
        self.assertEqual(paper.given_up(self.ledger, "sgo"), {})

    def test_verdict_needs_enough_games_and_more_than_luck(self):
        def say(edges):
            rows = [{"game": f"G{i}", "n": 100, "e": e} for i, e in enumerate(edges)]
            return paper.verdict(rows, lambda r: r["e"])
        self.assertIn("NOT YET: 29 of", say([.01] * 29))
        self.assertIn("LOOKS REAL", say([.01, .02] * 15))
        self.assertIn("NO:", say([.10, -.09] * 15))
        self.assertIn("NO:", say([-.01, -.02] * 15))
        many = [{"game": "G", "n": 1, "e": .01}] * 500              # one game is one game
        self.assertIn("NOT YET: 1 of", paper.verdict(many, lambda r: r["e"]))

    def test_whole_loop(self):
        def plan(snap):
            d = dataclasses.replace(self.want(price=40), odds_ts=self.now)
            self.ex.note([d], {T: (GAME, .57, self.now)})
            return [d], {T: (GAME, .57, self.now)}

        def sleep(s):
            self.now += s
            if len(self.k.trades) < 3:
                self.k.trade(self.now, 38, 10)
        why = run_demo.trade(self.om, plan, 2, 20, sleep=sleep, stop_file="/nonexistent/STOP")
        self.assertEqual((why, self.filled()), ("finished", 30))
        self.assertEqual([o for o in self.ex.orders.values() if o["status"] == "resting"], [])


class Billing(unittest.TestCase):
    def test_only_games_in_the_quoting_window_are_requested(self):
        urls = []
        with mock.patch.object(config, "VENDOR_HOURS_AHEAD", 12), \
             mock.patch("sgo_adapter._get", side_effect=lambda u, headers: urls.append(u) or {"data": []}):
            SportsGameOddsAdapter(market_types=["nfl_attd"]).fetch()
        self.assertIn("startsBefore=", urls[0])


if __name__ == "__main__":
    unittest.main()
