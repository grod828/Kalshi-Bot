"""Single place for keys, endpoints, and strategy knobs.
Everything your friends might want to tweak lives here or in quoting.Config."""
import os

# ---- Kalshi ----
# Order placing is demo-only (kalshi_client.DEMO_HOST). Your private key stays in a
# file on your own machine; never commit it (.gitignore covers *.pem and *.key).
KALSHI_DEMO_KEY_ID = os.getenv("KALSHI_DEMO_KEY_ID", "")
KALSHI_DEMO_KEY_PATH = os.getenv("KALSHI_DEMO_KEY_PATH", "kalshi_demo.key")

# Where Phase 1 gets its Kalshi market list: "mock" (fixture, offline) or
# "live" (public GET /events — read-only, no key, places nothing).
KALSHI_MARKETS = os.getenv("KALSHI_MARKETS", "mock")
# Which exchange to read market data from. Separate from KALSHI_ENV (orders):
# coverage only means something against prod's real listings.
KALSHI_DATA_ENV = os.getenv("KALSHI_DATA_ENV", "prod")   # "prod" | "demo"

# Series tickers to scan (verified against GET /series, Nov 2026).
# Total-corners series only; Kalshi's *TCORNERS series are team corners.
ALL_SERIES = {
    "mlb_hr": ["KXMLBHR"],            # "Pro Baseball Home Runs" (empty in offseason)
    "corners": ["KXEPLCORNERS", "KXUCLCORNERS", "KXLALIGACORNERS",
                "KXSERIEACORNERS", "KXBUNDESLIGACORNERS", "KXLIGUE1CORNERS"],
    "nfl_rush_yds": ["KXNFLRSHYDS"],  # "Jonathan Taylor: 25+ rushing yards" ladders
    "nfl_rec_yds": ["KXNFLRECYDS"],   # receiving yards ladders
    "nfl_first_td": ["KXNFLFIRSTTD"], # first TD scorer: one market per player/D-ST/No TD
    "nfl_attd": ["KXNFLTD"],          # anytime TD: "Nico Collins: 1+ touchdowns" (1+ only)
    "nfl_multi_td": ["KXNFLTD"],      # the same series' 2+ and 3+ touchdown lines
    "nfl_rec": ["KXNFLREC"],          # "Sam LaPorta: 4+ receptions" ladders
    # Anytime goalscorer: "Bukayo Saka: 1+ goals". Kalshi lists these only about an hour
    # before kickoff (75 games, Dec 2026), so the starting lineups are already out.
    "soccer_goal": ["KXEPLGOAL", "KXLALIGAGOAL", "KXUCLGOAL", "KXSERIEAGOAL",
                    "KXBUNDESLIGAGOAL", "KXLIGUE1GOAL", "KXMLSGOAL"],
}
ALL_SERIES["soccer_multi_goal"] = ALL_SERIES["soccer_goal"]      # the same series' 2+ and 3+ lines
# The pilot (Dec 2026): soccer total corners only: we SELL the over with resting
# NO bids on "9+ corners"; Kalshi users buying the over (YES) fill them. We win
# if it goes under, and never take liquidity.
# KALSHI_MARKET_SET=all brings back the NFL markets and MLB HR.
PILOT_TYPES = ("corners",)
NFL_TYPES = ("nfl_first_td", "nfl_attd", "nfl_multi_td", "nfl_rec", "nfl_rec_yds", "nfl_rush_yds")
SOCCER_TYPES = ("corners", "soccer_goal", "soccer_multi_goal")
GOAL_TYPES = {"soccer_goal", "soccer_multi_goal"}
# Series where each line belongs to one player: news about them pauses only their lines
PLAYER_SERIES = {s for t in NFL_TYPES + tuple(GOAL_TYPES) for s in ALL_SERIES[t]}
KALSHI_MARKET_SET = os.getenv("KALSHI_MARKET_SET", "pilot")      # "pilot" | "nfl" | "soccer" | "all"
KALSHI_SERIES = (ALL_SERIES if KALSHI_MARKET_SET == "all"
                 else {t: ALL_SERIES[t] for t in
                       {"nfl": NFL_TYPES, "soccer": SOCCER_TYPES}.get(KALSHI_MARKET_SET, PILOT_TYPES)})
# Only games on today's US Eastern date (run_phase1.py --today). Also limits what
# the odds vendor returns, and so what it bills.
TODAY_ONLY = os.getenv("TODAY_ONLY", "") == "1"
# Ask the odds vendor only for games starting within this many hours (None: all listed).
# run_demo.py sets it to its quoting window, so games we can't quote yet aren't billed.
VENDOR_HOURS_AHEAD = None

# Which side we bid, per market type (one-way). Yardage: we sell the
# milestone overs retail likes (bid NO), like holding "under 40 yards".
QUOTE_SIDE = {"mlb_hr": "yes", "corners": "no",
              "nfl_rush_yds": "no", "nfl_rec_yds": "no", "nfl_first_td": "no",
              "nfl_attd": "no", "nfl_multi_td": "no", "nfl_rec": "no",
              "soccer_goal": "no", "soccer_multi_goal": "no"}

# ---- FanDuel-priced markets ----
# Fair value from FanDuel instead of the sharp consensus:
#   FD_TWO_SIDED types: FanDuel's own over/under at that line, vig removed
#                       (corners; a line without both sides is not priced)
#   others:             FanDuel's yes price / (1 + its juice): FD_JUICE, measured,
#                       or FD_ASSUMED_JUICE where nothing has been measured yet
FAIR_FROM_FANDUEL = {"nfl_first_td", "nfl_attd", "corners"}
FD_TWO_SIDED = {"corners"}
FD_ASSUMED_JUICE = 0.05
# Anytime TD, measured on Dec 30, 2026 from FanDuel's closing prices and who really scored:
# 13% on about 5,650 lines this season (90% range 8-18%), 9% on the 2,022 of them we could
# match to Kalshi (2-16%). Too high a number makes us overpay on every line at once, so we
# stay at the low end of what the data supports.
FD_JUICE = {"nfl_attd": 0.08}
# Player ladders (4+ catches, 50+ yards, 2+ touchdowns), when run_demo.py trades: FanDuel's
# price at exactly Kalshi's number. With an over and an under there, the vig comes off both.
# With only an over, FanDuel pads longshots most: against Kalshi's middle, 1.07x on likely
# outcomes, 1.11x near 25%, 1.23x near 15% and 1.45x near 6% (191 lines, Dec 31, 2026 game).
# fair = the lower of p ** FD_CURVE and p / FD_CURVE_MIN; set a little under what we measured,
# because assuming too much padding makes us overpay.
# Goalscorers use the same curve until we have FanDuel's soccer prices to measure it on.
FD_LADDER_TYPES = {"nfl_multi_td", "nfl_rec", "nfl_rec_yds", "nfl_rush_yds",
                   "soccer_goal", "soccer_multi_goal"}
FD_CURVE = 1.08
FD_CURVE_MIN = 1.06
# ...unless a sharp book (SHARP_BOOKS, weighted by pricing.DEFAULT_WEIGHTS: Pinnacle 50%,
# Circa 30%, Bookmaker 20%) has a fresh two-sided price on the line: then fair value is
# the sharp one, and FanDuel only sets what we must beat. Needs a plan with those books
# (Pinnacle and Circa: SportsGameOdds Pro, Dec 2026).
SHARP_FIRST = True
# How the vig comes off the sharp books' prices. "power" takes more off the longshot,
# where books hide most of it; "multiplicative" splits it evenly. FanDuel's own price,
# when it stands alone, still uses "multiplicative": power would flip which corners
# lines we post (see README), so that's a decision to make on results.
DEVIG = "power"
# Quote rule overrides per market type (quoting.Config fields). The min_edge floor
# is the same for every market: 2c, or TOP_MIN_EDGE when run_demo.py trades.
#   improvement       cents the Kalshi counterparty must beat FanDuel by
#   improvement_rel   share of FanDuel's price they must beat it by
#   improvement_odds  American-odds points they must beat it by (3: +100 -> +103)
QUOTE_RULES = {
    "nfl_first_td": {"improvement": 0.0},
    "nfl_attd": {"improvement": 0.0},
    "nfl_multi_td": {"improvement": 0.0},
    "nfl_rec": {"improvement": 0.0},
    "nfl_rec_yds": {"improvement": 0.0},
    "nfl_rush_yds": {"improvement": 0.0},
    "soccer_goal": {"improvement": 0.0},
    "soccer_multi_goal": {"improvement": 0.0},
    # corners: the Kalshi over-buyer gets FanDuel's OVER odds + 3 points
    # (FanDuel over +100 -> they get +103; we hold the under/NO at -103)
    "corners": {"improvement": 0.0, "improvement_odds": 3},
}

# ---- Field markets: exactly one outcome wins (first TD scorer) ----
FIELD_TYPES = {"nfl_first_td"}
FIELD_DEVIG = "power"            # "power" (more vig off longshots) | "multiplicative"
FIELD_MIN_OVERROUND = 1.05       # skip a book whose field sums lower: it's missing outcomes
# We bid NO on each outcome; only the first scorer's NO can lose, so a game's
# worst case is its single largest NO position. Each outcome may use this
# share of the event budget; < 1 leaves room for inactive players settling at
# Kalshi's "fair market price" instead of 0/1.
FIELD_OUTCOME_BUDGET_FRAC = 0.5

# ---- Player yardage ladders (ladders.py) ----
# Rungs are priced from a lognormal fitted to the player's sharp lines.
LADDER_TYPES = {"nfl_rush_yds", "nfl_rec_yds", "nfl_rec", "nfl_multi_td", "soccer_multi_goal"}
MULTI_TYPES = {"nfl_multi_td", "soccer_multi_goal"}      # their 1+ line is a type of its own
# Spread of ln(yards) used when sharps quote only ONE line for a player.
# PLACEHOLDERS: calibrate from settled results / multi-line sharp fits.
LADDER_SIGMA = {"nfl_rush_yds": 0.60, "nfl_rec_yds": 0.70}
LADDER_MAX_MODEL_SD = 1.0        # don't quote rungs > 1 model SD from a sharp line
LADDER_MODEL_EXTRA_EDGE = 0.01   # +1c min_edge on rungs priced by the model

# ---- Odds vendor ----
VENDOR = os.getenv("ODDS_VENDOR", "mock")               # "mock" | "sportsgameodds"
VENDOR_API_KEY = os.getenv("ODDS_VENDOR_KEY", "")
# SportsGameOdds base URL. Point it at a local mock (e.g. Prism serving the spec
# from SportsGameOdds' Python SDK, http://127.0.0.1:4010) to test without a key.
# Stop after this many games returned in one run: SGO bills per game, and the free
# plan allows 2,500 a month (and 10 requests a minute). Raise it on a paid plan.
SGO_MAX_GAMES = int(os.getenv("SGO_MAX_GAMES", "500"))
SGO_BASE_URL = os.getenv("SGO_BASE_URL", "https://api.sportsgameodds.com/v2")
SHARP_BOOKS = ["pinnacle", "circa", "bookmaker"]
RETAIL_BOOKS = ["draftkings", "fanduel"]
RECORD_BOOKS = ["betmgm", "caesars", "espnbet", "bovada"]        # saved for study, not used to price
# Odds older than this are never quoted, and orders resting on them are pulled. The free
# plan's odds are 6-12s old when fetched (measured Dec 30) and we fetch every 60s, so a
# healthy feed peaks near 75s. On a faster plan with a 10s loop, set this to 15.
MAX_QUOTE_AGE_S = int(os.getenv("MAX_QUOTE_AGE_S", "90"))

# ---- Quoting window (PRE-GAME ONLY — no in-play quoting) ----
QUOTE_OPEN_HOURS_BEFORE_START = 12   # start resting quotes this early
QUOTE_PULL_MIN_BEFORE_START = 2      # pull ALL quotes this early: a cushion for a slow
                                     # pass, so nothing is still resting at kickoff
# Lineup-risk window: MLB lineups drop ~2-4h pre-first-pitch; HR props are most
# exposed to informed flow right then. Options: widen min_edge, or pause/requote
# on lineup confirmation. Ask the friends which they do (see FRIEND-REVIEW.md).
LINEUP_RISK_WINDOW_H = 4
LINEUP_WINDOW_EXTRA_EDGE = 0.01      # +1c min_edge inside the risk window
LINEUP_RISK_TYPES = {"mlb_hr"}       # player props only; not whole-game corners
# NFL teams name their inactive players 90 minutes before kickoff. Until then our player
# props need the extra edge above; around it we have no orders at all; after it, the news
# is out and the normal floor applies.
INACTIVES_TYPES = set(NFL_TYPES)
INACTIVES_QUIET_MIN = (100, 60)      # out from this many minutes before kickoff, back at this

# ---- Demo order placing (order_manager.py, run_demo.py) ----
ORDER_PREFIX = "kb-"             # client_order_id prefix; we never touch other orders
ORDER_TTL_S = 600                # every order expires by itself after this, or at the
                                 # kickoff pull if sooner: covers a crash or lost connection
ORDER_RENEW_S = 120              # replace an order this close to its own expiry
DEMO_LOOP_SECONDS = 60           # full pricing pass; the free odds plan can't take a 10s loop
STREAM_GAP_S = 0.5               # with live order books: check as soon as one moves, this far apart
KALSHI_READ_KEY_ID = os.getenv("KALSHI_READ_KEY_ID", "")         # read-only key from kalshi.com, only for
KALSHI_READ_KEY_PATH = os.getenv("KALSHI_READ_KEY_PATH", "kalshi_read.key")     # live books in --paper
BOOK_SECONDS = 2                 # between passes: re-read Kalshi's books, stay first in line
# Every order is at the top of Kalshi's book or not there at all (top_of_book.py). To be
# first, run_demo.py bids down to this edge after fees, less than quoting.Config.min_edge's
# 2c. Why 1c: replaying this season's real touchdown trades from the last hour before
# kickoff (91 games, Dec 30, 2026), sellers with 0-1c of edge ended up 0.1c behind Kalshi's
# last price, and with 1c or more 0.1c or more ahead of it. --min-edge sets it.
TOP_MIN_EDGE = 0.01
# Anytime TD: fair value is this share of Kalshi's own middle price, the rest FanDuel's.
# Over 91 games (Nov-Dec 2026) both predicted who scored equally well, so the money is in
# being paid the gap between buyers and sellers, not in disagreeing with Kalshi. Picked on
# games before Dec 13 and checked on those after. Markets not listed: FanDuel only.
KALSHI_WEIGHT = {"nfl_attd": 0.5, "nfl_multi_td": 0.5, "nfl_rec": 0.5, "nfl_rec_yds": 0.5,
                 "nfl_rush_yds": 0.5, "soccer_goal": 0.5, "soccer_multi_goal": 0.5}
BLEND_MIN_EDGE = 0.0025          # least edge after fees against that blend (--min-edge)
BLEND_MAX_GAP = 0.03             # no order if Kalshi and FanDuel are further apart than this
BLEND_FULL_EDGE = 0.01           # full stake from here; never under half, so small moves in
                                 # the middle don't make us resize and lose our place
BLEND_HOLD_SLACK = 0.0025        # an order already in line may stay with this much less edge
# Bids that add up to less than this many contracts, or this share of our order, don't
# count as competition: a 1-contract bid could otherwise walk us up to our limit.
LEAD_MIN_CONTRACTS = 25
LEAD_MIN_SHARE = 0.10
# Stake grows with the edge after fees at the price we actually bid: full size from here,
# a third of it at a third of this edge, nothing at break-even.
FULL_SIZE_EDGE = 0.03
# With more good lines than the game's cap can cover, money goes where each dollar should earn
# most: edge times the contracts likely to fill, guessed as this share of what the line traded.
# Edge alone would pick quiet lines that never fill.
FILL_SHARE = 0.05
# Each contract we already hold on the same outcome makes the next one worth less to us: by
# p x (1 - p) / bankroll dollars. That is Avellaneda-Stoikov's inventory shift with the
# caution of someone maximizing long-run growth. 1 = that amount, 0 = off.
INVENTORY_AVERSION = 1.0
EVENT_CORRELATION = 0.0          # share of what we hold elsewhere in the same game that counts too
                                 # (--universal sets it from config.yaml, and the five below)
PENNY = True                     # bid 1c above the best rival when our limits allow; False: only match it
MIN_NET_EDGE = 0.0               # dollars a contract after fees: no order ever rests with less than this
TOXIC_TICKS = 0                  # fair value fell this many cents since we placed an order: it loses
                                 # the leeway orders in line get, and must earn our full edge. 0: off
MIN_LIFE_S = 0                   # no new order on odds that will be too old within this many seconds
HOLD_TICKS = 0                   # tied for best: keep our place in line until fair value has risen by
                                 # more than this many cents, instead of paying 1c more. 0: off
# What resting sellers of the over really kept, dollars a contract after fees, against the last
# pre-game price: scout.py, 32 games each to Dec 28, 2026. Averaged with our own edge to decide
# which lines get the money first; it never changes a price. Unlisted: our own edge alone.
MEASURED_EDGE = {"KXNFLREC": 0.0066, "KXNFLRSHYDS": 0.0042, "KXNFLRECYDS": 0.0032, "KXNFLTD": 0.0,
                 "KXEPLCORNERS": 0.0002, "KXLALIGACORNERS": 0.0038}
# Goalscorers: 0.30c overall in 39 Premier League games to Dec 29, 2026 (likely 0.17 to 0.45), but
# it was nearly all on longshots. (the over's price below this, dollars a contract). The other
# leagues borrow these; 26 La Liga games: 0.07c, unproven.
GOAL_EDGE = ((.15, 0.0055), (.30, 0.0016), (1.0, 0.0))
MEASURED_EDGE.update({s: GOAL_EDGE for s in ALL_SERIES["soccer_goal"]})
MIN_LINE_RISK = 40               # dollars: least put on a line we fund
MAX_PLAYER_SHARE = 0.25          # most of a game's cap resting or held on one player
LEAD_SLACK_CENTS = 1             # leading by this much more than needed isn't worth a reprice
MAX_FAILED_PASSES = 3            # failed passes in a row before the bot stops
MAX_DAILY_LOSS = 0.03            # stop if equity falls this far from the day's first reading
                                 # (US Eastern day; restarting the bot doesn't reset it)

# ---- News protection (guard.py): what pauses a game ----
# 3c in 5 minutes: over the last 12h before kickoff on 84 busy touchdown lines (Dec 26-28,
# 2026) it went off on 3, all real moves (one ran 36c to 59c), and never on the other 81.
# A 60s window missed one of the three.
NEWS_JUMP_CENTS = 3              # Kalshi's price moves this much...
NEWS_WINDOW_S = 300              # ...within this long: that PLAYER's lines come down
NEWS_GAME_JUMP_CENTS = 6         # a move this big, or jumps on this many players, stops the
NEWS_GAME_PLAYERS = 3            # whole game. On Dec 28 (Giants-Lions, 284 lines) one receiver
                                 # set off all 19 of the 3c alarms: pausing the game for those
                                 # would have cost 23 of the last 58 minutes; none moved 5c
NEWS_MIN_DEPTH = 20              # ignore bids until this many contracts add up: a tiny
                                 # order can't move our idea of the price, or scare us off
NEWS_MAX_GAP_CENTS = 10          # a wider bid-ask gap than this isn't a real price
NEWS_ODDS_MOVE = 0.03            # the sportsbooks' fair price moves 3c between passes
FILL_WINDOW_S = 60               # fills on this many lines, or for this share of the
FILL_LINES = 8                   # game's cap, inside the window: someone knows something.
                                 # At 3 lines, 91 replayed games were paused 34% of the last
                                 # hour, and the fills that followed were no worse than others
FILL_LINES_SHARE = 0.40          # ...or this share of the lines we have up, if that's more
FILL_BURST_FRAC = 0.40           # tested together with FILL_LINES = 8
NEWS_PAUSE_S = 60                # stay out at least this long, then wait for newer odds
STOP_FILE = "STOP"               # create this file to pull everything and stop

# ---- Phone alert if the bot stops (alerts.py; set up with: python alerts.py) ----
ALERT_CHANNEL = os.getenv("ALERT_CHANNEL", "")          # empty: use the file setup makes
ALERT_FILE = "alert_channel.txt"
ALERT_SERVER = os.getenv("ALERT_SERVER", "https://ntfy.sh")

# ---- Raw prices kept for later study (recorder.py), paper runs only ----
RECORD_FILE = os.getenv("RECORD_FILE", "market_data.sqlite")    # "off": keep nothing
TAPE_DIR = os.getenv("TAPE_DIR", "tapes")        # whole sessions, for replay.py; "off": none

# ---- Results and messages (markout.py, webhooks.py); --universal sets these from config.yaml ----
MARKOUT_MINUTES = (1, 5, 30)     # after a fill, look at the price again this much later
WEBHOOK_FILE = "webhooks.txt"    # one Discord, Slack or Telegram address per line. They're passwords:
                                 # the file stays out of GitHub. Or set WEBHOOK_URL
WEBHOOKS_ON = True
WEBHOOK_HOURLY = 20              # most messages in an hour
WEBHOOK_QUIET_MIN = 10           # least time between two messages about the same kind of thing
EVENT_LOSS_ALERT = 1000          # dollars lost in one game, settled or at Kalshi's current price
DAILY_SUMMARY = True

# ---- Refresh loop (run_phase1.py --loop) ----
# A pass STARTS every LOOP_SECONDS (fixed schedule, not sleep-after-pass).
# Each NFL pass = 1 vendor request returning every listed game; SportsGameOdds
# bills per game returned, so 10s x ~14 games is ~120k games/day.
LOOP_SECONDS = int(os.getenv("LOOP_SECONDS", "10"))
EMPTY_SERIES_S = 110             # a series with no games is looked at every other minute: Kalshi
                                 # turns away anyone who asks too fast, and soccer has 13 of them
SERIES_INFO_TTL_S = 3600         # re-read each series' fee settings hourly, not every pass

# ---- Volatility (volatility.py) ----
# Computed on OUR fair value, recorded every pass and cut into bars. Regime:
#   expanding: Chaikin Volatility >= VOL_CHAIKIN_SPIKE  -> pull (no quote)
#   trending:  efficiency ratio >= VOL_TREND_ER          -> +ATR_EDGE_MULT x ATR
#   ranging:   otherwise                                 -> +BOLL_EDGE_MULT x band half-width
# All PLACEHOLDERS: pre-game prop prices move in jumps; calibrate on logged data.
VOL_BAR_SECONDS = 900            # 15-minute bars
VOL_MIN_BARS = 5                 # fewer bars: "warming up", no adjustment
VOL_ER_BARS = 8                  # efficiency-ratio lookback
VOL_TREND_ER = 0.5
VOL_ATR_BARS = 8                 # Wilder ATR period
ATR_EDGE_MULT = 1.0
VOL_BOLL_BARS = 20               # Bollinger lookback (uses what exists, >= VOL_MIN_BARS)
VOL_BOLL_K = 2.0
BOLL_EDGE_MULT = 0.5             # half of the 2-sd half-width = 1 sd
VOL_CHAIKIN_EMA = 5              # EMA of bar high-low range
VOL_CHAIKIN_ROC = 5              # rate-of-change lookback, in bars
VOL_CHAIKIN_SPIKE = 50.0         # % rise in the range EMA that pulls quotes
VOL_CHAIKIN_MIN_RANGE = 0.005    # ...and only if that range EMA is >= 0.5c
VOL_MAX_EXTRA_EDGE = 0.03        # cap on the volatility add-on (3c)

# ---- Mapping ----
FUZZY_THRESHOLD = 0.82       # difflib ratio below this -> needs manual review
OVERRIDES_CSV = "overrides.csv"

# ---- Phase 1 gate: judged PER SPORT (both parts must pass for a sport) ----
SPORT_OF = {"mlb_hr": "mlb", "corners": "soccer",
            "nfl_rush_yds": "nfl", "nfl_rec_yds": "nfl", "nfl_first_td": "nfl",
            "nfl_attd": "nfl", "nfl_multi_td": "nfl", "nfl_rec": "nfl",
            "soccer_goal": "soccer", "soccer_multi_goal": "soccer"}
# Part 1: avg distinct games with >= 1 mapped line, per day or per week.
# Weeks run Tuesday-Monday (one NFL week Thu-Mon; one soccer round Fri-Mon).
# PLACEHOLDER thresholds; set them from what each sport can actually supply:
#   MLB ~15 games/day in season; NFL ~14-16 games/week; soccer EPL + La Liga
#   ~20 games/round (Kalshi corners listings, Nov 2026).
GATE_EVENTS = {"mlb": ("day", 10), "soccer": ("week", 20), "nfl": ("week", 10)}
GATE_MIN_QUOTABLE_FRAC = 0.30    # part 2: share of priced lines with a non-empty band

# ---- Audit ----
# Live and mock runs get separate DBs so fixture passes never pollute real stats.
AUDIT_DB = os.getenv("AUDIT_DB", "phase1_audit_live.sqlite" if KALSHI_MARKETS == "live"
                     else "phase1_audit.sqlite")

# --- scout.py: which series it studies, and how sure it must be ---
# Paper results are filed under a code made from these settings, so changing one starts a new
# test instead of blending into the old results. Raise POLICY when the trading logic changes.
POLICY = 1
POLICY_SETTINGS = (
    "POLICY", "VENDOR", "FD_JUICE", "FD_CURVE", "FD_CURVE_MIN", "SHARP_FIRST", "KALSHI_WEIGHT", "BLEND_MIN_EDGE",
    "BLEND_FULL_EDGE", "BLEND_MAX_GAP", "BLEND_HOLD_SLACK", "TOP_MIN_EDGE", "FULL_SIZE_EDGE", "FILL_SHARE",
    "INVENTORY_AVERSION", "MEASURED_EDGE", "MIN_LINE_RISK", "MAX_PLAYER_SHARE", "LEAD_MIN_CONTRACTS",
    "LEAD_MIN_SHARE", "LEAD_SLACK_CENTS", "MAX_QUOTE_AGE_S", "QUOTE_OPEN_HOURS_BEFORE_START",
    "QUOTE_PULL_MIN_BEFORE_START", "INACTIVES_QUIET_MIN", "LINEUP_WINDOW_EXTRA_EDGE", "NEWS_JUMP_CENTS",
    "NEWS_WINDOW_S", "NEWS_GAME_JUMP_CENTS", "NEWS_GAME_PLAYERS", "NEWS_ODDS_MOVE", "NEWS_PAUSE_S",
    "FILL_LINES", "FILL_LINES_SHARE", "FILL_BURST_FRAC", "FILL_WINDOW_S", "NFL_TYPES", "SOCCER_TYPES")
# A bet type stops trading in paper once its own fills say it isn't worth it: after this many
# games, even the lucky end of its edge over Kalshi's last pre-game price is under QUIT_EDGE.
QUIT_GAMES = 10                  # 0 turns this off
QUIT_EDGE = 0.002                # dollars a contract
SCOUT_SERIES = ["KXNFLTD", "KXNBAPTS", "KXNHLTOTAL"]
SCOUT_MIN_GAMES = 20             # fewer finished games than this proves nothing
SCOUT_LINES = 25                 # lines studied per game, drawn by lot
