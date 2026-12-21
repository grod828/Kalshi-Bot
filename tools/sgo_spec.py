"""Check the SportsGameOdds adapter against SGO's own OpenAPI spec, no API key.

SGO's Python SDK (github.com/SportsGameOdds/sports-odds-api-python) embeds the
API's OpenAPI spec, gzipped and base64-encoded, in scripts/mock (it feeds the
SDK's Prism mock server). Any branch or tag works as --ref:
  main     latest SDK build (newest spec)        <- default
  v1.3.0   a release tag: pin it for reproducible checks
  next / generated  older working branches (next also embeds a spec)

  python tools/sgo_spec.py --ref main --out sgo_openapi.json   # save the spec
  python tools/sgo_spec.py --ref v1.3.0 --check                # verify adapter

--check confirms every request parameter (sgo_adapter.REQUEST_PARAMS) and
response field (RESPONSE_FIELDS) exists in the spec. Fields that the schema
omits but the spec's EXAMPLE responses contain (altLines) pass as "example".
Exit code 1 if anything is missing. Downloaded data is only decoded, never run.

To exercise the HTTP path without a key, serve the saved spec with Prism and
point the adapter at it:
  npm exec --package=@stainless-api/prism-cli@5.15.0 -- prism mock sgo_openapi.json
  SGO_BASE_URL=http://127.0.0.1:4010 ODDS_VENDOR=sportsgameodds python run_phase1.py --live
"""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import re
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

RAW = "https://raw.githubusercontent.com/SportsGameOdds/sports-odds-api-python/{ref}/scripts/mock"


def spec_from_mock_script(text: str) -> dict:
    m = re.search(r'EMBEDDED_SPEC="([A-Za-z0-9+/=]+)"', text)
    if not m:
        raise SystemExit("no embedded spec in that scripts/mock (try --ref main)")
    return json.loads(gzip.decompress(base64.b64decode(m.group(1))))


def fetch_spec(ref: str) -> dict:
    with urllib.request.urlopen(RAW.format(ref=ref), timeout=60) as r:
        return spec_from_mock_script(r.read().decode())


def _res(spec: dict, o):
    while isinstance(o, dict) and "$ref" in o:
        node = spec
        for k in o["$ref"].lstrip("#/").split("/"):
            node = node[k]
        o = node
    return o


def _props(spec: dict, o) -> dict:
    o = _res(spec, o)
    out = dict(o.get("properties", {}))
    for sub in o.get("allOf", []) + o.get("anyOf", []) + o.get("oneOf", []):
        out.update(_props(spec, sub))
    return out


def in_schema(spec: dict, root, path) -> bool:
    o = root
    for k in path:
        o = _res(spec, o)
        if k == "[]":
            o = o.get("items")
        elif k == "{}":
            o = o.get("additionalProperties")
        else:
            o = _props(spec, o).get(k)
        if not isinstance(o, dict):
            return False
    return True


def in_examples(examples: list, path) -> bool:
    def walk(v, p):
        if not p:
            return True
        k, rest = p[0], p[1:]
        if k == "[]":
            return isinstance(v, list) and any(walk(x, rest) for x in v)
        if k == "{}":
            return isinstance(v, dict) and any(walk(x, rest) for x in v.values())
        return isinstance(v, dict) and k in v and walk(v[k], rest)
    return any(walk(ev, path) for ex in examples for ev in ex.get("data", []))


def check(spec: dict) -> bool:
    import sgo_adapter
    get = spec["paths"]["/events/"]["get"]
    names = {_res(spec, p)["name"] for p in get["parameters"]}
    schema = _res(spec, get["responses"]["200"]["content"]["application/json"]["schema"])
    event = _res(spec, _props(spec, schema)["data"])["items"]
    examples = [_res(spec, e).get("value", {}) for e in
                get["responses"]["200"]["content"]["application/json"].get("examples", {}).values()]
    ok = True
    print(f"SportsGameOdds spec {spec['info'].get('version')} vs sgo_adapter")
    for p in sgo_adapter.REQUEST_PARAMS:
        good = p in names
        ok &= good
        print(f"  param  {p:22s} {'ok' if good else 'MISSING'}")
    for path in sgo_adapter.RESPONSE_FIELDS:
        where = ("schema" if in_schema(spec, event, path)
                 else "example" if in_examples(examples, path) else None)
        ok &= where is not None
        print(f"  field  {'.'.join(path):40s} {where or 'MISSING'}")
    print("OK" if ok else "MISMATCH: update sgo_adapter or check the API docs")
    return ok


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--ref", default="main", help="SDK branch or tag (default main)")
    ap.add_argument("--out", help="save the decoded OpenAPI spec to this file")
    ap.add_argument("--spec", help="use an already-saved spec file instead of downloading")
    ap.add_argument("--check", action="store_true", help="verify the adapter against the spec")
    a = ap.parse_args()
    spec = json.load(open(a.spec)) if a.spec else fetch_spec(a.ref)
    if a.out:
        with open(a.out, "w") as f:
            json.dump(spec, f)
        print(f"saved spec {spec['info'].get('version')} ({a.ref}) to {a.out}")
    if a.check:
        sys.exit(0 if check(spec) else 1)
