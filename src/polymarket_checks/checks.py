"""High-level batch verification for user trade logs and bundled cross-language suites."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from ._resources import coerce_table_decimal, load_case_suite, parse_timestamp_ns, parse_utc_timestamp_s
from ._types import CheckResult, SuiteReport
from .book import OrderBookVerifier, check_book_scenario
from .clocks import check_clock_causality
from .fees import check_fee, lookup_fee_rule
from .identity import check_keyset_query, resolve_outcome_asset
from .inputs import iter_book_events_for_orders, load_rows_with_schema
from .settlement import check_settlement, infer_grid_open_time_s


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in {"1", "true", "yes", "maker"}
    return bool(val)


def _event_ts_ns(event: Mapping[str, Any]) -> int | None:
    if event.get("timestamp_ns") is not None:
        return int(event["timestamp_ns"])
    if event.get("recv_ts_ns") is not None:
        return int(event["recv_ts_ns"])
    if event.get("exchange_ts_ms") is not None:
        return int(event["exchange_ts_ms"]) * 1_000_000
    return None


def _validate_row(row: dict[str, Any], row_id: str, seen_ids: set[str], *, allow_float: bool) -> list[CheckResult]:
    """Run Check #0 (input sanity) on every row so malformed CSVs never silently exit green."""
    errs: list[CheckResult] = []
    if "trade_id" in row:
        if row_id in seen_ids:
            errs.append(
                CheckResult(
                    status="FAIL",
                    code="DUPLICATE_TRADE_ID",
                    summary=f"[{row_id}] Duplicate trade/order identifier detected.",
                    details={"row_id": row_id},
                )
            )
        seen_ids.add(row_id)

    if "shares" in row:
        try:
            sh = coerce_table_decimal(row["shares"], "shares", allow_float=allow_float)
            if sh <= 0:
                errs.append(
                    CheckResult(
                        status="FAIL",
                        code="INVALID_SHARES",
                        summary=f"[{row_id}] shares must be strictly positive (got {sh}).",
                        details={"row_id": row_id, "shares": str(sh)},
                    )
                )
            else:
                row["shares"] = sh
        except ValueError as exc:
            errs.append(
                CheckResult(status="FAIL", code="INVALID_SHARES", summary=f"[{row_id}] {exc}", details={"row_id": row_id})
            )

    if "price" in row:
        try:
            px = coerce_table_decimal(row["price"], "price", allow_float=allow_float)
            if px <= 0 or px >= 1:
                errs.append(
                    CheckResult(
                        status="FAIL",
                        code="INVALID_PRICE_BOUNDS",
                        summary=f"[{row_id}] Binary market price must lie strictly in (0, 1) (got {px}).",
                        details={"row_id": row_id, "price": str(px)},
                    )
                )
            else:
                row["price"] = px
        except ValueError as exc:
            errs.append(
                CheckResult(status="FAIL", code="INVALID_PRICE_BOUNDS", summary=f"[{row_id}] {exc}", details={"row_id": row_id})
            )

    if "side" in row:
        side_u = str(row["side"]).strip().upper()
        if side_u not in {"BUY", "SELL"}:
            errs.append(
                CheckResult(
                    status="FAIL",
                    code="INVALID_SIDE",
                    summary=f"[{row_id}] side must be BUY or SELL (got {row['side']!r}).",
                    details={"row_id": row_id, "side": str(row["side"])},
                )
            )
        else:
            row["side"] = side_u

    if "claimed_fee" in row:
        try:
            fee = coerce_table_decimal(row["claimed_fee"], "claimed_fee", allow_float=allow_float)
            if fee < 0:
                errs.append(
                    CheckResult(
                        status="FAIL",
                        code="INVALID_FEE_VALUE",
                        summary=f"[{row_id}] claimed_fee must be non-negative (got {fee}).",
                        details={"row_id": row_id, "claimed_fee": str(fee)},
                    )
                )
            else:
                row["claimed_fee"] = fee
        except ValueError as exc:
            errs.append(
                CheckResult(status="FAIL", code="INVALID_FEE_VALUE", summary=f"[{row_id}] {exc}", details={"row_id": row_id})
            )

    if "trade_time" in row:
        try:
            parse_timestamp_ns(row["trade_time"], "trade_time")
        except ValueError as exc:
            errs.append(
                CheckResult(status="FAIL", code="INVALID_TIMESTAMP", summary=f"[{row_id}] {exc}", details={"row_id": row_id})
            )

    return errs


def check_trades(
    source: str | Path | Iterable[Mapping[str, Any]] | Any,
    *,
    column_map: str | Path | Mapping[str, str] | None = None,
    book_events: str | Path | Iterable[dict[str, Any]] | None = None,
    requested_latency_ms: int | None = 205,
    default_order_type: str = "FAK",
    allow_float: bool = True,
) -> SuiteReport:
    """Run all applicable correctness checks (validity, fees, identity, clocks, settlement, L2).

    Enforces chronological order-book replay: events are applied strictly up to each order's
    `decision_ts_ns + requested_latency_ms` arrival timestamp, never preloaded from the future.
    When `requested_latency_ms is None`, L2 replay is skipped cleanly. Missing columns produce
    explicit per-category `SKIPPED` / `UNKNOWN` coverage metadata rather than silent green runs.
    """
    rows, raw_columns = load_rows_with_schema(source, column_map=column_map)
    results: list[CheckResult] = []
    seen_ids: set[str] = set()
    total_rows = len(rows)

    cov: dict[str, dict[str, Any]] = {
        "input_validity": {"checked": 0, "total": total_rows, "status": "SKIPPED", "missing_hint": "Add rows"},
        "fees": {"checked": 0, "total": total_rows, "status": "SKIPPED", "missing_hint": "Add claimed_fee, shares, price, trade_time, asset, period"},
        "identity": {"checked": 0, "total": total_rows, "status": "SKIPPED", "missing_hint": "Add outcomes, target_outcome, clobTokenIds/positionIds"},
        "clocks": {"checked": 0, "total": total_rows, "status": "SKIPPED", "missing_hint": "Add decision_ts_ns and recv_ts_ns/available_ts_ns"},
        "settlement": {"checked": 0, "total": total_rows, "status": "SKIPPED", "missing_hint": "Add claimed_winner, price_to_beat, official_settlement_price"},
        "l2_execution": {
            "checked": 0,
            "total": total_rows,
            "status": "SKIPPED" if requested_latency_ms is None else "UNKNOWN",
            "missing_hint": (
                "Latency check disabled (--latency-ms -1)"
                if requested_latency_ms is None
                else "Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet)"
            ),
        },
    }

    verified_trading_checks = 0
    valid_rows: list[tuple[int, str, dict[str, Any]]] = []

    for idx, r in enumerate(rows, start=1):
        row_id = str(r.get("trade_id", f"row-{idx}"))
        cov["input_validity"]["checked"] += 1
        row_errs = _validate_row(r, row_id, seen_ids, allow_float=allow_float)
        if row_errs:
            results.extend(row_errs)
            continue
        valid_rows.append((idx, row_id, r))

    if total_rows > 0:
        has_val_fail = any(r.code.startswith(("INVALID_", "DUPLICATE_")) for r in results)
        cov["input_validity"]["status"] = "FAIL" if has_val_fail else "PASS"

    cat_statuses: dict[str, list[str]] = {k: [] for k in ("fees", "identity", "clocks", "settlement", "l2_execution")}

    for _, row_id, r in valid_rows:
        # 1. Fee verification (never silently guess asset="BTC" or period="5m")
        if all(k in r for k in ("shares", "price", "claimed_fee", "trade_time")):
            f_res = check_fee(
                shares=r["shares"],
                price=r["price"],
                claimed_fee=r["claimed_fee"],
                trade_time=r["trade_time"],
                category=str(r.get("category", "crypto_updown_short")),
                asset=str(r["asset"]) if "asset" in r else None,
                period=str(r["period"]) if "period" in r else None,
                is_maker=_parse_bool(r.get("is_maker", False)),
                raw_clob_base_fee=int(r["raw_clob_base_fee"]) if "raw_clob_base_fee" in r else None,
            )
            cov["fees"]["checked"] += 1
            cat_statuses["fees"].append(f_res.status)
            if f_res.status in {"PASS", "FAIL"}:
                verified_trading_checks += 1
            results.append(
                CheckResult(
                    status=f_res.status,
                    code=f_res.code,
                    summary=f"[{row_id}] {f_res.summary}",
                    details={"row_id": row_id, **f_res.details},
                )
            )

        # 2. Protocol V1/V2 outcome-token pairing verification
        if "outcomes" in r and "target_outcome" in r and ("clob_token_ids" in r or "position_ids" in r or "version" in r):
            id_res = resolve_outcome_asset(
                version=str(r["version"]) if "version" in r else "v1",
                outcomes=r["outcomes"],
                clob_token_ids=r.get("clob_token_ids"),
                position_ids=r.get("position_ids"),
                target_outcome=str(r["target_outcome"]),
                claimed_asset_id=str(r["token_id"]) if "token_id" in r else None,
            )
            cov["identity"]["checked"] += 1
            cat_statuses["identity"].append(id_res.status)
            if id_res.status in {"PASS", "FAIL"}:
                verified_trading_checks += 1
            results.append(
                CheckResult(
                    status=id_res.status,
                    code=id_res.code,
                    summary=f"[{row_id}] {id_res.summary}",
                    details={"row_id": row_id, **id_res.details},
                )
            )

        # 3. Clock causality verification
        if "decision_ts_ns" in r:
            default_clock_src = (
                "OBSERVED"
                if ("recv_ts_ns" in r or "available_ts_ns" in r)
                else ("BUCKET_LABEL" if "bucket_start_ns" in r else "UNKNOWN")
            )
            c_res = check_clock_causality(
                decision_ts_ns=r["decision_ts_ns"],
                clock_source=str(r.get("clock_source", default_clock_src)),
                exchange_ts_ms=r.get("exchange_ts_ms"),
                recv_ts_ns=r.get("recv_ts_ns"),
                available_ts_ns=r.get("available_ts_ns"),
                bucket_start_ns=r.get("bucket_start_ns"),
                bucket_width_ns=r.get("bucket_width_ns"),
                close_ts_ms=r.get("close_ts_ms"),
                resolved_ts_ms=r.get("resolved_ts_ms"),
                uses_settlement_label=_parse_bool(r.get("uses_settlement_label", False)),
                is_post_resolution_snapshot=_parse_bool(r.get("is_post_resolution_snapshot", False)),
                requested_latency_ms=requested_latency_ms,
            )
            cov["clocks"]["checked"] += 1
            cat_statuses["clocks"].append(c_res.status)
            if c_res.status in {"PASS", "FAIL"}:
                verified_trading_checks += 1
            results.append(
                CheckResult(
                    status=c_res.status,
                    code=c_res.code,
                    summary=f"[{row_id}] {c_res.summary}",
                    details={"row_id": row_id, **c_res.details},
                )
            )

        # 4. Settlement regime & Spot-vs-TWAP flip verification (prefer explicit open_time)
        if ("open_time" in r or "trade_time" in r) and any(
            k in r for k in ("claimed_winner", "claimed_formula", "claimed_window_seconds")
        ):
            period_s = str(r.get("period", "5m"))
            domain_s = str(r.get("domain", "crypto_updown"))
            if "open_time" in r:
                open_ref: str | int = r["open_time"]
            else:
                trade_s = parse_utc_timestamp_s(r["trade_time"])
                inferred = infer_grid_open_time_s(trade_s, domain_s, period_s)
                open_ref = inferred if inferred is not None else trade_s
            s_res = check_settlement(
                open_time=open_ref,
                domain=domain_s,
                period=period_s,
                price_to_beat=str(r["price_to_beat"]) if "price_to_beat" in r else None,
                close_spot=str(r["close_spot"]) if "close_spot" in r else None,
                official_settlement_price=(
                    str(r["official_settlement_price"]) if "official_settlement_price" in r else None
                ),
                claimed_formula=str(r["claimed_formula"]) if "claimed_formula" in r else None,
                claimed_window_seconds=(
                    int(r["claimed_window_seconds"]) if "claimed_window_seconds" in r else None
                ),
                claimed_winner=str(r["claimed_winner"]) if "claimed_winner" in r else None,
            )
            cov["settlement"]["checked"] += 1
            cat_statuses["settlement"].append(s_res.status)
            if s_res.status in {"PASS", "FAIL"}:
                verified_trading_checks += 1
            results.append(
                CheckResult(
                    status=s_res.status,
                    code=s_res.code,
                    summary=f"[{row_id}] {s_res.summary}",
                    details={"row_id": row_id, **s_res.details},
                )
            )

    # 5. Chronological L2 order-book depth & latency feasibility check
    if requested_latency_ms is not None:
        if book_events is None:
            if valid_rows:
                results.append(
                    CheckResult(
                        status="UNKNOWN",
                        code="MISSING_MILLISECOND_L2_BOOK",
                        summary=(
                            f"Execution feasibility at +{requested_latency_ms}ms cannot be verified from trade "
                            "rows or 1s snapshots alone; supply millisecond L2 events (--book-events)."
                        ),
                        details={"requested_latency_ms": requested_latency_ms, "rows_evaluated": len(valid_rows)},
                    )
                )
                cat_statuses["l2_execution"].append("UNKNOWN")
        else:
            order_candidates = [
                (idx, row_id, r)
                for idx, row_id, r in valid_rows
                if all(k in r for k in ("token_id", "side", "shares"))
            ]
            if order_candidates:
                verifier = OrderBookVerifier()
                ev_stream = iter_book_events_for_orders(
                    book_events,
                    [r for _, _, r in order_candidates],
                    max_latency_ms=requested_latency_ms,
                )
                raw_events = list(ev_stream)
                has_ev_clocks = bool(raw_events) and all(_event_ts_ns(ev) is not None for ev in raw_events)

                if has_ev_clocks:
                    timed_events = sorted(
                        ((int(_event_ts_ns(ev) or 0), ei, ev) for ei, ev in enumerate(raw_events)),
                        key=lambda x: (x[0], x[1]),
                    )
                    timed_orders: list[tuple[int, int, str, dict[str, Any]]] = []
                    for idx, row_id, r in order_candidates:
                        if "decision_ts_ns" in r:
                            dec_ns, dec_res = parse_timestamp_ns(r["decision_ts_ns"], "decision_ts_ns")
                        elif "trade_time" in r:
                            dec_ns, dec_res = parse_timestamp_ns(r["trade_time"], "trade_time")
                        else:
                            cov["l2_execution"]["checked"] += 1
                            cat_statuses["l2_execution"].append("UNKNOWN")
                            results.append(
                                CheckResult(
                                    status="UNKNOWN",
                                    code="MISSING_DECISION_CLOCK_FOR_L2",
                                    summary=f"[{row_id}] Order lacks decision_ts_ns/trade_time for temporal L2 replay.",
                                    details={"row_id": row_id},
                                )
                            )
                            continue
                        if requested_latency_ms > 0 and dec_res in {"s", "iso_s"} and "decision_ts_ns" not in r:
                            cov["l2_execution"]["checked"] += 1
                            cat_statuses["l2_execution"].append("UNKNOWN")
                            results.append(
                                CheckResult(
                                    status="UNKNOWN",
                                    code="INSUFFICIENT_DECISION_CLOCK_PRECISION",
                                    summary=(
                                        f"[{row_id}] Sub-second +{requested_latency_ms}ms replay requires "
                                        "decision_ts_ns or sub-second trade_time."
                                    ),
                                    details={"row_id": row_id, "resolution": dec_res},
                                )
                            )
                            continue
                        arrival_ns = dec_ns + requested_latency_ms * 1_000_000
                        timed_orders.append((arrival_ns, idx, row_id, r))

                    timed_orders.sort(key=lambda x: (x[0], x[1]))
                    ei = 0
                    for arrival_ns, _, row_id, r in timed_orders:
                        while ei < len(timed_events) and timed_events[ei][0] <= arrival_ns:
                            err = verifier.apply_event(timed_events[ei][2])
                            if err is not None:
                                results.append(err)
                            ei += 1
                        verified_trading_checks += _audit_single_l2_order(
                            verifier, row_id, r, default_order_type, requested_latency_ms, cov, cat_statuses, results
                        )
                else:
                    # Untimed static event fixtures (legacy unit scenario support).
                    for ev in raw_events:
                        err = verifier.apply_event(ev)
                        if err is not None:
                            results.append(err)
                    for _, row_id, r in order_candidates:
                        verified_trading_checks += _audit_single_l2_order(
                            verifier, row_id, r, default_order_type, requested_latency_ms, cov, cat_statuses, results
                        )

    for cat, sts in cat_statuses.items():
        if not sts:
            continue
        if "FAIL" in sts:
            cov[cat]["status"] = "FAIL"
        elif "UNKNOWN" in sts:
            cov[cat]["status"] = "UNKNOWN"
        elif "WARN" in sts:
            cov[cat]["status"] = "WARN"
        else:
            cov[cat]["status"] = "PASS"

    if not results:
        results.append(
            CheckResult(
                status="UNKNOWN",
                code="NO_CHECKABLE_COLUMNS",
                summary="Input contained no recognized fee, identity, clock, settlement, or order columns; pass --map.",
                details={"rows_read": total_rows},
            )
        )

    return SuiteReport(
        title="Polymarket Backtest Verification Report",
        results=tuple(results),
        metadata={
            "rows_read": total_rows,
            "raw_columns": raw_columns,
            "has_book_events": book_events is not None,
            "requested_latency_ms": requested_latency_ms,
            "verified_trading_checks": verified_trading_checks,
            "coverage": cov,
        },
    )


def _audit_single_l2_order(
    verifier: OrderBookVerifier,
    row_id: str,
    r: dict[str, Any],
    default_order_type: str,
    requested_latency_ms: int,
    cov: dict[str, dict[str, Any]],
    cat_statuses: dict[str, list[str]],
    results: list[CheckResult],
) -> int:
    is_maker = _parse_bool(r.get("is_maker", False))
    fee_rate = Decimal("0.05")
    fee_exp = 1
    if not is_maker and "trade_time" in r:
        rule = lookup_fee_rule(
            r["trade_time"],
            str(r.get("category", "crypto_updown_short")),
            asset=str(r["asset"]) if "asset" in r else None,
            period=str(r["period"]) if "period" in r else None,
        )
        if rule is None:
            cov["l2_execution"]["checked"] += 1
            cat_statuses["l2_execution"].append("UNKNOWN")
            results.append(
                CheckResult(
                    status="UNKNOWN",
                    code="UNMODELED_FEE_ERA",
                    summary=f"[{row_id}] Cannot price L2 execution fee: no fee rule covers this trade timestamp/asset.",
                    details={"row_id": row_id},
                )
            )
            return 0
        fee_rate = Decimal(rule["rate"])
        fee_exp = int(rule.get("exponent", 1))

    b_res, fill = verifier.execute_order(
        order_id=row_id,
        token_id=str(r["token_id"]),
        side=str(r["side"]),
        shares=r["shares"],
        limit_price=r.get("price"),
        order_type=default_order_type,
        fee_rate=fee_rate,
        fee_exponent=fee_exp,
        is_maker=is_maker,
    )
    cov["l2_execution"]["checked"] += 1

    if b_res.status != "PASS" or fill is None:
        cat_statuses["l2_execution"].append(b_res.status)
        results.append(
            CheckResult(
                status=b_res.status,
                code=b_res.code,
                summary=f"[{row_id}] {b_res.summary}",
                details={"row_id": row_id, **b_res.details},
            )
        )
        return 1 if b_res.status == "FAIL" else 0

    if fill.filled_shares < fill.requested_shares:
        cat_statuses["l2_execution"].append("FAIL")
        results.append(
            CheckResult(
                status="FAIL",
                code="UNFILLABLE_AT_ARRIVAL_DEPTH",
                summary=(
                    f"[{row_id}] Claimed {fill.requested_shares} sh at limit {r.get('price')}, "
                    f"but only {fill.filled_shares} sh available at +{requested_latency_ms}ms ({fill.status})."
                ),
                details={"row_id": row_id, "requested_latency_ms": requested_latency_ms, **fill.to_dict()},
            )
        )
        return 1

    cat_statuses["l2_execution"].append("PASS")
    results.append(
        CheckResult(
            status="PASS",
            code="BOOK_EXECUTION_OK",
            summary=f"[{row_id}] {b_res.summary}",
            details={"row_id": row_id, "requested_latency_ms": requested_latency_ms, **fill.to_dict()},
        )
    )
    return 1


def run_builtin_cases() -> SuiteReport:
    """Execute all bundled cross-language JSON test vectors, asserting every expected field."""
    outcomes: list[CheckResult] = []

    for c in load_case_suite("fees")["cases"]:
        inp, exp = c["input"], c["expected"]
        actual = check_fee(
            shares=inp["shares"],
            price=inp["price"],
            claimed_fee=inp["claimed_fee"],
            trade_time=inp["trade_time"],
            category=inp["category"],
            asset=inp.get("asset"),
            period=inp.get("period"),
            is_maker=bool(inp.get("is_maker", False)),
            raw_clob_base_fee=inp.get("raw_clob_base_fee"),
        )
        ok = (
            actual.status == exp["status"]
            and ("expected_rate" not in exp or actual.details.get("expected_rate") == exp["expected_rate"])
            and ("expected_fee" not in exp or actual.details.get("expected_fee") == exp["expected_fee"])
            and (exp.get("code") is None or actual.code == exp["code"])
        )
        outcomes.append(
            CheckResult(
                status="PASS" if ok else "FAIL",
                code=c["id"],
                summary=f"{c['id']}: expected {exp}, got {actual.status} ({actual.code}, {actual.details})",
                details={"case_id": c["id"], "expected": exp, "actual": actual.to_dict()},
            )
        )

    for c in load_case_suite("identity")["cases"]:
        inp, exp = c["input"], c["expected"]
        if "endpoint" in inp:
            actual = check_keyset_query(inp["endpoint"], inp.get("query_params"), as_of=inp["as_of"])
        else:
            actual = resolve_outcome_asset(
                version=inp.get("version"),
                outcomes=inp.get("outcomes"),
                clob_token_ids=inp.get("clobTokenIds"),
                position_ids=inp.get("positionIds"),
                target_outcome=inp["target_outcome"],
                claimed_asset_id=inp.get("claimed_asset_id"),
            )
        ok = (
            actual.status == exp["status"]
            and ("resolved_asset_id" not in exp or actual.details.get("resolved_asset_id") == exp["resolved_asset_id"])
            and (exp.get("code") is None or actual.code == exp["code"])
        )
        outcomes.append(
            CheckResult(
                status="PASS" if ok else "FAIL",
                code=c["id"],
                summary=f"{c['id']}: expected {exp}, got {actual.status} ({actual.code})",
                details={"case_id": c["id"], "expected": exp, "actual": actual.to_dict()},
            )
        )

    for c in load_case_suite("settlement")["cases"]:
        inp, exp = c["input"], c["expected"]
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
        ok = (
            actual.status == exp["status"]
            and ("expected_formula" not in exp or actual.details.get("expected_formula") == exp["expected_formula"])
            and (
                "expected_window_seconds" not in exp
                or actual.details.get("expected_window_seconds") == exp["expected_window_seconds"]
            )
            and ("expected_winner" not in exp or actual.details.get("expected_winner") == exp["expected_winner"])
            and (exp.get("code") is None or actual.code == exp["code"])
        )
        outcomes.append(
            CheckResult(
                status="PASS" if ok else "FAIL",
                code=c["id"],
                summary=f"{c['id']}: expected {exp}, got {actual.status} ({actual.code}, {actual.details})",
                details={"case_id": c["id"], "expected": exp, "actual": actual.to_dict()},
            )
        )

    for c in load_case_suite("clocks")["cases"]:
        inp, exp = c["input"], c["expected"]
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
        ok = actual.status == exp["status"] and (exp.get("code") is None or actual.code == exp["code"])
        outcomes.append(
            CheckResult(
                status="PASS" if ok else "FAIL",
                code=c["id"],
                summary=f"{c['id']}: expected {exp}, got {actual.status} ({actual.code})",
                details={"case_id": c["id"], "expected": exp, "actual": actual.to_dict()},
            )
        )

    for c in load_case_suite("book")["cases"]:
        inp, exp = c["input"], c["expected"]
        actual, fills = check_book_scenario(
            events=inp["events"],
            orders=inp["orders"],
            tick_size=inp["tick_size"],
            fee_rate=inp["fee_rate"],
        )
        ok = actual.status == exp["status"] and (exp.get("code") is None or actual.code == exp["code"])
        if ok and "fills" in exp:
            got_fills = [f.to_dict() for f in fills]
            if len(got_fills) != len(exp["fills"]):
                ok = False
            else:
                for g, e in zip(got_fills, exp["fills"], strict=True):
                    for key in ("order_id", "filled_shares", "unfilled_shares", "vwap", "fee_usdc"):
                        if key in e and g[key] != e[key]:
                            ok = False
                    if "status" in e and g["status"] != e["status"]:
                        ok = False
        outcomes.append(
            CheckResult(
                status="PASS" if ok else "FAIL",
                code=c["id"],
                summary=f"{c['id']}: expected {exp}, got {actual.status} ({actual.code})",
                details={"case_id": c["id"], "expected": exp, "actual": actual.to_dict()},
            )
        )

    return SuiteReport(
        title="Bundled Cross-Language Test Vector Suite",
        results=tuple(outcomes),
        metadata={"total_vectors": len(outcomes)},
    )
