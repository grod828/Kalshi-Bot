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
from guard import Guard, cap_account, fill_limit
from kalshi_client import ApiError, DemoClient, depth_from_api, order_body, sign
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
        self.groups = {}             # id -> {"limit", "tripped"}
        self.rivals = {}             # ticker -> {"yes": {cents: size}, "no": {...}}, others' bids

    def fill(self, oid, n):
        o = self.orders[oid]
        o["fill"] += n
        o["left"] -= n
        if o["left"] <= 0:
            o["status"] = "executed"
        g = self.groups.get(o.get("order_group_id"))
        if g:                        # one burst: Kalshi counts a rolling window
            g["count"] = g.get("count", 0) + n
            if g["count"] > g["limit"]:
                g["tripped"] = True
                for other in self.live():
                    if other.get("order_group_id") == o["order_group_id"]:
                        other["status"], other["left"] = "canceled", 0.0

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
        if path.startswith(kalshi_client.GROUPS):
            gid = path.split("/")[3]
            if gid == "create":
                gid = f"g{len(self.groups) + 1}"
                self.groups[gid] = {"limit": body["contracts_limit"], "tripped": False}
                return 201, {"order_group_id": gid, "subaccount": 0}
            if gid not in self.groups:
                return 404, {"error": {"code": "not_found"}}
            if method == "DELETE":
                del self.groups[gid]
            elif path.endswith("/reset"):
                self.groups[gid].update(tripped=False, count=0)
            elif path.endswith("/limit"):
                self.groups[gid]["limit"] = body["contracts_limit"]
            return 200, {"is_auto_cancel_enabled": self.groups.get(gid, {}).get("tripped"), "orders": []}
        if path == f"{kalshi_client.ORDERS}/batched":
            rows = []
            for want_gone in body["orders"]:
                status, d = self("DELETE", f"{kalshi_client.ORDERS}/{want_gone['order_id']}", {}, None)
                rows.append(d if status == 200 else {"order_id": want_gone["order_id"], "reduced_by": "0.00",
                                                     "error": {"code": "not_found"}})
            return 200, {"orders": rows}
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
            if self.groups.get(body.get("order_group_id"), {}).get("tripped"):
                return 400, {"error": {"code": "order_group_triggered"}}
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
    return Desired(ticker, side, price, n, price / 100, GAME, pull, odds_ts=NOW)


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
        writes = [m for m, p in self.ex.log if m in ("POST", "DELETE") and "group" not in p]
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
        self.now += config.ORDER_TTL_S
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


class SettledGames(Base):
    def test_finished_games_stop_counting_towards_the_limits(self):
        self.go(want())
        self.ex.fill("o1", 100)
        held = [{"ticker": T1, "position_fp": "-100", "market_exposure_dollars": "40", "fees_paid_dollars": "0"}]
        self.assertEqual(self.om.sync().risk, {GAME: 40})           # position list may lag: count our own
        self.now += 5 * 3600
        self.ex.positions = held
        self.assertEqual(self.om.sync().risk, {GAME: 40})           # still open hours later
        self.ex.positions = []
        self.assertEqual((self.om.sync().risk, self.om.sync().filled), ({}, {}))


class LostReplies(Base):
    def test_lost_create_that_worked_is_found_not_repeated(self):
        self.ex.lose_reply = True
        self.assertEqual(self.go(want())["placed"], 0)
        self.ex.lose_reply = False
        self.assertEqual(self.go(want())["kept"], 1)
        self.assertEqual(len(self.ex.orders), 1)

    def test_lost_create_that_failed_blocks_then_clears(self):
        self.ex.fail["POST /portfolio/events"] = [504]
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
        self.assertEqual(self.run_loop(lambda s: ([want()], {})), "finished")
        self.assertEqual((len(self.ex.orders), self.ex.live()), (1, []))

    def test_bad_odds_feed_pulls_orders_then_gives_up(self):
        calls = []

        def plan(snap):
            calls.append(len(self.ex.live()))
            if len(calls) > 1:
                raise OSError("odds down")
            return [want()], {}
        self.assertIn("failed passes", self.run_loop(plan, passes=10))
        self.assertEqual(calls, [0, 1, 0, 0])                       # flat after the first failure

    def test_stop_file(self):
        def plan(snap):
            open(self.stop, "w").close()
            return [want()], {}
        self.assertIn("STOP", self.run_loop(plan, passes=10))
        self.assertEqual(self.ex.live(), [])

    def test_ctrl_c(self):
        def plan(snap):
            if self.ex.orders:
                raise KeyboardInterrupt
            return [want()], {}
        self.assertEqual(self.run_loop(plan), "Ctrl-C")
        self.assertEqual(self.ex.live(), [])

    def test_drawdown(self):
        def plan(snap):
            self.ex.cash = 8_400
            return [want()], {}
        self.assertIn("equity fell", self.run_loop(plan))
        self.assertEqual(self.ex.live(), [])

    def test_warns_when_orders_cannot_be_pulled(self):
        self.ex.fail["DELETE"] = [500] * 99
        self.run_loop(lambda s: ([want()], {}), passes=1)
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
        for ask in range(19, 42):         # 3 hours out, so with the +1c before inactives
            market = {"yes_bid_dollars": f"0.{ask - 1:02d}", "yes_ask_dollars": f"0.{ask:02d}"}
            ticker = "KXNFLTD-26DEC24HOUPHI-PHITBIGSBY8-1"
            key = MarketKey("nfl_attd", "26DEC24HOUPHI", "Tank Bigsby", None, start_ts=time.time() + 3 * 3600)

            class Markets:
                books = {ticker: from_market(market)}

                def fetch(self):
                    return {ticker: key}
            vendor, quotes = practice.PracticeOdds(Markets()).fetch()
            out, con = [], open_db(":memory:")
            with mock.patch.object(config, "FD_JUICE", {"nfl_attd": practice.NFL_JUICE}):
                run_audit_pass(match_markets({ticker: key}, vendor), {ticker: key}, quotes, Config(),
                               con, vendor_markets=vendor, desired=out)
            con.close()
            self.assertEqual([(d.side, d.price_cents) for d in out], [("no", 100 - ask)], ask)


class TopOfBook(Base):
    """Our normal price is 40c and we can go up to 44c."""

    def setUp(self):
        super().setUp()
        self.guard = Guard(2_000, lambda: self.now)

    def desired(self, n=500, lo=40, hi=44):
        return dataclasses.replace(want(price=lo, n=n), max_price_cents=hi)

    def tick(self, d=None, **no):
        if no:
            self.ex.rivals[T1] = {"no": {int(k[1:]): v for k, v in no.items() if k[0] == "n"},
                                  "yes": {int(k[1:]): v for k, v in no.items() if k[0] == "y"}}
        _, did, places = run_demo.step(self.om, self.guard, [d or self.desired()], {}, None)
        price = [100 - round(float(o["price"]) * 100) for o in self.ex.live()]
        return (price[0] if len(price) == 1 else price), next(k for k, v in places.items() if v), did

    def test_goes_one_cent_ahead_of_the_best_rival(self):
        self.assertEqual(self.tick(n41=300, n39=50)[:2], (42, "first"))

    def test_normal_price_when_nobody_beats_it(self):
        self.assertEqual(self.tick(n35=300)[:2], (40, "first"))
        self.assertEqual(self.tick()[:2], (40, "first"))

    def test_answers_when_outbid_up_to_the_limit_then_steps_back(self):
        self.assertEqual(self.tick(n40=60)[:2], (41, "first"))
        self.assertEqual(self.tick(n42=60)[:2], (43, "first"))
        self.assertEqual(self.tick(n44=60)[:2], (44, "tied"))
        self.assertEqual(self.tick(n45=60)[:2], ([], "out"))        # never waits behind anyone
        self.assertEqual(self.tick(n40=60)[:2], (41, "first"))

    def test_never_outbids_itself(self):
        self.tick(n41=60)
        for _ in range(5):
            price, where, did = self.tick()
            self.assertEqual((price, where, did["kept"]), (42, "first", 1))
        self.assertEqual(len(self.ex.orders), 1)

    def test_sharing_a_price_with_a_rival_is_not_leading(self):
        self.tick(n41=60)                                           # we rest at 42
        self.assertEqual(self.tick(n42=60)[:2], (43, "first"))

    def test_comes_back_down_when_rivals_leave_but_not_for_one_cent(self):
        self.tick(n42=60)                                           # we rest at 43
        self.assertEqual(self.tick(n41=60)[0], 43)
        self.assertEqual(self.tick(n40=60)[0], 41)

    def test_never_reaches_the_ask(self):
        self.assertEqual(self.tick(n41=60, y58=10)[:2], (41, "tied"))   # NO ask is 42
        self.assertEqual(self.tick(n39=60, y60=10)[1], "out")           # ask 40: would fill at once
        self.assertEqual(self.ex.live(), [])

    def test_paying_more_never_risks_more(self):
        d = self.desired(n=500)
        self.tick(d, n43=60)
        o = self.ex.live()[0]
        self.assertEqual(o["left"], 454)                            # 500 x 40c = $200 = 454 x 44c
        self.assertLessEqual(o["left"] * .44, d.risk)

    def test_fills_between_pricing_passes_shrink_the_order(self):
        d = self.desired(n=100)
        self.tick(d)
        self.ex.fill("o1", 30)
        self.assertEqual(self.tick(d)[2]["kept"], 1)
        self.tick(d, n40=60)
        self.assertEqual(self.ex.live()[0]["left"], math.floor(40 / .41) - 30)

    def test_one_contract_cannot_walk_us_up(self):
        for rival in range(39, 45):
            self.assertEqual(self.tick(**{f"n{rival}": 1})[:2], (40, "first"))
        self.assertEqual(self.tick(n41=49, n43=1)[0], 42)           # together they add up to 50
        self.assertEqual(self.tick(self.desired(n=100), n41=24)[0], 40)
        self.assertEqual(self.tick(self.desired(n=100), n41=25)[0], 42)

    def test_stake_follows_the_edge_at_the_price_we_bid(self):
        d = dataclasses.replace(self.desired(n=1000), fair=.45)     # 5c of edge at 40c
        size = lambda rival: self.tick(d, **{f"n{rival}": 500}) and self.ex.live()[0]["left"]
        self.assertEqual(size(39), 1000)
        self.assertEqual(size(42), math.floor(400 * 2 / 3 / .43 + 1e-9))   # 2c left: two thirds
        self.assertEqual(size(43), math.floor(400 / 3 / .44 + 1e-9))       # 1c left: a third

    def test_what_we_hold_counts_toward_the_stake(self):
        d = dataclasses.replace(self.desired(n=700), fair=.42, max_price_cents=41)   # after 300 filled
        snap = Snapshot(filled={T1: 300})
        go = lambda cents: [o.contracts for o in top_of_book.target(
            [d], {T1: 300}, snap, {T1: Depth(no=((cents - 1, 500.0),))}, None)[0]]
        self.assertEqual(go(41), [math.floor(1000 * .4 / 3 / .41) - 300] if 1000 * .4 / 3 / .41 > 301 else [])
        self.assertEqual(go(40), [366])                             # 2c: 666 in all

    def test_max_counts_filled_contracts(self):
        snap = Snapshot(filled={T1: 3, T2: 5})
        orders, _ = top_of_book.target([want(T1, n=500), want(T2, n=500)], {}, snap, {}, 5)
        self.assertEqual([(d.ticker, d.contracts) for d in orders], [(T1, 2)])

    def test_sub_cent_rivals(self):
        self.assertEqual(self.tick(n41=60)[0], 42)
        depth = Depth(no=((41.5, 60.0),), yes=((56.5, 5.0),))       # NO ask 43.5
        self.assertEqual(top_of_book.best_price(self.desired(), depth, {}), (42, "first"))

    def test_rejected_market_is_left_alone_for_a_minute(self):
        self.ex.fail["POST /portfolio/events"] = [400] * 5
        for _ in range(4):
            self.tick()
        posts = lambda: sum(r == ("POST", kalshi_client.ORDERS) for r in self.ex.log)
        self.assertEqual(posts(), 1)
        self.assertLessEqual(len(self.lines), 2)
        self.now += 61
        self.tick()
        self.assertEqual(posts(), 2)

    def test_books_are_checked_between_pricing_passes(self):
        plans = []

        def plan(snap):
            plans.append(1)
            return [self.desired()], {}

        def sleep(s):                                               # a rival shows up mid-wait
            self.ex.rivals[T1] = {"no": {41: 60}}
        run_demo.trade(self.om, plan, 2, 60, sleep=sleep, stop_file="/nonexistent/STOP")
        prices = [100 - round(float(o["price"]) * 100) for o in self.ex.orders.values()]
        self.assertEqual((prices, len(plans)), ([40, 42], 2))
        self.assertGreaterEqual(sum(p == "/markets/orderbooks" for _, p in self.ex.log), 12)
        self.assertEqual(self.ex.live(), [])


class Blend(Base):
    """Fair value: half Kalshi's middle, half FanDuel's 56c. We need 0.25c of edge."""

    def setUp(self):
        super().setUp()
        self.guard = Guard(2_000, lambda: self.now)

    def d(self, fair=.56, lo=50, **kw):
        return dataclasses.replace(want(price=lo, n=100), fair=fair, weight=.5, min_edge=.0025, size=800, **kw)

    def at(self, bid, ask, mine=None, d=None, size=500.0):
        """NO bid and ask in cents -> (price or None, place)."""
        no = {bid: size}
        for c, n in (mine or {}).items():
            no[c] = no.get(c, 0) + n
        depth = Depth(no=tuple(sorted(no.items())), yes=((100 - ask, 500.0),))
        snap = Snapshot(resting={T1: [{"ticker": T1, "side": "no", "price": c, "remaining": n, "status": "resting"} for c, n in (mine or {}).items()]})
        out, places = top_of_book.target([d or self.d()], {}, snap, {T1: depth})
        return (out[0].price_cents if out else None), next(k for k, v in places.items() if v)

    def test_joins_the_best_price_when_the_gap_is_one_or_two_cents(self):
        self.assertEqual(self.at(55, 56), (55, "tied"))             # fair 55.75
        self.assertEqual(self.at(55, 57), (55, "tied"))             # 56 would be worth nothing
        self.assertEqual(self.at(54, 58), (55, "first"))            # room to go ahead

    def test_out_when_the_price_is_past_fair_or_the_two_disagree(self):
        self.assertEqual(self.at(57, 58), (None, "out"))            # fair 56.75
        self.assertEqual(self.at(59, 60), (None, "out"))            # 3.5c from FanDuel
        self.assertEqual(self.at(52, 53), (None, "out"))            # and the other way: news?

    def test_without_a_clear_middle_fanduel_alone_with_the_usual_edge(self):
        self.assertEqual(self.at(54, 70), (55, "first"))            # exactly 1c of edge
        self.assertEqual(self.at(55, 70), (55, "tied"))
        self.assertEqual(self.at(56, 70), (None, "out"))

    def test_keeps_its_place_through_small_moves(self):
        self.assertEqual(self.at(55, 56, d=self.d(fair=.5475)), (None, "out"))              # 0.12c of edge
        self.assertEqual(self.at(55, 56, mine={55: 100}, d=self.d(fair=.5475)), (55, "tied"))
        self.assertEqual(self.at(55, 56, mine={55: 100}, d=self.d(fair=.5440)), (None, "out"))
        self.assertEqual(self.at(54, 58, mine={56: 100})[0], 56)    # 1c too far ahead isn't worth a new place
        self.assertEqual(self.at(56, 57, mine={55: 100}), (56, "tied"))                     # behind: move up

    def test_our_own_order_does_not_move_our_idea_of_fair(self):
        self.assertEqual(self.at(54, 58), (55, "first"))
        for _ in range(3):
            self.assertEqual(self.at(54, 58, mine={55: 5000}), (55, "first"))

    def test_big_rival_cannot_drag_us_past_fanduel(self):
        prices = [self.at(b, b + 1)[0] for b in range(53, 64)]
        self.assertEqual([p for p in prices if p and p > 56], [])
        self.assertEqual(prices[-4:], [None] * 4)

    def test_budget_goes_only_to_lines_we_post(self):
        near, far = self.d(), dataclasses.replace(self.d(fair=.80), ticker=T2)
        depth = Depth(no=((55, 500.0),), yes=((44, 500.0),))
        go = lambda *ds, held=0: top_of_book.target(list(ds), {}, Snapshot(risk={near.game: held}),
                                                    {T1: depth, T2: depth}, None, 200)[0]
        (a,) = go(near, far)
        self.assertAlmostEqual(a.risk, 200, delta=1)                # T2 is out: T1 gets it all
        both = go(near, dataclasses.replace(near, ticker=T2))
        self.assertEqual([round(d.risk, -1) for d in both], [100, 100])
        self.assertLessEqual(sum(d.risk for d in go(near, held=150)), 50)
        self.assertEqual(go(near, held=200), [])

    def test_stake_is_half_to_full(self):
        d = self.d()
        self.assertEqual([round(top_of_book.stake(d, .56 - e), 6) for e in (.001, .005, .02)], [.5, .5, 1.0])
        self.assertAlmostEqual(top_of_book.stake(d, .552), .8)


class PlayerMarkets(unittest.TestCase):
    """Catches, yards and 2+ touchdowns: many lines per game, several per player."""
    G = "nfl|26DEC31BALCIN"

    def line(self, player="CINCHASE1", n=1000, fair=.60, loss=.59, volume=0, series="KXNFLREC", num=4, **kw):
        return Desired(f"{series}-26DEC31BALCIN-{player}-{num}", "no", 59, n, loss, self.G, NOW + 9000,
                       fair=fair, volume=volume, odds_ts=NOW, **kw)

    def test_money_goes_where_fills_are_likely(self):
        busy, quiet = self.line(volume=100_000), self.line("CINBROWN30", volume=100, fair=.62)
        got = dict(top_of_book.share_out([quiet, busy], 400, 2_000, Snapshot()))
        self.assertEqual(got[0], 0)                              # more edge, but nobody trades it
        self.assertGreater(got[1] * .59, 399)
        got = dict(top_of_book.share_out([quiet, busy], 600, 2_000, Snapshot()))
        self.assertLessEqual(got[1] * .59, 500)                  # one player's limit...
        self.assertGreaterEqual(got[0] * .59, 39)                # ...leaves money for the quiet one

    def test_bet_types_that_really_paid_get_the_money_first(self):
        catches = self.line(volume=100_000)
        scores = self.line("CINBROWN30", volume=100_000, fair=.601, series="KXNFLTD", num=1)
        got = dict(top_of_book.share_out([scores, catches], 400, 2_000, Snapshot()))
        self.assertEqual(got[0], 0)                              # a bit more edge on paper, none in practice

    def test_one_player_cannot_take_the_whole_game(self):
        lines = [self.line(num=k, volume=1e6) for k in (4, 5, 6)]
        got = dict(top_of_book.share_out(lines, 2_000, 2_000, Snapshot()))
        self.assertLessEqual(sum(got.values()) * .59, 500)
        held = Snapshot(cost={"KXNFLTD-26DEC31BALCIN-CINCHASE1-1": 450.0})      # his touchdowns count
        got = dict(top_of_book.share_out(lines, 2_000, 2_000, held))
        self.assertLessEqual(sum(got.values()) * .59, 50)

    def test_lines_already_resting_keep_their_money(self):
        a, b = self.line(volume=1000), self.line("CINBROWN30", volume=1e6)
        snap = Snapshot(resting={a.ticker: [{"ticker": a.ticker, "side": "no", "price": 59, "remaining": 60}]})
        self.assertEqual(top_of_book.share_out([a, b], 45, 2_000, snap)[0][0], 0)

    def guard(self):
        self.now, self.said = NOW, []
        return Guard(2_000, lambda: self.now, lambda *a: self.said.append(a))

    @staticmethod
    def at(no_cents):
        return depth_from_api({"yes_dollars": [[f"{(99 - no_cents) / 100:.4f}", "500"]],
                               "no_dollars": [[f"{(no_cents - 1) / 100:.4f}", "500"]]})

    def test_a_small_jump_stops_one_player_and_a_big_one_the_game(self):
        a, b = self.line(), self.line("CINBROWN30")
        for by, left in ((3, [b]), (6, [])):
            g = self.guard()
            g.watch_books([a, b], {a.ticker: self.at(60), b.ticker: self.at(60)}, Snapshot())
            self.now += 10
            g.watch_books([a, b], {a.ticker: self.at(60 + by), b.ticker: self.at(60)}, Snapshot())
            self.now += 1
            fresh = [dataclasses.replace(d, odds_ts=NOW) for d in (a, b)]
            self.assertEqual([d.ticker for d in g.allowed(fresh)[0]], [d.ticker for d in left])

    def test_jumps_on_three_players_stop_the_game(self):
        g = self.guard()
        for who in ("CINCHASE1", "CINBROWN30", "BALHENRY22"):
            self.assertEqual(g.games(), set())
            g.jump(self.G, f"KXNFLREC-26DEC31BALCIN-{who}-4", 3, "moved")
        self.assertEqual(g.games(), {self.G})

    def test_after_a_pause_lines_come_back_one_by_one_and_stay(self):
        a = self.line()
        b = dataclasses.replace(a, ticker="KXNFLREC-26DEC31BALCIN-CINBROWN30-4")
        g = self.guard()
        g.pause(self.G, "news")
        self.assertEqual(g.alarms(), {self.G})                   # clear the game now
        self.now += config.NEWS_PAUSE_S + 1
        fresh = dataclasses.replace(a, odds_ts=self.now)
        self.assertEqual([d.ticker for d in g.allowed([fresh, b])[0]], [a.ticker])
        self.assertEqual((g.games(), g.alarms()), ({self.G}, set()))     # b still waits; a isn't pulled again

    def test_a_paused_player_comes_back_on_fresh_odds(self):
        g, a = self.guard(), self.line()
        g.jump(self.G, a.ticker, 3, "moved")
        self.now += config.NEWS_PAUSE_S + 1
        self.assertEqual(g.allowed([a])[0], [])                  # odds are from before the jump
        ok, back = g.allowed([dataclasses.replace(a, odds_ts=self.now)])
        self.assertEqual((len(ok), back), (1, []))               # no game-wide reset needed

    def test_the_more_we_hold_on_a_player_the_more_edge_we_want(self):
        d = self.line(fair=.60, loss=.59, weight=.5, min_edge=.0025)
        book = self.at(60)                                       # middle 60c, so fair stays 60c
        top = lambda held: top_of_book.reprice(d, book, {}, held).max_price_cents
        self.assertEqual((top(0), top(5_000), top(20_000)), (59, 59, 57))
        self.assertAlmostEqual(top_of_book.inventory_edge(d, 5_000), .006)
        with mock.patch.object(config, "INVENTORY_AVERSION", 0):
            self.assertEqual(top(20_000), 59)

    def test_only_the_same_player_counts_as_inventory(self):
        same = top_of_book.same_outcome
        self.assertEqual(same("KXNFLREC-26DEC31BALCIN-CINCHASE1-4"), same("KXNFLTD-26DEC31BALCIN-CINCHASE1-1"))
        self.assertNotEqual(same("KXNFLREC-26DEC31BALCIN-CINCHASE1-4"), same("KXNFLREC-26DEC31BALCIN-CINBROWN30-4"))
        self.assertEqual(same("KXEPLCORNERS-26DEC26AVLLEE-8"), same("KXEPLCORNERS-26DEC26AVLLEE-9"))

    def test_live_books_make_the_loop_check_at_once(self):
        class Live:
            waits = 0

            def wait(me, seconds):
                me.waits += 1
                self.now += .1
                return me.waits % 2 == 1
        self.now, steps, live = NOW, [], Live()
        om = mock.Mock(clock=lambda: self.now, budget=2_000, max_deployed=1e9)
        om.client.equity.return_value = om.day_start.return_value = 200_000
        om.sync.return_value = Snapshot()
        nap = lambda s: setattr(self, "now", self.now + s)
        with mock.patch.object(run_demo, "step", lambda *a: steps.append(self.now) or (Snapshot(), {}, {
                "first": 1, "tied": 0, "out": 0})):
            run_demo.trade(om, lambda snap: ([self.line()], {}), 2, 5, sleep=nap, stop_file="/nope", live=live)
        gaps = [b - a for a, b in zip(steps, steps[1:])]
        self.assertGreater(len(steps), 6)                        # polling would manage 2 or 3
        fast = [g for g in gaps if g < config.STREAM_GAP_S - 1e-6]
        self.assertLessEqual(len(fast), 1)                       # only where the next pass begins

    def test_the_fill_alarm_grows_with_the_lines_we_have_up(self):
        g = self.guard()
        g.posted[self.G] = 50
        g.held = {}
        fills = lambda n: Snapshot(filled={f"KXNFLREC-26DEC31BALCIN-P{i}-4": 1 for i in range(n)},
                                   cost={f"KXNFLREC-26DEC31BALCIN-P{i}-4": .5 for i in range(n)})
        g.watch_fills(fills(19), lambda t: self.G)
        self.assertFalse(g.paused)
        g.watch_fills(fills(20), lambda t: self.G)
        self.assertTrue(g.paused)


class News(Base):
    """What pauses a game, and what brings it back. Resting: 40c x100 on two lines."""

    def setUp(self):
        super().setUp()
        self.guard = Guard(2_000, lambda: self.now, self.om._event)
        self.base = [want(T1), want(T2)]
        self.quiet()

    def quiet(self, no=39, yes=59, size=500):
        for t in (T1, T2):
            self.ex.rivals[t] = {"no": {no: size}, "yes": {yes: size}}

    def tick(self, dt=2):
        self.now += dt
        run_demo.step(self.om, self.guard, self.base, {}, None)
        return len(self.ex.live())

    def fresh(self, *tickers):
        self.base = [dataclasses.replace(d, odds_ts=self.now) if not tickers or d.ticker in tickers else d
                     for d in self.base]

    def test_quiet_market_stays_quoted(self):
        for _ in range(20):
            self.assertEqual(self.tick(), 2)
        self.assertEqual(len(self.ex.orders), 2)

    def test_price_jump_pulls_the_whole_game_at_once(self):
        self.tick()
        self.ex.rivals[T1] = {"no": {33: 500}, "yes": {65: 500}}
        self.assertEqual(self.tick(), 0)
        self.assertEqual(sum(p.endswith("/batched") for _, p in self.ex.log), 1)
        self.assertTrue(any("PAUSED" in s and "Kalshi moved" in s for s in self.lines))

    def test_comes_back_only_on_odds_confirmed_after_the_alarm(self):
        self.tick()
        self.ex.rivals[T1] = {"no": {33: 500}, "yes": {65: 500}}
        self.tick()
        self.quiet()
        self.now += 5
        self.fresh()
        self.assertEqual(self.tick(), 0)                            # fresh odds, but too soon
        self.base = [dataclasses.replace(d, odds_ts=self.now - 7) for d in self.base]
        self.assertEqual(self.tick(70), 0)                          # waited, but odds predate it
        self.fresh()
        self.assertEqual(self.tick(), 2)

    def test_slow_drift_is_not_news(self):
        for i in range(6):
            self.quiet(no=39 + i, yes=59 - i)                       # 1c every ~3 minutes
            self.base = [dataclasses.replace(d, odds_ts=self.now + 170, max_price_cents=50) for d in self.base]
            self.assertEqual(self.tick(170), 2)

    def test_bids_disappearing_is_news(self):
        self.tick()
        self.ex.rivals[T2] = {"no": {39: 500}, "yes": {}}
        self.assertEqual(self.tick(), 0)

    def test_tiny_orders_cannot_scare_us_off(self):
        self.tick()
        self.ex.rivals[T1]["yes"][59 - 0] = 500
        self.ex.rivals[T1]["no"][25] = 3
        self.ex.rivals[T1]["yes"][50] = 3
        self.assertEqual(self.tick(), 2)

    def test_empty_books_are_quoted_without_alarms(self):
        self.ex.rivals = {}
        for _ in range(5):
            self.assertEqual(self.tick(), 2)

    def test_our_own_orders_never_set_it_off(self):
        self.base = [want(T1, n=600), want(T2)]
        self.ex.rivals[T1] = {"no": {36: 500}, "yes": {58: 500}}
        self.assertEqual(self.tick(), 2)
        self.base = [want(T2)]                                      # ours leaves; the book may lag
        self.assertEqual(self.tick(), 1)
        self.assertFalse(self.guard.paused)

    def test_old_odds_are_pulled_between_passes(self):
        self.tick()
        self.assertEqual(self.tick(80), 2)
        self.assertEqual(self.tick(10), 0)
        self.assertFalse(self.guard.paused)

    def test_other_games_keep_trading(self):
        other = "KXEPLCORNERS-26DEC26MCICHE-9"
        self.base.append(dataclasses.replace(want(other), game=ticker_game(other)))
        self.tick()
        self.ex.rivals[T1] = {"no": {33: 500}, "yes": {65: 500}}
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.ex.live()[0]["ticker"], other)

    def test_fanduel_moves_and_takedowns(self):
        lines = {f"T{i}": (GAME, .5, NOW) for i in range(4)}
        for new, hit in (({**lines, "T1": (GAME, .52, NOW)}, False), ({**lines, "T1": (GAME, .53, NOW)}, True),
                         ({"T0": lines["T0"], "T1": lines["T1"]}, True), ({}, True), (dict(lines), False)):
            g = Guard(2_000, lambda: NOW)
            g.watch_odds(lines, [])
            g.watch_odds(new, self.base)
            self.assertEqual(bool(g.paused), hit, new)
        g.watch_odds({}, [])                                        # not quoting it: no alarm
        self.assertFalse(g.paused)

    @mock.patch.object(config, "FILL_LINES", 3)
    def test_fills_on_enough_lines_pause_the_game(self):
        t3 = T1[:-1] + "11"
        self.base = [want(t, n=100) for t in (T1, T2, t3)]
        self.tick()
        self.ex.fill("o1", 10)
        self.ex.fill("o2", 10)
        self.assertEqual(self.tick(), 3)
        self.ex.fill("o3", 10)
        self.assertEqual(self.tick(), 0)

    def test_positions_from_an_earlier_run_are_not_a_burst(self):
        self.ex.positions = [{"ticker": T1, "position_fp": "-4000", "market_exposure_dollars": "1600",
                              "fees_paid_dollars": "0"}]
        self.assertEqual(self.tick(), 1)                            # $400 of room left: one line... and
        self.assertFalse(self.guard.paused)

    def test_kalshis_own_fill_limit(self):
        self.base = [want(T1, n=100), want(T2, n=100)]
        self.tick()
        self.assertEqual(self.ex.groups["g1"]["limit"], 100)
        self.ex.fill("o1", 60)
        self.ex.fill("o2", 50)                                      # 110 in a burst: Kalshi pulls the rest
        self.assertEqual(self.ex.live(), [])
        self.assertEqual(self.tick(), 0)
        self.assertTrue(any("PAUSED" in s and "Kalshi pulled" in s for s in self.lines))
        self.now += 70
        self.fresh()
        self.assertEqual(self.tick(), 2)                            # group reset, quoting again
        self.assertFalse(self.ex.groups["g1"]["tripped"])

    def test_fill_limit_missing_means_no_order(self):
        self.ex.fail["POST /portfolio/order_groups"] = [400] * 9
        for _ in range(5):
            self.assertEqual(self.tick(), 0)
        self.assertEqual(sum("order_groups" in p for _, p in self.ex.log), 1)     # not every 2 seconds
        self.assertEqual(self.tick(60), 0)

    def test_group_lost_on_the_exchange_is_replaced(self):
        self.tick()
        self.ex.groups.clear()
        self.ex.fail["POST /portfolio/events"] = [400]
        self.quiet(no=37)
        self.base = [want(T1, price=38), want(T2)]
        self.tick()
        self.assertEqual(self.tick(61), 2)

    def test_batch_cancel_failure_falls_back_to_one_by_one(self):
        self.tick()
        self.ex.fail[f"DELETE {kalshi_client.ORDERS}/batched"] = [500] * 9
        self.ex.rivals[T1] = {"no": {33: 500}, "yes": {65: 500}}
        self.assertEqual(self.tick(), 0)

    def test_fill_during_the_pull_is_counted(self):
        self.tick()
        self.ex.on_cancel = lambda oid: oid == "o1" and self.ex.fill("o1", 30)
        self.ex.rivals[T1] = {"no": {33: 500}, "yes": {65: 500}}
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.om.sync().filled, {self.ex.orders["o1"]["ticker"]: 30})


class AccountLimits(Base):
    def test_total_across_games_is_capped(self):
        orders = [dataclasses.replace(want(f"{T1[:-1]}{i}", n=1000), game=f"g{i}") for i in range(5)]
        out = cap_account(orders, held=100, cap=1_000)
        self.assertEqual([d.contracts for d in out], [1000, 1000, 250])
        self.assertLessEqual(sum(d.risk for d in out), 900)
        self.assertEqual(cap_account(orders, 1_000, 1_000), [])

    def test_order_manager_checks_it_again(self):
        self.om.account_cap = 50
        self.assertEqual(self.go(want(T1), want(T2))["placed"], 1)

    def test_loop_keeps_the_reserve_back_and_does_not_churn(self):
        self.ex.cash = 100
        made = [dataclasses.replace(want(t, n=150), odds_ts=NOW) for t in (T1, T2)]
        run_demo.trade(self.om, lambda s: (made, {}), 3, 10, sleep=lambda s: None, stop_file="/nonexistent/STOP")
        sent = [float(o["count"]) for o in self.ex.orders.values()]
        self.assertEqual(sent, [150, 50])                           # $60 + $20 = 80% of $100

    def test_daily_loss_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "x.sqlite")
            a = self.manager(db)
            self.assertEqual(a.day_start(1_000), 1_000)
            self.ex.cash = 965
            b = self.manager(db)
            why = run_demo.trade(b, lambda s: ([want()], {}), 1, 1, sleep=lambda s: None,
                                 stop_file="/nonexistent/STOP")
            self.assertIn("daily limit", why)
            self.assertEqual(self.ex.orders, {})
            self.now += 86_400
            self.assertEqual(b.day_start(965), 965)

    def test_fill_limit_never_below_one_order(self):
        self.assertEqual(fill_limit([want(n=100)], 2_000), 100)
        self.assertEqual(fill_limit([want(n=400)] * 4, 2_000), 800)
        self.assertEqual(fill_limit([want(n=1000)] * 4, 2_000), 2000)     # $800 at 40c

    def test_groups_are_removed_at_the_end(self):
        run_demo.trade(self.om, lambda s: ([want()], {}), 1, 1, sleep=lambda s: None, stop_file="/nonexistent/STOP")
        self.assertEqual(self.ex.groups, {})


class OneCopy(unittest.TestCase):
    def test_second_copy_is_refused_until_the_first_is_gone(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(tempfile, "gettempdir", lambda: d):
            first = run_demo.only_copy("demo A")
            with self.assertRaises(SystemExit):
                run_demo.only_copy("demo A")
            run_demo.only_copy("demo B").close()
            first.close()
            run_demo.only_copy("demo A").close()

    def test_says_why_nothing_was_posted(self):
        self.assertEqual(run_demo.why_nothing({"a": {"skipped": {"x": 2, "y": 5}}, "b": {"skipped": {"x": 4}}}),
                         "x (6 lines)")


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

    def test_demo_and_paper_keep_one_cent(self):
        out, con = [], open_db(":memory:")
        self.addCleanup(con.close)
        key = MarketKey("corners", "26DEC26AVLLEE", "", 10.0, start_ts=time.time() + 3600)
        quotes = {"v": {"fanduel": BookQuote("fanduel", 100, -150, ts=time.time())}}
        run_audit_pass(match_markets({T2: key}, {"v": key}), {T2: key}, quotes, run_demo.strategy(), con,
                       vendor_markets={"v": key}, desired=out)
        fair_no = 1 - BookQuote("fanduel", 100, -150).fair_yes()
        self.assertGreaterEqual(fair_no - out[0].loss_at(out[0].max_price_cents), .01)
        self.assertLess(fair_no - out[0].loss_at(out[0].max_price_cents + 1), .01)
        self.assertAlmostEqual(out[0].fair, fair_no)

    def test_anytime_touchdowns_are_handed_over_for_the_blend(self):
        t, out = "KXNFLTD-26DEC31BALCIN-CINJCHASE1-1", []
        con = open_db(":memory:")
        self.addCleanup(con.close)
        key = MarketKey("nfl_attd", "26DEC31BALCIN", "Ja'Marr Chase", None, start_ts=time.time() + 1800)
        quotes = {"v": {"fanduel": BookQuote("fanduel", -120, None, ts=time.time())}}
        run_audit_pass(match_markets({t: key}, {"v": key}), {t: key}, quotes, run_demo.strategy(), con,
                       vendor_markets={"v": key}, desired=out)
        (d,) = out
        fair_no = 1 - (120 / 220) / 1.08
        self.assertAlmostEqual(d.fair, fair_no)
        self.assertEqual((d.weight, d.min_edge), (.5, .0025))
        self.assertLessEqual(d.price_cents, d.max_price_cents)
        self.assertGreater(d.size, 0)
        out.clear()                                                 # before the inactives list: 1c more
        early = dataclasses.replace(key, start_ts=time.time() + 5 * 3600)
        run_audit_pass(match_markets({t: early}, {"v": early}), {t: early}, quotes, run_demo.strategy(), con,
                       vendor_markets={"v": early}, desired=out)
        self.assertAlmostEqual(out[0].min_edge, .0125)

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
