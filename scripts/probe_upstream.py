#!/usr/bin/env python3
"""Optional read-only upstream contract probe for Polymarket public APIs.

Never invoked during offline unit tests or normal CLI usage. Exits non-zero on
empty market pages, invalid Data API v2 envelopes, broken pagination, non-finite
or drifted fee rates, invalid tick sizes, or missing active sample coverage.
"""

from __future__ import annotations

import json
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

USER_AGENT = "polymarket-checks-contract-probe/0.1 (+https://github.com/millibook/polymarket-checks)"


def _http_get(url: str, timeout: float = 10.0) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        return exc.code, None


def _parse_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_str_list(raw: Any) -> list[str] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, list) or len(raw) == 0:
        return None
    if not all(isinstance(x, str) and x.strip() != "" for x in raw):
        return None
    return [x.strip() for x in raw]


def _validate_keyset_market(m: Any, ver_param: str, id_field: str, failures: list[str], *, require_fields: bool) -> bool:
    if not isinstance(m, dict):
        failures.append(f"Gamma {ver_param} market row is not an object")
        return False
    if ver_param == "v2" and str(m.get("version", "")).lower() == "v1":
        failures.append("Gamma /markets/keyset (v2) returned a v1 market")
        return False
    enabled = m.get("enableOrderBook")
    if enabled is not None and not isinstance(enabled, bool):
        failures.append(f"Gamma {ver_param} market enableOrderBook must be boolean, got {enabled!r}")
        return False
    if not require_fields or not enabled:
        return bool(enabled)
    outcomes = _parse_str_list(m.get("outcomes"))
    ids = _parse_str_list(m.get(id_field))
    if outcomes is None or len(outcomes) < 2:
        failures.append(f"Gamma {ver_param} market has missing or invalid 'outcomes'")
        return False
    if ids is None:
        failures.append(f"Gamma {ver_param} market has missing or invalid '{id_field}'")
        return False
    if len(ids) != len(outcomes) or len(set(ids)) != len(ids):
        failures.append(f"Gamma {ver_param} market '{id_field}' length/uniqueness mismatch with 'outcomes'")
        return False
    return True


def _check_keyset(ver_param: str, http_get, failures: list[str]) -> None:
    url = f"https://gamma-api.polymarket.com/markets/keyset?limit=5&version={ver_param}"
    status, payload = http_get(url)
    if status != 200 or not isinstance(payload, dict):
        failures.append(f"Gamma /markets/keyset ({ver_param}) unexpected HTTP {status} or non-dict payload")
        return
    markets = payload.get("markets")
    if not isinstance(markets, list) or len(markets) == 0:
        failures.append(f"Gamma /markets/keyset ({ver_param}) returned empty markets list")
        return

    id_field = "positionIds" if ver_param == "v2" else "clobTokenIds"
    eligible_seen = 0
    before = len(failures)
    for m in markets:
        if _validate_keyset_market(m, ver_param, id_field, failures, require_fields=True):
            eligible_seen += 1
        if len(failures) > before:
            return

    if eligible_seen == 0:
        failures.append(f"Gamma /markets/keyset ({ver_param}) returned zero orderbook-enabled markets")
        return

    next_cur = payload.get("next_cursor")
    if next_cur is not None and (not isinstance(next_cur, str) or next_cur.strip() != ""):
        if not isinstance(next_cur, str):
            failures.append(f"Gamma /markets/keyset ({ver_param}) next_cursor must be a string, got {next_cur!r}")
            return
        qs = urllib.parse.urlencode({"limit": "5", "version": ver_param, "after_cursor": next_cur})
        p2_status, p2 = http_get(f"https://gamma-api.polymarket.com/markets/keyset?{qs}")
        if p2_status != 200 or not isinstance(p2, dict) or not isinstance(p2.get("markets"), list):
            failures.append(f"Gamma /markets/keyset ({ver_param}) pagination failed: HTTP {p2_status}")
            return
        p2_markets = p2["markets"]
        if len(p2_markets) == 0:
            failures.append(f"Gamma /markets/keyset ({ver_param}) pagination returned empty second page")
            return
        p2_before = len(failures)
        for m in p2_markets:
            if not isinstance(m, dict) or not m:
                failures.append(f"Gamma /markets/keyset ({ver_param}) page 2 contains empty or non-object row")
                return
            _validate_keyset_market(m, ver_param, id_field, failures, require_fields=False)
            if len(failures) > p2_before:
                return
        if p2.get("next_cursor") == next_cur:
            failures.append(f"Gamma /markets/keyset ({ver_param}) pagination cursor did not advance")
            return
        p1_ids = {m.get("id") for m in markets if isinstance(m, dict) and m.get("id") is not None}
        p2_ids = {m.get("id") for m in p2_markets if isinstance(m, dict) and m.get("id") is not None}
        if p1_ids and p2_ids and (p1_ids & p2_ids):
            failures.append(f"Gamma /markets/keyset ({ver_param}) pagination overlapped page 1 IDs: {sorted(p1_ids & p2_ids)}")


_TRADE_SAMPLE_KEYS = frozenset({"id", "price", "size", "timestamp", "asset", "conditionId"})


def _check_data_api(http_get, failures: list[str]) -> None:
    v1_status, _ = http_get("https://data-api.polymarket.com/trades?limit=1")
    if v1_status != 410:
        failures.append(f"Expected Data API v1 /trades HTTP 410, got HTTP {v1_status}")

    v2_status, v2_payload = http_get("https://data-api.polymarket.com/v2/trades?limit=1")
    if (
        v2_status != 200
        or not isinstance(v2_payload, dict)
        or not isinstance(v2_payload.get("data"), list)
        or not isinstance(v2_payload.get("pagination"), dict)
    ):
        failures.append(
            f"Data API v2 /v2/trades invalid envelope (expect dict with 'data' list and 'pagination' dict): HTTP {v2_status}"
        )
        return
    if len(v2_payload["data"]) == 0:
        failures.append("Data API v2 /v2/trades returned empty sample data (insufficient live sample)")
        return
    if len(v2_payload["pagination"]) == 0:
        failures.append("Data API v2 /v2/trades returned empty pagination metadata")
        return
    if not all(isinstance(row, dict) and bool(_TRADE_SAMPLE_KEYS & set(row.keys())) for row in v2_payload["data"]):
        failures.append("Data API v2 /v2/trades returned empty or unrecognized trade objects in 'data'")


def _check_active_coin(coin: str, expected_rate: float, base_slot: int, http_get, failures: list[str]) -> None:
    before = len(failures)
    body = None
    matched_slot = None
    for slot in (base_slot, base_slot - 300):
        st, candidate = http_get(f"https://gamma-api.polymarket.com/markets/slug/{coin}-updown-5m-{slot}")
        if st == 200 and isinstance(candidate, dict):
            body = candidate
            matched_slot = slot
            break
    if body is None:
        failures.append(f"Active {coin}-updown-5m lookup failed for slots {base_slot} and {base_slot - 300}")
        return

    if body.get("feesEnabled") is not True:
        failures.append(f"Active {coin}-updown-5m ({matched_slot}) expected feesEnabled=True, got {body.get('feesEnabled')!r}")

    sched = body.get("feeSchedule")
    if not isinstance(sched, dict) or "rate" not in sched:
        failures.append(f"Active {coin}-updown-5m ({matched_slot}) missing feeSchedule.rate")
    else:
        got = _parse_finite_float(sched["rate"])
        if got is None or not (0.0 <= got <= 0.20):
            failures.append(f"Active {coin}-updown-5m ({matched_slot}) feeSchedule.rate invalid/out of bounds: {sched['rate']!r}")
        elif abs(got - expected_rate) > 1e-9:
            failures.append(f"Active {coin}-updown-5m ({matched_slot}) feeSchedule.rate drifted: expected {expected_rate}, got {got}")
        if not _is_strict_int(sched.get("exponent")) or sched.get("exponent") != 1:
            failures.append(f"Active {coin}-updown-5m ({matched_slot}) feeSchedule.exponent drifted: expected int 1, got {sched.get('exponent')!r}")
        if sched.get("takerOnly") is not True:
            failures.append(f"Active {coin}-updown-5m ({matched_slot}) feeSchedule.takerOnly drifted: expected True, got {sched.get('takerOnly')!r}")

    cid = body.get("conditionId")
    if not isinstance(cid, str) or not cid.strip():
        failures.append(f"Active {coin}-updown-5m ({matched_slot}) missing conditionId")
        return

    clob_st, clob_body = http_get(f"https://clob.polymarket.com/clob-markets/{cid}")
    if clob_st != 200 or not isinstance(clob_body, dict):
        failures.append(f"CLOB /clob-markets/{cid} ({coin} {matched_slot}) unexpected HTTP {clob_st} or non-dict payload")
        return

    mts = _parse_finite_float(clob_body.get("mts"))
    if mts is None or not (0.0 < mts < 0.5):
        failures.append(f"CLOB /clob-markets/{cid} ({coin} {matched_slot}) missing or invalid mts: {clob_body.get('mts')!r}")

    fd = clob_body.get("fd")
    if not isinstance(fd, dict) or "r" not in fd:
        failures.append(f"CLOB /clob-markets/{cid} ({coin} {matched_slot}) missing fd.r")
    else:
        clob_r = _parse_finite_float(fd["r"])
        if clob_r is None or abs(clob_r - expected_rate) > 1e-9:
            failures.append(f"CLOB fd.r invalid or drifted for {coin}-updown-5m ({matched_slot}): expected {expected_rate}, got {fd['r']!r}")
        if not _is_strict_int(fd.get("e")) or fd.get("e") != 1:
            failures.append(f"CLOB fd.e drifted for {coin}-updown-5m ({matched_slot}): expected int 1, got {fd.get('e')!r}")
        if fd.get("to") is not True:
            failures.append(f"CLOB fd.to drifted for {coin}-updown-5m ({matched_slot}): expected True, got {fd.get('to')!r}")

    if len(failures) == before:
        print(f"Verified active {coin}-updown-5m ({matched_slot}): Gamma feeSchedule.rate={expected_rate}, CLOB fd.r={expected_rate}")


def run_probe(http_get=_http_get) -> list[str]:
    """Run semantic contract checks and return a list of failure descriptions."""
    failures: list[str] = []
    for ver_param in ("v1", "v2"):
        _check_keyset(ver_param, http_get, failures)
    _check_data_api(http_get, failures)

    aug_status, aug_market = http_get("https://gamma-api.polymarket.com/markets/slug/btc-updown-5m-1786665600")
    if aug_status != 200 or not isinstance(aug_market, dict):
        failures.append(f"Gamma historical slug check failed: HTTP {aug_status}")
    else:
        sched = aug_market.get("feeSchedule")
        if not isinstance(sched, dict) or "rate" not in sched:
            failures.append("Gamma historical BTC 5m market missing feeSchedule.rate")
        else:
            rate = _parse_finite_float(sched["rate"])
            if rate is None or not (0.0 <= rate <= 0.20):
                failures.append(f"Gamma historical BTC 5m feeSchedule.rate invalid/out of bounds: {sched['rate']!r}")
            else:
                print(f"Observed Gamma feeSchedule.rate for 2026-08-14 BTC 5m slug: {rate!r} (historical actual=0.07)")

    base_slot = (int(time.time()) // 300) * 300
    for coin, expected_rate in (("btc", 0.05), ("eth", 0.01), ("sol", 0.01), ("xrp", 0.01)):
        _check_active_coin(coin, expected_rate, base_slot, http_get, failures)
    return failures


def main() -> int:
    failures = run_probe()
    if failures:
        print("Upstream contract probe FAILED:", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print("Upstream contract probe passed (Gamma V1/V2 keyset + pagination + Data API v2 envelope + fee/tick bounds).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
