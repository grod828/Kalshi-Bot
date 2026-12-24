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
