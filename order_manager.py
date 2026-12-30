"""Keeps Kalshi's demo book matching the orders the pricing pass wants.

Each pass:  sync()       what is resting, what has filled, dollars at risk per game
            (pricing)    audit.run_audit_pass(filled=, risk_used=, desired=)
            reconcile()  cancel what's wrong first, then place what's missing

Rules that protect the money:
  - Only orders whose client_order_id starts with config.ORDER_PREFIX are ours;
    nothing else on the account is touched.
  - A fill can land between reading and cancelling. The cancel reply says how much
    was still open; the difference is treated as filled and never re-placed.
  - A create with no clear answer may have worked. That market gets no new order
    until the exchange shows what happened.
  - Before every create the game's total (held + resting + new) is checked again
    against the cap, separately from the pricing pass.
  - Kalshi's reads lag its writes. A new order that isn't visible yet blocks its
    market instead of being replaced, and a cancel the exchange confirmed is final
    even if a slow read still shows the order.
  - Each game's orders share a Kalshi order group: if too many contracts fill within
    seconds, Kalshi cancels the rest itself, faster than we could. No group, no order.
  - Held + resting over all games never passes account_cap (run_demo.py sets it to 80%
    of the account, keeping quoting.Config.reserve_frac back).
  - Known fills are kept in SQLite, so a restart doesn't forget them. The larger
    of our count and the exchange's is used (its position reads can lag).
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import time
import uuid
from dataclasses import dataclass, field

import config
from audit import game_id
from kalshi_client import ApiError, DemoClient, order_body
from guard import fill_limit
from mapping import kalshi_game_date
from quoting import Desired

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  client_id TEXT PRIMARY KEY, order_id TEXT, ticker TEXT, side TEXT, price INT,
  count REAL, filled REAL DEFAULT 0, remaining REAL, loss REAL, status TEXT,
  created REAL, expires REAL
);
CREATE TABLE IF NOT EXISTS order_groups (game TEXT PRIMARY KEY, group_id TEXT, max_fill INT);
CREATE TABLE IF NOT EXISTS day_start (day TEXT PRIMARY KEY, equity REAL);
CREATE TABLE IF NOT EXISTS order_events (ts REAL, ticker TEXT, what TEXT, detail TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS states (ts REAL, game TEXT, was TEXT, state TEXT, why TEXT);
"""
UNKNOWN_WAIT_S = 30          # how long to wait for a missing order to show up before ruling it out

OLD_FILL_S = 3600            # orders live 10 minutes at most, so an hour on, the exchange's
                             # position list is up to date and its word is final
GHOST_S = 3                  # Kalshi's book can still show an order this long after it's cancelled
REJECT_WAIT_S = 60           # after a rejection (no funds, market paused), leave that market alone


def ticker_game(ticker: str) -> str | None:
    """'KXEPLCORNERS-26DEC26AVLLEE-8' -> the audit's id for that game; None if not ours."""
    parts = ticker.split("-")
    for mtype, series in config.ALL_SERIES.items():
        if parts[0] in series and len(parts) >= 2:
            return game_id(config.SPORT_OF.get(mtype, mtype), "-".join(parts[:2]))
    return None


def _num(v) -> float:
    return float(v or 0)


@dataclass
class Snapshot:
    resting: dict[str, list[dict]] = field(default_factory=dict)   # ticker -> our order rows
    filled: dict[str, float] = field(default_factory=dict)         # ticker -> contracts held
    risk: dict[str, float] = field(default_factory=dict)           # game -> dollars at risk in fills
    cost: dict[str, float] = field(default_factory=dict)           # ticker -> the same, per market
    blocked: set[str] = field(default_factory=set)                 # tickers with a lost create
    ghosts: list[dict] = field(default_factory=list)               # cancelled seconds ago
    tied: float | None = None    # cash Kalshi keeps for all of it, if that's not simply the sum of risk

    @property
    def in_use(self) -> float:
        return sum(self.risk.values()) if self.tied is None else self.tied

    def own_size(self, ticker: str, side: str) -> dict[int, float]:
        """price -> our contracts there. Includes orders cancelled moments ago, which
        Kalshi's book may still show."""
        mine: dict[int, float] = {}
        for o in self.resting.get(ticker, []) + self.ghosts:
            if o["ticker"] == ticker and o["side"] == side:
                mine[o["price"]] = mine.get(o["price"], 0) + o["remaining"]
        return mine


class OrderManager:
    def __init__(self, client: DemoClient, db: str = "demo_orders.sqlite", clock=time.time,
                 budget: float = 2_000.0, log=print):
        self.client, self.clock, self.budget, self.log = client, clock, budget, log
        self.account_cap = float("inf")              # most at risk over all games, held + resting
        self.max_deployed = float("inf")             # the same as a fixed number of dollars (config.yaml)
        self.shares: dict[str, float] = {}           # game -> part of `budget` it may use (capital.py)
        self.book_risk = None                        # nets positions: see universal.Universal.book_risk
        self.why: dict[str, str] = {}                # ticker -> code: why it should have no order now
        self.unpriced: dict[str, str] = {}           # the same, from the pricing pass alone
        self.codes: dict[str, str] = {}              # game -> code for `halted`
        self.fair: dict[str, float | None] = {}      # client id -> fair value when we placed it
        self.pulled_by_kalshi: dict[str, str] = {}   # game -> why its orders were pulled for us
        self.halted: dict[str, str] = {}             # game -> why it may not have orders (universal.py)
        self.check = None                            # last look at a whole set of orders (universal.py)
        self.ghosts: list[tuple[float, dict]] = []   # (when, order) we just cancelled
        self.said: dict[str, str] = {}               # ticker -> last reason for skipping it
        self.rest_until: dict[str, float] = {}       # ticker or game -> no new order before this
        self.con = sqlite3.connect(db)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)
        if "reason" not in [r["name"] for r in self.con.execute("PRAGMA table_info(order_events)")]:
            self.con.execute("ALTER TABLE order_events ADD COLUMN reason TEXT")     # a file from before

    # ------------------------------------------------------------ bookkeeping
    def budget_for(self, game: str) -> float:
        return self.budget * self.shares.get(game, 1.0)

    def record_states(self, changes: list[tuple]) -> None:
        """changes: (ts, game, was, state, why), from states.py."""
        self.con.executemany("INSERT INTO states VALUES (?,?,?,?,?)", changes)
        self.con.commit()

    def _event(self, ticker: str, what: str, detail: str = "", reason: str = "") -> None:
        self.con.execute("INSERT INTO order_events VALUES (?,?,?,?,?)",
                         (self.clock(), ticker, what, detail, reason))
        self.con.commit()
        self.log(f"  {what:9s} {ticker} {detail}".rstrip())

    def _save(self, o: dict, status: str | None = None) -> None:
        """Record what the exchange says about one of our orders (adopting it if a
        restart or lost reply means we don't have it). Fills only ever go up."""
        side = o["outcome_side"]
        price = round(_num(o[f"{side}_price_dollars"]) * 100)
        status = status or ("resting" if o["status"] == "resting" else "done")
        old = self.con.execute("SELECT filled, status FROM orders WHERE client_id = ?",
                               (o["client_order_id"],)).fetchone()
        if old and old["status"] == "cancelled":     # confirmed gone; a slow read can't undo that
            status = "cancelled"
        filled = _num(o["fill_count_fp"])
        if old is None:
            self.con.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                o["client_order_id"], o["order_id"], o["ticker"], side, price,
                _num(o["initial_count_fp"]), 0, 0, price / 100, status, self.clock(), 0))
        elif filled > old["filled"]:
            self._event(o["ticker"], "FILLED", f"{filled - old['filled']:g} {side.upper()} at {price}c")
        self.con.execute("UPDATE orders SET order_id=?, filled=MAX(filled,?), remaining=?, status=? "
                         "WHERE client_id=?", (o["order_id"], filled, _num(o["remaining_count_fp"]),
                                               status, o["client_order_id"]))
        self.con.commit()

    # ------------------------------------------------------------------- sync
    def sync(self) -> Snapshot:
        live = {o["client_order_id"]: o for o in self.client.resting_orders()
                if (o.get("client_order_id") or "").startswith(config.ORDER_PREFIX)}
        for o in live.values():
            self._save(o)
        for row in self.con.execute("SELECT * FROM orders WHERE status IN ('resting','unknown')").fetchall():
            if row["client_id"] in live:
                continue
            if row["status"] == "unknown":
                self._resolve_unknown(row)
                continue
            try:                                     # left the book: filled, expired or cancelled
                gone = self.client.order(row["order_id"])
                self._save(gone)
                early = row["expires"] and self.clock() < row["expires"] - 2
                if gone["status"] == "canceled" and early:           # and not by us
                    self.pulled_by_kalshi[ticker_game(row["ticker"])] = (
                        "Kalshi pulled our order early: too many fills at once, or the market paused")
                elif gone["status"] == "canceled":
                    self._event(row["ticker"], "expired", f"{row['side'].upper()} {row['price']}c", "EXPIRED")
            except ApiError as e:
                if e.status != 404:
                    raise
                if self.clock() - row["created"] <= UNKNOWN_WAIT_S:
                    continue                         # too new to be readable yet: assume it's there
                self.con.execute("UPDATE orders SET status='done', remaining=0 WHERE client_id=?",
                                 (row["client_id"],))
                self.con.commit()

        snap = Snapshot()
        ours: dict[str, float] = {}
        cost: dict[str, float] = {}
        held: dict[tuple, list[float]] = {}          # (ticker, side) -> [contracts, dollars]
        lost: dict[str, float] = {}                  # ticker -> dollars in orders that may be live
        positions = {p["ticker"]: p for p in self.client.positions()}
        for r in self.con.execute("SELECT * FROM orders").fetchall():
            if (r["status"] not in ("resting", "unknown") and r["ticker"] not in positions
                    and self.clock() - r["created"] > OLD_FILL_S):
                continue                             # the game is settled: no longer at risk
            ours[r["ticker"]] = ours.get(r["ticker"], 0) + r["filled"]
            cost[r["ticker"]] = cost.get(r["ticker"], 0) + r["filled"] * r["loss"]
            if r["filled"] > 0:
                h = held.setdefault((r["ticker"], r["side"]), [0.0, 0.0])
                h[0], h[1] = h[0] + r["filled"], h[1] + r["filled"] * r["loss"]
            if r["status"] == "resting" and r["remaining"] > 0:
                snap.resting.setdefault(r["ticker"], []).append(
                    dict(r, fair=self.fair.get(r["client_id"])))
            elif r["status"] == "unknown":
                snap.blocked.add(r["ticker"])
                cost[r["ticker"]] += r["count"] * r["loss"]     # assume the worst: it's live
                lost[r["ticker"]] = lost.get(r["ticker"], 0) + r["count"] * r["loss"]
        for t, p in positions.items():
            ours[t] = max(ours.get(t, 0), abs(_num(p["position_fp"])))
            cost[t] = max(cost.get(t, 0), _num(p["market_exposure_dollars"]) + _num(p["fees_paid_dollars"]))
            if _num(p["position_fp"]):               # where the exchange counts more than we do, believe it
                h = held.setdefault((t, "yes" if _num(p["position_fp"]) > 0 else "no"), [0.0, 0.0])
                h[0] = max(h[0], abs(_num(p["position_fp"])))
                h[1] += max(0.0, cost[t] - lost.get(t, 0) - sum(held.get((t, s), (0, 0))[1] for s in ("yes", "no")))
        self.ghosts = [g for g in self.ghosts if self.clock() - g[0] < GHOST_S]
        snap.ghosts = [o for _, o in self.ghosts]
        snap.cost = {t: c for t, c in cost.items() if c > 0}
        snap.filled = {t: n for t, n in ours.items() if n > 0}
        for t, dollars in cost.items():
            g = ticker_game(t)
            if g and dollars > 0:
                snap.risk[g] = snap.risk.get(g, 0) + dollars
        if self.book_risk:                           # what can't all lose together shouldn't count as if it could
            worst, tied = self.book_risk(held)
            for t, dollars in lost.items():
                worst[ticker_game(t)] = worst.get(ticker_game(t), 0) + dollars
            snap.risk = {g: min(r, worst.get(g, r)) for g, r in snap.risk.items()}
            snap.tied = tied + sum(lost.values())
        return snap

    def _resolve_unknown(self, row) -> None:
        for o in self.client.orders_for(row["ticker"], row["created"] - 60):
            if o.get("client_order_id") == row["client_id"]:
                self._save(o)
                self._event(row["ticker"], "found", "the order whose reply was lost")
                return
        if self.clock() - row["created"] > UNKNOWN_WAIT_S:
            self.con.execute("UPDATE orders SET status='failed', remaining=0 WHERE client_id=?",
                             (row["client_id"],))
            self._event(row["ticker"], "ruled out", "the order whose reply was lost never arrived")

    def drop_groups(self) -> None:
        """At the end of a run. Deleting a group also cancels anything left in it."""
        for row in self.con.execute("SELECT * FROM order_groups").fetchall():
            try:
                self.client.delete_group(row["group_id"])
            except ApiError as e:
                if e.status != 404:
                    continue
            self._forget_group(row["game"])

    # -------------------------------------------------------------- reconcile
    def reconcile(self, desired: list[Desired], snap: Snapshot, books: dict | None = None) -> dict:
        """Returns counts of what was done. books: ticker -> book.Book or book.Depth."""
        now = self.clock()
        groups = self._groups(desired)
        did = dict(kept=0, placed=0, cancelled=0, shrunk=0, skipped=0)
        want = {d.ticker: d for d in desired}
        late: dict[str, float] = {}                  # filled while we were cancelling
        stuck: set[str] = set(snap.blocked)          # markets we must not add to this pass
        kept_risk: dict[str, float] = {}
        have: set[str] = set()

        for ticker, orders in snap.resting.items():
            d = want.get(ticker)
            for i, o in enumerate(orders):
                expires = o["expires"] or now
                renew = (o["expires"] == 0 or                       # adopted: expiry unknown to us
                         (expires - now < config.ORDER_RENEW_S and d and expires < d.gone_by - 1))
                good = (d and i == 0 and o["side"] == d.side and o["price"] == d.price_cents
                        and not renew and now < d.gone_by
                        and o["remaining"] >= 0.5 * min(d.contracts, d.enough))    # else worth losing our place
                exposed = o["remaining"]             # before shrinking: some may just have filled
                if good and o["remaining"] > d.contracts:
                    try:                                            # keeps our place in line
                        r = self.client.decrease(o["order_id"], ticker, d.contracts)
                        o["remaining"] = _num(r["remaining_count"])
                        self.con.execute("UPDATE orders SET remaining=? WHERE client_id=?",
                                         (o["remaining"], o["client_id"]))
                        self._event(ticker, "shrunk", f"to {o['remaining']:g}")
                        did["shrunk"] += 1
                    except ApiError:
                        good = False
                if good:
                    did["kept"] += 1
                    have.add(ticker)
                    kept_risk[d.game] = kept_risk.get(d.game, 0) + exposed * o["loss"]
                    continue
                gone = self._cancel(o, self._reason(o, d, renew, now))
                if gone is None:
                    stuck.add(ticker)
                    g = ticker_game(ticker)
                    kept_risk[g] = kept_risk.get(g, 0) + o["remaining"] * o["loss"]
                else:
                    did["cancelled"] += 1
                    if gone > 0:
                        late[ticker] = late.get(ticker, 0) + gone
                        g = ticker_game(ticker)
                        kept_risk[g] = kept_risk.get(g, 0) + gone * o["loss"]

        for ticker, d in want.items():
            n = int(d.contracts - late.get(ticker, 0))
            top = books[ticker].side(d.side) if books and ticker in books else None
            room = self.budget_for(d.game) - snap.risk.get(d.game, 0) - kept_risk.get(d.game, 0)
            total = self.account_cap - snap.in_use - sum(kept_risk.values())
            why = ("" if ticker not in have else "kept")
            if not why:
                why = ("waiting on a lost order" if ticker in stuck else
                       "Kalshi rejected it; trying again within a minute"
                       if now < self.rest_until.get(ticker, 0) else
                       "filled while repricing" if n < 1 else
                       "too close to kickoff" if d.gone_by - now < 1 else
                       "would fill at once" if top and top.ask is not None and d.price_cents >= top.ask else
                       "over the per-game cap" if n * d.loss > room + 0.01 else
                       "over the account-wide limit" if n * d.loss > total + 0.01 else
                       "couldn't set Kalshi's fill limit" if d.game not in groups else "")
            if why:
                if why != "kept":
                    did["skipped"] += 1
                    if self.said.get(ticker) != why:             # not again every few seconds
                        self._event(ticker, "skipped", why)
                    self.said[ticker] = why
                continue
            self.said.pop(ticker, None)
            if self._create(d, n, min(d.gone_by, now + config.ORDER_TTL_S), groups[d.game]):
                did["placed"] += 1
                kept_risk[d.game] = kept_risk.get(d.game, 0) + n * d.loss
            else:
                did["skipped"] += 1
        return did

    def _reason(self, o: dict, d: Desired | None, renew: bool, now: float) -> str:
        """Why an order has to go, as a code (markout.py counts them)."""
        if d is None:
            return self.why.get(o["ticker"], "NOT_WANTED")
        fell = (o["fair"] - d.fair) * 100 if None not in (o.get("fair"), d.fair) else 0
        return ("PRE_MATCH_CUTOFF" if now >= d.gone_by else
                "TOXIC_QUOTE" if d.price_cents < o["price"] and fell >= max(1, config.TOXIC_TICKS) - 1e-6 else
                "REPRICED" if (o["side"], o["price"]) != (d.side, d.price_cents) else
                "RENEWED" if renew else "RESIZED")

    def _cancel(self, o: dict, reason: str = "") -> float | None:
        """Cancel one order. Returns contracts that filled since we last looked, or
        None if we can't be sure it's gone."""
        try:
            closed = _num(self.client.cancel(o["order_id"], o["ticker"])["reduced_by"])
            late = max(0.0, o["remaining"] - closed)
        except ApiError as e:
            if e.status != 404:
                self._event(o["ticker"], "CANCEL?", str(e))
                return None
            try:                                     # already gone: filled or expired?
                final = self.client.order(o["order_id"])
            except ApiError:
                return None
            if final["status"] == "resting":
                return None
            late = max(0.0, _num(final["fill_count_fp"]) - o["filled"])
        return self._closed(o, late, reason)

    def _closed(self, o: dict, late: float, reason: str = "") -> float:
        self.ghosts.append((self.clock(), o))
        self.con.execute("UPDATE orders SET status='cancelled', remaining=0, filled=filled+? WHERE client_id=?",
                         (late, o["client_id"]))
        self._event(o["ticker"], "cancelled", f"{o['side'].upper()} {o['price']}c"
                    + (f", {late:g} filled first" if late else ""), reason)
        self.fair.pop(o["client_id"], None)
        return late

    def _groups(self, desired: list[Desired]) -> dict[str, str]:
        """game -> its Kalshi order group, created or adjusted to today's sizes."""
        by_game: dict[str, list[Desired]] = {}
        for d in desired:
            by_game.setdefault(d.game, []).append(d)
        out = {}
        for game, orders in by_game.items():
            if self.clock() < self.rest_until.get(game, 0):
                continue
            limit = fill_limit(orders, self.budget_for(game))
            row = self.con.execute("SELECT * FROM order_groups WHERE game=?", (game,)).fetchone()
            try:
                if row is None:
                    gid = self.client.new_group(limit)
                    self.con.execute("INSERT INTO order_groups VALUES (?,?,?)", (game, gid, limit))
                else:
                    gid = row["group_id"]
                    if not 0.75 <= limit / row["max_fill"] <= 1.34:      # not for every small change
                        self.client.set_group_limit(gid, limit)
                        self.con.execute("UPDATE order_groups SET max_fill=? WHERE game=?", (limit, game))
                self.con.commit()
                out[game] = gid
            except ApiError as e:                    # no limit, no orders
                self.rest_until[game] = self.clock() + REJECT_WAIT_S
                if e.status == 404:
                    self._forget_group(game)
        return out

    def _forget_group(self, game: str) -> None:
        self.con.execute("DELETE FROM order_groups WHERE game=?", (game,))
        self.con.commit()

    def reset_group(self, game: str) -> None:
        """Let Kalshi accept orders on this game again after its fill limit tripped."""
        row = self.con.execute("SELECT * FROM order_groups WHERE game=?", (game,)).fetchone()
        if row:
            try:
                self.client.reset_group(row["group_id"])
            except ApiError:
                self._forget_group(game)             # the next order gets a new one

    def pull(self, games: set[str], snap: Snapshot, codes: dict[str, str] | None = None) -> int:
        """Cancel everything resting on these games, in as few requests as possible."""
        return self._cancel_many([o for t, orders in snap.resting.items()
                                  if ticker_game(t) in games for o in orders],
                                 lambda o: (codes or {}).get(ticker_game(o["ticker"]), "PAUSED"))

    def _cancel_many(self, orders: list[dict], reason=lambda o: "") -> int:
        """Returns how many are confirmed gone."""
        try:
            closed = self.client.cancel_many(orders) if len(orders) > 1 else {}
        except ApiError:
            closed = {}
        gone = 0
        for o in orders:
            if o["order_id"] in closed:
                self._closed(o, max(0.0, o["remaining"] - closed[o["order_id"]]), reason(o))
                gone += 1
            else:
                gone += self._cancel(o, reason(o)) is not None
        return gone

    def day_start(self, equity: float) -> float:
        """The first equity reading of this US Eastern day, kept across restarts."""
        day = kalshi_game_date(dt.datetime.fromtimestamp(self.clock(), dt.timezone.utc))
        self.con.execute("INSERT OR IGNORE INTO day_start VALUES (?,?)", (day, equity))
        self.con.commit()
        return self.con.execute("SELECT equity FROM day_start WHERE day=?", (day,)).fetchone()[0]

    def _create(self, d: Desired, n: int, expires: float, group: str) -> bool:
        cid = f"{config.ORDER_PREFIX}{uuid.uuid4().hex}"
        body = order_body(d.ticker, d.side, d.price_cents, n, cid, expires, group)
        # Written down BEFORE sending, so a crash mid-request can't lose track of it.
        self.con.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         (cid, None, d.ticker, d.side, d.price_cents, n, 0, n, d.loss, "unknown",
                          self.clock(), int(expires)))
        self.con.commit()
        self.fair[cid] = d.fair
        try:
            r = self.client.create(body)
        except ApiError as e:
            if e.unknown or e.status == 409 and e.code in ("order_in_progress", "order_already_exists"):
                self._event(d.ticker, "LOST?", f"no clear answer ({e}); waiting to see")
                return False
            self.con.execute("UPDATE orders SET status='rejected', remaining=0 WHERE client_id=?", (cid,))
            if not e.crossed:                        # a crossing order gets a new price next time
                self.rest_until[d.ticker] = self.clock() + REJECT_WAIT_S
            try:
                if not e.crossed and self.client.group_tripped(group):
                    self.pulled_by_kalshi[d.game] = "too many fills at once: Kalshi's fill limit tripped"
            except ApiError as g:
                if g.status == 404:
                    self._forget_group(d.game)
            self._event(d.ticker, "rejected", "would fill at once" if e.crossed else str(e))
            return False
        filled, left = _num(r["fill_count"]), _num(r["remaining_count"])
        self.con.execute("UPDATE orders SET order_id=?, filled=?, remaining=?, status=? WHERE client_id=?",
                         (r["order_id"], filled, left, "resting" if left > 0 else "done", cid))
        self._event(d.ticker, "placed", f"{d.side.upper()} {d.price_cents}c x{n}"
                    + (f" ({d.note})" if d.note else ""))
        return True

    # ------------------------------------------------------------ pull it all
    def cancel_all(self, tries: int = 5, sleep=time.sleep, reason: str = "SHUTDOWN") -> int:
        """Pull every order of ours and check. Returns how many may still be resting;
        those still expire by themselves within ORDER_TTL_S."""
        left = -1
        for attempt in range(tries):
            try:
                orders = [o for o in self.client.resting_orders()
                          if (o.get("client_order_id") or "").startswith(config.ORDER_PREFIX)]
                left = len(orders)
                if not left:
                    return 0
                for o in orders:
                    self._save(o)
                self._cancel_many([dict(self.con.execute(
                    "SELECT * FROM orders WHERE client_id=?", (o["client_order_id"],)).fetchone())
                    for o in orders], lambda o: reason)
            except ApiError as e:
                self.log(f"  cancel-all attempt {attempt + 1}: {e}")
            sleep(min(1.0 * (attempt + 1), 3))
        return left if left >= 0 else 1
