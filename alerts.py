"""Tells your phone when the bot stops, even if the Mac is asleep, offline or crashed.

How: while the bot is healthy it keeps a message waiting at ntfy (a free notification app)
that says "the bot stopped", and keeps pushing its delivery time back. If the bot goes
quiet for any reason nobody pushes it back, so it arrives. Nothing has to work on the Mac
for the alert to reach you.

  python alerts.py        set it up once, and send a test message

Setup makes a long random channel name and keeps it in alert_channel.txt. Anyone who knows
that name can read the messages, so it stays out of GitHub, and messages never include
your name, account, orders or money. No channel: the bot runs the same, without alerts.
"""
from __future__ import annotations

import os
import secrets
import threading
import time
import urllib.error
import urllib.request

import config

LATE_S = 480                     # the alert arrives this long after the last sign of life
BEAT_S = 240                     # how often we push it back: ntfy's free limit is 250 messages a day


def channel(path: str = "") -> str:
    """The channel's name: ALERT_CHANNEL, else the file setup made, else none."""
    if config.ALERT_CHANNEL:
        return config.ALERT_CHANNEL
    try:
        with open(path or config.ALERT_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def _http(method: str, path: str, body: str, headers: dict) -> None:
    req = urllib.request.Request(f"{config.ALERT_SERVER}/{path}", data=body.encode() or None,
                                 method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=10):
        pass


class Alerts:
    """Sends in the background: a slow or broken ntfy never holds up trading."""

    def __init__(self, name: str = "", send=_http, clock=time.time, log=print, background=True):
        self.name, self.send, self.clock, self.log = name, send, clock, log
        self.background = background
        self.last = 0.0                              # when we last pushed the alert back
        self.told, self.busy = False, threading.Lock()
        self.threads: list[threading.Thread] = []

    def _go(self, *messages) -> None:
        """messages: (method, path after the channel, body, headers), sent in this order."""
        if not self.name:
            return

        def work():
            with self.busy:
                for method, path, body, headers in messages:
                    try:
                        self.send(method, self.name + path, body, headers)
                        self.told = False
                    except (OSError, ValueError) as e:
                        if not self.told:            # once, not every few minutes
                            self.log(f"        phone alert not sent ({e}); trading goes on")
                        self.told = True
        if not self.background:
            return work()
        self.threads = [t for t in self.threads if t.is_alive()]
        t = threading.Thread(target=work, name="alerts", daemon=True)
        self.threads.append(t)
        t.start()

    def alive(self) -> None:
        """Call after every pass that worked. Not calling it is what sets off the alert."""
        now = self.clock()
        if now - self.last < BEAT_S:
            return
        back = self.last and now - self.last > LATE_S
        self.last = now
        self._go(*([("POST", "", "The bot is running again.", {"Title": "Kalshi bot"})] if back else []),
                 ("POST", "/alive", "It has gone quiet: asleep, offline or crashed. Its orders expire by "
                                    "themselves within 10 minutes of being placed.",
                  {"In": f"{LATE_S}s", "Title": "Kalshi bot stopped", "Priority": "urgent", "Tags": "rotating_light"}))

    def stopped(self, why: str, wanted: bool, left: int = 0) -> None:
        """The bot is exiting on its own terms. wanted: you stopped it, so no alarm.
        left: orders it couldn't confirm are gone."""
        say = []
        if left:
            say = [("POST", "", f"It stopped, but {left} orders may still be resting. They expire within "
                                "10 minutes.", {"Title": "Kalshi bot: check orders", "Priority": "urgent"})]
        elif not wanted:
            say = [("POST", "", f"It stopped itself: {why}", {"Title": "Kalshi bot stopped",
                                                             "Priority": "high"})]
        if say or self.last:
            self._go(*say, ("DELETE", "/alive", "", {}))
        self.last = 0.0
        for t in self.threads:                       # let it out before the program ends
            t.join(12)


def main() -> None:
    name = channel()
    if not name:
        name = "kalshi-bot-" + secrets.token_hex(12)
        with open(config.ALERT_FILE, "w") as f:
            f.write(name + "\n")
        os.chmod(config.ALERT_FILE, 0o600)
    print(f"""1. Install the free app "ntfy" on your phone (App Store or Google Play) and allow notifications.
2. In the app tap +, and enter this topic name exactly:

     {name}

3. Press Return here to send a test message.""")
    try:
        input()
    except (EOFError, KeyboardInterrupt):
        print()
        return
    try:
        _http("POST", name, "Test: alerts work.", {"Title": "Kalshi bot"})
    except urllib.error.HTTPError as e:
        raise SystemExit("ntfy's free daily limit is used up on this internet connection; try tomorrow."
                         if e.code == 429 else f"ntfy refused the message ({e}).")
    except OSError as e:
        raise SystemExit(f"Couldn't reach ntfy ({e}). Check the internet connection and run this again.")
    print("Sent. If your phone buzzed, you're done: the bot uses this channel from now on.")


if __name__ == "__main__":
    main()
