"""Keeps our resting order first in line, without giving up the minimum edge.

The pricing pass gives each order a range:
  price_cents       our normal price (FanDuel + 3 points): never bid below it
  max_price_cents   the highest bid that still keeps the minimum edge after fees
Between passes, run_demo.py re-reads Kalshi's order books every config.BOOK_SECONDS and
calls target() to move each order inside that range:
  first    1c above the best competing bid
  tied     level with it, when 1c more would cross the book or break the minimum edge
  behind   someone is paying more than we can: wait at our normal price, where a fill
           is worth the most
Our own orders are taken out of the book first, so we never outbid ourselves. If
competitors leave we come back down, but not for a gap of only LEAD_SLACK_CENTS.
Paying more buys fewer contracts: the dollars at risk stay what the pricing pass allowed.
"""
from __future__ import annotations

import dataclasses
import math

import config
from book import Depth
from quoting import Desired


def best_price(d: Desired, depth: Depth, mine: dict[int, float]) -> tuple[int, str]:
    """(price in cents, "first" | "tied" | "behind"). mine: our resting contracts
    on this side of this market, by price."""
    rival = depth.best_bid(d.side, mine)
    ask = depth.side(d.side).ask
    limit = max(d.max_price_cents, d.price_cents)
    if ask is not None:
        limit = min(limit, math.ceil(ask) - 1)       # resting only: stay under the ask
    if rival is None or rival < d.price_cents:
        price, where = d.price_cents, "first"
    elif math.floor(rival) + 1 <= limit:
        price, where = math.floor(rival) + 1, "first"
    elif rival <= limit:
        price, where = math.floor(rival), "tied"
    else:
        return d.price_cents, "behind"
    for ours in mine:                                # already ahead by a hair more: don't move
        if (rival is None or ours > rival) and price < ours <= min(limit, price + config.LEAD_SLACK_CENTS):
            return ours, "first"
    return price, where


def target(base: list[Desired], filled_at_plan: dict, snap, depths: dict[str, Depth],
           max_contracts: int | None = None) -> tuple[list[Desired], dict[str, int]]:
    """The pricing pass's orders, moved to the front of the line and shrunk by anything
    filled since. Returns (orders, how many are first / tied / behind)."""
    out, places = [], {"first": 0, "tied": 0, "behind": 0}
    for d in base:
        mine: dict[int, float] = {}
        for o in snap.resting.get(d.ticker, []):
            if o["side"] == d.side:
                mine[o["price"]] = mine.get(o["price"], 0) + o["remaining"]
        price, where = best_price(d, depths.get(d.ticker) or Depth(), mine)
        loss = d.loss_at(price)
        held = snap.filled.get(d.ticker, 0)
        n = math.floor(d.risk / loss + 1e-9) - math.ceil(held - filled_at_plan.get(d.ticker, 0))
        if max_contracts:
            n = min(n, math.floor(max_contracts - held))
        if n < 1:
            continue
        places[where] += 1
        note = {"first": "first in line", "tied": "tied for first",
                "behind": "behind: the best price is past our limit"}[where]
        out.append(dataclasses.replace(d, price_cents=price, contracts=n, loss=loss, note=note))
    return out, places
