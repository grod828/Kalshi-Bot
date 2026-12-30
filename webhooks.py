"""Short messages to your own Discord, Slack or Telegram when something needs you.

  python webhooks.py       checks webhooks.txt and sends a test message

What it tells you about:
  stopped    the bot stopped by itself, or its daily loss limit was hit
  paused     orders pulled: sharp books took prices down, the odds feed failed, a price jumped
  api        Kalshi or the odds feed refuses our key, or keeps saying we ask too fast
  loss       one game is down more than telemetry.event_loss_alert_dollars
  daily      the day's result, once a day and when a run ends

Put one address per line in webhooks.txt, in the bot's folder:
  Discord    https://discord.com/api/webhooks/...
  Slack      https://hooks.slack.com/services/...
  Telegram   https://api.telegram.org/bot<token>/sendMessage?chat_id=<your chat's id>
Whoever has an address can post there, so treat it like a password: the file stays out of
GitHub, and errors never print it. alerts.py is a different thing: it reaches you even if
the Mac dies, and this can't.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

import config
from mapping import kalshi_game_date

KINDS = {"discord.com": "content", "discordapp.com": "content", "hooks.slack.com": "text", "api.telegram.org": "text"}
URGENT = ("stopped", "loss")     # these are never held back


class BadAddress(ValueError):
    pass


def field(url: str) -> str:
    """Where this service wants the message."""
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or u.hostname not in KINDS:
        raise BadAddress(f"{u.hostname or 'a line'} is not a Discord, Slack or Telegram https address")
    if u.hostname == "api.telegram.org" and "chat_id" not in urllib.parse.parse_qs(u.query):
        raise BadAddress("the Telegram address needs ?chat_id=... at the end")
    return KINDS[u.hostname]


def addresses(path: str = "") -> list[str]:
    lines = [os.getenv("WEBHOOK_URL", "")]
    try:
        with open(path or config.WEBHOOK_FILE) as f:
            lines += f.read().splitlines()
    except OSError:
        pass
    return [x.strip() for x in lines if x.strip() and not x.strip().startswith("#")]


def _post(url: str, text: str) -> None:
    req = urllib.request.Request(url, data=json.dumps({field(url): text[:1900]}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10):
        pass


class Webhooks:
    """Sends in the background: a slow or broken service never holds up trading."""

    def __init__(self, urls: list[str] | None = None, send=_post, clock=time.time, log=print, background=True):
        self.send, self.clock, self.log, self.background = send, clock, log, background
        self.urls = []
        for url in (addresses() if urls is None else urls) if config.WEBHOOKS_ON else []:
            try:
                field(url)
                self.urls.append(url)
            except BadAddress as e:
                self.log(f"        webhooks: skipping one line, {e}")
        self.last: dict[str, float] = {}             # kind -> when we last sent one
        self.held: dict[str, int] = {}               # kind -> not sent since
        self.sent: deque = deque()
        self.told, self.busy = False, threading.Lock()
        self.threads: list[threading.Thread] = []

    def tell(self, kind: str, text: str) -> bool:
        """Returns whether it went out. Held back: too soon after the last of its kind, or over
        the hourly limit; the next one says how many were."""
        now = self.clock()
        while self.sent and now - self.sent[0] >= 3600:
            self.sent.popleft()
        if not self.urls:
            return False
        if kind not in URGENT and (now - self.last.get(kind, 0) < config.WEBHOOK_QUIET_MIN * 60
                                   or len(self.sent) >= config.WEBHOOK_HOURLY):
            self.held[kind] = self.held.get(kind, 0) + 1
            return False
        more = self.held.pop(kind, 0)
        self.last[kind] = now
        self.sent.append(now)
        text = f"Kalshi bot, {kind}: {text}" + (f" (and {more} more since the last message)" if more else "")

        def work():
            with self.busy:
                for url in self.urls:
                    try:
                        self.send(url, text)
                        self.told = False
                    except (OSError, ValueError) as e:
                        if not self.told:            # the address is a secret: name only the site
                            why = f"error {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__
                            self.log(f"        message to {urllib.parse.urlsplit(url).hostname} not sent "
                                     f"({why}); trading goes on")
                        self.told = True
        if not self.background:
            work()
        else:
            self.threads = [t for t in self.threads if t.is_alive()]
            self.threads.append(threading.Thread(target=work, name="webhooks", daemon=True))
            self.threads[-1].start()
        return True

    def flush(self) -> None:
        for t in self.threads:
            t.join(12)


class Watcher:
    """Looks at the run once a pass and decides what's worth a message."""

    def __init__(self, hooks: Webhooks, om, ledger=None, clock=time.time):
        self.hooks, self.om, self.ledger, self.clock = hooks, om, ledger, clock
        self.paused: set[str] = set()
        self.lost = set(self._bad_games())           # games we've told you about, or from earlier runs
        self.day = self._today()

    def _bad_games(self) -> dict[str, float]:
        results = self.ledger.game_results() if self.ledger is not None else {}
        return {g: d for g, d in results.items() if d <= -config.EVENT_LOSS_ALERT}

    def _today(self) -> str:
        return kalshi_game_date(dt.datetime.fromtimestamp(self.clock(), dt.timezone.utc))

    def api_failed(self, site: str, code: int) -> None:
        """For kalshi_markets.FAILED."""
        why = "refuses our key" if code in (401, 403) else "says we ask too fast"
        self.hooks.tell("api", f"{site} {why} (error {code}).")

    def look(self, guard) -> None:
        """After each pass. guard: guard.Guard."""
        why = {g: w for g, w in self.om.halted.items() if self.om.codes.get(g) != "PRE_MATCH_CUTOFF"}
        why |= {g: guard.code.get(g, "").replace("_", " ").lower() for g in guard.games()}
        new = [g for g in why if g not in self.paused]
        self.paused = set(why)
        if new:
            named = "; ".join(f"{g.split('|')[-1]} ({why[g]})" for g in new[:5])
            self.hooks.tell("paused", f"{len(new)} game{'s' * (len(new) > 1)} pulled: {named}"
                            + (f" and {len(new) - 5} more" if len(new) > 5 else "") + ".")
        if self.ledger is None:
            return
        for g, dollars in self._bad_games().items():
            if g not in self.lost:
                self.lost.add(g)
                self.hooks.tell("loss", f"{g.split('|')[-1]} is down ${-dollars:,.0f}.")
        today = self._today()
        if today != self.day:
            self.summary(self.day)
            self.day = today

    def summary(self, day: str = "") -> None:
        if config.DAILY_SUMMARY and self.ledger is not None:
            text = self.ledger.day_summary(day or self._today())
            if text:
                self.hooks.last.pop("daily", None)   # there are only one or two a day
                self.hooks.tell("daily", text)

    def stopped(self, why: str, wanted: bool, left: int) -> None:
        if left:
            self.hooks.tell("stopped", f"{why}. {left} orders may still be resting for up to 10 minutes.")
        elif not wanted:
            self.hooks.tell("stopped", f"{why}. All orders are cancelled.")
        self.summary()
        self.hooks.flush()


def main() -> None:
    found = addresses()
    if not found:
        raise SystemExit(f"No addresses yet. Make a file called {config.WEBHOOK_FILE} in this folder with one "
                         "Discord, Slack or Telegram address per line (examples at the top of webhooks.py).")
    for url in found:
        site = urllib.parse.urlsplit(url).hostname
        try:
            _post(url, "Kalshi bot: test message, webhooks work.")
            print(f"{site}: sent")
        except BadAddress as e:
            print(f"One line can't be used: {e}")
        except urllib.error.HTTPError as e:
            print(f"{site}: refused it (error {e.code}). Check the address.")
        except OSError as e:
            print(f"{site}: couldn't reach it ({type(e).__name__})")


if __name__ == "__main__":
    main()
