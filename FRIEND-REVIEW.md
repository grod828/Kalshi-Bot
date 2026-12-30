# Review Packet — Kalshi One-Way MM

*For review by people already running a profitable version of this. Everything runs
with `python main.py` and `python run_phase1.py` — zero keys, zero installs.*

## What this is

One-way maker on Kalshi sports lines. **Pilot: soccer total corners, selling the over with resting NO bids,
priced from FanDuel.** Also built: MLB player HRs, NFL first TD and anytime TD,
NFL rushing/receiving yardage ladders,
**pre-game only** — all quotes pulled at game start, nothing in-play.
Fair value = weighted no-vig consensus of Pinnacle/Circa/BookMaker. Quote only when
the counterparty beats DK/FD by ≥1¢ AND we keep ≥2¢ vs fair. $200k bankroll,
$2,000 (1%) worst-case per game, all lines and markets on it counted together.
Quoting window in `config.py`: open 12h before start, pull 2 min before start, +1¢
min_edge on NFL props until 100 min before kickoff, no orders from 100 to 60 min before
(inactives list), and the normal floor after that.

## File map (read in this order)

| File | What it does | Key decisions to critique |
|---|---|---|
| `pricing.py` | Devig (mult + power), consensus, isotonic ladder smoothing | Book weights 50/30/20; 90s staleness; power for sharps, multiplicative for FanDuel alone |
| `quoting.py` | Quote band + sizing + outlier guards | min_edge 2¢, improvement 1¢, quote at bottom of band, 1%/game; refuse if edge > 8¢ or sharps disagree by > 4¢ |
| `mapping.py` + `team_aliases.py` | Kalshi↔vendor ticker matching | 0.82 fuzzy threshold; unmatched or ambiguous (doubleheaders) = never trade; Kalshi dates games in US Eastern |
| `audit.py` + `run_phase1.py` | Coverage + band-frequency study, SQLite | 30% quotable gate; ≥20 events/day gate |
| `kalshi_client.py` | Signed order client, demo site only | Every order post-only, 10-min expiry |
| `order_manager.py` + `run_demo.py` | Place, reprice, cancel, track fills; stop conditions | Cancel-then-place instead of amend; keep an order if ≥ half the wanted size is left |
| `vendor_adapter.py` | Vendor interface + mock | The contract a real adapter must satisfy |
| `main.py` | End-to-end demo | — |

## Specific questions for you

**Data / vendor**
1. Which odds feed do you use, and what's its real-world latency on prop/corners
   moves? We're starting with SportsGameOdds (bills per event, carries Pinnacle,
   Circa and BookMaker on NFL yardage). Is its prop latency good enough?
2. Do you get Circa and BookMaker from the same feed, or approximate with fewer books?
   SGO has **no sharp book on soccer corners** and only Circa on first TD scorer.
   Where do you get sharp corners prices?
3. What staleness cutoff do you run? Is 90s naive for props?

**Pricing / quoting**
4. Multiplicative vs power devig on HR props (15–35% range) — does it matter in practice?
5. Our band: [1 − DK/FD_price + 1¢, fair − 2¢], quote at the bottom. Do you get
   filled at max-edge prices, or did you have to quote closer to fair to see flow?
6. Is "beat DK/FD by 1¢" the right attractiveness anchor, or does Kalshi flow
   not actually price-shop against sportsbooks?
7. Ladder: we isotonic-smooth crossed rungs and size the whole ladder as one
   bucket weighted toward the 50% rung. How do you handle rung correlation?
7b. NFL yardage ladders: sharps quote one main line, Kalshi lists ~10 rungs. We price
   rungs from a lognormal fitted to the sharp lines, assuming a spread of ln(yards)
   of 0.60 for rushing and 0.70 for receiving when only one line exists. We add +1¢
   edge on model-priced rungs and skip rungs > 1 SD from a sharp line. What
   distribution do you use (lognormal, gamma, empirical), and what spreads? Do you
   get sharp alternate lines anywhere? Do the DK/FD milestones ("40+ yds") actually
   pull flow onto Kalshi's ladders, and is bidding NO (selling the overs) the side
   that fills?
7c. First TD scorer: we devig each sharp book's full field (power method), skip books
   whose field sums under 1.05, bid NO on each outcome, and let each outcome use 50%
   of the game budget, since only one NO can lose. Which books give you a complete
   sharp first-TD field? Power or multiplicative devig? How often do inactive players
   settle at Kalshi's "fair market price", and at what price? Is selling longshots
   the side that fills, or does Kalshi flow sell them too?

**Execution (pre-game only)**
8. What rate tier do you run, and does Basic (10 writes/s) survive the pull-everything
   moment when a full slate starts within the same hour?
9. Requote trigger: we plan pull-on-1-tick-drift. Pre-game, is that too twitchy?
9b. Volatility: on our own fair value (15-min bars) we pull on a Chaikin Volatility
   spike (+50%), and otherwise add 1× ATR (trending, efficiency ratio ≥ 0.5) or 0.5×
   Bollinger half-width (ranging) to the required edge, capped at 3¢. Do you use
   volatility on pre-game props at all, and on which series (your fair, Kalshi mid)?
9c. Pilot pricing (soccer total corners): we sell the over with resting NO bids on
   "9+ corners"; Kalshi users buying the over fill them at FanDuel's over odds + 3
   points (FanDuel +100 -> they get +103). Fair value is FanDuel's own over/under
   with the vig removed; we keep a 2¢ floor. About two-thirds of typical rungs post,
   mostly where the over is the favorite. Is FanDuel a good enough fair source for
   corners, and do Kalshi over-buyers compare against sportsbooks at all?
10. Pre-game adverse selection = mostly lineup/injury news. MLB lineups drop 2–4h
    before first pitch — do you pause HR quotes until lineups confirm, widen edge
    in that window (we default +1¢), or just eat it?
11. How early do you start quoting? We default 12h pre-start — is early resting
    liquidity picked off overnight, or is it free flow?
12. Maker fees per series: which series were quietly unprofitable after fees? (Our
    series are all `quadratic` today, so resting quotes are free and only crossing
    pays 0.07×P(1−P). Edges and sizing are now net of fees, and unknown schedules
    assume maker fees. Has Kalshi ever moved a series you trade onto maker fees, and
    did it kill the edge? Under maker fees our thin HR edges mostly disappear.)

**Inventory & news (after we're filled)**
13. News breaks after a fill: a lineup scratch, or an injury that shifts usage
    (e.g. we hold a backup RB's *under* rushing yards and the starter goes down).
    Do you exit on Kalshi, hedge at a sportsbook, or hold to settlement? Our rule:
    ignore entry price; **sell only if the Kalshi bid, net of fees, is ≥ the new
    sharp fair**, otherwise hold, unless the position now breaches a risk limit.
    How often is the Kalshi bid actually still above new fair after news?
14. How fast do you pull resting quotes when news hits, and what triggers it:
    sharp fair moving N¢, a news/injury feed, or both? What's your news-to-cancel
    latency? (We think this matters more than what to do with filled inventory:
    the loss happens when stale quotes get hit, not when you decide to sell.)
    Ours: Kalshi's price moving 3¢ in 5 minutes, the books' fair moving 3¢, or 3 lines
    filled in a minute pulls the whole game within about 2 seconds, for at least 60.
15. Kalshi HR markets settle a scratched / non-starting / no-plate-appearance
    player at **"the fair market price"** (per the market's secondary rules), not
    void like most sportsbooks. How is that price set in practice, and has it
    hurt you on quotes resting through the lineup window?
16. Do you count filled inventory against the event budget immediately? We do:
    remaining budget = event budget − worst-case of what's already filled, and
    all markets on the same player in one bucket (like the corners ladder).

**Risk / sizing**
17. 1% of a $200k bankroll ($2,000) worst-case per game, up to 80 at once — sane or aggressive?
    (Pre-game-only means capital locks up from fill until settlement — did
    settlement lag ever constrain your deployable bankroll?)
18. What's your kill-switch list? Ours: any failed pass pulls every order; 3 in a row,
    a 3% loss on the day or a STOP file ends the run; orders expire at the kickoff pull.
19. Outliers: we **refuse to quote when edge > 8¢ or the sharps disagree by > 4¢**,
    on the theory that a huge edge usually means our fair is wrong (stale book,
    bad mapping, unseen news), and because size = budget ÷ price, a cheap outlier
    would otherwise get *more* contracts. Are those thresholds sane? Is a flat 8¢
    wrong for longshots (a 5¢ edge on a 10% prop is huge)? Do you ever size *up*
    on big edges? What's your max loss on any single contract or line?
20. Anything that blew up on you that isn't on this list?

**If they'll share:** fill logs or markout stats — even a week's worth recalibrates
every parameter above better than months of our own trial and error.

## How to plug in their feedback

Every number they'd want to change is in exactly one place:
`quoting.Config` (edges, sizing), `config.py` (books, weights via
`pricing.DEFAULT_WEIGHTS`, staleness, fuzzy threshold, series tickers).
Vendor swap = one new class in `vendor_adapter.py`. No strategy code changes.
