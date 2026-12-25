"""Immutable result contracts for Polymarket correctness checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Status = Literal["PASS", "FAIL", "WARN", "UNKNOWN", "SKIPPED"]
VALID_STATUSES: frozenset[str] = frozenset({"PASS", "FAIL", "WARN", "UNKNOWN", "SKIPPED"})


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "total": len(self.results),
            "counts": self.counts,
            "metadata": dict(self.metadata),
            "results": [r.to_dict() for r in self.results],
        }
