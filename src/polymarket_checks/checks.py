"""High-level batch verification orchestrating immutable records and single-source reporting."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from ._matching import PRICE_QUANT, SimulatedFill
from ._report import _ReportBuilder
from ._resources import decimal_context, parse_timestamp_ns, parse_utc_timestamp_s
from ._selftest import run_builtin_cases
from ._types import CheckResult, LiquidityRole, SuiteReport, _BookEvent, _TradeRecord
from .book import OrderBookVerifier
from .clocks import check_clock_causality
from .fees import check_fee, check_vwap_fee, resolve_fee_parameters
from .identity import resolve_outcome_asset
from .inputs import (
    _parse_book_event,
    _parse_trade_row,
    extract_event_clock_ns,
    iter_book_events_for_orders,
    load_rows_with_schema,
)
from .settlement import check_settlement, infer_grid_open_time_s

__all__ = ["check_trades", "run_builtin_cases"]

_CRYPTO_UPDOWN_CATS = frozenset({"crypto_updown", "crypto_updown_short", "crypto_5m", "crypto_15m"})


def _normalize_default_role(default_role: str | None) -> LiquidityRole | None:
    if default_role is None:
        return None
    norm = default_role.strip().lower()
    if norm in {"", "none"}:
        return None
    if norm == "taker":
        return "TAKER"
    if norm == "maker":
        return "MAKER"
    raise ValueError(f"Unsupported default_role {default_role!r}; expected 'taker', 'maker', or None")


def _effective_is_maker(rec: _TradeRecord, default_role: LiquidityRole | None) -> bool | None:
    role = rec.liquidity_role if rec.liquidity_role is not None else default_role
    if role == "MAKER":
        return True
    if role == "TAKER":
        return False
    return None


def _fee_time_of(rec: _TradeRecord) -> str | int | float | None:
    if rec.trade_time_raw is not None:
        return rec.trade_time_raw
    if rec.executed_raw is not None:
        return rec.executed_raw
    return rec.decision_ts_raw


def _register_explicit_binary_pairs(verifier: OrderBookVerifier, records: list[_TradeRecord]) -> set[str]:
    paired_tokens: set[str] = set()
    for rec in records:
        if not rec.market_id or not rec.has_identity_claim or rec.outcomes is None:
            continue
        id_res = resolve_outcome_asset(
            version=rec.version,
            outcomes=list(rec.outcomes) if isinstance(rec.outcomes, tuple) else rec.outcomes,
            clob_token_ids=list(rec.clob_token_ids) if isinstance(rec.clob_token_ids, tuple) else rec.clob_token_ids,
            position_ids=list(rec.position_ids) if isinstance(rec.position_ids, tuple) else rec.position_ids,
            target_outcome=rec.target_outcome or "",
        )
        if id_res.status not in {"PASS", "FAIL"} or not id_res.details.get("resolved_asset_id"):
            continue
        try:
            import json

            out_l = json.loads(rec.outcomes) if isinstance(rec.outcomes, str) else list(rec.outcomes)
            if not isinstance(out_l, list) or len(out_l) != 2:
                continue
            second = resolve_outcome_asset(
                version=rec.version,
                outcomes=out_l,
                clob_token_ids=list(rec.clob_token_ids) if isinstance(rec.clob_token_ids, tuple) else rec.clob_token_ids,
                position_ids=list(rec.position_ids) if isinstance(rec.position_ids, tuple) else rec.position_ids,
                target_outcome=str(out_l[1] if str(out_l[0]).strip().lower() == (rec.target_outcome or "").strip().lower() else out_l[0]),
            )
            a_id = id_res.details.get("resolved_asset_id")
            b_id = second.details.get("resolved_asset_id")
            if a_id and b_id and a_id != b_id:
                sa, sb = str(a_id), str(b_id)
                verifier.register_binary_pair(rec.market_id, sa, sb)
                paired_tokens.add(sa)
                paired_tokens.add(sb)
        except (ValueError, TypeError):
            continue
    return paired_tokens


def _audit_fee_row(
    rec: _TradeRecord,
    default_role: LiquidityRole | None,
    sim_fills: dict[int, SimulatedFill],
    report: _ReportBuilder,
) -> None:
    if rec.shares is None or rec.claimed_fee is None:
        return
    unit_px = rec.fill_price if rec.fill_price is not None else rec.price
    is_maker = _effective_is_maker(rec, default_role)
    ft = _fee_time_of(rec)
    cat = rec.category if rec.category is not None else (rec.domain if rec.domain is not None else "crypto_updown_short")

    if unit_px is not None:
        if ft is None and rec.explicit_rate is None and is_maker is not True:
            return
        res = check_fee(
            shares=rec.shares, price=unit_px, claimed_fee=rec.claimed_fee, trade_time=ft,
            category=cat, asset=rec.asset, period=rec.period, is_maker=is_maker,
            explicit_rate=rec.explicit_rate, explicit_exponent=rec.fee_exponent,
            raw_clob_base_fee=rec.raw_clob_base_fee,
        )
        report.record_row("fees", rec.row_index, rec.row_id, res)
        return

    if rec.vwap is not None:
        sim = sim_fills.get(rec.row_index)
        sim_fee = (
            sim.fee_usdc
            if (sim is not None and sim.filled_shares == rec.shares and sim.vwap is not None and abs(sim.vwap - rec.vwap) <= PRICE_QUANT)
            else None
        )
        res = check_vwap_fee(
            shares=rec.shares, vwap=rec.vwap, claimed_fee=rec.claimed_fee, trade_time=ft,
            category=cat, asset=rec.asset, period=rec.period, is_maker=is_maker,
            explicit_rate=rec.explicit_rate, explicit_exponent=rec.fee_exponent,
            raw_clob_base_fee=rec.raw_clob_base_fee, simulated_fee=sim_fee,
        )
        report.record_row("fees", rec.row_index, rec.row_id, res)


def _audit_identity_row(rec: _TradeRecord, report: _ReportBuilder) -> None:
    if not rec.has_identity_claim or rec.target_outcome is None:
        return
    res = resolve_outcome_asset(
        version=rec.version,
        outcomes=list(rec.outcomes) if isinstance(rec.outcomes, tuple) else rec.outcomes,
        clob_token_ids=list(rec.clob_token_ids) if isinstance(rec.clob_token_ids, tuple) else rec.clob_token_ids,
        position_ids=list(rec.position_ids) if isinstance(rec.position_ids, tuple) else rec.position_ids,
        target_outcome=rec.target_outcome,
        claimed_asset_id=rec.token_id,
    )
    if res.status == "PASS" and rec.token_id is None:
        res = CheckResult(
            status="UNKNOWN",
            code="MISSING_CLAIMED_ASSET_ID",
            summary="Outcome resolved cleanly, but row lacks claimed token_id to verify against.",
            details=res.details,
        )
    report.record_row("identity", rec.row_index, rec.row_id, res)


def _audit_clock_row(rec: _TradeRecord, requested_latency_ms: int | None, report: _ReportBuilder) -> None:
    if rec.decision_ts_raw is None:
        return
    default_src = (
        "OBSERVED"
        if (rec.recv_ts_raw is not None or rec.available_ts_raw is not None)
        else ("BUCKET_LABEL" if rec.bucket_start_raw is not None else "UNKNOWN")
    )
    dec_arg: int | str = (
        rec.decision_ts_ns
        if (rec.decision_ts_ns is not None and rec.decision_ts_res in {"ns", "iso_s", "iso_subsec"})
        else rec.decision_ts_raw
    )
    res = check_clock_causality(
        decision_ts_ns=dec_arg,
        clock_source=rec.clock_source if rec.clock_source is not None else default_src,
        exchange_ts_ms=rec.exchange_ts_raw,
        recv_ts_ns=rec.recv_ts_raw,
        available_ts_ns=rec.available_ts_raw,
        bucket_start_ns=rec.bucket_start_raw,
        bucket_width_ns=rec.bucket_width_raw,
        close_ts_ms=rec.close_ts_raw,
        resolved_ts_ms=rec.resolved_ts_raw,
        uses_settlement_label=rec.uses_settlement_label,
        is_post_resolution_snapshot=rec.is_post_resolution_snapshot,
        requested_latency_ms=requested_latency_ms,
    )
    report.record_row("clocks", rec.row_index, rec.row_id, res)


def _audit_settlement_row(rec: _TradeRecord, report: _ReportBuilder) -> None:
    has_claim = any(v is not None for v in (rec.claimed_winner, rec.claimed_formula, rec.claimed_window_seconds))
    ref_time = rec.open_time_raw if rec.open_time_raw is not None else _fee_time_of(rec)
    if not has_claim or ref_time is None:
        return

    domain = rec.domain
    if domain is None and rec.category is not None and rec.category.lower() in _CRYPTO_UPDOWN_CATS:
        domain = "crypto_updown"
    if domain is None:
        report.record_row(
            "settlement", rec.row_index, rec.row_id,
            CheckResult("UNKNOWN", "MISSING_SETTLEMENT_SCOPE", "Supply domain (e.g. crypto_updown) to verify settlement regime."),
        )
        return
    if domain != "crypto_updown" and rec.open_time_raw is None:
        res = check_settlement(
            open_time=ref_time if isinstance(ref_time, (str, int)) else int(ref_time),
            domain=domain, period=rec.period or "",
            price_to_beat=rec.price_to_beat, close_spot=rec.close_spot,
            official_settlement_price=rec.official_settlement_price,
            claimed_formula=rec.claimed_formula, claimed_window_seconds=rec.claimed_window_seconds,
            claimed_winner=rec.claimed_winner,
        )
        report.record_row("settlement", rec.row_index, rec.row_id, res)
        return
    if rec.open_time_raw is None and rec.period is None:
        report.record_row(
            "settlement", rec.row_index, rec.row_id,
            CheckResult("UNKNOWN", "MISSING_SETTLEMENT_SCOPE", "Supply open_time or period to infer the market open slot."),
        )
        return
    period = rec.period or ""
    if rec.open_time_raw is not None:
        open_ref: str | int = rec.open_time_raw if isinstance(rec.open_time_raw, (str, int)) else int(rec.open_time_raw)
    else:
        trade_s = parse_utc_timestamp_s(ref_time)
        inferred = infer_grid_open_time_s(trade_s, domain, period)
        open_ref = inferred if inferred is not None else trade_s

    res = check_settlement(
        open_time=open_ref, domain=domain, period=period,
        price_to_beat=rec.price_to_beat, close_spot=rec.close_spot,
        official_settlement_price=rec.official_settlement_price,
        claimed_formula=rec.claimed_formula, claimed_window_seconds=rec.claimed_window_seconds,
        claimed_winner=rec.claimed_winner,
    )
    report.record_row("settlement", rec.row_index, rec.row_id, res)


def _decision_clock_for_l2(rec: _TradeRecord) -> tuple[int | None, str | None]:
    if rec.decision_ts_ns is not None:
        return rec.decision_ts_ns, rec.decision_ts_res
    if rec.trade_time_ns is not None:
        return rec.trade_time_ns, rec.trade_time_res
    return None, None


def _run_single_l2_order(
    verifier: OrderBookVerifier,
    rec: _TradeRecord,
    default_role: LiquidityRole | None,
    default_order_type: str,
    requested_latency_ms: int,
) -> tuple[CheckResult, SimulatedFill | None]:
    is_maker = _effective_is_maker(rec, default_role)
    cat = rec.category if rec.category is not None else (rec.domain if rec.domain is not None else "crypto_updown_short")
    fee_err, fee_rate, fee_exp, fee_formula, _ = resolve_fee_parameters(
        trade_time=_fee_time_of(rec), category=cat, asset=rec.asset, period=rec.period,
        is_maker=is_maker, explicit_rate=rec.explicit_rate, explicit_exponent=rec.fee_exponent,
    )
    lim_px = rec.limit_price if rec.limit_price is not None else rec.price
    b_res, fill = verifier.execute_order(
        order_id=rec.row_id, market_id=rec.market_id, token_id=rec.token_id or "",
        side=rec.side or "", shares=rec.shares or 0, limit_price=lim_px,
        order_type=default_order_type, fee_rate=fee_rate, fee_exponent=fee_exp,
        fee_formula=fee_formula, is_maker=is_maker, fee_unknown_error=fee_err,
    )
    if b_res.code == "PRIOR_UNCERTAIN_LIQUIDITY_DEPLETION" and rec.shares is not None:
        opt_filled = Decimal(str(b_res.details.get("optimistic_filled", "0")))
        if opt_filled < rec.shares:
            return CheckResult(
                status="FAIL", code="UNFILLABLE_AT_ARRIVAL_DEPTH",
                summary=f"Claimed {rec.shares} sh at limit {lim_px}, but at most {opt_filled} sh available at +{requested_latency_ms}ms even under optimistic prior depletion.",
                details={"requested_latency_ms": requested_latency_ms, **b_res.details},
            ), None
    if b_res.status != "PASS" or fill is None:
        return b_res, None
    assert rec.shares is not None
    if fill.filled_shares < rec.shares:
        return CheckResult(
            status="FAIL", code="UNFILLABLE_AT_ARRIVAL_DEPTH",
            summary=f"Claimed {rec.shares} sh at limit {lim_px}, but only {fill.filled_shares} sh available at +{requested_latency_ms}ms ({fill.status}).",
            details={"requested_latency_ms": requested_latency_ms, **fill.to_dict()},
        ), fill
    if fill.vwap is not None:
        with decimal_context():
            if rec.fill_price is not None:
                better_fp = (rec.side == "BUY" and rec.fill_price < fill.vwap - PRICE_QUANT) or (
                    rec.side == "SELL" and rec.fill_price > fill.vwap + PRICE_QUANT
                )
                if better_fp:
                    return CheckResult(
                        status="FAIL", code="CLAIMED_FILL_PRICE_UNATTAINABLE",
                        summary=f"Claimed fill_price {rec.fill_price} outperforms attainable L2 VWAP {fill.vwap} at +{requested_latency_ms}ms.",
                        details={"requested_latency_ms": requested_latency_ms, "claimed_fill_price": str(rec.fill_price), **fill.to_dict()},
                    ), fill
            if rec.vwap is not None:
                better_vwap = (rec.side == "BUY" and rec.vwap < fill.vwap - PRICE_QUANT) or (
                    rec.side == "SELL" and rec.vwap > fill.vwap + PRICE_QUANT
                )
                if better_vwap:
                    return CheckResult(
                        status="FAIL", code="CLAIMED_VWAP_UNATTAINABLE",
                        summary=f"Claimed vwap {rec.vwap} outperforms attainable L2 VWAP {fill.vwap} at +{requested_latency_ms}ms.",
                        details={"requested_latency_ms": requested_latency_ms, "claimed_vwap": str(rec.vwap), **fill.to_dict()},
                    ), fill
    return CheckResult(
        status="PASS", code="BOOK_EXECUTION_OK",
        summary=b_res.summary,
        details={"requested_latency_ms": requested_latency_ms, **fill.to_dict()},
    ), fill


def _replay_l2_orders(
    records: list[_TradeRecord],
    book_events: str | Path | Iterable[dict[str, Any]] | None,
    requested_latency_ms: int | None,
    default_role: LiquidityRole | None,
    default_order_type: str,
) -> tuple[dict[int, SimulatedFill], dict[int, CheckResult], list[tuple[CheckResult, tuple[int, ...]]]]:
    sim_fills: dict[int, SimulatedFill] = {}
    row_results: dict[int, CheckResult] = {}
    stream_results: list[tuple[CheckResult, tuple[int, ...]]] = []
    if requested_latency_ms is None:
        return sim_fills, row_results, stream_results
    if book_events is None:
        if records:
            stream_results.append((
                CheckResult(
                    "UNKNOWN", "MISSING_MILLISECOND_L2_BOOK",
                    f"Execution feasibility at +{requested_latency_ms}ms cannot be verified from trade rows or 1s snapshots alone; supply millisecond L2 events (--book-events).",
                    {"requested_latency_ms": requested_latency_ms, "rows_evaluated": len(records)},
                ),
                (),
            ))
        return sim_fills, row_results, stream_results

    candidates: list[_TradeRecord] = []
    for rec in records:
        if rec.token_id and rec.side and rec.shares is not None:
            candidates.append(rec)
        else:
            row_results[rec.row_index] = CheckResult("UNKNOWN", "MISSING_ORDER_FIELDS_FOR_L2", "Order lacks token_id, side, or shares required for L2 replay.")
    if not candidates:
        return sim_fills, row_results, stream_results

    timed_orders: list[tuple[int, _TradeRecord]] = []
    for rec in candidates:
        dec_ns, dec_res = _decision_clock_for_l2(rec)
        if dec_ns is None:
            row_results[rec.row_index] = CheckResult("UNKNOWN", "MISSING_DECISION_CLOCK_FOR_L2", "Order lacks decision_ts_ns/trade_time (executed_at alone is not used as decision time).")
            continue
        if requested_latency_ms > 0 and dec_res in {"s", "iso_s"} and rec.decision_ts_ns is None:
            row_results[rec.row_index] = CheckResult("UNKNOWN", "INSUFFICIENT_DECISION_CLOCK_PRECISION", f"Sub-second +{requested_latency_ms}ms replay requires decision_ts_ns or sub-second trade_time.", {"resolution": dec_res})
            continue
        timed_orders.append((dec_ns + requested_latency_ms * 1_000_000, rec))
    if not timed_orders:
        return sim_fills, row_results, stream_results

    verifier = OrderBookVerifier()
    paired_tokens = _register_explicit_binary_pairs(verifier, records)
    cand_tokens = {r.token_id for r in candidates if r.token_id}
    relevant_tokens = cand_tokens | paired_tokens
    order_dicts = [{"token_id": r.token_id, "decision_ts_ns": r.decision_ts_raw, "trade_time": r.trade_time_raw} for r in candidates]
    for tok in sorted(paired_tokens - cand_tokens):
        order_dicts.append({"token_id": tok})
    max_arrival_ns = max(ts for ts, _ in timed_orders)
    cand_indices = tuple(r.row_index for r in candidates)

    timed_evs: list[tuple[int, int, _BookEvent]] = []
    missing_clock = False
    for ei, raw_ev in enumerate(iter_book_events_for_orders(book_events, order_dicts, max_latency_ms=requested_latency_ms)):
        if not isinstance(raw_ev, Mapping):
            stream_results.append((CheckResult("FAIL", "MALFORMED_BOOK_EVENT", f"Book event must be a mapping (got {type(raw_ev).__name__})."), cand_indices))
            return sim_fills, row_results, stream_results
        raw_tid = raw_ev.get("token_id")
        if raw_tid is not None and not isinstance(raw_tid, bool) and str(raw_tid).strip() and str(raw_tid).strip() not in relevant_tokens:
            continue
        phys_ns, clk_err = extract_event_clock_ns(raw_ev)
        if clk_err is not None:
            stream_results.append((clk_err, cand_indices))
            return sim_fills, row_results, stream_results
        if phys_ns is None:
            missing_clock = True
            continue
        if phys_ns > max_arrival_ns:
            continue
        pev, err = _parse_book_event(raw_ev)
        if err is not None:
            stream_results.append((err, cand_indices))
            return sim_fills, row_results, stream_results
        assert pev is not None
        timed_evs.append((phys_ns, ei, pev))

    if missing_clock:
        for rec in candidates:
            row_results[rec.row_index] = CheckResult("UNKNOWN", "MISSING_BOOK_EVENT_CLOCK", "Book event stream contains row(s) missing recv_ts_ns/timestamp_ns; refusing static preload.")
        return sim_fills, row_results, stream_results

    timed_evs.sort(key=lambda x: (x[0], x[1]))
    timed_orders.sort(key=lambda x: (x[0], x[1].row_index))
    ei = 0
    for arrival_ns, rec in timed_orders:
        while ei < len(timed_evs) and timed_evs[ei][0] <= arrival_ns:
            err = verifier.apply_parsed_event(timed_evs[ei][2])
            if err is not None:
                stream_results.append((err, (rec.row_index,)))
            ei += 1
        res, fill = _run_single_l2_order(verifier, rec, default_role, default_order_type, requested_latency_ms)
        if fill is not None:
            sim_fills[rec.row_index] = fill
        row_results[rec.row_index] = res
    return sim_fills, row_results, stream_results


def check_trades(
    source: str | Path | Iterable[Mapping[str, Any]] | Any,
    *,
    column_map: str | Path | Mapping[str, str] | None = None,
    book_events: str | Path | Iterable[dict[str, Any]] | None = None,
    requested_latency_ms: int | None = 205,
    default_order_type: str = "FAK",
    allow_float: bool = True,
    default_role: str | None = None,
) -> SuiteReport:
    """Audit exported Polymarket trades without mutating inputs or guessing missing fields."""
    with decimal_context():
        norm_role = _normalize_default_role(default_role)
        rows, raw_columns = load_rows_with_schema(source, column_map=column_map)
        report = _ReportBuilder(len(rows), requested_latency_ms)
        seen_trade_ids: set[str] = set()
        seen_order_ids: set[str] = set()
        valid_records: list[_TradeRecord] = []

        for idx, row in enumerate(rows, start=1):
            rec, errs = _parse_trade_row(idx, row, seen_trade_ids, seen_order_ids, allow_float=allow_float)
            if report.record_validity(idx, errs) and rec is not None:
                valid_records.append(rec)

        sim_fills, l2_row_results, l2_stream_results = _replay_l2_orders(
            valid_records, book_events, requested_latency_ms, norm_role, default_order_type
        )
        for rec in valid_records:
            _audit_fee_row(rec, norm_role, sim_fills, report)
            _audit_identity_row(rec, report)
            _audit_clock_row(rec, requested_latency_ms, report)
            _audit_settlement_row(rec, report)
            if rec.row_index in l2_row_results:
                report.record_row("l2_execution", rec.row_index, rec.row_id, l2_row_results[rec.row_index])
        for s_res, eval_rows in l2_stream_results:
            report.record_stream("l2_execution", s_res, evaluated_rows=eval_rows)

        return report.build(
            title="Polymarket Backtest Verification Report",
            raw_columns=raw_columns,
            has_book_events=book_events is not None,
        )
