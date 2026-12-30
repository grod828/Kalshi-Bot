"""Replaying a recorded session: same bot, same answer, nothing seen before its time."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

try:
    import yaml  # noqa: F401
except ImportError:
    raise unittest.SkipTest("the any-sport engine needs pyyaml") from None

import config
import kalshi_markets
import replay
import sgo_adapter
import tape
import test_universal as tu

START, LINE = tu.NOW, f"KXNBATOTAL-{tu.CODE}-210"
KALSHI = "https://k/trade-api/v2"
ARGS = {"universal": True, "leagues": ["NBA"], "interval": 60.0, "nfl": False, "soccer": False, "kalshi_only": False}


class Session(unittest.TestCase):
    """Five minutes of one NBA game, written the way a live run writes it."""

    def setUp(self):
        was = {k: copy.deepcopy(v) for k, v in vars(config).items() if k.isupper()}
        self.addCleanup(lambda: [setattr(config, k, v) for k, v in was.items()])
        self.addCleanup(sgo_adapter._PLAN.update, copy.deepcopy(sgo_adapter._PLAN))
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.now = START
        self.path = os.path.join(self.dir.name, "s.jsonl.gz")

    def record(self, trades=(), odds_fail_at=None, results=(), price=lambda minute: .5):
        t = tape.Tape(self.path, {"args": ARGS, "config": tu.CFG, "vendor": "mock", "settings": "x"}, clock=lambda: self.now)
        lines = [m["ticker"] for ev in tu.LISTINGS.values() for m in ev["markets"]]
        for minute in range(5):
            self.now = START + minute * 60
            for s in tu.CFG["leagues"]["NBA"]["series"]:
                self.now += .3
                t.heard(f"{KALSHI}/events?series_ticker={s}", {"events": [tu.LISTINGS[s]] if s in tu.LISTINGS else []}, .2)
                if s in tu.LISTINGS:
                    t.heard(f"{KALSHI}/series/{s}", {"series": {"fee_type": "quadratic", "fee_multiplier": 1}})
            self.now += .5
            url = "https://sgo/v2/events?leagueID=NBA"
            if minute == odds_fail_at:
                t.failed(url, urllib.error.HTTPError("", 429, "Too Many Requests", {}, None))
            else:
                with mock.patch.object(tu, "NOW", self.now):
                    t.heard(url, {"data": [tu.event(tu.prices(price(minute)))]}, .4)
            for _ in range(16):
                self.now += 3
                t.books({x: {"yes_dollars": [["0.4800", "300"]], "no_dollars": [["0.4400", "300"]]} for x in lines})
        t.close()
        self.end = self.now
        tape.add(self.path, [{"t": self.end, "k": "trades", "id": LINE, "v": [
            {"trade_id": str(i), "created_time": tu.iso(START + at), "yes_price_dollars": f"{1 - no:.4f}",
             "no_price_dollars": f"{no:.4f}", "count_fp": str(n), "taker_outcome_side": "yes"}
            for i, (at, no, n) in enumerate(trades)]}]
            + [{"t": self.end, "k": "result", "id": x, "v": v} for x, v in results])

    def test_fills_settles_and_repeats_exactly(self):
        self.record(trades=[(100, .40, 40), (200, .30, 25)], results=[(LINE, 0.0)])
        one = replay.run(self.path)
        self.assertGreater(one["orders"], 5)
        fills = one["fills"]
        self.assertEqual([(f["ticker"], f["n"], f["sport"], f["kind"], f["sharps"]) for f in fills],
                         [(LINE, 40, "nba", "total", 1), (LINE, 25, "nba", "total", 1)])
        self.assertEqual({f["payout"] for f in fills}, {1.0})
        self.assertAlmostEqual(fills[0]["marks"]["1"][1], .5, places=2)
        self.assertEqual(replay.run(self.path), one)
        self.assertIs(replay.time.time, replay.REAL_TIME)                 # back to normal afterwards
        self.assertIsNot(kalshi_markets._get.__name__, "get")
        text = replay.compare(["as recorded", "again"], {"as recorded": [one], "again": [one]})
        self.assertIn("Contracts filled", text)

    def test_the_first_reply_for_a_new_group_of_lines_is_used(self):
        self.record()
        world = replay.World(self.path, replay.Clock(START + 5))
        world.get(f"{KALSHI}/events?series_ticker=KXNBATOTAL")
        ours = world.get(f"{KALSHI}/markets/orderbooks?tickers={LINE}")["orderbooks"][0]["orderbook_fp"]
        self.assertEqual((ours["no_dollars"], world.guessed), ([("0.4400", "300")], set()))

    def test_a_first_replay_only_asks_about_lines_that_traded(self):
        for saved in (True, False):                              # by the run itself, or asked for now
            with self.subTest(saved=saved):
                self.path = os.path.join(self.dir.name, f"{saved}.jsonl.gz")
                self.record()
                asked = []

                def get(url, *a, **k):
                    kind, name, q = tape.source(url)
                    asked.append((kind, name))
                    if kind == "trades":
                        return {"trades": [{"trade_id": "x", "created_time": tu.iso(START + 50), "count_fp": "5"}]}
                    return {"markets": [{"ticker": t, "status": "active", "volume_fp": "105" if t == LINE else "100"}
                                        for t in q["tickers"].split(",")]}
                if saved:
                    v = tape.volumes({m["ticker"] for ev in tu.LISTINGS.values() for m in ev["markets"]}, get, KALSHI)
                    tape.add(self.path, [{"t": self.end, "k": "volumes", "v": v}])
                with mock.patch.object(kalshi_markets, "_get", get), mock.patch.object(replay, "REAL_SLEEP", lambda s: None), \
                        mock.patch.object(replay, "REAL_TIME", lambda: self.end + 100):
                    replay.complete(self.path, say=lambda *a: None)
                    self.assertEqual([n for k, n in asked if k == "trades"], [LINE])
                    replay.complete(self.path, say=lambda *a: None)      # nothing left to ask
                    self.assertEqual([n for k, n in asked if k == "trades"], [LINE])

    def test_kalshi_not_answering_is_said_plainly(self):
        self.record()
        busy = urllib.error.HTTPError("", 429, "Too Many Requests", {}, None)
        with mock.patch.object(replay, "complete", side_effect=busy), mock.patch.object(sys, "argv", ["replay.py", self.path]):
            with self.assertRaisesRegex(SystemExit, "run this again"):
                replay.main()

    def test_from_the_command_line_it_is_the_same(self):
        self.record(trades=[(100, .40, 40)], results=[(LINE, 0.0)])
        out = os.path.join(self.dir.name, "one.json")
        subprocess.run([sys.executable, "-W", "ignore", replay.__file__, self.path, "--one", out], check=True, timeout=60)
        with open(out) as f:
            self.assertEqual(json.load(f), json.loads(json.dumps(replay.run(self.path))))

    def test_a_setting_changes_the_outcome(self):
        self.record(trades=[(100, .40, 40)], results=[(LINE, 1.0)])
        self.assertEqual(len(replay.run(self.path)["fills"]), 1)
        self.assertEqual(replay.run(self.path, {"pricing.target_edge_cents": "20"})["fills"], [])
        self.assertEqual(replay.run(self.path, {"safety.cutoff_s": "22000"})["orders"], 0)
        for bad in ({"pricing.nope": "1"}, {"NOPE": "1"}, {"execution.mode": "live"}):
            with self.assertRaises(SystemExit):
                replay.run(self.path, bad)

    def test_the_outage_happens_again(self):
        self.record(odds_fail_at=2)
        r = replay.run(self.path)
        self.assertGreater(r["reasons"]["STALE_FEED"], 0)

    def test_a_falling_price_is_not_known_early(self):
        self.record(price=lambda minute: .5 if minute < 3 else .6)        # the over gets likelier at minute 3
        r = replay.run(self.path)
        self.assertGreater(r["reasons"]["STEAM_MOVE"], 0)
        clock = replay.Clock(START)
        world = replay.World(self.path, clock)
        world.get(f"{KALSHI}/markets/orderbooks?tickers={LINE}")
        with self.assertRaises(KeyError):
            world.items["odds", "E1"]                            # nobody has asked for odds yet, so none have come
        over = lambda: world.get("https://sgo/v2/events?leagueID=NBA")["data"][0]["odds"]["points-all-game-ou-over"][
            "byBookmaker"]["pinnacle"]["odds"]
        first, asked = over(), clock.now
        clock.now = START + 160
        self.assertEqual(over(), first)
        clock.now = START + 175                                  # the next reply lands within the wait: we wait
        self.assertNotEqual(over(), first)
        self.assertGreater(clock.now, START + 180)
        self.assertGreater(asked, START)

    def test_lines_without_a_book_use_the_listing(self):
        self.record()
        world = replay.World(self.path, replay.Clock(START + 3))
        world.get(f"{KALSHI}/events?series_ticker=KXNBATOTAL")
        ours, _ = world.get(f"{KALSHI}/markets/orderbooks?tickers={LINE}&tickers=KXNONE-1")["orderbooks"]
        self.assertEqual(ours["orderbook_fp"], {"yes_dollars": [[.48, 0.0]], "no_dollars": [[.48, 0.0]]})
        self.assertEqual(world.guessed, {LINE})

    def test_older_recordings_get_todays_new_settings(self):
        self.assertEqual(replay.with_defaults({"a": {"x": 1}}, {"a": {"x": 2, "y": 3}, "b": 4}), {"a": {"x": 1, "y": 3}, "b": 4})


if __name__ == "__main__":
    unittest.main()
