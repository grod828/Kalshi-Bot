"""Keeps our resting order first in line, without giving up the minimum edge.

The pricing pass gives each order a range:
  price_cents       our normal price (FanDuel + 3 points): never bid below it
  max_price_cents   the highest bid that still keeps the minimum edge after fees; on
                    markets in config.KALSHI_WEIGHT, reprice() works it out again from
                    Kalshi's live middle price
Between passes, run_demo.py re-reads Kalshi's order books every config.BOOK_SECONDS and
calls target() to move each order inside that range:
  first    1c above the best competing bid
  tied     level with it, when 1c more would cross the book or break the minimum edge
  out      someone is paying more than we can, or any price of ours would trade at once:
           no order, since we only rest at the top
Our own orders are taken out of the book first, so we never outbid ourselves. Bids that
add up to very little don't count as competition (config.LEAD_MIN_*): otherwise anyone
could walk us up to our limit with one contract. If competitors leave we come back down, but not for a gap of only LEAD_SLACK_CENTS.
Paying more leaves less edge, so it also stakes less: see stake().
"""
from __future__ import annotations

import dataclasses
import math

import config
from book import Depth
from guard import player_of
from quoting import Desired


def _most(d: Desired, edge: float) -> int:
    """Highest price in cents that keeps `edge` after fees; 0 if none does."""
    c = min(99, math.floor((d.fair - edge) * 100 + 1e-9))
    while c > 0 and d.fair - d.loss_at(c) < edge - 1e-9:
        c -= 1
    return max(c, 0)


def reprice(d: Desired, depth: Depth, mine: dict[int, float]) -> Desired | None:
    """Mix Kalshi's middle price (without our own orders) into fair value and work out how
    high we may bid. None: too far from FanDuel to trust. No clear middle: FanDuel alone,
    with the usual minimum edge."""
    if not d.weight or d.fair is None:
        return d
    mid = depth.mid(d.side, mine, config.NEWS_MIN_DEPTH, config.NEWS_MAX_GAP_CENTS)
    if mid is None:
        d = dataclasses.replace(d, weight=0.0)
        edge = max(d.min_edge, config.TOP_MIN_EDGE)
        return dataclasses.replace(d, max_price_cents=_most(d, edge))
    if abs(mid / 100 - d.fair) > config.BLEND_MAX_GAP + 1e-9:
        return None
    d = dataclasses.replace(d, fair=d.weight * mid / 100 + (1 - d.weight) * d.fair)
    return dataclasses.replace(d, max_price_cents=_most(d, d.min_edge),
                               hold_price_cents=_most(d, d.min_edge - config.BLEND_HOLD_SLACK))


def best_price(d: Desired, depth: Depth, mine: dict[int, float]) -> tuple[int, str]:
    """(price in cents, "first" | "tied" | "out"). mine: our resting contracts
    on this side of this market, by price."""
    rival = depth.solid_bid(d.side, mine, max(config.LEAD_MIN_CONTRACTS,
                                              config.LEAD_MIN_SHARE * d.contracts))
    ask = depth.side(d.side).ask
    limit = d.max_price_cents if d.weight or d.max_price_cents else d.price_cents
    hold = max(limit, d.hold_price_cents)
    if ask is not None:
        limit = min(limit, math.ceil(ask) - 1)       # resting only: stay under the ask
        hold = min(hold, math.ceil(ask) - 1)
    if limit < d.price_cents:
        price, where = d.price_cents, "out"          # even our lowest price costs too much
    elif rival is None or rival < d.price_cents:
        price, where = d.price_cents, "first"
    elif math.floor(rival) + 1 <= limit:
        price, where = math.floor(rival) + 1, "first"
    elif rival <= limit:
        price, where = math.floor(rival), "tied"
    else:
        price, where = d.price_cents, "out"
    for ours in mine:                                # already in line: a new order starts at the back
        if ours > hold or ours < d.price_cents or (rival is not None and ours < rival):
            continue
        ahead = rival is None or ours > rival
        if (where == "out" and d.hold_price_cents) or (
                ahead and price < ours <= price + config.LEAD_SLACK_CENTS):
            return ours, "first" if ahead else "tied"
    return price, where


def stake(d: Desired, loss: float) -> float:
    """Share of the full size to bid when one contract costs `loss`, fee included."""
    if d.fair is None:
        return 1.0
    if d.weight:
        return max(0.5, min(1.0, (d.fair - loss) / config.BLEND_FULL_EDGE))
    return max(0.0, min(1.0, (d.fair - loss) / config.FULL_SIZE_EDGE))


def share_out(orders: list[Desired], room: float, budget: float, snap) -> list[tuple[int, int]]:
    """Too many good lines for one game's money: (index, contracts) for each, best first.
    Lines already resting go first, so a small change in the ranking doesn't cost us our
    place in line. Then by expected profit per dollar tied up: edge times likely fills."""
    def likely(d: Desired) -> float:                 # contracts we can hope to have filled
        return min(d.contracts, max(config.MIN_LINE_RISK / d.loss, config.FILL_SHARE * d.volume))

    def worth(d: Desired) -> float:
        n = likely(d)
        return ((d.fair or 0) - d.loss) * min(n, config.FILL_SHARE * d.volume) / (n * d.loss)

    spent: dict = {}
    for t, dollars in snap.cost.items():
        if player_of(t):
            key = t.split("-")[1], player_of(t)
            spent[key] = spent.get(key, 0) + dollars
    ranked = sorted(range(len(orders)), key=lambda i: (
        not snap.own_size(orders[i].ticker, orders[i].side), -worth(orders[i]), orders[i].ticker))
    got = dict.fromkeys(ranked, 0)
    for spare in (False, True):                      # likely fills first; then what's left, evenly
        unmet = sum((orders[i].contracts - got[i]) * orders[i].loss for i in ranked)
        part = min(1.0, room / unmet) if unmet > 0 else 0.0
        for i in ranked:
            d, who, limit = orders[i], player_of(orders[i].ticker), room
            if who:
                who = d.ticker.split("-")[1], who
                limit = min(room, config.MAX_PLAYER_SHARE * budget - spent.get(who, 0))
            ask = part * (d.contracts - got[i]) if spare else likely(d)
            n = max(0, math.floor(min(ask, limit / d.loss) + 1e-9))
            got[i] += n
            room -= n * d.loss
            if who:
                spent[who] = spent.get(who, 0) + n * d.loss
    return [(i, got[i]) for i in ranked]


def target(base: list[Desired], filled_at_plan: dict, snap, depths: dict[str, Depth],
           max_contracts: int | None = None, budget: float = math.inf) -> tuple[list[Desired], dict[str, int]]:
    """The pricing pass's orders, moved to the front of the line and shrunk by anything
    filled since. budget: worst case per game, shared among the lines we do post, so ones
    left out don't tie any of it up. Returns (orders, how many are first / tied / out)."""
    out, places = [], {"first": 0, "tied": 0, "out": 0}
    for plan in base:
        depth, mine = depths.get(plan.ticker) or Depth(), snap.own_size(plan.ticker, plan.side)
        d = reprice(plan, depth, mine)
        price, where = best_price(d, depth, mine) if d else (0, "out")
        if where == "out":
            places["out"] += 1
            continue
        loss, size = d.loss_at(price), d.size or d.contracts
        held, planned = snap.filled.get(d.ticker, 0), filled_at_plan.get(d.ticker, 0)
        n = math.floor(size * d.loss / loss + 1e-9) - math.ceil(held - planned)
        # the edge sets the whole position, so what we already hold counts toward it
        whole = (size + planned) * d.loss * stake(d, loss) / loss
        n = min(n, math.floor(whole + 1e-9) - math.ceil(held))
        if max_contracts:
            n = min(n, math.floor(max_contracts - held))
        if n < 1:
            continue
        places[where] += 1
        note = {"first": "first in line", "tied": "tied for first"}[where]
        out.append(dataclasses.replace(d, price_cents=price, contracts=n, loss=loss, note=note))
    for game in {d.game for d in out} if budget < math.inf else ():
        lines = [i for i, d in enumerate(out) if d.game == game]
        room, total = max(0.0, budget - snap.risk.get(game, 0)), sum(out[i].risk for i in lines)
        if total > room:
            for i, n in share_out([out[i] for i in lines], room, budget, snap):
                if n < 1:
                    places["first" if out[lines[i]].note == "first in line" else "tied"] -= 1
                    places["unfunded"] = places.get("unfunded", 0) + 1
                out[lines[i]] = dataclasses.replace(out[lines[i]], contracts=n)
    return [d for d in out if d.contracts > 0], places
