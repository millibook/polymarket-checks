"""Bundled cross-language JSON test vector runner."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ._resources import load_case_suite
from ._types import CheckResult, SuiteReport
from .book import check_book_scenario
from .clocks import check_clock_causality
from .fees import check_fee
from .identity import check_keyset_query, resolve_outcome_asset
from .settlement import check_settlement

_FEE_KEYS = frozenset({"status", "code", "expected_rate", "expected_fee"})
_FEE_INPUT_KEYS = frozenset({
    "category", "asset", "period", "trade_time", "shares", "price",
    "is_maker", "claimed_fee", "raw_clob_base_fee", "explicit_rate", "explicit_exponent",
})
_ID_KEYS = frozenset({"status", "code", "resolved_asset_id"})
_ID_INPUT_KEYS = frozenset({"version", "outcomes", "clobTokenIds", "positionIds", "target_outcome", "claimed_asset_id"})
_KEYSET_INPUT_KEYS = frozenset({"endpoint", "query_params", "as_of"})
_SETTLE_KEYS = frozenset({"status", "code", "expected_formula", "expected_window_seconds", "expected_winner"})
_SETTLE_INPUT_KEYS = frozenset({
    "domain", "period", "open_time", "price_to_beat", "close_spot",
    "official_settlement_price", "claimed_formula", "claimed_window_seconds", "claimed_winner",
})
_CLK_KEYS = frozenset({"status", "code"})
_CLK_INPUT_KEYS = frozenset({
    "clock_source", "exchange_ts_ms", "recv_ts_ns", "available_ts_ns", "decision_ts_ns",
    "bucket_start_ns", "bucket_width_ns", "close_ts_ms", "resolved_ts_ms",
    "uses_settlement_label", "is_post_resolution_snapshot", "requested_latency_ms",
})
_BOOK_KEYS = frozenset({"status", "code", "fills"})
_BOOK_INPUT_KEYS = frozenset({"tick_size", "fee_rate", "events", "orders"})
_FILL_KEYS = frozenset({"order_id", "filled_shares", "unfilled_shares", "vwap", "fee_usdc", "status"})
_REQUIRED_FILL_KEYS = frozenset({"order_id", "filled_shares"})


def _validate_expected(exp: Mapping[str, Any], allowed_keys: frozenset[str], actual: CheckResult) -> bool:
    if not set(exp.keys()).issubset(allowed_keys):
        return False
    if "status" not in exp or actual.status != exp["status"]:
        return False
    if "code" in exp and (exp["code"] is None or actual.code != exp["code"]):
        return False
    return True


def _record(
    outcomes: list[CheckResult],
    seen_ids: set[str],
    case: Mapping[str, Any],
    ok: bool,
    actual: CheckResult,
    *,
    input_keys_ok: bool,
) -> None:
    cid = str(case["id"])
    exp = case["expected"]
    dup_id = cid in seen_ids
    seen_ids.add(cid)
    passed = ok and input_keys_ok and not dup_id
    reason = ""
    if dup_id:
        reason = " [duplicate case id]"
    elif not input_keys_ok:
        reason = " [unexpected input key]"
    outcomes.append(
        CheckResult(
            status="PASS" if passed else "FAIL",
            code=cid,
            summary=f"{cid}{reason}: expected {exp}, got {actual.status} ({actual.code}, {actual.details})",
            details={"case_id": cid, "expected": exp, "actual": actual.to_dict()},
        )
    )


def _run_fee_cases(outcomes: list[CheckResult], seen_ids: set[str]) -> None:
    for c in load_case_suite("fees")["cases"]:
        inp, exp = c["input"], c["expected"]
        in_ok = set(inp.keys()).issubset(_FEE_INPUT_KEYS)
        raw_mk = inp.get("is_maker", False)
        actual = check_fee(
            shares=inp["shares"],
            price=inp["price"],
            claimed_fee=inp["claimed_fee"],
            trade_time=inp["trade_time"],
            category=inp["category"],
            asset=inp.get("asset"),
            period=inp.get("period"),
            is_maker=(None if raw_mk is None else bool(raw_mk)),
            explicit_rate=inp.get("explicit_rate"),
            explicit_exponent=inp.get("explicit_exponent"),
            raw_clob_base_fee=inp.get("raw_clob_base_fee"),
        )
        ok = _validate_expected(exp, _FEE_KEYS, actual) and all(
            actual.details.get(k) == exp[k] for k in ("expected_rate", "expected_fee") if k in exp
        )
        _record(outcomes, seen_ids, c, ok, actual, input_keys_ok=in_ok)


def _run_identity_cases(outcomes: list[CheckResult], seen_ids: set[str]) -> None:
    for c in load_case_suite("identity")["cases"]:
        inp, exp = c["input"], c["expected"]
        if "endpoint" in inp:
            in_ok = set(inp.keys()).issubset(_KEYSET_INPUT_KEYS)
            actual = check_keyset_query(inp["endpoint"], inp.get("query_params"), as_of=inp["as_of"])
        else:
            in_ok = set(inp.keys()).issubset(_ID_INPUT_KEYS)
            actual = resolve_outcome_asset(
                version=inp.get("version"),
                outcomes=inp.get("outcomes"),
                clob_token_ids=inp.get("clobTokenIds"),
                position_ids=inp.get("positionIds"),
                target_outcome=inp["target_outcome"],
                claimed_asset_id=inp.get("claimed_asset_id"),
            )
        ok = _validate_expected(exp, _ID_KEYS, actual) and (
            "resolved_asset_id" not in exp or actual.details.get("resolved_asset_id") == exp["resolved_asset_id"]
        )
        _record(outcomes, seen_ids, c, ok, actual, input_keys_ok=in_ok)


def _run_settlement_cases(outcomes: list[CheckResult], seen_ids: set[str]) -> None:
    for c in load_case_suite("settlement")["cases"]:
        inp, exp = c["input"], c["expected"]
        in_ok = set(inp.keys()).issubset(_SETTLE_INPUT_KEYS)
        actual = check_settlement(
            open_time=inp["open_time"],
            domain=inp["domain"],
            period=inp["period"],
            price_to_beat=inp.get("price_to_beat"),
            close_spot=inp.get("close_spot"),
            official_settlement_price=inp.get("official_settlement_price"),
            claimed_formula=inp.get("claimed_formula"),
            claimed_window_seconds=inp.get("claimed_window_seconds"),
            claimed_winner=inp.get("claimed_winner"),
        )
        ok = _validate_expected(exp, _SETTLE_KEYS, actual) and all(
            actual.details.get(k) == exp[k]
            for k in ("expected_formula", "expected_window_seconds", "expected_winner")
            if k in exp
        )
        _record(outcomes, seen_ids, c, ok, actual, input_keys_ok=in_ok)


def _run_clock_cases(outcomes: list[CheckResult], seen_ids: set[str]) -> None:
    for c in load_case_suite("clocks")["cases"]:
        inp, exp = c["input"], c["expected"]
        in_ok = set(inp.keys()).issubset(_CLK_INPUT_KEYS)
        actual = check_clock_causality(
            decision_ts_ns=inp["decision_ts_ns"],
            clock_source=inp.get("clock_source", "OBSERVED"),
            exchange_ts_ms=inp.get("exchange_ts_ms"),
            recv_ts_ns=inp.get("recv_ts_ns"),
            available_ts_ns=inp.get("available_ts_ns"),
            bucket_start_ns=inp.get("bucket_start_ns"),
            bucket_width_ns=inp.get("bucket_width_ns"),
            close_ts_ms=inp.get("close_ts_ms"),
            resolved_ts_ms=inp.get("resolved_ts_ms"),
            uses_settlement_label=bool(inp.get("uses_settlement_label", False)),
            is_post_resolution_snapshot=bool(inp.get("is_post_resolution_snapshot", False)),
            requested_latency_ms=inp.get("requested_latency_ms"),
        )
        _record(outcomes, seen_ids, c, _validate_expected(exp, _CLK_KEYS, actual), actual, input_keys_ok=in_ok)


def _fills_match(got_fills: list[dict[str, Any]], exp_fills: list[dict[str, Any]]) -> bool:
    if len(got_fills) != len(exp_fills):
        return False
    for got, exp in zip(got_fills, exp_fills, strict=True):
        if not isinstance(exp, Mapping) or not _REQUIRED_FILL_KEYS.issubset(exp.keys()):
            return False
        if not set(exp.keys()).issubset(_FILL_KEYS):
            return False
        if any(got.get(k) != exp[k] for k in _FILL_KEYS if k in exp):
            return False
    return True


def _run_book_cases(outcomes: list[CheckResult], seen_ids: set[str]) -> None:
    for c in load_case_suite("book")["cases"]:
        inp, exp = c["input"], c["expected"]
        in_ok = set(inp.keys()).issubset(_BOOK_INPUT_KEYS)
        actual, fills = check_book_scenario(
            events=inp["events"],
            orders=inp["orders"],
            tick_size=inp["tick_size"],
            fee_rate=inp["fee_rate"],
        )
        ok = _validate_expected(exp, _BOOK_KEYS, actual)
        if ok and "fills" in exp:
            ok = _fills_match([f.to_dict() for f in fills], exp["fills"])
        _record(outcomes, seen_ids, c, ok, actual, input_keys_ok=in_ok)


def run_builtin_cases() -> SuiteReport:
    """Execute all bundled cross-language JSON test vectors, rejecting unknown, duplicate, or null expectations."""
    outcomes: list[CheckResult] = []
    seen_ids: set[str] = set()
    _run_fee_cases(outcomes, seen_ids)
    _run_identity_cases(outcomes, seen_ids)
    _run_settlement_cases(outcomes, seen_ids)
    _run_clock_cases(outcomes, seen_ids)
    _run_book_cases(outcomes, seen_ids)
    return SuiteReport(
        title="Bundled Cross-Language Test Vector Suite",
        results=tuple(outcomes),
        metadata={
            "total_vectors": len(outcomes),
            "verified_trading_checks": sum(1 for r in outcomes if r.status == "PASS"),
        },
    )
