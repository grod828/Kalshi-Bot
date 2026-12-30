"""Kalshi's published reward formula, and the pretend orders built on it."""
import unittest

import rewards as r


class Formula(unittest.TestCase):
    def test_only_bids_down_to_the_target_count(self):
        book = {.50: 600, .49: 600, .48: 9000}
        ok, share = r.score(book, 1000, .5, .01, (.50, 600))
        self.assertTrue(ok)
        self.assertAlmostEqual(share, .5)              # 1,200 at 50c reach the target alone
        self.assertEqual(r.score(book, 1000, .5, .01, (.48, 1000)), (True, 0.0))

    def test_each_step_below_the_reference_halves_the_score(self):
        ok, share = r.score({.50: 500}, 1000, .5, .01, (.49, 500))
        self.assertTrue(ok)
        self.assertAlmostEqual(share, 250 / 750)

    def test_a_tiny_order_on_top_does_not_set_the_reference(self):
        # 50 at 52c is under a fifth of the target, so 50c is the reference and counts in full
        _, share = r.score({.52: 50}, 1000, .5, .01, (.50, 950))
        self.assertAlmostEqual(share, .95)

    def test_too_few_contracts_pay_nothing(self):
        self.assertEqual(r.score({.50: 999}, 1000, .5, .01), (False, 0.0))

    def test_both_sides_must_reach_the_target(self):
        book = {"yes": {.40: 1000}, "no": {.55: 10}}
        self.assertEqual(r.pays(book, 1000, .5, .01, {"yes": (.40, 1000)}), 0)
        self.assertGreater(r.pays(book, 1000, .5, .01, {"yes": (.40, 1000), "no": (.55, 1000)}), .7)

    def test_one_side_alone_earns_at_most_half(self):
        book = {"yes": {.05: 10}, "no": {.90: 1000}}
        self.assertLessEqual(r.pays(book, 1000, .5, .01, {"yes": (.06, 1000)}), .5)


class Plans(unittest.TestCase):
    def test_no_plan_would_trade_right_away(self):
        book = {"yes": {.40: 2000}, "no": {.59: 2000}}   # 1c apart: no room to step ahead
        for o, _, _ in r.plans(book, 1000, .5, .01):
            self.assertLess(o.get("yes", (.40,))[0] + o.get("no", (.59,))[0], 1)

    def test_picks_respect_cash_and_one_plan_per_market(self):
        offers = [{"ticker": t, "event": e, "cost": 900, "day": d}
                  for t, e, d in (("A", "1", 9), ("A", "1", 8), ("B", "1", 7), ("C", "2", 6), ("D", "3", 1))]
        got = r.pick(offers, 5000)
        self.assertEqual([o["ticker"] for o in got], ["A", "C", "D"])   # B: event 1 is at its limit
        self.assertLessEqual(sum(o["cost"] for o in r.pick(offers, 1000)), 1000)


class Fills(unittest.TestCase):
    def test_only_trades_that_hit_our_side_fill_us(self):
        book = {"yes": {.10: 1000}, "no": {.88: 1000}}
        trades = [("no", .10, 400), ("yes", .12, 999)]
        pnl, n, cash = r.fill_cost(trades, {"yes": (.10, 1000)}, book, .04)
        self.assertEqual(n, 200)                       # half the level is ours
        self.assertAlmostEqual(cash, 20)
        self.assertAlmostEqual(pnl, 200 * (.04 - .10))

    def test_the_no_side_is_priced_from_the_no_side(self):
        pnl, n, cash = r.fill_cost([("yes", .90, 100)], {"no": (.10, 1000)}, {"yes": {}, "no": {}}, .80)
        self.assertEqual(n, 100)
        self.assertAlmostEqual(cash, 10)
        self.assertAlmostEqual(pnl, 100 * (.20 - .10))


if __name__ == "__main__":
    unittest.main()
