# Kalshi One-Way MM — PoC + Phase 1 toolkit

Run with zero setup (pure stdlib, nothing placed anywhere):

```
python main.py           # pricing/sizing/quoting demo with dry-run orders
python run_phase1.py     # ticker mapping + coverage/band audit (one pass + gate report)
python run_phase1.py --loop       # a pass every 10s (LOOP_SECONDS); --loop N overrides
python run_phase1.py --report     # gate report from accumulated SQLite data
python run_phase1.py --live       # same audit against REAL Kalshi markets (public API, no key)
python kalshi_markets.py          # just list what Kalshi has open right now
python run_demo.py --dry --practice   # the demo-site order bot, plan only (sends nothing)
python -m unittest -v             # all tests (offline): live-market parser + quoting guards
```

### Live Kalshi markets (`--live`)

Reads open events for the series in `config.KALSHI_SERIES` from Kalshi's public
market-data API (prod by default, `KALSHI_DATA_ENV=demo` to switch). No key, no
orders. Results go to `phase1_audit_live.sqlite`, kept apart from mock runs; pass
`--live` to `--report` / `--loop` too.

- Corners: Kalshi lists "9+ total corners", which is stored as line 8.5 so it
  maps to a sportsbook "Over 8.5".
- MLB HR: only the 1+ HR prop is kept (2+ markets skipped). `KXMLBHR` has no
  open events in the offseason.
- With the default mock odds vendor every live line shows UNMATCHED. Use the real
  feed for a meaningful run: `ODDS_VENDOR=sportsgameodds python run_phase1.py --live`.

### Odds vendor: SportsGameOdds (`sgo_adapter.py`)

```
export ODDS_VENDOR=sportsgameodds
export ODDS_VENDOR_KEY=...        # from sportsgameodds.com (free plan available)
python run_phase1.py --live
```

- One `GET /v2/events` per league asks for every market we need at once. SGO bills
  **per event returned**, not per market or book, so bundling is free.
- Odd IDs used: `batting_homeRuns-PLAYER_ID-game-yn`, `rushing_yards-` /
  `receiving_yards-` / `receiving_receptions-` / `touchdowns-PLAYER_ID-game-ou` (with alternate lines),
  `firstTouchdown-PLAYER_ID-game-yn`, and `cornerKicks-all-game-ou`.
- SGO's `bookmakereu` is our `bookmaker`. Retail alternate lines with only an over
  price become yes-only milestones. Start times are converted to Kalshi's Eastern date.
- **Coverage, per SGO's market table (Nov 2026):**

| Market | Sharp books at SGO | DK/FD | Can be priced? |
|---|---|---|---|
| NFL rushing/receiving yards | Pinnacle, Circa, BookMaker | yes | yes |
| MLB player HR | Circa, Pinnacle | yes | yes |
| NFL first TD | Circa only | yes | yes, one sharp book (no D/ST or "no TD" outcomes) |
| NFL anytime TD | Pinnacle, Circa (both sides) | yes | yes |
| Soccer total corners | **none**, in any league (rechecked Dec 30) | yes (Bundesliga: no FanDuel) | from FanDuel only |
| Soccer goalscorers | **none** in the leagues we checked (Dec 30) | yes | from FanDuel only |

- Quote timestamps are SGO's `lastUpdatedAt`, which means "last confirmed" (live check:
  130 of 130 available FanDuel prices had the same 9-second age), so the
  staleness filter is real. On the free plan they refresh about every 30 seconds (Dec 30).
- **Plan limits.** Books and leagues outside your plan are skipped automatically. The free
  plan (Dec 2026) has FanDuel and DraftKings only (no Pinnacle, Circa or BookMaker), and
  Champions League and MLS but **not** EPL, La Liga, Serie A, Bundesliga or Ligue 1. It
  allows 10 requests a minute and 2,500 games a month, so don't use `--loop` on it. A run
  stops after `SGO_MAX_GAMES` (500) games: raise it on a paid plan, because seven soccer
  games read every minute use 420 an hour.
- **One game cheaply:** `--today` asks only for games on today's Eastern date.

```
KALSHI_MARKET_SET=nfl ODDS_VENDOR=sportsgameodds python run_phase1.py --live --today
```

- **First live run** (Texans at Eagles, Dec 24 2026): all 43 player lines matched, 0 orders.
  The 5% juice we assumed then is at most 1.8¢ on anytime TD and 0.7¢ on first TD, under the
  2¢ floor. Kalshi's best ask was already at or below FanDuel on 30 of the 43.


**Testing against SportsGameOdds' own spec (no API key).** SGO's Python SDK
([sports-odds-api-python](https://github.com/SportsGameOdds/sports-odds-api-python))
embeds the API's OpenAPI spec in `scripts/mock`. `tools/sgo_spec.py` pulls it from any
SDK branch or tag and checks every request parameter and response field the adapter uses:

```
python tools/sgo_spec.py --ref main --check      # newest spec (main, Nov 2026)
python tools/sgo_spec.py --ref v1.3.0 --check    # pin a release tag
python tools/sgo_spec.py --ref main --out sgo_openapi.json
```

- `main` has the newest spec. `v1.3.0` (July) predates the documented `altLines`, and
  `v1.0.0` has no embedded spec. `next` and `generated` are older working branches.
- The spec names the filters `oddID` and `includeOpposingOdds`; the adapter uses those.
- `fixtures/sgo_spec_examples.json` is a trimmed copy of the spec's example responses
  (Apache-2.0), used by `test_sgo_spec.py` to parse real-shaped data, alternate lines included.
- To test the HTTP path, serve the spec with the SDK's mock server and point the bot at it:
  `npm exec --package=@stainless-api/prism-cli@5.15.0 -- prism mock sgo_openapi.json`, then
  `SGO_BASE_URL=http://127.0.0.1:4010 ODDS_VENDOR=sportsgameodds python run_phase1.py --live`.
  The mock returns the spec's example game (an NFL game), not corners.

### Phase 1 gate (per sport)

Each sport (`config.SPORT_OF`) is judged on its own, and is ready to trade only if
both parts pass. Thresholds are in `config.py`, and the defaults are **placeholders**:

| Sport | Part 1: mappable games | Why that period |
|---|---|---|
| MLB | ≥ 10 per **day** | ~15 games a day in season |
| NFL | ≥ 10 per **week** | ~14–16 games a week, almost all on Sunday |
| Soccer | ≥ 20 per **week** | EPL + La Liga ≈ 20 games a round |

Part 2, for every sport: the quote band is non-empty on ≥ 30% of priced lines.

- Weeks run Tuesday–Monday (one NFL week, one soccer round).
- A game counts once per period, however many passes or series saw it. The NFL
  rushing and receiving markets for the same game are one game.
- The mock fixture is tiny, so `python run_phase1.py` reads FAIL for every sport by design.
Mock markets carry no fee data, so they assume the worst-case maker fee and quote fewer
corners rungs than live markets would.

### NFL yardage ladders (`ladders.py`)

This is how the research tools price them. `run_demo.py` prices player ladders straight from
FanDuel instead: see "NFL player markets" below.

Kalshi lists about 10 rungs per player (`KXNFLRSHYDS`, `KXNFLRECYDS`: "Jonathan Taylor:
40+ rushing yards", from 10+ to 80+). Sharp books usually quote one main O/U line.

- **Pricing:** every rung is read off a lognormal fitted to the player's sharp lines.
  With 2+ lines both parameters are fitted; with one, the spread is an assumed value
  per stat (`LADDER_SIGMA`: **placeholders to calibrate**).
- **Guards:** model-priced rungs need +1¢ edge (`LADDER_MODEL_EXTRA_EDGE`), and rungs
  more than 1 model SD from a sharp line aren't quoted (`LADDER_MAX_MODEL_SD`).
  Lognormal has no mass at 0 yards, so very low rungs are the least trustworthy.
- **Side:** we bid **NO**, selling the milestone overs retail buys at DK/FD
  (`QUOTE_SIDE`). A rung is priced only if DK/FD offer that milestone, and their
  yes-only quotes are fine (`BookQuote(..., no_american=None)`).
- **Matching:** a Kalshi rung with no vendor market at that exact line maps to the
  player's ladder (status `model`).
- **Fees:** both series are plain `quadratic`, so resting orders pay nothing.

### The pilot: soccer total corners, priced from FanDuel

By default (`KALSHI_MARKET_SET=pilot`) the bot scans only soccer total corners (Kalshi
`KX…CORNERS`: EPL, Champions League, La Liga, Serie A, Bundesliga, Ligue 1).
`KALSHI_MARKET_SET=all` brings back the NFL markets and MLB HR.

- **Side:** we **sell the over**: resting limit orders to buy **NO** on "9+ total
  corners". Kalshi users buying the over (YES) fill them, and we win if the game goes
  under. We never take liquidity.
- **Fair value:** FanDuel's own over/under at that line with the vig removed
  (`FD_TWO_SIDED`). A line where FanDuel shows only one side isn't priced. Our vendor
  has no sharp-book corners prices, so this replaces the sharp consensus.
- **Quote rule** (`QUOTE_RULES["corners"]`): the Kalshi over-buyer gets **FanDuel's over
  odds + 3 points** (`improvement_odds`): FanDuel over +100 → they get +103. We keep at
  least **2¢** edge after fees. Kalshi trades in whole cents and our bid rounds in the
  buyer's favor, so near even money they often get a bit more (-108 rather than -112).
- **Results on sample lines** (no maker fee on corners): 6 of 9 post an order, at
  2.0–4.0¢ edge. Low rungs, where the over is a big favorite, post most easily, because
  FanDuel's vig sits on the over there. Longshot overs (high rungs) don't post.

| Line (FD over/under) | Over-buyer pays if filled | Better than FD | Buyer after Kalshi taker fee | Our resting order | Our edge if filled |
|---|---|---|---|---|---|
| 7.5 (-320/+240) | 76¢ (-317) | 0.2¢ | 77.3¢ vs FD 76.2¢ | NO 24¢ | 3.9¢ |
| 8.5 (-175/+135) | 63¢ (-170) | 0.6¢ | 64.6¢ vs FD 63.6¢ | NO 37¢ | 3.1¢ |
| 8.5 (-200/+150) | 66¢ (-194) | 0.7¢ | 67.6¢ vs FD 66.7¢ | NO 34¢ | 3.5¢ |
| 9.5 (-115/-115) | 52¢ (-108) | 1.5¢ | 53.7¢ vs FD 53.5¢ | NO 48¢ | 2.0¢ |
| 10.5 (-110/-120) | 51¢ (-104) | 1.4¢ | 52.7¢ vs FD 52.4¢ | NO 49¢ | 2.0¢ |
| 9.5 (-125/-125), wide | 54¢ (-117) | 1.6¢ | 55.7¢ vs FD 55.6¢ | NO 46¢ | 4.0¢ |
| 9.5 (-130/+100), 10.5 (+140/-185), 11.5 (+230/-320) | no order posted | | | | |

  The buyer beats FanDuel on headline price, but after Kalshi's taker fee (about
  1.7¢ near 50¢) they pay slightly more than FanDuel on every line.

**2¢ floor everywhere.** `min_edge` = 2¢ after fees is never overridden; volatility
and ladder-model add-ons go on top. For the NFL markets (outside the pilot) this means
first TD priced at FanDuel ÷ 1.05 only quotes when FanDuel's price is around 45% or higher.
`run_demo.py` uses 1¢ instead (see "Staying first in line").

**FanDuel's juice on anytime TD: 8%, measured** (Dec 30, 2026) from its closing prices and
who really scored. About 5,650 lines this season say 13% (90% range 8–18%); the 2,022 of
them matched to Kalshi's own settlements say 9% (2–16%). We use the low end, because too high
a number overpays on every line at once. September and October were graded from box scores,
where some players who never played can't be told apart, so 13% may run a little high.
First TD hasn't been measured and stays at 5%.

### Volatility (`volatility.py`)

Every priced line's fair value is stored each pass (`fair_history`) and cut into
15-minute bars. Each pass, per market:

| Regime | Detected by | Effect |
|---|---|---|
| Warming up | < 5 bars of history | no adjustment |
| Expanding | Chaikin Volatility ≥ +50% (and range ≥ 0.5¢) | **pull**: no quote |
| Trending | efficiency ratio ≥ 0.5 over 8 bars | min edge + 1 × ATR(8) |
| Ranging | otherwise | min edge + 0.5 × Bollinger half-width (20 bars, 2 sd) |

The add-on is capped at 3¢. Each decision is logged to `vol_log`. All the numbers are
in `config.py` and are **placeholders**: pre-game prop prices sit still for hours and
then jump on news, so calibrate them on logged history. Because of the 5-bar warm-up,
the volatility layer only does anything after a market has been watched for about
75 minutes (`--loop`).

**Refresh loop:** a pass *starts* every `LOOP_SECONDS` (10 s) on a fixed schedule, so
the cycle is 10 s whatever the pass takes (about 1.7 s live for the pilot's ~610 Kalshi
lines, mock odds). A pass that overruns starts the next one at once. Fair values are
stored only when they change, and each series' fee settings are re-read hourly.
**Vendor cost:** each NFL pass is one SportsGameOdds request, billed per game returned,
so 10 s × ~14 games is about 120,000 games a day. Check that against your plan.

### NFL first TD scorer (`KXNFLFIRSTTD`)

One Kalshi market per outcome: about 20 players, both D/STs ("HOU Texans D/ST"), and
"No Touchdown". Kalshi lists only likely scorers; if an unlisted player scores first,
every listed market resolves No.

- **Pricing:** books quote first TD yes-only, as a list. Each sharp book's whole field
  for the game is devigged (`pricing.devig_field`: power method by default, which
  takes more vig off longshots), then averaged across books. A book whose field sums
  to less than 1.05 is skipped, since it's missing outcomes. The vendor must group a
  game's outcomes with `MarketKey.event_id` and should include players Kalshi doesn't list.
- **Side and risk:** we bid **NO** on each outcome (selling the longshots retail buys
  at DK/FD). Only the first scorer's NO can lose, so a game's worst case is its single
  largest NO position. Each outcome may use `FIELD_OUTCOME_BUDGET_FRAC` (50%) of the
  event budget, which leaves room for inactive players settling at Kalshi's "fair
  market price".
- **Matching:** D/STs normalize to the team nickname ("Houston Texans Defense" →
  `dst texans`), initials match ("C.J." = "CJ"), and "No Touchdown" (present in every
  game) is matched inside its game via the game's other mapped outcomes.
- **Fees:** this series **charges maker fees** (`quadratic_with_maker_fees`). At typical
  NO prices of 85–95¢ that's about 0.1–0.25¢ a contract, already netted out.

### Limits: loss per game and quoting window

- **$2,000 per game**, 1% of the $200k bankroll (`quoting.Config`). All our orders on a
  game count together, across every line and market, because they can all lose at once.
  In first TD scorer only one NO can lose, so only the largest counts. Over the cap,
  every order shrinks by the same share. Why 1%: about a quarter-Kelly stake at a 2-4¢
  edge, and about 5,000 contracts, already half of what a typical EPL game's corners
  trade before kickoff. On the demo site, filled contracts count against it too.
- **Window:** quotes open 12 hours before kickoff and are pulled 2 minutes before it. The
  kickoff is the earlier of the odds vendor's and Kalshi's; with neither, never quoted.
  MLB props need +1¢ edge in the last 4 hours (lineup news). NFL props: see "NFL inactives".
- `--any-time` prices games outside the window too, for research only.

### Versus Kalshi's own book (`book.py`)

Every live pass compares each priced line with Kalshi's best bid and ask (they arrive
with the market list, so it costs no extra request) and logs it to `book_log`:

- **Position** of the order we'd post: `best` (first in line), `joins`, `behind`, or
  `crosses` (it would fill at once and make us a taker; order code must not send it).
- **Edge if first:** what we'd keep after fees by paying 1¢ more than the best order. It
  ignores FanDuel's price as a limit, so it shows where Kalshi itself leaves room.

What live data showed on Dec 24 2026:

| | NFL touchdowns (Texans at Eagles) | Corners (11 open EPL / La Liga games) |
|---|---|---|
| Bid-ask gap | 1¢ on every line | median 6¢ (2-11¢) |
| Room to be first in line | none | 53 of 55 lines have a gap of 3¢ or more |

Corners trade late: 940 contracts in total across those 55 lines days ahead, but a median
of about 20,600 per finished EPL game (80 games). In the 6 latest EPL games a median of
about 9,300 traded before kickoff (estimated as 2 hours before the market closed), mostly
in the last 6 hours.

### Matching (`mapping.py`, `team_aliases.py`)

- Matchups are split into teams. Each side is normalized (accents, punctuation, club
  tokens like FC/AS/Calcio, and numbers like "05" are dropped) and then aliased, and
  home/away order is ignored. So Kalshi's "Bilbao vs Espanyol" matches "Athletic Club
  v RCD Espanyol". Add aliases to `team_aliases.py` when real mismatches show up.
- **Dates:** Kalshi files games under their **US Eastern** date. A vendor adapter must
  set `game_date = mapping.kalshi_game_date(start_utc)`, not the UTC date. If it
  doesn't, the UNMATCHED list says "vendor dates in UTC?".
- **Ambiguity:** if two markets normalize to the same key (an MLB doubleheader), both
  stay UNMATCHED rather than risk the wrong game. Resolve them with `overrides.csv`.

Reviewing this for someone? Start with `FRIEND-REVIEW.md`.

What it does: devigs Pinnacle/Circa/BookMaker (mock feed), builds weighted consensus fair value, computes the one-way quote band (counterparty must beat DK/FD by ≥1¢ AND we keep ≥2¢ edge vs fair), sizes from the $200k bankroll ($2,000 worst case per game), and prints dry-run orders.

## Files

- `pricing.py` — devig (multiplicative + power), consensus, isotonic ladder smoothing
- `ladders.py` — NFL yardage ladders: lognormal fitted to the sharp lines prices every Kalshi rung
- `pricing.py` also devigs one-sided multi-outcome fields (`devig_field`, `field_consensus`) for first TD scorer
- `scout.py` — studies finished games: which Kalshi series pay whoever rests at the top
- `stream.py` — live order books over Kalshi's WebSocket (optional; REST takes over when it's off)
- `volatility.py` — per-market regime from recorded fair values: Chaikin spike → pull, ATR (trending) or Bollinger (ranging) → extra edge
- `book.py` — our price vs Kalshi's best bid/ask: position in line, edge if first
- `fees.py` — Kalshi fee math; edges and sizing are measured **after** fees (see below)
- `quoting.py` — quote band + bankroll sizing + outlier guards: no quote if edge > 8¢ (`max_edge`) or the sharps disagree by > 4¢ (`max_sharp_spread`); `Config` holds all knobs
- `mapping.py` — Kalshi↔vendor ticker matching: normalize → exact → fuzzy → overrides.csv; unmatched and ambiguous lines never trade
- `team_aliases.py` — team-name aliases (Kalshi's short names ↔ common sportsbook names)
- `vendor_adapter.py` — vendor interface + mock; `ODDS_VENDOR` picks the adapter
- `sgo_adapter.py` — SportsGameOdds adapter (real odds feed)
- `config.yaml` — every setting of the any-sport engine; `settings.py` checks it and refuses typos
- `universal.py` — any-sport planner: Kalshi listings + odds feed → orders; matching, final price checks
- `oracle.py` — any-sport odds reading: devig, book weights, bad-print filter
- `dists.py` — prices lines no sportsbook quotes (normal, Student t, lognormal, Poisson, negative binomial)
- `states.py` — what each game may do now: active, lineup caution, news, stale odds, closed
- `capital.py` — a game's true worst case, and which lines get full size
- `tape.py` / `replay.py` — records whole sessions; runs them again with other settings
- `markout.py` — how fills aged, why orders came down
- `recorder.py` — saves raw prices from paper runs; `alerts.py` — phone alert if the bot stops;
  `webhooks.py` — messages to Discord, Slack or Telegram
- `audit.py` / `run_phase1.py` — coverage + band-frequency study into SQLite, with a two-part pass/fail gate report (events/day + quotable)
- `config.py` — keys, series tickers, books, thresholds (env-var overridable)
- `mock_feed.py` — mock sharp + DK/FD odds for `main.py`
- `kalshi_client.py` — signed order client, demo site only
- `order_manager.py` — keeps resting orders matching the prices we want; tracks fills
- `run_demo.py` — the demo-site bot: loop, stop conditions, cancel-all
- `paper.py` — paper trading on real market data: simulated fills, profit log, report
- `guard.py` — news protection: what pauses a game, and the account-wide limits
- `top_of_book.py` — moves each order to the front of the line, within its price range
- `kalshi_only.py` — prices soccer from Kalshi alone (`--kalshi-only`, paper trading only)
- `practice.py` — made-up FanDuel corners odds for exercising the order code
- `kalshi_markets.py` — live Kalshi market discovery (public, read-only) → `MarketKey`s
- `main.py` — the demo
- `CHECKLIST.md` — 100 questions about the strategy, risk and live system, answered, with the gaps
- `FRIEND-REVIEW.md` — review packet: decisions to critique + questions for experienced operators

## Fees

Kalshi charges `rate × multiplier × P × (1 − P)` per contract, rounded up to the cent
per order. Takers pay 0.07; makers pay 0.0175, but **only on series whose fee type is
`quadratic_with_maker_fees`**. Plain `quadratic` series charge resting orders nothing.

- `min_edge` (2¢) is enforced after the fee, and per-contract worst-case loss = price + fee.
- `--live` reads each series' `fee_type` / `fee_multiplier` and applies event overrides
  (seen live: a `KXMLBHR` event overrode the series' ×0.5 to ×1).
- Without real fee data (the mock, `main.py`, a failed lookup) the bot assumes the worst
  case: maker fees on, ×1. That's why the mock reads 62% quotable, not 88%. 2 of 3 mock HR
  props don't clear 2¢ once a maker fee is charged.
- As of Nov 2026 every series in `config.KALSHI_SERIES` is plain `quadratic`, so resting
  quotes pay no fee. Rates are from public fee guides; Kalshi's fee schedule is the
  source of truth.

## Placing orders on Kalshi's demo site (`run_demo.py`)

Mock money only. The demo host is a constant and no setting points it at real money;
Kalshi's demo and production keys are separate too.

```
python run_demo.py --dry --practice     # what it would do: no key, sends nothing
python run_demo.py --practice           # places and manages corners orders on the demo site
python run_demo.py --practice --nfl     # the same on NFL anytime touchdowns
python run_demo.py                      # real odds (ODDS_VENDOR=sportsgameodds)
```

**Setup:** make an account at https://demo.kalshi.co, create an API key in its account
settings, and save the private key as `kalshi_demo.key` in this folder (git ignores
`*.key`). Then `pip install cryptography` and set `KALSHI_DEMO_KEY_ID`
(`KALSHI_DEMO_KEY_PATH` if the file is elsewhere). For a first run, add
`--max 5 --passes 3`.

**Practice odds** are made up from Kalshi's own production prices plus typical vig, because
the free odds plan has no EPL or La Liga and real NFL touchdown odds leave no 2¢ edge
(`--nfl` also assumes 25% juice instead of the measured 8%, in practice mode only). They exercise the
order code and say nothing about profit. With real odds, every pass bills the odds plan for each game it returns.

**Each pass** reads what's resting and filled, prices the lines, then cancels what's wrong
and places what's missing. An order already at the right price is left alone, and a
smaller size is a decrease, so it keeps its place in line.

**NFL player markets** (`--nfl`): touchdowns 1+, 2+ and 3+, receptions, receiving yards and
rushing yards, always selling the over (buying NO). First touchdown is read too, but never
leaves enough edge to post.
- FanDuel's price must be for exactly Kalshi's number: "4+ catches" is FanDuel's over 3.5.
- If FanDuel has both sides, the vig comes off both. Most rungs are over-only, and FanDuel pads
  longshots most: against Kalshi's middle, 1.07x on likely outcomes, 1.11x near 25%, 1.23x near
  15%, 1.45x near 6% (191 lines, one game). We take off a little less (`FD_CURVE`), since
  assuming too much padding makes us overpay. 1+ touchdowns keep their own measured 8%.
- One game now has about 200 lines worth posting and $2,000 to cover them. The money goes where
  each dollar should earn most: edge (half ours, half what that bet type really paid) times
  likely fills (5% of what the line has traded). At most a quarter of it rides on one player,
  whose lines win and lose together.

**Soccer** (`--soccer`): anytime goalscorers (1+, 2+ and 3+ goals) and total corners in the
Premier League, La Liga, Champions League, Serie A, Bundesliga and Ligue 1, plus MLS
goalscorers. Always selling the over.
- **Goalscorers open late.** Kalshi lists them about an hour before kickoff (75 games checked),
  after the lineups are out. Start the bot earlier and it picks them up within about two minutes.
- Priced like the NFL player lines: half Kalshi's middle price, half FanDuel's at exactly the same
  number. FanDuel's padding on goalscorers hasn't been measured, so it uses the NFL curve.
- A player who never comes on settles at the price before kickoff, not at zero.
- Goalscorers and corners in one game share its $2,000. A price jump on a scorer pauses that player.
- **`--kalshi-only`** (paper only) needs no odds plan: fair value is Kalshi's own middle price, and
  the bot only posts where the gap between buyers and sellers pays 0.25¢. Nothing warns it when
  Kalshi itself is wrong, so use real odds once the plan has the league.

What sellers of the over kept in the last hour before kickoff, against the last price before it
(`scout.py`, games to Dec 29, 2026):

| Market | Games | Kept per contract | Likely range |
|---|---|---|---|
| Premier League goalscorers | 39 | +0.30¢ | +0.17 to +0.45 |
| ...priced under 5¢ | 40 | +0.66¢ | +0.43 to +0.89 |
| ...5 to 15¢ | 40 | +0.57¢ | +0.31 to +0.90 |
| ...15 to 30¢ | 40 | +0.16¢ | -0.12 to +0.51 |
| ...30¢ and up | 27 | -0.05¢ | -0.34 to +0.27 |
| La Liga goalscorers | 26 | +0.07¢ | unproven |
| La Liga corners | 40 | +0.38¢ | +0.06 to +0.69 |
| Premier League corners | 40 | +0.02¢ | -0.31 to +0.42 |

The price bands are for 1+ goal, and were looked at after the fact, but La Liga
agrees: +0.50¢ under 15¢ over 26 games (+0.17 to +0.79). So the money goes to longshots first (`GOAL_EDGE`), but
each one ties up 85 to 98¢ to earn about half a cent, and one that scores loses all of it.

**Holding more costs more.** Each contract held on a player (or a corners game) raises the edge
we ask for on the rest by p × (1 − p) ÷ bankroll: Avellaneda-Stoikov's inventory shift, with the
caution of someone growing a bankroll. At 5,000 contracts on a coin flip that's 0.6¢.

**Live order books** (`stream.py`). With a key and `pip install websockets`, Kalshi pushes every
book change and the bot reacts within about half a second instead of two. The demo site uses the
demo key. `--paper` needs a key from kalshi.com: make it **read-only**, then set
`KALSHI_READ_KEY_ID` and `KALSHI_READ_KEY_PATH`. It can only receive. If a message is missed or
nothing is heard for 5 seconds, the bot goes back to asking every 2 seconds until it reconnects.

**Staying first in line** (`top_of_book.py`): every 2 seconds between passes the bot
re-reads the full order books and moves each order to 1¢ above the best competing bid.
- **Every order is at the top or not there at all.** If being first would cost too much,
  the line is left out; nothing ever waits behind someone else.
- **NFL player markets: fair value is half Kalshi's middle price, half FanDuel's** (juice
  removed), refreshed every 2 seconds, and it bids up to 0.25¢ under that after fees. No
  order if the two are more than 3¢ apart. If Kalshi has no clear middle, FanDuel alone
  with 1¢ of edge.
- Other markets: FanDuel alone, 1¢ of edge after fees. `--min-edge` changes both; the
  research tools still use 2¢. No order bids below the normal price (FanDuel, + 3 points
  on corners).
- It goes 1¢ ahead only if that still leaves the edge above; otherwise it ties for first.
- Bids that add up to under 25 contracts, or a tenth of our order, don't count as
  competition. Before, a rival with one contract could walk us from 40¢ to 48¢.
- **Stake follows edge** at the price it actually bids. NFL: full size at 1¢, never
  under half. Other markets: full size at 3¢, a third at 1¢. The $2,000 a game is split only
  among the lines it posts.
- **It keeps its place in line.** An order already at the top stays through a 0.25¢ dip in
  edge, because a new order starts at the back.
- It ties the best bid when buyers and sellers are only 1¢ apart: 1¢ more would trade at once.
- It removes its own orders from the book first, so it never outbids itself, and comes
  back down when rivals leave. A higher price buys fewer contracts, never more risk.

**NFL inactives.** Teams name who isn't playing 90 minutes before kickoff. Player props need
1¢ more edge until 100 minutes before, have no orders at all from 100 to 60 minutes before
(orders expire by themselves at the 100-minute mark), and use the normal floor after that.

**News protection** (`guard.py`), checked every 2 seconds. A game is pulled, all its orders
in one request, when any of these happens:
- Kalshi's price on one of our lines moves 6¢ within 5 minutes, or 3¢ on three different
  players. A single 3¢ move, or real bids vanishing, stops only that player's lines (on corners,
  the game). On Dec 28 one receiver set off all 19 of the 3¢ alarms in 284 lines; pausing the
  whole game for him would have cost 23 of the last 58 minutes.
  Our own orders and bids under 20 contracts are ignored. Tested on the last 12 hours
  before kickoff for 84 busy touchdown lines (Dec 26–28): 3 alarms, all real moves, none on
  the other 81. One line ran from 36¢ to 59¢ about 80 minutes before kickoff.
- The sportsbooks' fair price moves that much between passes, or they take down half the
  game's lines.
- 8 lines (or 40% of the lines we have up, if more), or $800, fill in one game within 60 seconds.
- Kalshi's own fill limit trips (an *order group*: Kalshi cancels the rest by itself when
  too many contracts fill within 15 seconds; 3 on the demo site), or it pauses the market.

The game comes back after 60 seconds, but only on odds confirmed after the alarm. Separately,
orders resting on odds older than 90 seconds are pulled (`MAX_QUOTE_AGE_S`; set 15 on a paid
plan with a 10-second loop), and a line isn't quoted if DraftKings' fair price is more than
4¢ from FanDuel's.

**Sharp books:** when the odds plan includes Pinnacle, Circa or BookMaker and one has a fresh
two-sided price on a line, fair value is their weighted price (50/30/20) with the vig taken
off by the power method, and FanDuel only sets the price to beat. Otherwise FanDuel stands
alone with the vig split evenly. The power method on FanDuel's own price would move fair
value by up to 2¢ (over -300/+230: 71.2% becomes 73.0%), which changes which corners lines
post, so it's left for the results to decide.

**Safety rules**
- Everything held and resting, over all games, stays under 80% of the account (20% reserve).
- Every order is `post_only`: Kalshi rejects it rather than let it fill at once. We also
  skip it ourselves if it would cross the demo book.
- Every order expires by itself after 10 minutes, or at the kickoff pull if sooner. That
  covers a crash or a lost connection.
- Fills count against the $2,000 per game and shrink the next order. They're kept in
  `demo_orders.sqlite`, so a restart remembers them.
- If a new order gets no clear reply, that market waits until Kalshi shows what happened.
- Only orders the bot placed are touched (`client_order_id` starts with `kb-`).
- Only one copy can trade an account on one computer: two would cancel each other's orders.
- It cancels everything and stops on Ctrl-C, a file called `STOP`, 3 failed passes in a
  row, or equity down 3% ($6,000) on the day
  (US Eastern; restarting the bot doesn't reset it). It also goes flat after any failed pass.

**Limits:** demo prices and fills aren't like the real site's, and its corners books are
empty, so expect few fills there; its NFL touchdown books are busy. In first TD scorer, resting orders are added up against the cap
even though only one can lose, so fewer rest than the pricing allows.

## Paper trading (`run_demo.py --paper`)

The same bot on Kalshi's **real** market data, with a pretend $200,000. No key, and nothing
is sent: `paper.py` stands in for Kalshi's order API and only reads public data.

```bash
ODDS_VENDOR=sportsgameodds python run_demo.py --paper --nfl     # real odds
ODDS_VENDOR=sportsgameodds SGO_MAX_GAMES=100000 python run_demo.py --paper --soccer
python run_demo.py --paper --soccer --kalshi-only               # no odds plan needed
python run_demo.py --report                                     # results so far
```

**When an order fills:** only when real people traded there while it was resting. A trade at
a worse price than ours would have hit us first. A trade at our price counts only after
everyone already in line when we joined. Trades that happened just before a cancel still
count, since those are the ones news causes. Checked on 318 real trades from Giants at Lions
(Dec 28): 40 random orders all matched a separate calculation.

**What's recorded per fill** (`paper.sqlite`): price, fee, the sportsbooks' fair value at the
time, Kalshi's middle price 1, 5 and 30 minutes later and just before the kickoff pull, the
last fair value before the pull, and the final result once Kalshi settles it.

**Ready for real money?** The report answers this itself: yes only when fills beat Kalshi's
last price before kickoff, after fees, by more than luck, over at least 30 games.

**What history says** (Dec 30, 2026): 205,000 real Kalshi touchdown trades from 91 games in
November and December.
- Kalshi's middle price just before kickoff predicted who scored as well as FanDuel's closing
  price. So the money is in being paid the gap between buyers and sellers.
- Sellers at the top of the book in the last hour kept about 0.4¢ a contract against the last
  middle price. The gap itself paid them about 0.45¢, so better-informed buyers cost little.
- Half and half, 0.25¢: about 2,200 contracts and $9 a game. FanDuel alone, 1¢: 1,400 and
  $7.50. The rule was picked on games before Dec 13; after it the two made about the same
  money, and the new one bought about 43% more contracts.
- By final results, both are lost in luck: -$17 a game, give or take $64.
- It assumes we get 15% of the trades when tied, and it uses FanDuel's closing price, which we
  wouldn't quite have had.

**Which bet types pay** (`python scout.py --report`, after `python scout.py KXNFLREC ...`): real
trades in the last hour of the newest 32 games, against the last price before kickoff. "Sell
over" is this bot's side.

| Bet type | Sell over, a contract | Likely range | Verdict |
|---|---|---|---|
| Receptions | +0.66¢ | +0.40 to +1.04 | pays |
| Rushing yards | +0.42¢ | -0.24 to +0.86 | unproven |
| Receiving yards | +0.32¢ | -0.20 to +0.77 | unproven |
| Touchdowns (1+, 2+, 3+) | 0.00¢ | -0.14 to +0.13 | unproven |

This is everyone who sold the over, not just lines our prices would have picked. It is
less kind to touchdowns than the 91-game study above (0.4¢), which kept only lines FanDuel also
priced. We haven't tracked down the whole difference, so trust the lower number. Money goes
first to the bet types that paid (`MEASURED_EDGE`).

**It drops what doesn't work.** After 10 games, a bet type whose own paper fills can't beat
Kalshi's last pre-game price by 0.2¢, even at the lucky end, stops trading
(`QUIT_GAMES`, `QUIT_EDGE`). The report lists every bet type separately.

**Reading the report:** the edge lines settle down long before the profit does. A positive
edge that turns negative within minutes means people fill us just before the price moves.
The report gives no verdict on profit until 30 games have settled.

**Changing a setting starts a new test.** Results are filed under a code made from every setting
that matters (`POLICY_SETTINGS`), so old and new rules never blend. Cancels take half a second
to land, and trades in that time still fill us.

**Limits:** it can't know how others would react to our orders, and it learns of a fill up to
about 10 seconds late (20 when many lines trade at once). With `--practice` odds it says nothing
about profit.

## Any sport (`run_demo.py --universal`)

```bash
pip install pyyaml
SGO_MAX_GAMES=100000 python run_demo.py --universal --leagues NFL,NBA
```

One engine for every market in `config.yaml`: 39 Kalshi series over NFL, NBA, NHL, college football
and basketball, MLB, the Premier League and La Liga. Winners, spreads, totals, team totals, player
lines. Adding a market is one line there, no code. Leave out `--leagues` for all of them. Paper only:
`execution.mode` in `config.yaml` accepts `shadow` (real prices, pretend orders) and nothing else.
It doesn't touch `--nfl` or `--soccer`, and its results are filed apart from theirs.

**Fair value.** Each book's padding comes off with the power method, two-way or three-way, then the
books are averaged by weight (Pinnacle and Circa most, once the odds plan has them). A line nobody
quotes comes from a curve through the ones that are, bent to pass through every quote, with an extra
0.5¢ of edge. Kinds where that missed by over 1¢ on real odds are quoted lines only. Half of fair
value is Kalshi's own middle price, as in the other modes.

**What we ask for:** at least fee + 0.5¢ target + 0.5¢ for being picked off, more when holding more
in that game, times the band for time to kickoff.

| State | When | Orders |
|---|---|---|
| ACTIVE | normally | full; over 12 hours out, twice the edge and a third of the size |
| LINEUP_CAUTION | 75 to 15 minutes before (football: 100 to 60) | 1.5 times the edge, half size (football: none) |
| NEWS_SUSPENDED | sharp books take down a third of their prices, or a whole main market, or the game | none until 3 normal reads in a row |
| STALE_HALTED | the odds feed fails or takes over 20s | none until it answers, then the usual minute's pause |
| PRE_MATCH_CLOSED | 2 minutes before the start, or the feed says it started | none, ever again |

Also: a sharp price moving 1.5¢ in two minutes pulls that market for one read. One sharp book over 4¢
from the others stops that market. The start is the earliest time any source gives: on Dec 30 Kalshi
listed every Premier League goal total an hour late.

**Checked Dec 30 on real listings and odds** (47 games). Our prices against Kalshi's middle: typically
0.5 to 1.5¢ apart in all 24 series, and 26 of 2,475 lines over 5¢, nearly all NBA player lines. With the
odds feed cut mid-run, all 127 paper orders were gone before the pass ended.

**What it costs in odds.** Each game counts each time it's read. NBA and NHL that night were 19 games,
about 1,100 an hour: the free plan's 2,500 a month last two hours. It needs the paid plan.

**Not proven:** that these markets pay whoever rests in line. Only the NFL and soccer lines above were
studied (`scout.py`). Selling a position back to cut risk isn't built: exposure is held down by asking
for more edge and by the per-game limit.

### When an order moves (`execution:`)
| Fair value | Our order |
|---|---|
| fell 1¢ or more since we placed it | must earn its full edge again, or it's cancelled at the next check |
| rose by up to 1¢, tied for best | stays: its place in line is worth more than the cent |
| rose by more, or someone outbid us | moves to 1¢ above the best rival if there's room |

An order that still earns its full edge after a fall isn't cancelled: placing it again at the same
price would only lose its place. An order isn't replaced by a bigger one either, unless it's too small
for the fills we can hope for. That, and a fix for lines being cancelled and placed again after a pause,
took the same 14 minutes of NBA and NHL from 1,754 orders to 1,119 in replay, with the same 2 fills. No order ever rests with under 0.25¢ after fees, and every order is
sent post-only, so it can't fill at once as a taker.

### Where the money goes (`capital:`, `capital.py`)
- **One game can cost at most $2,000**, whatever happens. Positions that can't all lose together count
  once: NO on both teams for $1.10 can only lose 10¢. Unfilled orders always count in full.
- **All games together: at most $160,000** in orders and positions.
- **Busy lines get full size, quiet ones a quarter.** The score is contracts traded an hour × cents we'd
  keep × how many sharp books stand behind the price. It changes sizes, never prices.
- **Freed cash.** Kalshi gives cash back early only for markets it marks as mutually exclusive: who wins.
  Not for spreads, totals or player lines (checked Dec 30). It must be switched on in your Kalshi
  account before your first order in a game. Until then keep `collateral_return: false`; the bot
  frees room under the $2,000 limit either way, but not room under the $160,000 one.

## Run a session again (`replay.py`)
Every paper run records itself to `tapes/`: odds, listings, order books, trades, outages.
```bash
python replay.py
python replay.py tapes/FILE --set pricing.target_edge_cents=0.25 --set safety.cutoff_s=900
```
The first lists what's recorded. The second runs the session as it was and once more per `--set`, side
by side: profit, fill rate, and how far prices moved against us after fills. Pairs after one `--set` go
together. It's the real bot on the recorded clock and network, so the same tape and settings always give
the same answer, and nothing is seen before its time. The first replay of a tape asks Kalshi for the
public trades of every line that traded in that window (a few minutes for a big one), and for results.

**Checked Dec 30 against real sessions.** Soccer, 35 lines: the replay placed the same 35 orders at the
same prices. NBA and NHL, first 10 minutes: 1,442 orders against 1,404 live, and the reasons they came
down agree within 7% for the three big ones. Of the two lines that filled live, the replay filled one
(71 of 76 contracts) and missed the other (41 contracts). So compare a replay with another replay, not with the live run.

It can't know how others would have reacted to different orders. Lines we weren't following have only
Kalshi's best prices on tape, not the full book. Try settings on some sessions and check them on others:
with a few games, the best-looking setting is mostly luck. 14 minutes of NBA and NHL took 2.4 MB; delete old
files whenever you like. `TAPE_DIR=off` records none.

## Were they good fills? (`markout.py`)
```bash
python markout.py
```
For every paper fill: the edge we thought we had, what was left of it 1, 5 and 30 minutes later and at
kickoff, by sport, market type, time to kickoff, and number of sharp books. Then why orders came down
(STEAM_MOVE, NEWS_SUSPENDED, STALE_FEED, PRE_MATCH_CUTOFF, TOXIC_QUOTE, OUTBID...) and every state games
went through. If the edge fades after fills, the people filling us know more than we do. Fills are in
`paper.sqlite`, orders and states in `paper_orders.sqlite`.

## Messages to Discord, Slack or Telegram (`webhooks.py`)
Put one webhook address per line in a file called `webhooks.txt` in this folder, then:
```bash
python webhooks.py
```
That sends a test. The bot then tells you when games are pulled, a key is refused, one game is down
$1,000, or it stopped by itself, plus the day's result. At most one message per kind of trouble in 10
minutes and 20 an hour. An address is a password: git ignores the file, and it doesn't belong in
`config.yaml`. This doesn't replace the phone alert below: it can't reach you if the Mac is off.

## Saved prices (`recorder.py`)
Paper runs save every raw price they see to `market_data.sqlite`: Kalshi's best prices for every
line, full order books for the lines worth quoting, and nine sportsbooks' odds where your plan
has them. Only changes are written. The file stops growing at 5 GB. `python recorder.py` shows what's there. `RECORD_FILE=off` turns it off.

## Phone alert if the bot stops (`alerts.py`)
```
python alerts.py
```
That walks you through it once: install the free ntfy app, add the channel it shows, get a test
message. From then on, if the bot goes quiet for 8 minutes for any reason (crash, sleep, no
internet) your phone gets an urgent message. The message waits at ntfy, not on the Mac, so it
arrives even if the Mac is off. If the bot stops itself, it says why. Ctrl-C sends nothing.
Anyone who knows the channel name can read the messages, so it stays in `alert_channel.txt`,
which git ignores.

## A full Sunday
Measured Dec 30 on Jan 3's real listings, odds and books (12 games, 2,826 lines, 573 worth
quoting, about 160 orders), with a stand-in for Kalshi that answers in 0.16s:

| | Before | Now |
|---|---|---|
| Time between checks of our place in line | 5.5s | 3.5s |
| Order book requests a minute | 108 | 45 |
| Pricing pass, computing time | 3.4s | 0.9s |

Lines with an order are checked every time; the others take turns, so each is seen about every
10 seconds. With live order books (a read-only Kalshi key) none of this applies.

## Not built yet

Quoting both sides (tested: about $5 a game more, no smaller swings), several price levels per
line (nothing may wait behind the top), in-play quoting (the odds feed is 30 to 90 seconds old), selling a position back, a
faster loop than the odds plan allows, and any real-money trading.
