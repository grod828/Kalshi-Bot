"""PRACTICE odds: made-up FanDuel prices, to exercise the order code.

Our odds plan has no EPL or La Liga, and real NFL touchdown odds leave no 2c edge, so
with real odds the demo bot would have nothing to place. Both sets start from Kalshi's
PRODUCTION prices:
  corners  a FanDuel over/under around the middle of Kalshi's bid and ask, plus typical vig
  NFL      anytime TD: a FanDuel price that puts our order level with Kalshi's best offer.
           run_demo.py also assumes NFL_JUICE instead of the measured 8%, or nothing would post

They say nothing about whether either market is profitable: fair value here is just
Kalshi's own price. run_demo.py --practice is the only thing that uses them.
"""
from __future__ import annotations

import dataclasses
import time

from kalshi_markets import LiveKalshiMarkets
from pricing import BookQuote, prob_to_american

# Only leagues with corners games listed now: Kalshi's production site turns away
# anonymous reads that come too fast, so ask for as little as possible.
SERIES = {"corners": ["KXEPLCORNERS", "KXLALIGACORNERS"]}
NFL_SERIES = {"nfl_attd": ["KXNFLTD"]}
# Practice only; the real number is config.FD_JUICE. High enough that
# prices from about 18c to 42c still post until the NFL inactives list, when player props need 1c more.
NFL_JUICE = 0.25
VIG = 0.07        # both sides' implied probabilities add up to 1.07


class PracticeOdds:
    def __init__(self, markets=None, nfl: bool = False):
        self.live = markets or LiveKalshiMarkets(env="prod", series=NFL_SERIES if nfl else SERIES,
                                                 verbose=False)

    def fetch(self):
        keys, quotes, now = {}, {}, time.time()
        for ticker, mk in self.live.fetch().items():
            top = self.live.books[ticker].yes
            if top.bid is None or top.ask is None:
                continue
            mid = (top.bid + top.ask) / 200
            if not .08 <= mid <= .92:
                continue
            vid = f"practice:{ticker}"
            if mk.market_type == "nfl_attd":
                # 0.6c above the offer: the 3-point improvement takes off up to 0.5c and
                # rounding in the buyer's favor takes the rest, landing on the offer.
                keys[vid] = dataclasses.replace(mk)
                quotes[vid] = {"fanduel": BookQuote(
                    "fanduel", round(prob_to_american((top.ask + .6) / 100)), None, ts=now)}
            elif mk.market_type == "corners":
                keys[vid] = dataclasses.replace(mk)
                quotes[vid] = {"fanduel": BookQuote(
                    "fanduel", round(prob_to_american(mid * (1 + VIG))),
                    round(prob_to_american((1 - mid) * (1 + VIG))), ts=now)}
        return keys, quotes
