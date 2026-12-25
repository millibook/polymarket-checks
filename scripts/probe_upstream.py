#!/usr/bin/env python3
"""Optional read-only upstream contract probe for Polymarket public APIs.

Never invoked during offline unit tests or normal CLI usage. Exits non-zero on
empty market pages, legacy Data API v2 bare-list envelopes, broken pagination,
out-of-range fee rates, or BTC/ETH fee-tier contract drift.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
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


def run_probe(http_get=_http_get) -> list[str]:
    """Run semantic contract checks and return a list of failure descriptions."""
    failures: list[str] = []

    # 1. Gamma keyset non-empty check + pagination cursor progress + V1/V2 field presence
    for ver_param in ("v1", "v2"):
        url = f"https://gamma-api.polymarket.com/markets/keyset?limit=5&version={ver_param}"
        status, payload = http_get(url)
        if status != 200 or not isinstance(payload, dict):
            failures.append(f"Gamma /markets/keyset ({ver_param}) unexpected HTTP {status} or non-dict payload")
            continue
        markets = payload.get("markets")
        if not isinstance(markets, list) or len(markets) == 0:
            failures.append(f"Gamma /markets/keyset ({ver_param}) returned empty markets list")
            continue
        for m in markets:
            if not m.get("enableOrderBook"):
                continue
            if "outcomes" not in m:
                failures.append(f"Gamma {ver_param} market missing 'outcomes'")
                break
            if ver_param == "v2" and "positionIds" not in m:
                failures.append("Gamma v2 market missing 'positionIds'")
                break
            if ver_param == "v1" and "clobTokenIds" not in m:
                failures.append("Gamma v1 market missing 'clobTokenIds'")
                break
        next_cur = payload.get("next_cursor")
        if next_cur:
            p2_status, p2 = http_get(f"{url}&after_cursor={next_cur}")
            if p2_status != 200 or not isinstance(p2, dict) or not isinstance(p2.get("markets"), list):
                failures.append(f"Gamma /markets/keyset ({ver_param}) pagination failed: HTTP {p2_status}")
            elif p2["markets"] and markets[0].get("id") == p2["markets"][0].get("id"):
                failures.append(f"Gamma /markets/keyset ({ver_param}) cursor returned duplicate first page")

    # 2. Data API v1 retirement (HTTP 410) & v2 strict {"data": [...], "pagination": {...}} envelope
    v1_status, _ = http_get("https://data-api.polymarket.com/trades?limit=1")
    if v1_status != 410:
        failures.append(f"Expected Data API v1 /trades HTTP 410, got HTTP {v1_status}")

    v2_status, v2_payload = http_get("https://data-api.polymarket.com/v2/trades?limit=1")
    if (
        v2_status != 200
        or not isinstance(v2_payload, dict)
        or not isinstance(v2_payload.get("data"), list)
        or "pagination" not in v2_payload
    ):
        failures.append(
            f"Data API v2 /v2/trades invalid envelope (expect dict with 'data' list and 'pagination'): HTTP {v2_status}"
        )

    # 3. Historical August 14, 2026 BTC 5m feeSchedule drift monitor + numeric bounds
    aug_status, aug_market = http_get(
        "https://gamma-api.polymarket.com/markets/slug/btc-updown-5m-1786665600"
    )
    if aug_status != 200 or not isinstance(aug_market, dict):
        failures.append(f"Gamma historical slug check failed: HTTP {aug_status}")
    else:
        sched = aug_market.get("feeSchedule")
        if not isinstance(sched, dict) or "rate" not in sched:
            failures.append("Gamma historical BTC 5m market missing feeSchedule.rate")
        else:
            rate = float(sched["rate"])
            if not (0.0 <= rate <= 0.20):
                failures.append(f"Gamma historical BTC 5m feeSchedule.rate out of bounds: {rate}")
            else:
                print(f"Observed Gamma feeSchedule.rate for 2026-08-14 BTC 5m slug: {rate!r} (historical actual=0.07)")

    # 4. Active BTC/ETH/SOL/XRP 5m deterministic slot cross-check across Gamma & CLOB
    base_slot = (int(time.time()) // 300) * 300
    for coin, expected_rate in (("btc", 0.05), ("eth", 0.01), ("sol", 0.01), ("xrp", 0.01)):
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
            continue

        sched = body.get("feeSchedule")
        if not isinstance(sched, dict) or "rate" not in sched:
            failures.append(f"Active {coin}-updown-5m ({matched_slot}) missing feeSchedule.rate")
        else:
            got = float(sched["rate"])
            if not (0.0 <= got <= 0.20):
                failures.append(f"Active {coin}-updown-5m ({matched_slot}) feeSchedule.rate out of bounds: {got}")
            elif abs(got - expected_rate) > 1e-9:
                failures.append(
                    f"Active {coin}-updown-5m ({matched_slot}) feeSchedule.rate drifted: expected {expected_rate}, got {got}"
                )
            if sched.get("exponent") != 1:
                failures.append(
                    f"Active {coin}-updown-5m ({matched_slot}) feeSchedule.exponent drifted: expected 1, got {sched.get('exponent')!r}"
                )
            if sched.get("takerOnly") is not True:
                failures.append(
                    f"Active {coin}-updown-5m ({matched_slot}) feeSchedule.takerOnly drifted: expected True, got {sched.get('takerOnly')!r}"
                )

        cid = body.get("conditionId")
        if not isinstance(cid, str) or not cid:
            failures.append(f"Active {coin}-updown-5m ({matched_slot}) missing conditionId")
            continue

        clob_st, clob_body = http_get(f"https://clob.polymarket.com/clob-markets/{cid}")
        if clob_st != 200 or not isinstance(clob_body, dict):
            failures.append(f"CLOB /clob-markets/{cid} ({coin} {matched_slot}) unexpected HTTP {clob_st} or non-dict payload")
            continue

        fd = clob_body.get("fd")
        if not isinstance(fd, dict) or "r" not in fd:
            failures.append(f"CLOB /clob-markets/{cid} ({coin} {matched_slot}) missing fd.r")
        else:
            clob_r = float(fd["r"])
            if abs(clob_r - expected_rate) > 1e-9:
                failures.append(
                    f"CLOB fd.r drifted for {coin}-updown-5m ({matched_slot}): expected {expected_rate}, got {clob_r}"
                )
            if fd.get("e") != 1:
                failures.append(
                    f"CLOB fd.e drifted for {coin}-updown-5m ({matched_slot}): expected 1, got {fd.get('e')!r}"
                )
            if fd.get("to") is not True:
                failures.append(
                    f"CLOB fd.to drifted for {coin}-updown-5m ({matched_slot}): expected True, got {fd.get('to')!r}"
                )
        print(f"Verified active {coin}-updown-5m ({matched_slot}): Gamma feeSchedule.rate={expected_rate}, CLOB fd.r={expected_rate}")

    return failures


def main() -> int:
    failures = run_probe()
    if failures:
        print("Upstream contract probe FAILED:", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print("Upstream contract probe passed (Gamma V1/V2 keyset + pagination + Data API v2 envelope + fee bounds).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
