"""Six-clock point-in-time causality checks.

Separates six distinct timestamps that backtests frequently conflate:
  1. exchange_ts_ms   : upstream matching engine or block timestamp (ms)
  2. recv_ts_ns       : physical capture receipt clock on raw event streams (ns)
  3. bucket_start_ns  : aggregation bar/snapshot interval open label (ns)
  4. available_ts_ns  : earliest causal time the observation could be known (ns)
  5. decision_ts_ns   : strategy signal / order formation timestamp (ns)
  6. resolved_ts_ms   : timestamp when final settlement label became publicly known (ms)
"""

from __future__ import annotations

from ._types import CheckResult

VALID_CLOCK_SOURCES = frozenset({"OBSERVED", "BUCKET_LABEL", "DERIVED_BOUND", "UNKNOWN"})
# Allow up to 5ms minor NTP jitter before flagging exchange_ts > recv_ts as a disguised bucket label.
CLOCK_SKEW_TOLERANCE_NS = 5_000_000
# 2017-07-14T02:40:00Z in nanoseconds; guards against passing epoch seconds or ms into *_ts_ns fields.
MIN_EPOCH_NS = 1_500_000_000_000_000_000


def _parse_int_opt(val: int | str | None, field_name: str) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool) or isinstance(val, float):
        raise ValueError(f"{field_name} must be an integer or decimal integer string (got {val!r})")
    if isinstance(val, int):
        return val
    s = val.strip()
    if s.startswith("-") and s[1:].isdigit():
        return int(s)
    if s.isdigit():
        return int(s)
    raise ValueError(f"Invalid integer for {field_name}: {val!r}")


def check_clock_causality(
    *,
    decision_ts_ns: int | str,
    clock_source: str = "OBSERVED",
    exchange_ts_ms: int | str | None = None,
    recv_ts_ns: int | str | None = None,
    bucket_start_ns: int | str | None = None,
    bucket_width_ns: int | str | None = None,
    available_ts_ns: int | str | None = None,
    close_ts_ms: int | str | None = None,
    resolved_ts_ms: int | str | None = None,
    uses_settlement_label: bool = False,
    is_post_resolution_snapshot: bool = False,
    requested_latency_ms: int | None = None,
) -> CheckResult:
    """Audit a single feature/book observation against the strategy decision clock."""
    src = clock_source.strip().upper()
    if src not in VALID_CLOCK_SOURCES:
        raise ValueError(f"Unsupported clock_source {clock_source!r}; expected one of {sorted(VALID_CLOCK_SOURCES)}")

    dec_ns = _parse_int_opt(decision_ts_ns, "decision_ts_ns")
    exch_ms = _parse_int_opt(exchange_ts_ms, "exchange_ts_ms")
    rec_ns = _parse_int_opt(recv_ts_ns, "recv_ts_ns")
    bstart_ns = _parse_int_opt(bucket_start_ns, "bucket_start_ns")
    bwidth_ns = _parse_int_opt(bucket_width_ns, "bucket_width_ns")
    avail_ns = _parse_int_opt(available_ts_ns, "available_ts_ns")
    cl_ms = _parse_int_opt(close_ts_ms, "close_ts_ms")
    res_ms = _parse_int_opt(resolved_ts_ms, "resolved_ts_ms")

    assert dec_ns is not None
    for name, ns_val in (
        ("decision_ts_ns", dec_ns),
        ("recv_ts_ns", rec_ns),
        ("available_ts_ns", avail_ns),
        ("bucket_start_ns", bstart_ns),
    ):
        if ns_val is not None and ns_val < MIN_EPOCH_NS:
            return CheckResult(
                status="FAIL",
                code="INVALID_CLOCK_UNIT_SCALE",
                summary=f"{name} ({ns_val}) is below nanosecond epoch scale; pass UTC nanoseconds as int or string.",
                details={"field": name, "value": str(ns_val)},
            )

    if avail_ns is not None and rec_ns is not None and avail_ns < rec_ns:
        return CheckResult(
            status="FAIL",
            code="AVAILABLE_PRECEDES_RECEIPT",
            summary=(
                f"available_ts_ns ({avail_ns}) precedes physical recv_ts_ns ({rec_ns}); "
                "an observation cannot become usable before arrival."
            ),
            details={"available_ts_ns": str(avail_ns), "recv_ts_ns": str(rec_ns)},
        )

    if is_post_resolution_snapshot:
        if cl_ms is None or dec_ns < cl_ms * 1_000_000:
            return CheckResult(
                status="FAIL",
                code="POST_RESOLUTION_SNAPSHOT_LEAK",
                summary="Post-resolution snapshot (e.g. Gamma outcomePrices=['1','0']) used before close_ts_ms.",
                details={"decision_ts_ns": str(dec_ns)},
            )
        if res_ms is None:
            return CheckResult(
                status="UNKNOWN",
                code="MISSING_RESOLUTION_TIMESTAMP",
                summary="Post-resolution snapshot requires resolved_ts_ms; close_ts_ms alone does not confirm resolution.",
                details={"decision_ts_ns": str(dec_ns), "close_ts_ms": cl_ms},
            )
        if dec_ns < res_ms * 1_000_000:
            return CheckResult(
                status="FAIL",
                code="POST_RESOLUTION_SNAPSHOT_LEAK",
                summary="Post-resolution snapshot (e.g. Gamma outcomePrices=['1','0']) used before resolved_ts_ms.",
                details={"decision_ts_ns": str(dec_ns), "resolved_ts_ms": res_ms},
            )

    if uses_settlement_label:
        if res_ms is None or dec_ns < res_ms * 1_000_000:
            return CheckResult(
                status="FAIL",
                code="PREMATURE_RESOLUTION_LABEL",
                summary="Settlement outcome read before resolved_ts_ms (close_ts_ms is not final resolution).",
                details={"decision_ts_ns": str(dec_ns), "resolved_ts_ms": res_ms},
            )

    if rec_ns is not None and exch_ms is not None:
        exch_ns = exch_ms * 1_000_000
        if exch_ns > rec_ns + CLOCK_SKEW_TOLERANCE_NS:
            leak_ms = (exch_ns - dec_ns) / 1e6
            return CheckResult(
                status="FAIL",
                code="BUCKET_LABEL_LOOKAHEAD",
                summary=(
                    f"exchange_ts_ms ({exch_ms}) is {(exch_ns - rec_ns)/1e6:.1f}ms after recv_ts_ns; "
                    f"recv_ts_ns acts as a bucket start label (leaks {leak_ms:+.1f}ms vs decision)."
                ),
                details={
                    "exchange_ts_ms": exch_ms,
                    "recv_ts_ns": str(rec_ns),
                    "decision_ts_ns": str(dec_ns),
                },
            )

    eff_avail_ns = (
        max(avail_ns, rec_ns)
        if (avail_ns is not None and rec_ns is not None)
        else (avail_ns if avail_ns is not None else rec_ns)
    )
    if eff_avail_ns is not None and eff_avail_ns > dec_ns:
        leak_ms = (eff_avail_ns - dec_ns) / 1e6
        return CheckResult(
            status="FAIL",
            code="FUTURE_RECEIPT_LEAK",
            summary=f"Observation arrived {leak_ms:.3f}ms after decision_ts_ns.",
            details={
                "available_ts_ns": str(eff_avail_ns),
                "decision_ts_ns": str(dec_ns),
                "lookahead_ms": round(leak_ms, 3),
            },
        )

    if src == "BUCKET_LABEL":
        if bstart_ns is None or bwidth_ns is None or bwidth_ns <= 0:
            return CheckResult(
                status="UNKNOWN",
                code="MISSING_BUCKET_BOUNDS",
                summary="BUCKET_LABEL observation requires bucket_start_ns and positive bucket_width_ns.",
                details={"decision_ts_ns": str(dec_ns)},
            )
        bucket_close_ns = bstart_ns + bwidth_ns
        if bucket_close_ns > dec_ns:
            leak_ms = (bucket_close_ns - dec_ns) / 1e6
            return CheckResult(
                status="FAIL",
                code="UNCLOSED_BUCKET_LOOKAHEAD",
                summary=(
                    f"Unclosed {bwidth_ns // 1_000_000}ms bar/snapshot read {leak_ms:.1f}ms "
                    "before bucket completion."
                ),
                details={
                    "bucket_close_ns": str(bucket_close_ns),
                    "decision_ts_ns": str(dec_ns),
                    "lookahead_ms": round(leak_ms, 3),
                },
            )
        if requested_latency_ms is not None and requested_latency_ms * 1_000_000 < bwidth_ns:
            return CheckResult(
                status="UNKNOWN",
                code="INSUFFICIENT_CLOCK_PRECISION",
                summary=(
                    f"Cannot verify +{requested_latency_ms}ms execution on "
                    f"{bwidth_ns // 1_000_000}ms bucket snapshots; millisecond L2 deltas required."
                ),
                details={"requested_latency_ms": requested_latency_ms, "bucket_width_ns": str(bwidth_ns)},
            )
        return CheckResult(
            status="PASS",
            code="CLOCK_OK",
            summary="Completed bucket boundary precedes decision_ts_ns (add feed transit lag if modeling live wire).",
            details={"available_ts_ns": str(bucket_close_ns), "decision_ts_ns": str(dec_ns)},
        )

    if src == "UNKNOWN" or eff_avail_ns is None:
        return CheckResult(
            status="UNKNOWN",
            code="MISSING_AVAILABLE_CLOCK",
            summary="No physical recv_ts_ns or available_ts_ns bound supplied; causality cannot be proven.",
            details={"exchange_ts_ms": exch_ms, "decision_ts_ns": str(dec_ns)},
        )

    return CheckResult(
        status="PASS",
        code="CLOCK_OK",
        summary="Observation arrived at or before decision_ts_ns.",
        details={"available_ts_ns": str(eff_avail_ns), "decision_ts_ns": str(dec_ns)},
    )
