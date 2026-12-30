"""Compare our price with Kalshi's own order book.

FanDuel tells us what a line is worth; Kalshi's book tells us whether an order
there would ever be filled. For each priced line this answers:

  position      where our resting order would sit on our side of the book:
                "best"    ahead of every other order
                "joins"   same price as the best (queued behind it)
                "behind"  others pay more: filled only after they are
                "crosses" at or past the other side: would fill at once, as a taker
                ""        we have no order on this line
  edge_to_lead  our edge after fees if we paid 1c more than the best order, the
                price it takes to be first in line (None if that would cross)

Prices are cents on OUR side (NO prices when we bid NO). Top of book only: it
says nothing about the depth behind it.
"""
from __future__ import annotations

from dataclasses import dataclass

POSITIONS = ("best", "joins", "behind", "crosses")


@dataclass(frozen=True)
class Top:
    """Best prices in cents for one side; None = nobody there."""
    bid: float | None
    ask: float | None
    bid_size: float = 0.0


@dataclass(frozen=True)
class Book:
    yes: Top
    no: Top
    volume: float = 0.0

    def side(self, side: str) -> Top:
        return self.no if side == "no" else self.yes


@dataclass(frozen=True)
class Depth:
    """Every resting bid in one market, as (cents, contracts), best last."""
    yes: tuple = ()
    no: tuple = ()

    def best_bid(self, side: str, mine: dict | None = None) -> float | None:
        """Highest bid on `side` once our own contracts (price -> size) are removed."""
        for cents, size in sorted(self.no if side == "no" else self.yes, reverse=True):
            if size - (mine or {}).get(cents, 0) > 0.005:
                return cents
        return None

    def solid_bid(self, side: str, mine: dict, min_size: float) -> float | None:
        """Price at which others' bids add up to min_size contracts, best first."""
        total = 0.0
        for cents, size in sorted(self.no if side == "no" else self.yes, reverse=True):
            total += max(0.0, size - mine.get(cents, 0))
            if total >= min_size:
                return cents
        return None

    def mid(self, side: str, mine: dict, min_size: float, max_gap: float) -> float | None:
        """Middle of the market in `side` cents, from others' bids alone (`mine` is ours
        on `side`). None if a side is missing or they're too far apart to mean much."""
        bid = self.solid_bid(side, mine, min_size)
        other = self.solid_bid("yes" if side == "no" else "no", {}, min_size)
        if bid is None or other is None or 100 - other - bid > max_gap:
            return None
        return (bid + 100 - other) / 2

    def side(self, side: str) -> Top:
        """Best bid and ask, ours included. A bid on one side IS an ask on the other."""
        other = self.best_bid("yes" if side == "no" else "no")
        return Top(self.best_bid(side), None if other is None else round(100 - other, 4))


@dataclass(frozen=True)
class Comparison:
    position: str
    bid: float | None
    ask: float | None
    edge_to_lead: float | None


def _cents(v) -> float | None:
    """'0.8400' -> 84.0. Kalshi sends 0 (bid) or 1 (ask) for an empty side."""
    try:
        c = round(float(v) * 100, 4)
    except (TypeError, ValueError):
        return None
    return c if 0 < c < 100 else None


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def depth_from_api(orderbook_fp: dict) -> Depth:
    """Kalshi's orderbook_fp ({"yes_dollars": [[price, size], ...], "no_dollars": ...})."""
    levels = lambda k: tuple((round(float(p) * 100, 4), float(n)) for p, n in orderbook_fp.get(k) or [])
    return Depth(levels("yes_dollars"), levels("no_dollars"))


def from_market(mkt: dict) -> Book:
    """Kalshi market object -> Book. A YES bid at p IS a NO ask at 1-p, so the
    NO side is derived; yes_ask_size is therefore the size of the best NO bid."""
    yb, ya = _cents(mkt.get("yes_bid_dollars")), _cents(mkt.get("yes_ask_dollars"))
    flip = lambda c: None if c is None else round(100 - c, 4)
    return Book(yes=Top(yb, ya, _num(mkt.get("yes_bid_size_fp"))),
                no=Top(flip(ya), flip(yb), _num(mkt.get("yes_ask_size_fp"))),
                volume=_num(mkt.get("volume_fp")))


def compare(book: Book, side: str, our_cents: int | None, fair_yes: float, fee_at) -> Comparison:
    """our_cents: our resting price, or None if we'd post nothing.
    fee_at(price 0-1) -> maker fee per contract in dollars."""
    top = book.side(side)
    lead = (int(top.bid) + 1) if top.bid is not None else 1
    fair = fair_yes if side == "yes" else 1 - fair_yes
    can_lead = lead < 100 and (top.ask is None or lead < top.ask)
    edge = fair - lead / 100 - fee_at(lead / 100) if can_lead else None
    if not our_cents:
        pos = ""
    elif top.ask is not None and our_cents >= top.ask:
        pos = "crosses"
    elif top.bid is None or our_cents > top.bid:
        pos = "best"
    else:
        pos = "joins" if our_cents == top.bid else "behind"
    return Comparison(pos, top.bid, top.ask, edge)
