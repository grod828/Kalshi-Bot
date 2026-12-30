"""Order handling against a fake exchange. No network, no key."""
import base64
import dataclasses
import math
import os
import tempfile
import time
import unittest
from unittest import mock

import config
import kalshi_client
import practice
import run_demo
import top_of_book
from audit import game_id, open_db, run_audit_pass
from book import Depth, from_market
from kalshi_client import ApiError, DemoClient, order_body, sign
from mapping import MarketKey, match_markets
from order_manager import OrderManager, Snapshot, ticker_game
from pricing import BookQuote
from quoting import Config, Desired

T1, T2 = "KXEPLCORNERS-26DEC26AVLLEE-9", "KXEPLCORNERS-26DEC26AVLLEE-10"
GAME = ticker_game(T1)
NOW = 1_800_000_000.0


class FakeExchange:
    """Just enough of Kalshi's V2 order API."""

    def __init__(self):
        self.orders, self.n, self.log = {}, 0, []
        self.cash = 10_000.0
        self.fail = {}               # "METHOD path-prefix" -> list of statuses to return first
        self.lose_reply = False      # accept a create, then drop the connection
        self.on_cancel = None        # runs just before a cancel is processed
        self.hidden = set()          # order ids that reads can't see yet
        self.positions = []
        self.rivals = {}             # ticker -> {"yes": {cents: size}, "no": {...}}, others' bids

    def fill(self, oid, n):
        o = self.orders[oid]
        o["fill"] += n
        o["left"] -= n
        if o["left"] <= 0:
            o["status"] = "executed"

    def show(self, o):
        yes = float(o["price"])
        return {"order_id": o["id"], "client_order_id": o["client_order_id"], "ticker": o["ticker"],
                "outcome_side": "yes" if o["side"] == "bid" else "no", "status": o["status"],
                "yes_price_dollars": f"{yes:.4f}", "no_price_dollars": f"{1 - yes:.4f}",
                "fill_count_fp": f"{o['fill']:.2f}", "remaining_count_fp": f"{o['left']:.2f}",
                "initial_count_fp": o["count"]}

    def book(self, ticker):
        """Everyone's bids, ours merged in, as Kalshi shows them."""
        sides = {s: dict(self.rivals.get(ticker, {}).get(s, {})) for s in ("yes", "no")}
        for o in self.live():
            if o["ticker"] == ticker:
                yes = round(float(o["price"]) * 100)
                s, c = ("yes", yes) if o["side"] == "bid" else ("no", 100 - yes)
                sides[s][c] = sides[s].get(c, 0) + o["left"]
        return {f"{s}_dollars": [[f"{c / 100:.4f}", f"{n:.2f}"] for c, n in sorted(v.items())]
                for s, v in sides.items()}

    def live(self):
        return [o for o in self.orders.values() if o["status"] == "resting"]

    def __call__(self, method, path, params, body):
        self.log.append((method, path))
        for key, statuses in self.fail.items():
            if f"{method} {path}".startswith(key) and statuses:
                return statuses.pop(0), {}
        oid = path.split("/")[-1]
        if path == "/portfolio/balance":
            return 200, {"balance_dollars": str(self.cash), "portfolio_value_dollars": "0"}
        if path == "/portfolio/positions":
            return 200, {"market_positions": self.positions, "cursor": ""}
        if path == "/markets/orderbooks":
            return 200, {"orderbooks": [{"ticker": t, "orderbook_fp": self.book(t)}
                                        for t in params["tickers"]]}
        if path == "/portfolio/orders":
            rows = [o for o in self.orders.values() if o["id"] not in self.hidden
                    and params.get("ticker") in (None, o["ticker"])
                    and params.get("status") in (None, o["status"])]
            return 200, {"orders": [self.show(o) for o in rows], "cursor": ""}
        if method == "GET":
            if oid in self.hidden or oid not in self.orders:
                return 404, {"error": {"code": "not_found"}}
            return 200, {"order": self.show(self.orders[oid])}
        if method == "POST" and path == kalshi_client.ORDERS:
            self.n += 1
            o = {**body, "id": f"o{self.n}", "status": "resting", "fill": 0.0, "left": float(body["count"])}
            self.orders[o["id"]] = o
            if self.lose_reply:
                return 0, {}
            return 201, {"order_id": o["id"], "fill_count": "0.00", "remaining_count": body["count"]}
        if path.endswith("/decrease"):
            o = self.orders[path.split("/")[-2]]
            o["left"] = float(body["reduce_to"])
            return 200, {"order_id": o["id"], "remaining_count": body["reduce_to"]}
        if method == "DELETE":
            if self.on_cancel:
                self.on_cancel(oid)
            o = self.orders.get(oid)
            if not o or o["status"] != "resting":
                return 404, {"error": {"code": "not_found"}}
            left, o["left"], o["status"] = o["left"], 0.0, "canceled"
            return 200, {"order_id": oid, "reduced_by": f"{left:.2f}"}
        raise AssertionError((method, path))


def want(ticker=T1, price=40, n=100, side="no", pull=NOW + 6 * 3600):
    return Desired(ticker, side, price, n, price / 100, GAME, pull)


class Base(unittest.TestCase):
    def setUp(self):
        self.ex, self.now, self.lines = FakeExchange(), NOW, []
        self.client = DemoClient("k", "", transport=self.ex, sleep=lambda s: None)
        self.om = self.manager()

    def manager(self, db=":memory:", **kw):
        om = OrderManager(self.client, db, clock=lambda: self.now, log=self.lines.append, **kw)
        self.addCleanup(om.con.close)
        return om

    def go(self, *desired, om=None, books=None):
        om = om or self.om
        return om.reconcile(list(desired), om.sync(), books)


class Requests(Base):
    def test_buying_no_is_an_ask_in_yes_prices(self):
        b = order_body(T1, "no", 24, 500, "kb-1", 123.9)
        self.assertEqual((b["side"], b["price"], b["count"], b["expiration_time"]), ("ask", "0.7600", "500.00", 123))
        self.assertTrue(b["post_only"] and b["cancel_order_on_pause"])
        self.assertEqual(order_body(T1, "yes", 24, 5, "x", 1)["side"], "bid")

    def test_nonsense_orders_refused(self):
        for side, price, n in (("no", 0, 1), ("no", 100, 1), ("no", 50, 0), ("under", 50, 1)):
            with self.assertRaises(ValueError):
                order_body(T1, side, price, n, "x", 1)

    def test_demo_host_only(self):
        self.assertIn("demo", kalshi_client.DEMO_HOST)
        for f in ("kalshi_client.py", "order_manager.py", "run_demo.py"):
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), f)) as fh:
                self.assertNotIn("elections.kalshi.com", fh.read())

    def test_create_never_repeated_when_outcome_unknown(self):
        self.ex.fail["POST"] = [503]
        with self.assertRaises(ApiError) as e:
            self.client.create(order_body(T1, "no", 40, 1, "kb-1", NOW))
        self.assertTrue(e.exception.unknown)
        self.assertEqual(len(self.ex.log), 1)

    def test_rate_limit_and_failed_reads_are_retried(self):
        self.ex.fail["POST"], self.ex.fail["GET"] = [429, 429], [500, 0]
        self.client.create(order_body(T1, "no", 40, 1, "kb-1", NOW))
        self.assertEqual(self.client.equity(), 10_000)

    def test_signatures_verify_for_both_key_types(self):
        try:
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
        except ImportError:
            self.skipTest("cryptography not installed")
        k = ed25519.Ed25519PrivateKey.generate()
        k.public_key().verify(base64.b64decode(sign(k, b"msg")), b"msg")
        r = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        r.public_key().verify(base64.b64decode(sign(r, b"msg")), b"msg", padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())


class Reconcile(Base):
    def test_places_then_leaves_alone(self):
        self.assertEqual(self.go(want())["placed"], 1)
        did = self.go(want())
        self.assertEqual((did["kept"], did["placed"], did["cancelled"]), (1, 0, 0))
        self.assertEqual(len(self.ex.live()), 1)

    def test_reprices_by_cancelling_first(self):
        self.go(want(price=40))
        self.go(want(price=38))
        writes = [m for m, p in self.ex.log if m in ("POST", "DELETE")]
        self.assertEqual(writes, ["POST", "DELETE", "POST"])
        self.assertEqual([o["price"] for o in self.ex.live()], ["0.6200"])

    def test_unwanted_order_pulled(self):
        self.go(want())
        self.go()
        self.assertEqual(self.ex.live(), [])

    def test_smaller_size_keeps_place_in_line(self):
        self.go(want(n=100))
        did = self.go(want(n=60))
        self.assertEqual((did["shrunk"], did["cancelled"]), (1, 0))
        self.assertEqual(self.ex.live()[0]["left"], 60)

    def test_fill_while_cancelling_is_not_replaced(self):
        self.go(want(price=40, n=100))
        self.ex.on_cancel = lambda oid: self.ex.fill(oid, 70)
        self.go(want(price=38, n=100))
        self.assertEqual([o["left"] for o in self.ex.live()], [30])
        self.ex.on_cancel = None
        self.assertEqual(self.om.sync().filled[T1], 70)

    def test_complete_fill_while_cancelling(self):
        self.go(want(n=100))
        self.ex.on_cancel = lambda oid: self.ex.fill(oid, 100)      # cancel gets a 404
        self.go(want(price=38, n=100))
        self.assertEqual(self.ex.live(), [])
        self.assertEqual(self.om.sync().filled[T1], 100)

    def test_failed_cancel_blocks_a_second_order(self):
        self.go(want(price=40))
        self.ex.fail["DELETE"] = [500] * 4
        self.assertEqual(self.go(want(price=38))["placed"], 0)
        self.assertEqual(len(self.ex.live()), 1)

    def test_cap_counts_fills_resting_and_new(self):
        om = self.manager(budget=100)
        self.go(want(T1, 40, 100), om=om)                           # $40
        self.ex.fill("o1", 100)                                     # still $40, now held
        did = self.go(want(T2, 50, 130), om=om)                     # $65 more: over $100
        self.assertEqual((did["placed"], did["skipped"]), (0, 1))
        self.assertEqual(self.go(want(T2, 50, 110), om=om)["placed"], 1)

    def test_never_sends_an_order_that_would_fill_at_once(self):
        book = from_market({"yes_bid_dollars": "0.6000", "yes_ask_dollars": "0.6500"})
        self.assertEqual(book.side("no").ask, 40)
        self.assertEqual(self.go(want(price=40), books={T1: book})["placed"], 0)
        self.assertEqual(self.go(want(price=39), books={T1: book})["placed"], 1)

    def test_nothing_placed_at_the_pull_time_and_expiry_never_passes_it(self):
        self.assertEqual(self.go(want(pull=NOW))["placed"], 0)
        self.go(want(pull=NOW + 90))
        self.assertEqual(self.ex.live()[0]["expiration_time"], NOW + 90)
        self.now = NOW + 91
        self.go(want(pull=NOW + 90))
        self.assertEqual(self.ex.live(), [])

    def test_expired_orders_are_logged_once(self):
        self.go(want())
        self.ex.orders["o1"].update(status="canceled", left=0.0)
        self.now += 60
        self.go()
        self.go()
        self.assertEqual(sum("expired" in x for x in self.lines), 1)

    def test_order_renewed_before_it_expires(self):
        self.go(want())
        self.assertEqual(self.ex.live()[0]["expiration_time"], NOW + config.ORDER_TTL_S)
        self.now += config.ORDER_TTL_S - config.ORDER_RENEW_S + 1
        self.go(want())
        self.assertEqual([o["expiration_time"] for o in self.ex.live()], [int(self.now + config.ORDER_TTL_S)])

    def test_other_peoples_orders_untouched(self):
        self.client.create(order_body(T1, "no", 30, 5, "manual-1", NOW))
        self.go()
        self.assertEqual(self.om.cancel_all(sleep=lambda s: None), 0)
        self.assertEqual(len(self.ex.live()), 1)


class LostReplies(Base):
    def test_lost_create_that_worked_is_found_not_repeated(self):
        self.ex.lose_reply = True
        self.assertEqual(self.go(want())["placed"], 0)
        self.ex.lose_reply = False
        self.assertEqual(self.go(want())["kept"], 1)
        self.assertEqual(len(self.ex.orders), 1)

    def test_lost_create_that_failed_blocks_then_clears(self):
        self.ex.fail["POST"] = [504]
        self.go(want())
        self.assertEqual(self.go(want())["placed"], 0)              # still unsure
        self.now += 31
        self.assertEqual(self.go(want())["placed"], 1)

    def test_new_order_not_readable_yet_is_not_duplicated(self):
        self.go(want())
        self.ex.hidden = {"o1"}
        self.now += 5
        self.assertEqual(self.go(want())["placed"], 0)
        self.assertEqual(len(self.ex.orders), 1)

    def test_slow_read_cannot_revive_a_cancelled_order(self):
        self.go(want())
        self.go()
        self.ex.orders["o1"].update(status="resting", left=100.0)   # stale listing
        self.assertEqual(self.om.sync().resting, {})

    def test_restart_remembers_fills_and_adopts_orders(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "o.sqlite")
            om = self.manager(db)
            self.go(want(), om=om)
            self.ex.fill("o1", 25)
            om.sync()
            om.con.close()
            snap = self.manager(db).sync()
        self.assertEqual((snap.filled[T1], snap.resting[T1][0]["remaining"]), (25, 75))
        self.assertAlmostEqual(snap.risk[GAME], 10.0)

    def test_exchange_position_wins_when_larger(self):
        self.ex.positions = [{"ticker": T1, "position_fp": "-300.00", "market_exposure_dollars": "120",
                              "fees_paid_dollars": "1"}]
        snap = self.manager().sync()
        self.assertEqual((snap.filled[T1], snap.risk[GAME]), (300, 121))


class Loop(Base):
    def run_loop(self, plan, passes=3, **kw):
        with tempfile.TemporaryDirectory() as d:
            self.stop = os.path.join(d, "STOP")
            return run_demo.trade(self.om, plan, passes, 1, sleep=lambda s: None, stop_file=self.stop, **kw)

    def test_always_ends_flat(self):
        self.assertEqual(self.run_loop(lambda s: [want()]), "finished")
        self.assertEqual((len(self.ex.orders), self.ex.live()), (1, []))

    def test_bad_odds_feed_pulls_orders_then_gives_up(self):
        calls = []

        def plan(snap):
            calls.append(len(self.ex.live()))
            if len(calls) > 1:
                raise OSError("odds down")
            return [want()]
        self.assertIn("failed passes", self.run_loop(plan, passes=10))
        self.assertEqual(calls, [0, 1, 0, 0])                       # flat after the first failure

    def test_stop_file(self):
        def plan(snap):
            open(self.stop, "w").close()
            return [want()]
        self.assertIn("STOP", self.run_loop(plan, passes=10))
        self.assertEqual(self.ex.live(), [])

    def test_ctrl_c(self):
        def plan(snap):
            if self.ex.orders:
                raise KeyboardInterrupt
            return [want()]
        self.assertEqual(self.run_loop(plan), "Ctrl-C")
        self.assertEqual(self.ex.live(), [])

    def test_drawdown(self):
        def plan(snap):
            self.ex.cash = 8_400
            return [want()]
        self.assertIn("equity fell", self.run_loop(plan))
        self.assertEqual(self.ex.live(), [])

    def test_warns_when_orders_cannot_be_pulled(self):
        self.ex.fail["DELETE"] = [500] * 99
        self.run_loop(lambda s: [want()], passes=1)
        self.assertIn("WARNING", self.lines[-1])


class Practice(unittest.TestCase):
    def test_invents_a_two_sided_price_around_kalshis_middle(self):
        market = {"yes_bid_dollars": "0.4600", "yes_ask_dollars": "0.5400"}

        class Markets:
            books = {T1: from_market(market), T2: from_market({})}

            def fetch(self):
                return {t: MarketKey("corners", "26DEC26AVLLEE", "", 9.0) for t in (T1, T2)}
        keys, quotes = practice.PracticeOdds(Markets()).fetch()
        self.assertEqual(list(keys), [f"practice:{T1}"])            # nobody quoting T2: skipped
        q = quotes[f"practice:{T1}"]["fanduel"]
        self.assertEqual((q.yes_american, q.no_american), (-115, -115))


    def test_nfl_order_joins_the_best_offer_with_enough_edge(self):
        for ask in range(19, 42):         # an hour out, so with the +1c lineup edge
            market = {"yes_bid_dollars": f"0.{ask - 1:02d}", "yes_ask_dollars": f"0.{ask:02d}"}
            ticker = "KXNFLTD-26DEC24HOUPHI-PHITBIGSBY8-1"
            key = MarketKey("nfl_attd", "26DEC24HOUPHI", "Tank Bigsby", None, start_ts=time.time() + 3600)

            class Markets:
                books = {ticker: from_market(market)}

                def fetch(self):
                    return {ticker: key}
            vendor, quotes = practice.PracticeOdds(Markets()).fetch()
            out, con = [], open_db(":memory:")
            with mock.patch.object(config, "FD_ASSUMED_JUICE", practice.NFL_JUICE):
                run_audit_pass(match_markets({ticker: key}, vendor), {ticker: key}, quotes, Config(),
                               con, vendor_markets=vendor, desired=out)
            con.close()
            self.assertEqual([(d.side, d.price_cents) for d in out], [("no", 100 - ask)], ask)


class TopOfBook(Base):
    """Our normal price is 40c and we can go up to 44c."""

    def desired(self, n=500, lo=40, hi=44):
        return dataclasses.replace(want(price=lo, n=n), max_price_cents=hi)

    def tick(self, d=None, **no):
        if no:
            self.ex.rivals[T1] = {"no": {int(k[1:]): v for k, v in no.items() if k[0] == "n"},
                                  "yes": {int(k[1:]): v for k, v in no.items() if k[0] == "y"}}
        _, did, places = run_demo.step(self.om, [d or self.desired()], {}, None)
        price = [100 - round(float(o["price"]) * 100) for o in self.ex.live()]
        return (price[0] if len(price) == 1 else price), next(k for k, v in places.items() if v), did

    def test_goes_one_cent_ahead_of_the_best_rival(self):
        self.assertEqual(self.tick(n41=300, n39=50)[:2], (42, "first"))

    def test_normal_price_when_nobody_beats_it(self):
        self.assertEqual(self.tick(n35=300)[:2], (40, "first"))
        self.assertEqual(self.tick()[:2], (40, "first"))

    def test_answers_when_outbid_up_to_the_limit_then_steps_back(self):
        self.assertEqual(self.tick(n40=10)[:2], (41, "first"))
        self.assertEqual(self.tick(n42=10)[:2], (43, "first"))
        self.assertEqual(self.tick(n44=10)[:2], (44, "tied"))
        self.assertEqual(self.tick(n45=10)[:2], (40, "behind"))

    def test_never_outbids_itself(self):
        self.tick(n41=10)
        for _ in range(5):
            price, where, did = self.tick()
            self.assertEqual((price, where, did["kept"]), (42, "first", 1))
        self.assertEqual(len(self.ex.orders), 1)

    def test_sharing_a_price_with_a_rival_is_not_leading(self):
        self.tick(n41=10)                                           # we rest at 42
        self.assertEqual(self.tick(n42=25)[:2], (43, "first"))

    def test_comes_back_down_when_rivals_leave_but_not_for_one_cent(self):
        self.tick(n42=10)                                           # we rest at 43
        self.assertEqual(self.tick(n41=10)[0], 43)
        self.assertEqual(self.tick(n40=10)[0], 41)

    def test_never_reaches_the_ask(self):
        self.assertEqual(self.tick(n41=10, y58=10)[:2], (41, "tied"))   # NO ask is 42
        self.assertEqual(self.tick(n39=10, y60=10)[2]["placed"], 0)     # ask 40: would fill at once
        self.assertEqual(self.ex.live(), [])

    def test_paying_more_never_risks_more(self):
        d = self.desired(n=500)
        self.tick(d, n43=10)
        o = self.ex.live()[0]
        self.assertEqual(o["left"], 454)                            # 500 x 40c = $200 = 454 x 44c
        self.assertLessEqual(o["left"] * .44, d.risk)

    def test_fills_between_pricing_passes_shrink_the_order(self):
        d = self.desired(n=100)
        self.tick(d)
        self.ex.fill("o1", 30)
        self.assertEqual(self.tick(d)[2]["kept"], 1)
        self.tick(d, n40=10)
        self.assertEqual(self.ex.live()[0]["left"], math.floor(40 / .41) - 30)

    def test_max_counts_filled_contracts(self):
        snap = Snapshot(filled={T1: 3, T2: 5})
        orders, _ = top_of_book.target([want(T1, n=500), want(T2, n=500)], {}, snap, {}, 5)
        self.assertEqual([(d.ticker, d.contracts) for d in orders], [(T1, 2)])

    def test_sub_cent_rivals(self):
        self.assertEqual(self.tick(n41=10)[0], 42)
        depth = Depth(no=((41.5, 10.0),), yes=((56.5, 5.0),))       # NO ask 43.5
        self.assertEqual(top_of_book.best_price(self.desired(), depth, {}), (42, "first"))

    def test_rejected_market_is_left_alone_for_a_minute(self):
        self.ex.fail["POST"] = [400] * 5
        for _ in range(4):
            self.tick()
        self.assertEqual(sum(m == "POST" for m, _ in self.ex.log), 1)
        self.assertLessEqual(len(self.lines), 2)
        self.now += 61
        self.tick()
        self.assertEqual(sum(m == "POST" for m, _ in self.ex.log), 2)

    def test_books_are_checked_between_pricing_passes(self):
        plans = []

        def plan(snap):
            plans.append(1)
            return [self.desired()]

        def sleep(s):                                               # a rival shows up mid-wait
            self.ex.rivals[T1] = {"no": {41: 10}}
        run_demo.trade(self.om, plan, 2, 60, sleep=sleep, stop_file="/nonexistent/STOP")
        prices = [100 - round(float(o["price"]) * 100) for o in self.ex.orders.values()]
        self.assertEqual((prices, len(plans)), ([40, 42], 2))
        self.assertGreaterEqual(sum(p == "/markets/orderbooks" for _, p in self.ex.log), 12)
        self.assertEqual(self.ex.live(), [])


class PricingPass(unittest.TestCase):
    """audit.run_audit_pass tells the order manager what to rest."""

    def run_pass(self, **kw):
        key = MarketKey("corners", "26DEC26AVLLEE", "", 10.0, start_ts=time.time() + 3600)
        now = time.time()
        quotes = {"v": {"fanduel": BookQuote("fanduel", 100, -150, ts=now)}}
        out, con = [], open_db(":memory:")
        self.addCleanup(con.close)
        kalshi, vendor = {T2: key}, {"v": key}
        run_audit_pass(match_markets(kalshi, vendor), kalshi, quotes, Config(), con,
                       vendor_markets=vendor, desired=out, **kw)
        return key, out

    def test_order_matches_quote_and_is_pulled_before_kickoff(self):
        key, (d,) = self.run_pass()
        self.assertEqual((d.ticker, d.side), (T2, "no"))
        self.assertEqual(d.pull_ts, key.start_ts - 120)
        self.assertLessEqual(d.risk, 2_000)
        fair_no = 1 - BookQuote("fanduel", 100, -150).fair_yes()
        self.assertGreaterEqual(fair_no - d.loss_at(d.max_price_cents), .02)        # the most we'd pay
        self.assertLess(fair_no - d.loss_at(d.max_price_cents + 1), .02)

    def test_held_contracts_shrink_the_order(self):
        _, (full,) = self.run_pass()
        _, (rest,) = self.run_pass(filled={T2: 100})
        self.assertEqual(full.contracts - rest.contracts, 100)
        self.assertEqual(self.run_pass(filled={T2: full.contracts})[1], [])

    def test_no_room_left_in_the_game(self):
        key, (d,) = self.run_pass()
        self.assertEqual(self.run_pass(risk_used={d.game: 2_000})[1], [])

    def test_ticker_game_matches_the_audit(self):
        self.assertEqual(ticker_game(T1), ticker_game(T2))
        self.assertIsNone(ticker_game("KXOTHER-1-2"))


if __name__ == "__main__":
    unittest.main()
