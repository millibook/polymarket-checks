"""Single-source report builder keeping row results, stream errors, and coverage aligned."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ._types import CheckResult, SuiteReport, TRADING_CATEGORIES

_DEFAULT_HINTS: dict[str, str] = {
    "input_validity": "Add rows",
    "fees": "Add claimed_fee, shares, price, trade_time, asset, period, trader_side (or --default-role taker)",
    "identity": "Add outcomes, target_outcome, token_id, clobTokenIds/positionIds",
    "clocks": "Add decision_ts_ns and recv_ts_ns/available_ts_ns",
    "settlement": "Add claimed_winner, domain/category, period, price_to_beat, official_settlement_price",
}


class _ReportBuilder:
    """Deterministic accumulator for validity, row-level rules, and stream-level events."""

    def __init__(self, total_rows: int, requested_latency_ms: int | None) -> None:
        self._total_rows = total_rows
        self._requested_latency_ms = requested_latency_ms
        self._results: list[CheckResult] = []
        self._checked: dict[str, set[int]] = {
            "input_validity": set(),
            **{cat: set() for cat in TRADING_CATEGORIES},
        }
        self._statuses: dict[str, list[str]] = {
            "input_validity": [],
            **{cat: [] for cat in TRADING_CATEGORIES},
        }
        self._rows_valid = 0
        self._stream_errors = 0
        self._verified_trading_checks = 0

    def record_validity(self, row_index: int, errors: list[CheckResult]) -> bool:
        """Record Check #0 results for a row; returns True if the row passed input validity."""
        self._checked["input_validity"].add(row_index)
        if errors:
            self._results.extend(errors)
            self._statuses["input_validity"].append("FAIL")
            return False
        self._rows_valid += 1
        self._statuses["input_validity"].append("PASS")
        return True

    def record_row(self, category: str, row_index: int, row_id: str, result: CheckResult) -> None:
        """Record a row-scoped check result and update coverage & verified counts automatically."""
        self._checked[category].add(row_index)
        self._statuses[category].append(result.status)
        if category in TRADING_CATEGORIES and result.status in {"PASS", "FAIL"}:
            self._verified_trading_checks += 1
        prefix = f"[{row_id}] "
        summary = result.summary if result.summary.startswith(prefix) else f"{prefix}{result.summary}"
        details = {"row_id": row_id, **result.details}
        self._results.append(
            CheckResult(status=result.status, code=result.code, summary=summary, details=details)
        )

    def record_stream(
        self,
        category: str,
        result: CheckResult,
        *,
        evaluated_rows: Iterable[int] = (),
    ) -> None:
        """Record a stream-scoped event/diagnostic so failures always sync to category coverage."""
        for idx in evaluated_rows:
            self._checked[category].add(idx)
        self._statuses[category].append(result.status)
        if result.status == "FAIL":
            self._stream_errors += 1
        self._results.append(result)

    def _category_status(self, category: str) -> str:
        statuses = self._statuses[category]
        if not statuses:
            if category == "l2_execution":
                return "SKIPPED" if self._requested_latency_ms is None else "UNKNOWN"
            return "SKIPPED"
        for target in ("FAIL", "UNKNOWN", "WARN"):
            if target in statuses:
                return target
        return "PASS"

    def _category_hint(self, category: str) -> str:
        if category != "l2_execution":
            return _DEFAULT_HINTS[category]
        if self._requested_latency_ms is None:
            return "Latency check disabled (--latency-ms -1)"
        return "Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet)"

    def build(
        self,
        *,
        title: str,
        raw_columns: list[str],
        has_book_events: bool,
    ) -> SuiteReport:
        """Finalize an immutable SuiteReport with unambiguous row/stream/result counters."""
        if not self._results:
            self._results.append(
                CheckResult(
                    status="UNKNOWN",
                    code="NO_CHECKABLE_COLUMNS",
                    summary="Input contained no recognized fee, identity, clock, settlement, or order columns; pass --map.",
                    details={"rows_read": self._total_rows},
                )
            )

        coverage: dict[str, dict[str, Any]] = {}
        for cat in ("input_validity", *TRADING_CATEGORIES):
            checked_n = len(self._checked[cat])
            entry: dict[str, Any] = {
                "checked": checked_n,
                "total": self._total_rows,
                "status": self._category_status(cat),
                "missing_hint": self._category_hint(cat),
            }
            if cat in TRADING_CATEGORIES and 0 < checked_n < self._total_rows:
                entry["partial"] = True
            coverage[cat] = entry

        return SuiteReport(
            title=title,
            results=tuple(self._results),
            metadata={
                "rows_read": self._total_rows,
                "rows_valid": self._rows_valid,
                "stream_errors": self._stream_errors,
                "total_results": len(self._results),
                "raw_columns": raw_columns,
                "has_book_events": has_book_events,
                "requested_latency_ms": self._requested_latency_ms,
                "verified_trading_checks": self._verified_trading_checks,
                "coverage": coverage,
            },
        )
