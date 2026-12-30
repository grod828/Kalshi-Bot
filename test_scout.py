"""What scout.py concludes from finished games."""
import unittest
from unittest import mock

import scout

START = 1_800_000_000


def candle(t, bid, ask, volume=10):
    return {"end_period_ts": t, "volume_fp": str(volume),
            "yes_bid": {"close_dollars": f"{bid:.4f}"}, "yes_ask": {"close_dollars": f"{ask:.4f}"}}


class Maths(unittest.TestCase):
    def test_the_resting_seller_earns_what_the_buyer_overpays(self):
        r = scout.maker_result([("yes", .42, 100), ("no", .39, 50)], .40, "no", 0)
        self.assertAlmostEqual(r["over"][1], 2.0)            # sold the over 2c above the close
        self.assertAlmostEqual(r["over"][2], 42.0)           # and it lost
        self.assertAlmostEqual(r["under"][1], .5)            # bought it 1c below the close
        self.assertAlmostEqual(r["under"][2], -19.5)

    def test_fees_come_off(self):
        r = scout.maker_result([("yes", .5, 100)], .5, "no", .0175)
        self.assertAlmostEqual(r["over"][1], -.4375)

    def test_the_close_is_the_last_clear_price_before_we_pull_out(self):
        m = scout.mids([candle(START - 600, .40, .42), candle(START - 180, .43, .45),
                        candle(START - 120, .30, .60), candle(START + 60, .80, .82)])
        self.assertAlmostEqual(scout.closing(m, START), .44)
        self.assertIsNone(scout.closing(scout.mids([candle(START + 60, .8, .82)]), START))

    def test_verdict(self):
        good = [(100, .5 + i % 3 / 10) for i in range(30)]
        self.assertEqual(scout.verdict(good)[3], "pays")
        self.assertEqual(scout.verdict([(n, -e) for n, e in good])[3], "loses")
        self.assertEqual(scout.verdict([(100, (-1) ** i) for i in range(30)])[3], "unproven")
        self.assertEqual(scout.verdict(good[:5])[3], "not enough games")

    def test_trying_more_series_widens_the_range(self):
        g = [(100, (i % 7) - 2.5) for i in range(30)]
        self.assertLess(scout.verdict(g, tried=20)[1], scout.verdict(g, tried=1)[1])


class Learning(unittest.TestCase):
    def kalshi(self, url):
        self.asked.append(url)
        if "/series/" in url:
            return {"series": {"title": "Catches", "fee_type": "quadratic"}}
        if "/events?" in url:
            return {"events": [{"event_ticker": "S-1", "markets": [
                {"ticker": "S-1-A-4", "floor_strike": 3.5, "volume_fp": "100", "result": "no"}]}]}
        if "/candlesticks" in url:
            c = [candle(START - 600, .40, .42), candle(START - 180, .40, .42)]
            c += [candle(START + 300 + 60 * i, .40 + .1 * (i % 2), .42 + .1 * (i % 2)) for i in range(1, 9)]
            return {"markets": [{"market_ticker": "S-1-A-4", "candlesticks": c}]}
        return {"trades": [{"taker_outcome_side": "yes", "yes_price_dollars": ".42", "count_fp": "10"},
                           {"taker_outcome_side": "yes", "yes_price_dollars": ".90", "count_fp": "10",
                            "is_block_trade": True}]}

    def test_studies_a_game_once_and_reports_it(self):
        self.asked, db = [], scout.open_db(":memory:")
        self.addCleanup(db.close)
        with mock.patch.object(scout, "patient", self.kalshi), \
                mock.patch.object(scout, "kickoff_ts", lambda m: START):
            scout.learn(db, "S", 5)
            seen = len(self.asked)
            scout.learn(db, "S", 5)
        self.assertEqual(len(self.asked) - seen, 2)          # nothing read about the game again
        k = scout.known(db)["S"]
        self.assertEqual((k["games"], k["bad_start"], k["over_n"]), (1, 0, 10))
        lines = []
        scout.report(db, lines.append)
        self.assertIn("not enough games", lines[-1])

    def test_a_wrong_start_time_throws_the_game_out(self):
        calm = lambda url: ({"markets": [{"market_ticker": "S-1-A-4", "candlesticks":
                             [candle(START - 600 + 60 * i, .40 + .1 * (i % 2), .42 + .1 * (i % 2)) for i in range(8)]}]}
                            if "/candlesticks" in url else self.kalshi(url))
        self.asked, db = [], scout.open_db(":memory:")
        self.addCleanup(db.close)
        with mock.patch.object(scout, "patient", calm), mock.patch.object(scout, "kickoff_ts", lambda m: START):
            scout.learn(db, "S", 5)
        self.assertEqual((scout.known(db)["S"]["games"], scout.known(db)["S"]["bad_start"]), (0, 1))


if __name__ == "__main__":
    unittest.main()
