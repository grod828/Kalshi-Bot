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
from quoting import Config, Desired


def _most(d: Desired, edge: float) -> int:
    """Highest price in cents that keeps `edge` after fees; 0 if none does."""
    c = min(99, math.floor((d.fair - edge) * 100 + 1e-9))
    while c > 0 and d.fair - d.loss_at(c) < edge - 1e-9:
        c -= 1
    return max(c, 0)


def same_outcome(ticker: str) -> str:
    """What decides this line: one player's game, else the whole game (corners)."""
    return "-".join([ticker.split("-")[1], player_of(ticker) or ""])


def inventory_edge(d: Desired, held: float) -> float:
    """Extra edge to ask for when `held` contracts already ride on the same outcome. Under
    a tenth of a cent it's not worth losing our place in line over."""
    if d.fair is None:
        return 0.0
    extra = config.INVENTORY_AVERSION * held * d.fair * (1 - d.fair) / Config().bankroll
    return extra if extra >= .001 else 0.0


def reprice(d: Desired, depth: Depth, mine: dict[int, float], held: float = 0.0) -> Desired | None:
    """Mix Kalshi's middle price (without our own orders) into fair value and work out how
    high we may bid. None: too far from FanDuel to trust. No clear middle: FanDuel alone,
    with the usual minimum edge. held: contracts we have on the same outcome."""
    extra = inventory_edge(d, held)
    if d.fair is not None and extra and not d.weight and d.max_price_cents:
        d = dataclasses.replace(d, max_price_cents=min(
            d.max_price_cents, _most(d, max(d.min_edge, config.TOP_MIN_EDGE) + extra)))
    if not d.weight or d.fair is None:
        return d
    d = dataclasses.replace(d, min_edge=d.min_edge + extra)
    mid = depth.mid(d.side, mine, config.NEWS_MIN_DEPTH, config.NEWS_MAX_GAP_CENTS)
    if mid is None:
        d = dataclasses.replace(d, weight=0.0)
        edge = max(d.min_edge, config.TOP_MIN_EDGE + extra)
        return dataclasses.replace(d, max_price_cents=_most(d, edge))
    if abs(mid / 100 - d.fair) > config.BLEND_MAX_GAP + 1e-9:
        return None
    d = dataclasses.replace(d, fair=d.weight * mid / 100 + (1 - d.weight) * d.fair)
    return dataclasses.replace(d, max_price_cents=_most(d, d.min_edge),
                               hold_price_cents=_most(d, d.min_edge - config.BLEND_HOLD_SLACK))


def toxic(moved: float | None) -> bool:
    """Has fair value moved against an order since we placed it? moved: cents, down is negative."""
    return bool(config.TOXIC_TICKS) and moved is not None and moved <= 1e-6 - config.TOXIC_TICKS


def best_price(d: Desired, depth: Depth, mine: dict[int, float], moved: float | None = None) -> tuple[int, str]:
    """(price in cents, "first" | "tied" | "out"). mine: our resting contracts
    on this side of this market, by price. moved: cents fair value has moved since we placed
    them, None if unknown. Down is urgent (we'd overpay); up can wait (our place in line is
    worth more than a cent): see config.TOXIC_TICKS and HOLD_TICKS."""
    rival = depth.solid_bid(d.side, mine, max(config.LEAD_MIN_CONTRACTS,
                                              config.LEAD_MIN_SHARE * d.contracts))
    ask = depth.side(d.side).ask
    limit = d.max_price_cents if d.weight or d.max_price_cents else d.price_cents
    if config.MIN_NET_EDGE and d.fair is not None:
        limit = min(limit, _most(d, config.MIN_NET_EDGE))
    hold = limit if toxic(moved) else max(limit, d.hold_price_cents)
    if config.MIN_NET_EDGE and d.fair is not None:
        hold = min(hold, _most(d, config.MIN_NET_EDGE))
    if ask is not None:
        limit = min(limit, math.ceil(ask) - 1)       # resting only: stay under the ask
        hold = min(hold, math.ceil(ask) - 1)
    if limit < d.price_cents:
        price, where = d.price_cents, "out"          # even our lowest price costs too much
    elif rival is None or rival < d.price_cents:
        price, where = d.price_cents, "first"
    elif config.PENNY and math.floor(rival) + 1 <= limit:
        price, where = math.floor(rival) + 1, "first"
    elif rival <= limit:
        price, where = math.floor(rival), "tied"
    else:
        price, where = d.price_cents, "out"
    for ours in mine:                                # already in line: a new order starts at the back
        if ours > hold or ours < d.price_cents or (rival is not None and ours < rival):
            continue
        ahead = rival is None or ours > rival
        if (config.HOLD_TICKS and moved is not None and moved <= config.HOLD_TICKS + 1e-6
                and not ahead and price == ours + 1):
            return ours, "tied"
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


def measured(d: Desired, unknown: float) -> float:
    """What this bet type has really paid resting sellers (config.MEASURED_EDGE)."""
    paid = config.MEASURED_EDGE.get(d.ticker.split("-")[0], unknown)
    if isinstance(paid, tuple):                      # depends on the price of what they're buying
        over = 1 - d.fair if d.side == "no" else d.fair
        paid = next(e for below, e in paid if over <= below)
    return paid


def likely(d: Desired) -> float:
    """Contracts we can hope to have filled."""
    return min(d.contracts, max(config.MIN_LINE_RISK / d.loss, config.FILL_SHARE * d.volume))


def share_out(orders: list[Desired], room: float, budget: float, snap) -> list[tuple[int, int]]:
    """Too many good lines for one game's money: (index, contracts) for each, best first.
    Lines already resting go first, so a small change in the ranking doesn't cost us our
    place in line. Then by expected profit per dollar tied up: edge times likely fills,
    where the edge is half ours and half what that bet type has really paid."""
    def worth(d: Desired) -> float:
        n = likely(d)
        edge = (d.fair or 0) - d.loss
        edge = (edge + measured(d, edge)) / 2
        return edge * min(n, config.FILL_SHARE * d.volume) / (n * d.loss)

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
           max_contracts: int | None = None, budget: float = math.inf, shares: dict | None = None,
           why: dict | None = None) -> tuple[list[Desired], dict[str, int]]:
    """The pricing pass's orders, moved to the front of the line and shrunk by anything
    filled since. budget: worst case per game, shared among the lines we do post, so ones
    left out don't tie any of it up. shares: game -> part of that budget it may use (capital.py).
    why: filled in with a reason code for each line left out.
    Returns (orders, how many are first / tied / out)."""
    out, places, why = [], {"first": 0, "tied": 0, "out": 0}, {} if why is None else why
    riding: dict[str, float] = {}                    # outcome -> contracts we hold on it
    around: dict[str, float] = {}                    # game -> the same, over all its outcomes
    for t, n in snap.filled.items():
        riding[same_outcome(t)] = riding.get(same_outcome(t), 0) + n
        around[t.split("-")[1]] = around.get(t.split("-")[1], 0) + n
    for plan in base:
        depth, mine = depths.get(plan.ticker) or Depth(), snap.own_size(plan.ticker, plan.side)
        own = riding.get(same_outcome(plan.ticker), 0)
        rest = around.get(plan.ticker.split("-")[1], 0) - own        # the game's other outcomes
        d = reprice(plan, depth, mine, own + config.EVENT_CORRELATION * rest)
        was = next((o["fair"] for o in snap.resting.get(plan.ticker, []) if o.get("fair") is not None), None)
        moved = (d.fair - was) * 100 if d and was is not None and d.fair is not None else None
        price, where = best_price(d, depth, mine, moved) if d else (0, "out")
        if where == "out":
            places["out"] += 1
            why[plan.ticker] = "FAR_FROM_BOOKS" if not d else "TOXIC_QUOTE" if toxic(moved) else "OUTBID"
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
            why[plan.ticker] = "FULL_POSITION"
            continue
        places[where] += 1
        note = {"first": "first in line", "tied": "tied for first"}[where]
        d = dataclasses.replace(d, price_cents=price, contracts=n, loss=loss, note=note)     # `enough` needs these
        out.append(dataclasses.replace(d, enough=likely(d)))
    for game in {d.game for d in out} if budget < math.inf else ():
        lines, limit = [i for i, d in enumerate(out) if d.game == game], budget * (shares or {}).get(game, 1)
        room, total = max(0.0, limit - snap.risk.get(game, 0)), sum(out[i].risk for i in lines)
        if total > room:
            for i, n in share_out([out[i] for i in lines], room, limit, snap):
                if n < 1:
                    why[out[lines[i]].ticker] = "NO_BUDGET"
                    places["first" if out[lines[i]].note == "first in line" else "tied"] -= 1
                    places["unfunded"] = places.get("unfunded", 0) + 1
                out[lines[i]] = dataclasses.replace(out[lines[i]], contracts=n)
    return [d for d in out if d.contracts > 0], places
