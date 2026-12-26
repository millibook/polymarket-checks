"""Immutable result contracts and typed internal boundary records."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

Status = Literal["PASS", "FAIL", "WARN", "UNKNOWN", "SKIPPED"]
LiquidityRole = Literal["MAKER", "TAKER"]
VALID_STATUSES: frozenset[str] = frozenset({"PASS", "FAIL", "WARN", "UNKNOWN", "SKIPPED"})
TRADING_CATEGORIES: tuple[str, ...] = ("fees", "identity", "clocks", "settlement", "l2_execution")


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Outcome of a single rule, row, or invariant evaluation."""

    status: Status
    code: str
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "code": self.code,
            "summary": self.summary,
            "details": dict(self.details),
        }


def _normalize_require(require: str | Iterable[str]) -> list[str]:
    if isinstance(require, str):
        return [x.strip().lower() for x in require.split(",") if x.strip()]
    out: list[str] = []
    for raw_cat in require:
        cat = str(raw_cat).strip().lower()
        if cat:
            out.append(cat)
    return out


@dataclass(frozen=True, slots=True)
class SuiteReport:
    """Aggregated summary across a batch of checks or trade rows."""

    title: str
    results: tuple[CheckResult, ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def counts(self) -> dict[Status, int]:
        tally: dict[Status, int] = {"PASS": 0, "FAIL": 0, "WARN": 0, "UNKNOWN": 0, "SKIPPED": 0}
        for res in self.results:
            tally[res.status] += 1
        return tally

    @property
    def has_failures(self) -> bool:
        return any(r.status == "FAIL" for r in self.results)

    @property
    def has_unknowns(self) -> bool:
        return any(r.status == "UNKNOWN" for r in self.results)

    @property
    def has_warnings(self) -> bool:
        return any(r.status == "WARN" for r in self.results)

    @property
    def verified_trading_checks(self) -> int:
        return int(self.metadata.get("verified_trading_checks", 0))

    def missing_required(self, require: str | Iterable[str] = ()) -> list[str]:
        """Return requested check categories that did not cleanly verify every row."""
        cov = self.metadata.get("coverage", {})
        missing: list[str] = []
        for cat in _normalize_require(require):
            info = cov.get(cat)
            if (
                not isinstance(info, dict)
                or info.get("status") != "PASS"
                or info.get("total", 0) == 0
                or info.get("checked", 0) < info.get("total", 0)
            ):
                missing.append(cat)
        return missing

    def exit_code(self, *, strict: bool = False, require: str | Iterable[str] = ()) -> int:
        """Compute canonical exit code shared by CLI and pytest callers."""
        if self.has_failures or self.missing_required(require):
            return 1
        cov = self.metadata.get("coverage", {})
        partial_checked = [
            cat
            for cat in TRADING_CATEGORIES
            if isinstance(cov.get(cat), dict) and 0 < cov[cat].get("checked", 0) < cov[cat].get("total", 0)
        ]
        if strict and (self.has_unknowns or self.has_warnings or self.verified_trading_checks == 0 or partial_checked):
            return 1
        if self.verified_trading_checks == 0:
            return 2
        return 0

    def passed(self, *, strict: bool = False, require: str | Iterable[str] = ()) -> bool:
        """Return True only when exit_code is 0 (never green on zero verified trading checks)."""
        return self.exit_code(strict=strict, require=require) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "total": len(self.results),
            "counts": self.counts,
            "metadata": dict(self.metadata),
            "results": [r.to_dict() for r in self.results],
        }


@dataclass(frozen=True, slots=True)
class _TradeRecord:
    """Immutable normalized trade/signal row parsed once at the input boundary."""

    row_index: int
    row_id: str
    trade_id: str | None = None
    order_id: str | None = None
    market_id: str | None = None
    domain: str | None = None
    category: str | None = None
    asset: str | None = None
    period: str | None = None
    version: str | None = None
    outcomes: str | tuple[Any, ...] | None = None
    clob_token_ids: str | tuple[Any, ...] | None = None
    position_ids: str | tuple[Any, ...] | None = None
    has_identity_claim: bool = False
    target_outcome: str | None = None
    token_id: str | None = None
    side: Literal["BUY", "SELL"] | None = None
    liquidity_role: LiquidityRole | None = None
    shares: Decimal | None = None
    price: Decimal | None = None
    fill_price: Decimal | None = None
    limit_price: Decimal | None = None
    vwap: Decimal | None = None
    claimed_fee: Decimal | None = None
    explicit_rate: Decimal | None = None
    fee_exponent: int | None = None
    raw_clob_base_fee: int | None = None
    decision_ts_ns: int | None = None
    decision_ts_raw: int | str | None = None
    decision_ts_res: str | None = None
    trade_time_ns: int | None = None
    trade_time_raw: int | str | float | None = None
    trade_time_res: str | None = None
    executed_ts_ns: int | None = None
    executed_raw: int | str | float | None = None
    open_time_raw: int | str | float | None = None
    recv_ts_raw: int | str | None = None
    available_ts_raw: int | str | None = None
    exchange_ts_raw: int | str | None = None
    bucket_start_raw: int | str | None = None
    bucket_width_raw: int | str | None = None
    close_ts_raw: int | str | None = None
    resolved_ts_raw: int | str | None = None
    clock_source: str | None = None
    uses_settlement_label: bool = False
    is_post_resolution_snapshot: bool = False
    price_to_beat: str | None = None
    close_spot: str | None = None
    official_settlement_price: str | None = None
    claimed_winner: str | None = None
    claimed_formula: str | None = None
    claimed_window_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class _BookEvent:
    """Immutable L2 book event produced uniformly by Dict/JSON/JSONL/Parquet adapters.

    `bids`/`asks` distinguish missing side (`None`) from explicit empty side (`()`).
    """

    event_type: str
    token_id: str
    market_id: str | None = None
    recv_ts_ns: int | None = None
    epoch: str | None = None
    seq: int | None = None
    invalid_seq: bool = False
    gap_reset: bool = False
    is_checkpoint: bool = False
    side: Literal["BID", "ASK"] | None = None
    price_units: int | None = None
    price_raw: str | None = None
    prev_size: Decimal | None = None
    new_size: Decimal | None = None
    tick_units: int | None = None
    tick_raw: str | None = None
    bids: tuple[tuple[int, Decimal], ...] | None = None
    asks: tuple[tuple[int, Decimal], ...] | None = None
