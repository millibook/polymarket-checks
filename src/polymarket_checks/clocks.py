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

from ._resources import parse_timestamp_ns
from ._types import CheckResult

VALID_CLOCK_SOURCES = frozenset({"OBSERVED", "BUCKET_LABEL", "DERIVED_BOUND", "UNKNOWN"})
CLOCK_SKEW_TOLERANCE_NS = 5_000_000
MIN_EPOCH_NS = 1_500_000_000_000_000_000
MAX_EPOCH_NS = 10_000_000_000_000_000_000
MIN_EPOCH_MS = 1_500_000_000_000
MAX_EPOCH_MS = 10_000_000_000_000


def _parse_int_opt(val: int | str | None, field_name: str, *, allow_iso_ns: bool = False) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool) or isinstance(val, float):
        raise ValueError(f"{field_name} must be an integer or decimal integer string (got {val!r})")
    if isinstance(val, int):
        return val
    s = val.strip()
    if (s.startswith("-") and s[1:].isdigit()) or s.isdigit():
        return int(s)
    if allow_iso_ns and any(ch in s for ch in ("-", "T", ":", "Z", " ")):
        ns_val, _ = parse_timestamp_ns(s, field_name)
        return ns_val
    raise ValueError(f"Invalid integer for {field_name}: {val!r}")


def _check_scale(
    dec_ns: int,
    rec_ns: int | None,
    avail_ns: int | None,
    bstart_ns: int | None,
    exch_ms: int | None,
    cl_ms: int | None,
    res_ms: int | None,
) -> CheckResult | None:
    for name, ns_val in (
        ("decision_ts_ns", dec_ns),
        ("recv_ts_ns", rec_ns),
        ("available_ts_ns", avail_ns),
        ("bucket_start_ns", bstart_ns),
    ):
        if ns_val is not None and not (MIN_EPOCH_NS <= ns_val < MAX_EPOCH_NS):
            return CheckResult(
                status="FAIL",
                code="INVALID_CLOCK_UNIT_SCALE",
                summary=f"{name} ({ns_val}) is outside nanosecond epoch scale; pass UTC nanoseconds as int or string.",
                details={"field": name, "value": str(ns_val)},
            )
    for name, ms_val in (
        ("exchange_ts_ms", exch_ms),
        ("close_ts_ms", cl_ms),
        ("resolved_ts_ms", res_ms),
    ):
        if ms_val is not None and not (MIN_EPOCH_MS <= ms_val < MAX_EPOCH_MS):
            return CheckResult(
                status="FAIL",
                code="INVALID_CLOCK_UNIT_SCALE",
                summary=f"{name} ({ms_val}) is outside millisecond epoch scale; pass UTC milliseconds as int or string.",
                details={"field": name, "value": str(ms_val)},
            )
    return None


def _check_resolution_failures(
    dec_ns: int, cl_ms: int | None, res_ms: int | None, uses_settlement_label: bool, is_post_resolution_snapshot: bool
) -> CheckResult | None:
    if is_post_resolution_snapshot:
        if cl_ms is not None and dec_ns < cl_ms * 1_000_000:
            return CheckResult(
                status="FAIL", code="POST_RESOLUTION_SNAPSHOT_LEAK",
                summary="Post-resolution snapshot (e.g. Gamma outcomePrices=['1','0']) used before close_ts_ms.",
                details={"decision_ts_ns": str(dec_ns), "close_ts_ms": cl_ms},
            )
        if res_ms is not None and dec_ns < res_ms * 1_000_000:
            return CheckResult(
                status="FAIL", code="POST_RESOLUTION_SNAPSHOT_LEAK",
                summary="Post-resolution snapshot (e.g. Gamma outcomePrices=['1','0']) used before resolved_ts_ms.",
                details={"decision_ts_ns": str(dec_ns), "resolved_ts_ms": res_ms},
            )
    if uses_settlement_label:
        if cl_ms is not None and dec_ns < cl_ms * 1_000_000:
            return CheckResult(
                status="FAIL", code="PREMATURE_RESOLUTION_LABEL",
                summary="Settlement outcome read before close_ts_ms.",
                details={"decision_ts_ns": str(dec_ns), "close_ts_ms": cl_ms},
            )
        if res_ms is not None and dec_ns < res_ms * 1_000_000:
            return CheckResult(
                status="FAIL", code="PREMATURE_RESOLUTION_LABEL",
                summary="Settlement outcome read before resolved_ts_ms (close_ts_ms is not final resolution).",
                details={"decision_ts_ns": str(dec_ns), "resolved_ts_ms": res_ms},
            )
    return None


def _check_bucket_clock(
    src: str,
    dec_ns: int,
    exch_ms: int | None,
    rec_ns: int | None,
    bstart_ns: int | None,
    bwidth_ns: int | None,
    requested_latency_ms: int | None,
) -> CheckResult:
    if bstart_ns is None or bwidth_ns is None or bwidth_ns <= 0:
        return CheckResult(
            status="UNKNOWN", code="MISSING_BUCKET_BOUNDS",
            summary="BUCKET_LABEL observation requires bucket_start_ns and positive bucket_width_ns.",
            details={"decision_ts_ns": str(dec_ns)},
        )
    bucket_close_ns = bstart_ns + bwidth_ns
    if bucket_close_ns > dec_ns:
        if src != "BUCKET_LABEL" and rec_ns is not None and exch_ms is not None and exch_ms * 1_000_000 > rec_ns + CLOCK_SKEW_TOLERANCE_NS:
            leak_ms = (exch_ms * 1_000_000 - dec_ns) / 1e6
            return CheckResult(
                status="FAIL", code="BUCKET_LABEL_LOOKAHEAD",
                summary=(
                    f"exchange_ts_ms ({exch_ms}) is {(exch_ms * 1_000_000 - rec_ns)/1e6:.1f}ms after recv_ts_ns; "
                    f"recv_ts_ns acts as a bucket start label (leaks {leak_ms:+.1f}ms vs decision)."
                ),
                details={"exchange_ts_ms": exch_ms, "recv_ts_ns": str(rec_ns), "decision_ts_ns": str(dec_ns)},
            )
        leak_ms = (bucket_close_ns - dec_ns) / 1e6
        return CheckResult(
            status="FAIL", code="UNCLOSED_BUCKET_LOOKAHEAD",
            summary=f"Unclosed {bwidth_ns // 1_000_000}ms bar/snapshot read {leak_ms:.1f}ms before bucket completion.",
            details={"bucket_close_ns": str(bucket_close_ns), "decision_ts_ns": str(dec_ns), "lookahead_ms": round(leak_ms, 3)},
        )
    if exch_ms is not None and exch_ms * 1_000_000 > dec_ns + CLOCK_SKEW_TOLERANCE_NS:
        leak_ms = (exch_ms * 1_000_000 - dec_ns) / 1e6
        return CheckResult(
            status="FAIL", code="FUTURE_RECEIPT_LEAK",
            summary=f"Bucket exchange_ts_ms ({exch_ms}) lies {leak_ms:.3f}ms after decision_ts_ns.",
            details={"exchange_ts_ms": exch_ms, "decision_ts_ns": str(dec_ns), "lookahead_ms": round(leak_ms, 3)},
        )
    if requested_latency_ms is not None and requested_latency_ms * 1_000_000 < bwidth_ns:
        return CheckResult(
            status="UNKNOWN", code="INSUFFICIENT_CLOCK_PRECISION",
            summary=f"Cannot verify +{requested_latency_ms}ms execution on {bwidth_ns // 1_000_000}ms bucket snapshots; millisecond L2 deltas required.",
            details={"requested_latency_ms": requested_latency_ms, "bucket_width_ns": str(bwidth_ns)},
        )
    return CheckResult(
        status="PASS", code="CLOCK_OK",
        summary="Completed bucket boundary precedes decision_ts_ns (add feed transit lag if modeling live wire).",
        details={"available_ts_ns": str(bucket_close_ns), "decision_ts_ns": str(dec_ns)},
    )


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

    dec_ns = _parse_int_opt(decision_ts_ns, "decision_ts_ns", allow_iso_ns=True)
    exch_ms = _parse_int_opt(exchange_ts_ms, "exchange_ts_ms")
    rec_ns = _parse_int_opt(recv_ts_ns, "recv_ts_ns", allow_iso_ns=True)
    bstart_ns = _parse_int_opt(bucket_start_ns, "bucket_start_ns", allow_iso_ns=True)
    bwidth_ns = _parse_int_opt(bucket_width_ns, "bucket_width_ns")
    avail_ns = _parse_int_opt(available_ts_ns, "available_ts_ns", allow_iso_ns=True)
    cl_ms = _parse_int_opt(close_ts_ms, "close_ts_ms")
    res_ms = _parse_int_opt(resolved_ts_ms, "resolved_ts_ms")
    assert dec_ns is not None

    scale_err = _check_scale(dec_ns, rec_ns, avail_ns, bstart_ns, exch_ms, cl_ms, res_ms)
    if scale_err is not None:
        return scale_err
    if avail_ns is not None and rec_ns is not None and avail_ns < rec_ns:
        return CheckResult(
            status="FAIL", code="AVAILABLE_PRECEDES_RECEIPT",
            summary=f"available_ts_ns ({avail_ns}) precedes physical recv_ts_ns ({rec_ns}); an observation cannot become usable before arrival.",
            details={"available_ts_ns": str(avail_ns), "recv_ts_ns": str(rec_ns)},
        )

    eff_avail_ns = max(avail_ns, rec_ns) if (avail_ns is not None and rec_ns is not None) else (avail_ns if avail_ns is not None else rec_ns)
    if eff_avail_ns is not None and eff_avail_ns > dec_ns:
        leak_ms = (eff_avail_ns - dec_ns) / 1e6
        return CheckResult(
            status="FAIL", code="FUTURE_RECEIPT_LEAK",
            summary=f"Observation arrived {leak_ms:.3f}ms after decision_ts_ns.",
            details={"available_ts_ns": str(eff_avail_ns), "decision_ts_ns": str(dec_ns), "lookahead_ms": round(leak_ms, 3)},
        )

    res_fail = _check_resolution_failures(dec_ns, cl_ms, res_ms, uses_settlement_label, is_post_resolution_snapshot)
    if res_fail is not None:
        return res_fail

    is_bucket_mode = src == "BUCKET_LABEL" or bstart_ns is not None or bwidth_ns is not None
    if is_bucket_mode:
        if bstart_ns is not None and bwidth_ns is not None and bwidth_ns > 0 and (bstart_ns + bwidth_ns > dec_ns):
            return _check_bucket_clock(src, dec_ns, exch_ms, rec_ns, bstart_ns, bwidth_ns, requested_latency_ms)
        if exch_ms is not None and exch_ms * 1_000_000 > dec_ns + CLOCK_SKEW_TOLERANCE_NS:
            leak_ms = (exch_ms * 1_000_000 - dec_ns) / 1e6
            return CheckResult(
                status="FAIL", code="FUTURE_RECEIPT_LEAK",
                summary=f"Bucket exchange_ts_ms ({exch_ms}) lies {leak_ms:.3f}ms after decision_ts_ns.",
                details={"exchange_ts_ms": exch_ms, "decision_ts_ns": str(dec_ns), "lookahead_ms": round(leak_ms, 3)},
            )
    else:
        if rec_ns is not None and exch_ms is not None and exch_ms * 1_000_000 > rec_ns + CLOCK_SKEW_TOLERANCE_NS:
            leak_ms = (exch_ms * 1_000_000 - dec_ns) / 1e6
            return CheckResult(
                status="FAIL", code="BUCKET_LABEL_LOOKAHEAD",
                summary=(
                    f"exchange_ts_ms ({exch_ms}) is {(exch_ms * 1_000_000 - rec_ns)/1e6:.1f}ms after recv_ts_ns; "
                    f"recv_ts_ns acts as a bucket start label (leaks {leak_ms:+.1f}ms vs decision)."
                ),
                details={"exchange_ts_ms": exch_ms, "recv_ts_ns": str(rec_ns), "decision_ts_ns": str(dec_ns)},
            )
        if exch_ms is not None and exch_ms * 1_000_000 > dec_ns + CLOCK_SKEW_TOLERANCE_NS:
            leak_ms = (exch_ms * 1_000_000 - dec_ns) / 1e6
            return CheckResult(
                status="FAIL", code="FUTURE_RECEIPT_LEAK",
                summary=f"Observation exchange_ts_ms ({exch_ms}) lies {leak_ms:.3f}ms after decision_ts_ns.",
                details={"exchange_ts_ms": exch_ms, "decision_ts_ns": str(dec_ns), "lookahead_ms": round(leak_ms, 3)},
            )

    if (is_post_resolution_snapshot or uses_settlement_label) and res_ms is None:
        return CheckResult(
            status="UNKNOWN", code="MISSING_RESOLUTION_TIMESTAMP",
            summary="Resolution-gated feature requires resolved_ts_ms; close_ts_ms alone does not confirm finality.",
            details={"decision_ts_ns": str(dec_ns), "close_ts_ms": cl_ms},
        )
    if is_bucket_mode:
        return _check_bucket_clock(src, dec_ns, exch_ms, rec_ns, bstart_ns, bwidth_ns, requested_latency_ms)

    if src == "UNKNOWN" or eff_avail_ns is None:
        return CheckResult(
            status="UNKNOWN", code="MISSING_AVAILABLE_CLOCK",
            summary="No physical recv_ts_ns or available_ts_ns bound supplied; causality cannot be proven.",
            details={"exchange_ts_ms": exch_ms, "decision_ts_ns": str(dec_ns)},
        )
    return CheckResult(
        status="PASS", code="CLOCK_OK",
        summary="Observation arrived at or before decision_ts_ns.",
        details={"available_ts_ns": str(eff_avail_ns), "decision_ts_ns": str(dec_ns)},
    )
