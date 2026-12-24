"""PRACTICE odds: made-up FanDuel corners prices, to exercise the order code.

Our odds plan has no EPL or La Liga, and NFL touchdowns leave no 2c edge, so with
real odds the demo bot would have nothing to place. This invents a FanDuel
over/under around the middle of Kalshi's PRODUCTION bid and ask, plus typical vig.

It says nothing about whether corners are profitable: fair value here is just
Kalshi's own price. run_demo.py --practice is the only thing that uses it.
"""
from __future__ import annotations

import dataclasses
import time

from kalshi_markets import LiveKalshiMarkets
from pricing import BookQuote, prob_to_american

# Only leagues with corners games listed now: Kalshi's production site turns away
# anonymous reads that come too fast, so ask for as little as possible.
SERIES = {"corners": ["KXEPLCORNERS", "KXLALIGACORNERS"]}
VIG = 0.07        # both sides' implied probabilities add up to 1.07


class PracticeOdds:
    def __init__(self, markets=None):
        self.live = markets or LiveKalshiMarkets(env="prod", series=SERIES, verbose=False)

    def fetch(self):
        keys, quotes, now = {}, {}, time.time()
        for ticker, mk in self.live.fetch().items():
            top = self.live.books[ticker].yes
            if mk.market_type != "corners" or top.bid is None or top.ask is None:
                continue
            mid = (top.bid + top.ask) / 200
            if .08 <= mid <= .92:
                vid = f"practice:{ticker}"
                keys[vid] = dataclasses.replace(mk)
                quotes[vid] = {"fanduel": BookQuote(
                    "fanduel", round(prob_to_american(mid * (1 + VIG))),
                    round(prob_to_american((1 - mid) * (1 + VIG))), ts=now)}
        return keys, quotes
