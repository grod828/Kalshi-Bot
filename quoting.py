"""Quote band computation (beat DK/FD + keep edge) and bankroll sizing."""
from __future__ import annotations

import math
from dataclasses import dataclass

import config
from fees import WORST_CASE, FeeSchedule
from pricing import BookQuote, american_to_prob, improve_odds


@dataclass
class Config:
    bankroll: float = 200_000.0
    reserve_frac: float = 0.20        # never deployed
    # Max worst-case loss per GAME, all markets together (cap_game_risk). 1% =
    # $2,000: about quarter-Kelly at a 2-4c edge, and ~5,000 contracts, already
    # half of what a typical EPL game's corners trade before kickoff.
    event_risk_frac: float = 0.01
    lines_per_event_hr: int = 4       # HR prop lines quoted per game
    min_edge: float = 0.02            # keep >= 2c vs fair, after fees: the floor for EVERY market
    improvement: float = 0.01         # beat DK/FD by >= 1c
    improvement_rel: float = 0.0      # ...and by this share of their price (0.03 = 3% better)
    improvement_odds: float = 0.0     # ...and by this many American-odds points (3: +100 -> +103)
    depth_multiple: float = 3.0       # size <= 3x top-of-book depth
    hard_cap_contracts: int = 2000
    # Outlier guards: a huge apparent edge is more often OUR error (stale feed,
    # bad mapping, news we haven't seen) than free money — and since size is
    # budget / price, a cheap outlier would otherwise get MORE contracts.
    # Trading only: mix Kalshi's middle price into fair value (config.KALSHI_WEIGHT).
    # Research tools leave it off; they compare FanDuel with Kalshi.
    blend: bool = False
    max_edge: float = 0.08            # refuse to quote above 8c edge vs fair
    max_sharp_spread: float = 0.04    # refuse if books disagree by > 4c
    # Fees: min_edge is enforced NET of Kalshi's fee. Resting quotes are maker
    # orders; `fees` is the fallback when a market's real schedule is unknown.
    fee_role: str = "maker"
    fees: FeeSchedule = WORST_CASE

    @property
    def deployable(self) -> float:
        return self.bankroll * (1 - self.reserve_frac)

    @property
    def event_budget(self) -> float:
        return self.bankroll * self.event_risk_frac

    @property
    def max_concurrent_events(self) -> int:
        return int(self.deployable / self.event_budget)


@dataclass
class Quote:
    side: str            # "yes" or "no"
    price_cents: int
    contracts: int
    edge: float          # expected edge vs fair AFTER fees, in probability points
    reason: str
    fee: float = 0.0     # Kalshi fee per contract at price_cents, in dollars
    max_cents: int = 0   # highest price that still keeps min_edge after fees


def retail_best_no_price(dk_fd: list[BookQuote]) -> float | None:
    """Best (lowest) vigged NO price a retail bettor can get at DK/FD."""
    prices = [american_to_prob(q.no_american) for q in dk_fd if q.no_american is not None]
    return min(prices) if prices else None


def retail_best_yes_price(dk_fd: list[BookQuote]) -> float | None:
    prices = [american_to_prob(q.yes_american) for q in dk_fd if q.yes_american is not None]
    return min(prices) if prices else None


def compute_quote(
    fair_p: float,
    dk_fd: list[BookQuote],
    side: str,
    line_budget: float,
    cfg: Config,
    book_depth: int = 500,
    sharp_spread: float | None = None,
    fees: FeeSchedule | None = None,
) -> Quote | None:
    """One-way quote on `side`. Bidding YES at b fills a NO-buyer at (1-b);
    that (1-b) must beat DK/FD's NO price by >= improvement (cents) and by
    improvement_rel (a share of that price). Symmetric for NO.

    sharp_spread: pricing.sharp_spread() of the books behind fair_p; above
    cfg.max_sharp_spread we don't trust fair_p and don't quote.
    fees: the market's Kalshi fee schedule (None -> cfg.fees, worst case).
    The min_edge floor and the sizing both include the fee.

    Returns None when there's no retail price; otherwise a Quote, with
    contracts=0 and a NO QUOTE reason when it declines."""
    if sharp_spread is not None and sharp_spread > cfg.max_sharp_spread:
        return Quote(side, 0, 0, 0.0,
                     f"NO QUOTE: books disagree by {sharp_spread*100:.1f}c "
                     f"(max {cfg.max_sharp_spread*100:.0f}c) — fair not trustworthy")
    if side == "yes":
        retail = retail_best_no_price(dk_fd)
        if retail is None:
            return None
        # counterparty pays at most DK/FD's price, improved by improvement_odds
        # points, x (1 - rel), minus improvement cents: better than DK/FD
        lo = 1 - improve_odds(retail, cfg.improvement_odds) * (1 - cfg.improvement_rel) \
            + cfg.improvement
        hi = fair_p - cfg.min_edge          # we keep our edge
    else:
        retail = retail_best_yes_price(dk_fd)
        if retail is None:
            return None
        lo = 1 - improve_odds(retail, cfg.improvement_odds) * (1 - cfg.improvement_rel) \
            + cfg.improvement
        hi = (1 - fair_p) - cfg.min_edge

    fees = fees or cfg.fees
    fair_side = fair_p if side == "yes" else 1 - fair_p

    def fee_at(c: int) -> float:
        return fees.per_contract(c / 100, cfg.fee_role)

    # lo rounds UP so the counterparty's improvement over DK/FD is never shaved
    # by rounding (round() could leave "3% better" at 2.8%); hi rounds down.
    lo_c = max(1, math.ceil(lo * 100 - 1e-9))
    hi_c = min(99, math.floor(hi * 100 + 1e-9))
    # Edge floor is net of fees: lower the top of the band until it clears.
    while hi_c >= lo_c and fair_side - hi_c / 100 - fee_at(hi_c) < cfg.min_edge - 1e-9:
        hi_c -= 1
    if lo_c > hi_c:
        return Quote(side, 0, 0, 0.0, f"NO QUOTE: band empty (need >= {lo_c}c vs DK/FD, "
                                      f"but edge floor after fees caps at {hi_c}c)")
    price = lo_c  # bottom of band = max edge; step up later if fills are scarce
    fee = fee_at(price)
    gross_edge = fair_side - price / 100
    edge = gross_edge - fee
    # Outlier check is on the gross edge: it's about our fair disagreeing with price.
    if gross_edge > cfg.max_edge + 1e-9:   # tolerance: 0.37 - 0.29 != 0.08 in floats
        return Quote(side, price, 0, edge,
                     f"NO QUOTE: OUTLIER edge {gross_edge*100:.1f}c > max {cfg.max_edge*100:.0f}c "
                     f"— check feed staleness, mapping, news before trusting it", fee)
    worst_case = price / 100 + fee  # bid price + fee is max loss per contract
    contracts = min(
        int(line_budget / worst_case),
        int(cfg.depth_multiple * book_depth),
        cfg.hard_cap_contracts,
    )
    if contracts < 1:
        return Quote(side, price, 0, edge, "NO QUOTE: budget too small for 1 contract", fee)
    return Quote(side, price, contracts, edge,
                 f"quote {side.upper()} {price}c x{contracts} | edge {edge:.3f} "
                 f"after {fee*100:.2f}c fee | "
                 f"counterparty pays {100-price}c vs DK/FD {round(retail*100)}c", fee, hi_c)


@dataclass(frozen=True)
class Desired:
    """An order we want resting right now."""
    ticker: str
    side: str
    price_cents: int
    contracts: int
    loss: float          # worst case per contract in dollars, fee included
    game: str
    pull_ts: float       # must be gone by then
    max_price_cents: int = 0            # top_of_book.py may bid up to here (0: don't)
    fees: FeeSchedule | None = None     # to reprice; None: keep the fee inside `loss`
    note: str = ""       # why this price, for the log
    until: float = 0.0   # must be gone by this earlier time too (0: only pull_ts)
    fair: float | None = None   # what one contract is worth to us, in dollars; sizes the order
    size: int = 0        # contracts at full stake, before the per-game cap (0: `contracts`)
    weight: float = 0.0  # Kalshi's share of fair value, see config.KALSHI_WEIGHT
    volume: float = 0.0  # contracts this market has traded so far
    min_edge: float = 0.0       # least edge after fees; only read when weight > 0
    hold_price_cents: int = 0   # an order already in line may stay up to here
    enough: float = math.inf    # contracts we can hope to have filled: more isn't worth our place in line
    odds_ts: float = 0.0 # when the odds behind it were last confirmed; 0: unknown, too old

    def loss_at(self, cents: int) -> float:
        if cents == self.price_cents:
            return self.loss
        if self.fees is None:
            return self.loss + (cents - self.price_cents) / 100
        return cents / 100 + self.fees.per_contract(cents / 100, "maker")

    @property
    def risk(self) -> float:
        return self.contracts * self.loss

    @property
    def gone_by(self) -> float:
        return min(self.pull_ts, self.until or self.pull_ts)


def quiet_start(start_ts: float | None, now: float, market_type: str) -> float:
    """When to be out for the NFL inactives list; 0 if that doesn't apply or has passed."""
    if start_ts is None or market_type not in config.INACTIVES_TYPES:
        return 0.0
    at = start_ts - config.INACTIVES_QUIET_MIN[0] * 60
    return at if now < at else 0.0


def quote_window(start_ts: float | None, now: float, market_type: str) -> tuple[str, float]:
    """(why we may not quote now, or "", extra edge required). Pre-game only:
    opens QUOTE_OPEN_HOURS_BEFORE_START before the game, everything is pulled
    QUOTE_PULL_MIN_BEFORE_START before it. No known start time -> no quote."""
    if start_ts is None:
        return "outside quoting window: start time unknown", 0.0
    left = start_ts - now
    if left <= config.QUOTE_PULL_MIN_BEFORE_START * 60:
        return "outside quoting window: pulled for game start", 0.0
    if left > config.QUOTE_OPEN_HOURS_BEFORE_START * 3600:
        return "outside quoting window: not open yet", 0.0
    if market_type in config.INACTIVES_TYPES:
        if config.INACTIVES_QUIET_MIN[1] * 60 < left <= config.INACTIVES_QUIET_MIN[0] * 60:
            return "waiting for the NFL inactives list", 0.0
        return "", config.LINEUP_WINDOW_EXTRA_EDGE if quiet_start(start_ts, now, market_type) else 0.0
    lineup = (market_type in config.LINEUP_RISK_TYPES
              and left <= config.LINEUP_RISK_WINDOW_H * 3600)
    return "", config.LINEUP_WINDOW_EXTRA_EDGE if lineup else 0.0


def cap_game_risk(orders: list[tuple[int, float, bool]], budget: float) -> list[int]:
    """Contracts for ONE game's orders so its worst case fits the budget.
    orders: (contracts, max loss per contract incl. fee, is_field). Lines on a
    game can all lose together, so their losses add up; in a field market
    (first TD scorer) only one NO can lose, so just the largest counts.
    Over budget, every order is scaled down by the same share."""
    def worst(ns):
        risk = [(n * loss, f) for n, (_, loss, f) in zip(ns, orders)]
        return (sum(r for r, f in risk if not f)
                + max((r for r, f in risk if f), default=0.0))
    ns = [n for n, _, _ in orders]
    total = worst(ns)
    return ns if total <= budget else [int(n * budget / total) for n in ns]


def size_ladder(
    ladder_fairs: list[tuple[float, float]],
    dk_fd_by_line: dict[float, list[BookQuote]],
    side: str,
    cfg: Config,
    spread_by_line: dict[float, float | None] | None = None,
    fees: FeeSchedule | None = None,
) -> list[tuple[float, Quote | None]]:
    """Corners ladder: ONE event budget across all rungs (correlated bucket).
    Weight rungs by proximity to 50% fair (most two-way flow), then quote each.
    spread_by_line: per-rung pricing.sharp_spread(), passed to compute_quote."""
    spread_by_line = spread_by_line or {}
    if not ladder_fairs:
        return []
    weights = [max(0.05, 1 - abs(p - 0.5) * 2) for _, p in ladder_fairs]
    total_w = sum(weights)
    out = []
    for (line, fair_p), w in zip(ladder_fairs, weights):
        budget = cfg.event_budget * (w / total_w)
        q = compute_quote(fair_p, dk_fd_by_line.get(line, []), side, budget, cfg,
                          sharp_spread=spread_by_line.get(line), fees=fees)
        out.append((line, q))
    return out
