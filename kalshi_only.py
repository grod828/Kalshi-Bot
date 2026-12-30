"""Price soccer from Kalshi alone, for leagues our odds plan doesn't include.

With no sportsbook to look at, fair value is the middle of Kalshi's own bid and ask. The
only profit then is part of the gap between buyers and sellers, and nothing warns us when
Kalshi itself is wrong or slow, so run_demo.py allows it in paper trading only.
"""
from __future__ import annotations

import dataclasses
import time

from pricing import BookQuote, prob_to_american

PAD = 0.07        # typical sportsbook padding for the stand-in quote; more trips the 8c outlier check
ROOM_CENTS = 3    # let our lowest bid sit this much lower; top_of_book.py picks the real price
LOW, HIGH = 0.02, 0.90


class KalshiOnly:
    """Stands in for the odds vendor, but reads the prices run_demo.plan() just fetched."""
    uses_kalshi = True

    def quotes_from(self, kalshi: dict, books: dict) -> tuple[dict, dict]:
        keys, quotes, now = {}, {}, time.time()
        for ticker, mk in kalshi.items():
            top = books[ticker].yes if ticker in books else None
            if top is None or top.bid is None or top.ask is None:
                continue
            mid = (top.bid + top.ask) / 200
            if not LOW <= mid <= HIGH:
                continue
            vid = f"kalshi:{ticker}"
            keys[vid] = dataclasses.replace(mk)
            pad = 1 + min(PAD, .99 / max(mid, 1 - mid) - 1)     # no side may reach 100%
            # both sides padded alike, so taking the padding off lands back on the middle
            quotes[vid] = {"fanduel": BookQuote("fanduel", round(prob_to_american(mid * pad)),
                                                round(prob_to_american((1 - mid) * pad)), ts=now)}
        return keys, quotes

    @staticmethod
    def make_room(orders: list) -> list:
        """The lowest price an order may take normally comes from what a sportsbook charges.
        Here that's made up, and on longshots it lands above Kalshi's best bid: lower it."""
        low = [(d, max(1, d.price_cents - ROOM_CENTS)) for d in orders]
        return [dataclasses.replace(d, price_cents=c, loss=d.loss_at(c)) for d, c in low]
