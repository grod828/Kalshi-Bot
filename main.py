"""Kalshi one-way MM PoC — dry-run demo.

Run:  python main.py            (no keys needed, nothing is placed anywhere)
Real order handling on Kalshi's demo site: run_demo.py.
"""
from kalshi_client import order_body
from mock_feed import CORNERS_LADDER, HR_PROPS
from pricing import consensus_fair, ladder_fair, sharp_spread
from quoting import Config, compute_quote, size_ladder

cfg = Config()


def show_order(ticker, side, price_cents, contracts):
    """Print the request that would be sent. Nothing leaves this machine."""
    b = order_body(ticker, side, price_cents, contracts, "example", 0)
    print(f"  [DRY-RUN] {b['side']} {b['count']} {ticker} at YES ${b['price']}, post_only")


print(f"Bankroll ${cfg.bankroll:,.0f} | deployable ${cfg.deployable:,.0f} | "
      f"event budget ${cfg.event_budget:,.0f} | max {cfg.max_concurrent_events} concurrent events")
print(f"Fees: {cfg.fees.source} ({cfg.fees.fee_type} x{cfg.fees.multiplier:g}, "
      f"{cfg.fee_role}); edges below are AFTER fees\n")

# ---------- MLB HR props: one-way YES bids ----------
print("=" * 70)
print("MLB PLAYER HOME RUNS  (one-way: bidding YES)")
print("=" * 70)
line_budget = cfg.event_budget / cfg.lines_per_event_hr
for ticker, m in HR_PROPS.items():
    fair = consensus_fair(m["sharps"])
    q = compute_quote(fair, m["dk_fd"], side="yes", line_budget=line_budget, cfg=cfg,
                      sharp_spread=sharp_spread(m["sharps"]))
    print(f"\n{m['desc']}  [{ticker}]")
    print(f"  sharp consensus fair P(HR) = {fair:.3f}")
    print(f"  {q.reason}")
    if q.contracts > 0:
        print(f"  worst case loss ${q.contracts * (q.price_cents / 100 + q.fee):,.0f} incl. fees "
              f"(line budget ${line_budget:,.0f})")
        show_order(ticker, q.side, q.price_cents, q.contracts)

# ---------- Corners ladder: one-way YES (over) bids, single risk bucket ----------
print("\n" + "=" * 70)
print(f"SOCCER CORNERS LADDER  ({CORNERS_LADDER['event']})  (one-way: selling OVERs with NO bids)")
print("=" * 70)
rungs = [(line, r["sharps"]) for line, r in CORNERS_LADDER["rungs"].items()]
fairs, flagged = ladder_fair(rungs)
if flagged:
    print("  ⚠ ladder had crossed/stale rungs — smoothed with isotonic regression")
print("  smoothed fair P(over):", "  ".join(f"{l}:{p:.3f}" for l, p in fairs))

dk_fd_by_line = {line: r["dk_fd"] for line, r in CORNERS_LADDER["rungs"].items()}
total_risk = 0.0
spreads = {line: sharp_spread(r["sharps"]) for line, r in CORNERS_LADDER["rungs"].items()}
for line, q in size_ladder(fairs, dk_fd_by_line, CORNERS_LADDER["side"], cfg, spreads):
    print(f"\n  Over {line}: {q.reason if q else 'no data'}")
    if q and q.contracts > 0:
        risk = q.contracts * (q.price_cents / 100 + q.fee)
        total_risk += risk
        show_order(CORNERS_LADDER["ticker_fmt"].format(line=line),
                                 q.side, q.price_cents, q.contracts)
print(f"\n  Ladder bucket worst-case (all rungs lose together): ${total_risk:,.0f} "
      f"vs event budget ${cfg.event_budget:,.0f} "
      f"{'OK' if total_risk <= cfg.event_budget else 'BREACH — sizer bug!'}")
