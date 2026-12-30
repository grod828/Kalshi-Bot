# 100 questions, answered

Checked against the code and data on Dec 30, 2026. **OK** = built or measured. **PART** = partly.
**GAP** = missing. **N/A** = doesn't apply. The bot rests orders to buy NO ("sell the over") on NFL
player lines, before the game only, on paper or Kalshi's demo site.

## The test, fixed in advance

> Resting NO at the best price on NFL player lines before kickoff, our fills beat Kalshi's last
> pre-game middle price, after fees, averaged one vote per game.

- **PASS:** 30+ games and the average is above twice its standard error (`paper.verdict`).
- **FAIL:** 30+ games and it isn't.
- **KILL a bet type:** 10+ games and even the lucky end is under 0.2¢ (`QUIT_GAMES`, `QUIT_EDGE`).
- **Changed a setting?** Results get a new settings code and the count starts again at zero.

## Economics
| # | Status | Answer |
|---|---|---|
| 1 | OK | Spread. We sell slightly above the middle and hold to the result. No rebates, arbitrage or inside information. |
| 2 | OK | People buying overs now instead of waiting in line. They like "yes, he'll do it" bets and pay for speed. |
| 3 | PART | On touchdowns they have: 0.00¢ over 32 games. Receptions trade far less, so there's less to fight over. That's our explanation, not something we've proved. |
| 4 | PART | Receptions: 29 of 32 games positive, but all in one stretch, Dec 18 to 29. Could still be temporary. |
| 5 | PART | Receptions +0.66¢ a contract after fees, for everyone who sold the over. Resting orders pay no fee on these series. Our own number needs paper fills. |
| 6, 7 | OK | Rewards are left out completely. |
| 8, 9 | PART | At 15% of receptions sales in the last hour: about $53 a game with $4,800 at risk, so roughly $20 at our $2,000 limit. Bigger orders wait longer in line; not measured. |
| 10 | OK | News we see late, buyers who know more than us, rivals taking the top, or odds that go stale. |

## Market mechanics
| # | Status | Answer |
|---|---|---|
| 11 | OK | Best price first, then first come first served. These lines move in 1¢ steps. |
| 12 | OK | Every order is `post_only`: Kalshi rejects it rather than fill it at once. |
| 13 | OK | 1¢ to 99¢, whole contracts, at least one. |
| 14 | PART | Displayed size is real but can vanish. Under 25 contracts, or a tenth of our order, doesn't count as competition. |
| 15 | OK | Counted as they come; the rest stays in line. |
| 16 | OK | We move up. Making an order smaller keeps our place; a new price or bigger size loses it. |
| 17 | OK | At the back. Paper assumes that too. |
| 18 | OK | Kalshi's `taker_outcome_side` on each trade. |
| 19 | OK | They trade through the game. We open 12 hours before and leave 2 minutes before. |
| 20 | OK | $1 or $0 after the result, about a minute later. Fair-price settlements are handled. |
| 21, 22 | OK | Yes: selling YES at 60¢ is buying NO at 40¢, in one book (`book.py`). |

## Data
| # | Status | Answer |
|---|---|---|
| 23 | OK | Full books, trades, our orders, results. |
| 24 | PART | Fills keep Kalshi's trade time, not when we heard. Our own actions keep local time. |
| 25 | OK | Seconds inside; milliseconds only when signing requests. |
| 26 | OK | The live stream restarts on a skipped message; repeated trades are dropped by ID. |
| 27 | PART | Live yes. Afterwards: every book change we read is saved, not every change Kalshi sent. |
| 28 | PART | In the order Kalshi lists them; a book change we saw at that instant goes first. |
| 29 | PART | Paper: only what was known then. The history study uses closing prices we wouldn't quite have had. |
| 30 | PART | Fills use Kalshi's time. The line ahead of us uses the moment we looked. |
| 31 | OK | Player, number, date and series must all match; doubtful ones never trade. |
| 32 | OK | Paper runs record the whole session, and `replay.py` runs it again with other settings. |
| 33 | GAP | Not tracked. Unknown fee types are charged as the worst case. |
| 34 | PART | Kalshi's trade list can lag, so paper looks twice. History has no line positions. |

## Hypothesis
| # | Status | Answer |
|---|---|---|
| 35, 40, 42 | OK | See the box at the top. |
| 36 | PART | Paid for waiting while others hurry. Plausible, not proven. |
| 37, 38 | OK | Judged at the last price before kickoff, though we hold to the result. Results are far noisier. |
| 39 | PART | Zero: doing nothing. A random line at the top would be a stronger comparison; not built. |
| 41 | OK | All of `config.POLICY_SETTINGS`, by its settings code. |
| 43 | PART | Receptions was the best of 4 types, and the range is widened for that. Its price buckets are not, so nothing uses them. |
| 44 | PART | Receptions: positive in all four quarters of the sample. Rushing yards: negative in the first. Only 11 days in all. |

## Execution model
| # | Status | Answer |
|---|---|---|
| 45, 46 | OK | Everything already at our price goes first, and must trade before we fill. |
| 47 | OK | The real trade tape, never a touch. |
| 48 | OK | Both. |
| 49, 50 | OK | Paper cancels take half a second, and trades in that time still fill us. New orders are instant, which flatters us a little. |
| 51 | OK | Middle price 1, 5 and 30 minutes later and just before kickoff. |
| 52 | OK | No: trades decide fills, the middle price only grades them. |
| 53 | GAP | Orders that never filled aren't scored. |
| 54 | OK | Same code; only the exchange behind it is swapped. |
| 55 | PART | One fill model, on the careful side. `replay.py` shows how settings change the result, not how other fill rules would. |
| 56 | GAP | Unknown until there are real fills. Plan on half. |

## Statistics
| # | Status | Answer |
|---|---|---|
| 57, 58 | PART | The touchdown rule was picked before Dec 13 and checked after. The new markets have had no such check: paper is their first. |
| 59 | PART | Ranges widen with the number of series tried. Checking the report every week isn't corrected for. |
| 60 | OK | Whole games. |
| 61 | OK | Receptions +0.66¢, likely +0.40 to +1.04, 32 games, about 24,000 contracts a game sampled. |
| 62 | OK | No. Receptions without its best game: +0.55¢. The paper report shows this too. |
| 63 | OK | Receptions by quarter: +0.51, +0.66, +0.45, +0.99¢. |
| 64 | OK | Receptions per game: median +0.60¢, 5th percentile -0.28¢, worst -0.48¢. |
| 65 | PART | Fees yes. Half a second of delay only in paper, not in the history. |
| 66, 67 | OK | No forward results exist yet. From now on a change shows up as a new settings code. |

## Inventory and risk
| # | Status | Answer |
|---|---|---|
| 68 | OK | Worst-case dollars, always one direction. |
| 69, 70 | OK | Yes. If everything fills at once a game still loses at most $2,000. |
| 71 | OK | $2,000 a game, a quarter of that per player, 80% of the account. In the any-sport engine quiet games get less (`capital.py`). |
| 72, 75 | N/A | One side only: no second leg to miss. |
| 73 | OK | $2,000 a game. The bot stops at 3% down ($6,000) on the day. Games already held can still lose more. |
| 74 | OK | The full $2,000. A good night for overs hurts most lines together. |
| 76 | OK | Nothing rolls over; each line settles by itself. |
| 77 | OK | Kalshi holds the full cost up front; 20% stays free. Only who-wins markets can give cash back early, and only if switched on. |
| 78 | OK | Daily loss, 3 failed passes, a STOP file, Ctrl-C. News pauses a player or a game. |

## Live system
| # | Status | Answer |
|---|---|---|
| 79, 80 | OK | Kalshi. Re-read on every check. |
| 81, 82 | OK | Written down before sending. An unanswered order blocks that line until we know. |
| 83, 84 | OK | A failed pass pulls everything. A stale live book is never used. |
| 85 | OK | Ctrl-C and a normal stop cancel everything. After a crash or running out of memory, orders expire within 10 minutes. |
| 86 | OK | It asks Kalshi again until none are left, and warns if it can't confirm. |
| 87 | OK | Stale limits, a phone alert that arrives even if the Mac is off (`alerts.py`), and messages to Discord, Slack or Telegram (`webhooks.py`). |
| 88 | OK | Yes, from its own files plus Kalshi. |
| 89 | OK | Decisions, orders, fills, cancels, profit: SQLite. |
| 90 | PART | Every order, its reason for coming down, every fill and what the price did next are saved (`markout.py`), but not joined in one record. |

## Deploying capital
| # | Status | Answer |
|---|---|---|
| 91 | OK | `--dry` and `--paper` send nothing. |
| 92 | PART | History yes, demo orders yes, forward paper just starting. |
| 93 | PART | Tick and order size yes. The $200,000 is pretend. |
| 94, 95 | GAP | No real-money mode, so no separate account or ramp plan. |
| 96, 98 | GAP | Nothing real to compare with. |
| 97 | GAP | Never timed. The half second in paper is a guess. |
| 99 | GAP | Nobody named. Stopping takes seconds. |
| 100 | PART | Stopping safely: tested on paper and demo. Making money: not yet. |
