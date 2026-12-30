"""Kalshi order client. DEMO SITE ONLY: the host is a constant and no setting
points it at real money. Demo and production credentials are separate, so a
production key doesn't work here either.

Orders use Kalshi's V2 endpoints (/portfolio/events/orders; the old
/portfolio/orders writes return 410 since 2026). V2 has one book per market in
YES prices: buying NO at 24c is an `ask` at $0.76.

Every order is post_only (Kalshi rejects it rather than let it fill at once),
has an expiry (it disappears by itself if this program dies), and is cancelled
if the exchange pauses.

Needs `pip install cryptography` to sign requests. Key: create one at
https://demo.kalshi.co (Account settings > API Keys) and set
KALSHI_DEMO_KEY_ID and KALSHI_DEMO_KEY_PATH. Ed25519 and RSA keys both work.
"""
from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from book import Depth, depth_from_api

DEMO_HOST = "https://demo-api.kalshi.co"
ROOT = "/trade-api/v2"
ORDERS = "/portfolio/events/orders"
GROUPS = "/portfolio/order_groups"


class ApiError(Exception):
    """unknown=True: no clear answer (timeout, 5xx). The request may have worked."""

    def __init__(self, status: int, code: str = "", details: str = "", unknown: bool = False):
        super().__init__(f"{status} {code} {details}".strip())
        self.status, self.code, self.details, self.unknown = status, code, details, unknown

    @property
    def crossed(self) -> bool:
        return self.code == "invalid_order" and "post only cross" in self.details


def order_body(ticker: str, side: str, price_cents: int, contracts: int,
               client_order_id: str, expires_ts: float, group: str = "") -> dict:
    """V2 request body for a resting buy of `side` at price_cents."""
    if side not in ("yes", "no") or not 1 <= price_cents <= 99 or contracts < 1:
        raise ValueError(f"bad order: {side} {price_cents}c x{contracts}")
    yes_cents = price_cents if side == "yes" else 100 - price_cents
    return {"ticker": ticker, "side": "bid" if side == "yes" else "ask",
            "price": f"{yes_cents / 100:.4f}", "count": f"{int(contracts)}.00",
            "client_order_id": client_order_id, "time_in_force": "good_till_canceled",
            "expiration_time": int(expires_ts), "post_only": True,
            "cancel_order_on_pause": True, "self_trade_prevention_type": "taker_at_cross",
            **({"order_group_id": group} if group else {})}


def load_key(path: str):
    from cryptography.hazmat.primitives import serialization
    with open(path, "rb") as f:
        return serialization.load_pem_private_key(f.read(), password=None)


def sign(key, message: bytes) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ed25519, padding
    if isinstance(key, ed25519.Ed25519PrivateKey):
        sig = key.sign(message)
    else:
        sig = key.sign(message, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                            salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    return base64.b64encode(sig).decode()


class DemoClient:
    def __init__(self, key_id: str, key_path: str, transport=None, sleep=time.sleep):
        self.key_id = key_id
        self.key = None if transport else load_key(key_path)
        self.transport = transport or self._http     # tests plug in a fake exchange
        self.sleep = sleep
        self.stream = None                           # stream.BookStream, if there is one

    def _http(self, method: str, path: str, params: dict, body: dict | None):
        ts = str(int(time.time() * 1000))
        headers = {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                   # signed over the path WITHOUT query parameters
                   "KALSHI-ACCESS-SIGNATURE": sign(self.key, (ts + method + ROOT + path).encode()),
                   "Content-Type": "application/json", "Accept": "application/json"}
        url = DEMO_HOST + ROOT + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        req = urllib.request.Request(url, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except ValueError:
                return e.code, {}
        except OSError:                              # timeout, dropped connection, DNS
            return 0, {}

    def call(self, method: str, path: str, params: dict | None = None, body: dict | None = None,
             tries: int = 4) -> dict:
        """Reads and cancels are safe to repeat. A create is repeated only after a
        429, which means it was turned away; never when the outcome is unknown."""
        for attempt in range(tries):
            status, data = self.transport(method, path, params or {}, body)
            if 200 <= status < 300:
                return data
            unknown = status in (0, 408) or status >= 500
            if attempt < tries - 1 and (status == 429 or (unknown and method != "POST")):
                self.sleep(0.5 * 2 ** attempt)
                continue
            err = data.get("error") if isinstance(data.get("error"), dict) else data
            raise ApiError(status, err.get("code") or "", err.get("details") or err.get("message") or "",
                           unknown)
        raise AssertionError("unreachable")

    def _pages(self, path: str, key: str, **params) -> list[dict]:
        out, cursor = [], ""
        while True:
            data = self.call("GET", path, {**params, "limit": 200, **({"cursor": cursor} if cursor else {})})
            out += data.get(key) or []
            cursor = data.get("cursor") or ""
            if not cursor:
                return out

    def resting_orders(self) -> list[dict]:
        return self._pages("/portfolio/orders", "orders", status="resting")

    def orders_for(self, ticker: str, since_ts: float) -> list[dict]:
        return self._pages("/portfolio/orders", "orders", ticker=ticker, min_ts=int(since_ts))

    def order(self, order_id: str) -> dict:
        return self.call("GET", f"/portfolio/orders/{order_id}")["order"]

    def positions(self) -> list[dict]:
        return self._pages("/portfolio/positions", "market_positions", count_filter="position")

    def equity(self) -> float:
        """Cash plus the value of open positions, in dollars."""
        b = self.call("GET", "/portfolio/balance")
        return float(b["balance_dollars"]) + float(b.get("portfolio_value_dollars") or 0)

    def depths(self, tickers: list[str]) -> dict[str, Depth]:
        """Full order books: from the live copy if it's current, else up to 100 per request."""
        live = self.stream.books(tickers) if self.stream and tickers else None
        if live:
            return {t: depth_from_api(b) for t, b in live.items()}
        out = {}
        for i in range(0, len(tickers), 100):
            data = self.call("GET", "/markets/orderbooks", {"tickers": tickers[i:i + 100]})
            out.update({b["ticker"]: depth_from_api(b["orderbook_fp"]) for b in data["orderbooks"]})
        return out

    def create(self, body: dict) -> dict:
        return self.call("POST", ORDERS, body=body)

    def cancel(self, order_id: str, ticker: str) -> dict:
        return self.call("DELETE", f"{ORDERS}/{order_id}", {"market_ticker": ticker})

    def cancel_many(self, orders: list[dict]) -> dict[str, float]:
        """Cancel up to 20 orders per request. order_id -> contracts closed, only for the
        ones Kalshi confirms; the caller settles the rest one by one."""
        out = {}
        for i in range(0, len(orders), 20):
            body = {"orders": [{"order_id": o["order_id"], "market_ticker": o["ticker"]}
                               for o in orders[i:i + 20]]}
            for r in self.call("DELETE", f"{ORDERS}/batched", body=body)["orders"]:
                if not r.get("error"):
                    out[r["order_id"]] = float(r["reduced_by"])
        return out

    # Order groups: Kalshi cancels a whole group by itself once more than `limit`
    # contracts fill within 15 seconds (3 on the demo site).
    def new_group(self, limit: int) -> str:
        return self.call("POST", f"{GROUPS}/create", body={"contracts_limit": int(limit)})["order_group_id"]

    def group_tripped(self, group: str) -> bool:
        return bool(self.call("GET", f"{GROUPS}/{group}")["is_auto_cancel_enabled"])

    def set_group_limit(self, group: str, limit: int) -> None:
        self.call("PUT", f"{GROUPS}/{group}/limit", body={"contracts_limit": int(limit)})

    def reset_group(self, group: str) -> None:
        self.call("PUT", f"{GROUPS}/{group}/reset", body={})

    def delete_group(self, group: str) -> None:
        self.call("DELETE", f"{GROUPS}/{group}")

    def decrease(self, order_id: str, ticker: str, to: int) -> dict:
        return self.call("POST", f"{ORDERS}/{order_id}/decrease",
                         body={"reduce_to": f"{int(to)}.00", "market_ticker": ticker})
