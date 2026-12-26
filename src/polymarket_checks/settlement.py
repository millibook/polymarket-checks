"""Historical Chainlink Spot vs 30s/60s TWAP settlement verification."""

from __future__ import annotations

from typing import Any

from ._resources import _thaw_copy, load_polymarket_ledger, parse_decimal, parse_utc_timestamp_s
from ._types import CheckResult

_GRID_SECONDS: dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}


def infer_grid_open_time_s(ts_s: int, domain: str, period: str) -> int | None:
    """Floor a trade timestamp onto the UTC market open slot for fixed crypto_updown periods."""
    if domain.strip().lower() != "crypto_updown":
        return None
    step = _GRID_SECONDS.get(period.strip().lower())
    if step is None:
        return None
    return ts_s - (ts_s % step)


def lookup_settlement_rule(
    open_time: str | int,
    *,
    domain: str = "crypto_updown",
    period: str = "5m",
    ledger: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve the active Chainlink settlement regime at market open time."""
    ts_s = parse_utc_timestamp_s(open_time)
    dom_norm = domain.strip().lower()
    per_norm = period.strip().lower()
    data = ledger if ledger is not None else load_polymarket_ledger()
    matches: list[dict[str, Any]] = []
    for rule in data.get("settlement_rules", ()):
        if rule.get("domain", "").lower() != dom_norm:
            continue
        periods = [p.lower() for p in rule.get("periods", [])]
        if per_norm not in periods:
            continue
        start_s = parse_utc_timestamp_s(rule["effective_from"])
        end_raw = rule.get("effective_to")
        end_s = parse_utc_timestamp_s(end_raw) if end_raw else None
        if ts_s >= start_s and (end_s is None or ts_s < end_s):
            matches.append(rule)
    if len(matches) > 1:
        ids = [str(m.get("id")) for m in matches]
        raise RuntimeError(f"Ambiguous overlapping settlement rules for ({domain}, {period}) at {open_time}: {ids}")
    return _thaw_copy(matches[0]) if matches else None


def _resolve_winner(settlement_px: str, strike_px: str, tie_rule: str = "gte_up") -> str:
    s_dec = parse_decimal(settlement_px, "settlement_price")
    k_dec = parse_decimal(strike_px, "price_to_beat")
    if tie_rule == "gte_up":
        return "UP" if s_dec >= k_dec else "DOWN"
    if tie_rule == "gt_up":
        return "UP" if s_dec > k_dec else "DOWN"
    raise ValueError(f"Unsupported tie_rule: {tie_rule!r}")


def check_settlement(
    *,
    open_time: str | int,
    domain: str = "crypto_updown",
    period: str = "5m",
    price_to_beat: str | None = None,
    close_spot: str | None = None,
    official_settlement_price: str | None = None,
    claimed_formula: str | None = None,
    claimed_window_seconds: int | None = None,
    claimed_winner: str | None = None,
) -> CheckResult:
    """Verify settlement regime, lookback window, and Spot-vs-TWAP winner consistency."""
    if claimed_winner is None and claimed_formula is None and claimed_window_seconds is None:
        return CheckResult(
            status="UNKNOWN",
            code="INSUFFICIENT_SETTLEMENT_CLAIMS",
            summary="No claimed winner, formula, or TWAP window supplied for settlement verification.",
            details={"expected_formula": None, "expected_window_seconds": None, "expected_winner": None},
        )

    rule = lookup_settlement_rule(open_time, domain=domain, period=period)
    if rule is None:
        return CheckResult(
            status="UNKNOWN",
            code="UNMODELED_SETTLEMENT_REGIME",
            summary=f"No historical settlement rule found for ({domain}, {period}) at {open_time}.",
            details={"expected_formula": None, "expected_window_seconds": None, "expected_winner": None},
        )

    exp_formula = str(rule["formula"])
    exp_window = int(rule["window_seconds"])
    tie_rule = str(rule.get("tie_rule", "gte_up"))

    exp_winner: str | None = None
    if price_to_beat is not None:
        if exp_formula == "chainlink_spot":
            ref_px = official_settlement_price if official_settlement_price is not None else close_spot
            if ref_px is not None:
                exp_winner = _resolve_winner(ref_px, price_to_beat, tie_rule)
        elif official_settlement_price is not None:
            exp_winner = _resolve_winner(official_settlement_price, price_to_beat, tie_rule)

    if (
        exp_formula == "chainlink_twap"
        and exp_winner is not None
        and claimed_winner is not None
        and claimed_winner.strip().upper() != exp_winner
    ):
        spot_winner = (
            _resolve_winner(close_spot, price_to_beat, tie_rule)
            if (close_spot is not None and price_to_beat is not None)
            else None
        )
        code = (
            "SPOT_VS_TWAP_SETTLEMENT_FLIP"
            if (claimed_formula == "chainlink_spot" or spot_winner == claimed_winner.strip().upper())
            else "WRONG_SETTLEMENT_OUTCOME"
        )
        return CheckResult(
            status="FAIL",
            code=code,
            summary=(
                f"Claimed winner {claimed_winner.upper()} contradicts official {exp_window}s TWAP outcome "
                f"{exp_winner} (price_to_beat={price_to_beat}, settlement_price={official_settlement_price})."
            ),
            details={
                "rule_id": rule["id"],
                "expected_formula": exp_formula,
                "expected_window_seconds": exp_window,
                "expected_winner": exp_winner,
            },
        )

    if claimed_formula is not None and claimed_formula.strip().lower() != exp_formula:
        return CheckResult(
            status="FAIL",
            code="WRONG_SETTLEMENT_FORMULA",
            summary=f"Market open {open_time} uses {exp_formula} ({exp_window}s), not {claimed_formula}.",
            details={
                "rule_id": rule["id"],
                "expected_formula": exp_formula,
                "expected_window_seconds": exp_window,
                "expected_winner": exp_winner,
            },
        )

    if claimed_window_seconds is not None and int(claimed_window_seconds) != exp_window:
        return CheckResult(
            status="FAIL",
            code="WRONG_SETTLEMENT_WINDOW",
            summary=f"Market open {open_time} ({period}) uses {exp_window}s TWAP window, not {claimed_window_seconds}s.",
            details={
                "rule_id": rule["id"],
                "expected_formula": exp_formula,
                "expected_window_seconds": exp_window,
                "expected_winner": exp_winner,
            },
        )

    if claimed_winner is not None and exp_winner is None:
        if exp_formula == "chainlink_twap" and official_settlement_price is None and price_to_beat is not None:
            return CheckResult(
                status="UNKNOWN",
                code="MISSING_OFFICIAL_TWAP_VALUE",
                summary=(
                    f"Cannot verify {claimed_winner.upper()} on {exp_window}s TWAP market without authoritative "
                    "settlement_price or full native TWAP stream."
                ),
                details={
                    "rule_id": rule["id"],
                    "expected_formula": exp_formula,
                    "expected_window_seconds": exp_window,
                    "expected_winner": None,
                },
            )
        return CheckResult(
            status="UNKNOWN",
            code="MISSING_SETTLEMENT_ANCHOR",
            summary=(
                f"Cannot verify claimed winner {claimed_winner.upper()} without price_to_beat and "
                "authoritative settlement price."
            ),
            details={
                "rule_id": rule["id"],
                "expected_formula": exp_formula,
                "expected_window_seconds": exp_window,
                "expected_winner": None,
            },
        )

    if exp_winner is not None and claimed_winner is not None and claimed_winner.strip().upper() != exp_winner:
        return CheckResult(
            status="FAIL",
            code="WRONG_SETTLEMENT_OUTCOME",
            summary=f"Claimed winner {claimed_winner.upper()} disagrees with expected outcome {exp_winner}.",
            details={
                "rule_id": rule["id"],
                "expected_formula": exp_formula,
                "expected_window_seconds": exp_window,
                "expected_winner": exp_winner,
            },
        )

    return CheckResult(
        status="PASS",
        code="SETTLEMENT_OK",
        summary=f"Settlement matches {rule['id']} ({exp_formula}, window={exp_window}s).",
        details={
            "rule_id": rule["id"],
            "expected_formula": exp_formula,
            "expected_window_seconds": exp_window,
            "expected_winner": exp_winner,
        },
    )
