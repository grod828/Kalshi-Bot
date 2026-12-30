"""Reads config.yaml, and refuses to start on anything it doesn't recognise."""
from __future__ import annotations

from pathlib import Path

import dists

NUM = (int, float)
STATES = ("ACTIVE", "LINEUP_CAUTION")
KINDS = ("winner", "spread", "total", "team_total", "player", "both_score")
SHAPE = {"dist": str, "sd": NUM, "df": NUM, "sigma": NUM, "r": NUM, "model": bool}
NEEDS = {"normal": ("sd",), "student_t": ("sd", "df"), "lognormal": ("sigma",), "poisson": (), "negbin": ("r",)}
MARKET = {"kind": str, "stat": str, "shape": str, "three_way": bool, "side": str}
SCHEMA = {
    "feed": {"books": {"*": {"weight": NUM, "sharp": bool}}, "stand_ins": list, "devig": str,
             "one_sided_power": NUM, "max_quote_age_s": NUM, "max_latency_s": NUM, "listing_refresh_s": NUM},
    "pricing": {k: NUM for k in ("kalshi_weight", "target_edge_cents", "adverse_selection_cents",
                                 "model_extra_cents", "model_max_sd", "model_max_sd_alone", "room_cents", "max_ladder_fix_cents",
                                 "min_price_cents", "max_price_cents")},
    "size": {k: NUM for k in ("max_line_dollars", "event_correlation", "inventory_aversion", "min_requote_ticks")},
    "execution": {"mode": str, "record": bool, "penny": bool, "min_net_edge_cents": NUM, "toxic_ticks": NUM,
                  "max_passive_edge_ticks": NUM, "min_order_life_s": NUM},
    "capital": {"max_total_capital_deployed": NUM, "max_event_worst_case_loss": NUM, "min_share": NUM,
                "volume_window_min": NUM, "collateral_return": bool},
    "telemetry": {"markout_minutes": [NUM], "webhooks": bool, "max_messages_per_hour": NUM, "quiet_min": NUM,
                  "daily_summary": bool, "event_loss_alert_dollars": NUM},
    "bands": {"*": [{"above": NUM, "edge": NUM, "size": NUM, "state": str}]},
    "safety": {k: NUM for k in ("open_hours", "cutoff_s", "steam_cents", "steam_window_s", "pulled_share",
                                "calm_polls", "forget_after_min", "max_book_gap_cents", "failures_to_halt",
                                "failures_to_quit")},
    "shapes": {"*": SHAPE},
    "leagues": {"*": {"feed": str, "sport": str, "bands": str, "series": {"*": MARKET}}},
}
OPTIONAL = {"sharp", "bands", *SHAPE, *MARKET} - {"dist", "kind"}


class BadSettings(ValueError):
    pass


def _check(value, want, at: str) -> None:
    if isinstance(want, dict):
        if not isinstance(value, dict):
            raise BadSettings(f"{at}: expected settings under it")
        for k, v in value.items():
            if k not in want and "*" not in want:
                raise BadSettings(f"{at}: unknown setting '{k}'")
            _check(v, want.get(k, want.get("*")), f"{at}.{k}".lstrip("."))
        for k in want:
            if k != "*" and k not in value and (at == "" or k not in OPTIONAL):
                raise BadSettings(f"{at or 'config.yaml'}: '{k}' is missing")
    elif isinstance(want, list):
        if not isinstance(value, list) or not value:
            raise BadSettings(f"{at}: expected a list")
        for i, v in enumerate(value):
            _check(v, want[0], f"{at}[{i + 1}]")
    elif not isinstance(value, want) or (want == NUM and (isinstance(value, bool) or value < 0)):
        raise BadSettings(f"{at}: {value!r} is not a valid value")


def check(s: dict) -> dict:
    _check(s, SCHEMA, "")
    for name, shape in s["shapes"].items():
        if shape["dist"] not in dists.DISTS:
            raise BadSettings(f"shapes.{name}: dist must be one of {', '.join(dists.DISTS)}")
        for need in NEEDS[shape["dist"]]:
            if not shape.get(need):
                raise BadSettings(f"shapes.{name}: {shape['dist']} needs '{need}'")
    for name, rows in s["bands"].items():
        if [r["above"] for r in rows] != sorted((r["above"] for r in rows), reverse=True) or rows[-1]["above"]:
            raise BadSettings(f"bands.{name}: rows must go from the earliest down to above: 0")
        if any(r["state"] not in STATES for r in rows):
            raise BadSettings(f"bands.{name}: state must be {' or '.join(STATES)}")
    if "default" not in s["bands"]:
        raise BadSettings("bands: 'default' is missing")
    if s["feed"]["devig"] not in ("power", "multiplicative"):
        raise BadSettings("feed.devig: power or multiplicative")
    if s["pricing"]["kalshi_weight"] > 1 or s["safety"]["pulled_share"] > 1:
        raise BadSettings("kalshi_weight and pulled_share go from 0 to 1")
    if s["execution"]["mode"] != "shadow":
        raise BadSettings("execution.mode: only 'shadow' exists (real prices, pretend orders). "
                          "This bot has no real-money mode")
    if s["execution"]["min_order_life_s"] >= s["feed"]["max_quote_age_s"]:
        raise BadSettings("execution.min_order_life_s must be below feed.max_quote_age_s, or nothing is ever placed")
    if not 0 < s["capital"]["min_share"] <= 1:
        raise BadSettings("capital.min_share: more than 0, at most 1 (1 gives every line full size)")
    if not 60 <= s["safety"]["cutoff_s"]:
        raise BadSettings("safety.cutoff_s: at least 60, so nothing rests into live play")
    unknown = set(s["feed"]["stand_ins"]) - set(s["feed"]["books"])
    if unknown:
        raise BadSettings(f"feed.stand_ins: {', '.join(sorted(unknown))} is not under feed.books")
    for lg, league in s["leagues"].items():
        if league.get("bands", "default") not in s["bands"]:
            raise BadSettings(f"leagues.{lg}: no bands called '{league['bands']}'")
        for t, m in league["series"].items():
            at = f"leagues.{lg}.{t}"
            if m["kind"] not in KINDS:
                raise BadSettings(f"{at}: kind must be one of {', '.join(KINDS)}")
            if m["kind"] not in ("winner", "both_score") and m.get("shape") not in s["shapes"]:
                raise BadSettings(f"{at}: needs a shape from the shapes list")
            if m["kind"] == "player" and not m.get("stat"):
                raise BadSettings(f"{at}: player markets need a stat")
            if m.get("side", "no") not in ("yes", "no"):
                raise BadSettings(f"{at}: side is yes or no")
    return s


def load(path: str | Path = Path(__file__).with_name("config.yaml")) -> dict:
    try:
        import yaml
    except ImportError:
        raise SystemExit("The any-sport engine needs one more package. Run:\n  .venv/bin/pip install pyyaml") from None
    try:
        with open(path) as f:
            return check(yaml.safe_load(f) or {})
    except (yaml.YAMLError, BadSettings, OSError) as e:
        raise SystemExit(f"{Path(path).name} has a problem: {e}") from None


def band(rows: list[dict], minutes: float) -> dict:
    return next((r for r in rows if minutes > r["above"]), rows[-1])
