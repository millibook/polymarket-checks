"""Zero-dependency CLI for Polymarket backtest correctness verification (`demo`, `check`, `selftest`)."""

from __future__ import annotations

import argparse
import json
import sys

from ._resources import load_case_suite
from .checks import check_trades, run_builtin_cases


def _cmd_demo(as_json: bool) -> int:
    summary = load_case_suite("demo_summary")
    suite = run_builtin_cases()
    if suite.has_failures:
        print("Internal test vector regression failed.", file=sys.stderr)
        return 1

    if as_json:
        print(
            json.dumps(
                {"demo": summary, "vector_suite": {"total": len(suite.results), "counts": suite.counts}},
                indent=2,
            )
        )
        return 0

    fc = summary["fee_case"]
    cc = summary["clock_case"]
    sc = summary["settlement_case"]
    s3 = summary.get("settlement_3d_case")
    ec = summary["execution_case"]

    print("Recorded empirical benchmark results (2026-12-18 & 2026-12-21..23 UTC) · no live fetch")
    print(f"Offline self-test · {len(suite.results)} cross-language regression cases")
    print("=" * 78)
    print(
        f"[FAIL] Historical fee drift ({fc['market_date']} · {fc['market_kind']}, {fc['shares']} sh @ ${fc['price']})\n"
        f"       Historical rule (rate={fc['historical_rate']}) -> ${fc['historical_fee_usdc']} USDC\n"
        f"       Gamma API snapshot (rate={fc['current_gamma_rate']}) -> ${fc['current_metadata_fee_usdc']} USDC "
        f"(understated by {fc['understatement_pct']}%, sampled {fc['verified_fills_sampled']} fills)"
    )
    print("-" * 78)
    print(
        f"[FAIL] 1s bucket label look-ahead ({cc['sample_date']} · {cc['rows_checked']:,} snapshots)\n"
        f"       Decision clock {cc['decision_clock']} matched 1s bucket whose exchange_ts_ms closed at "
        f"{cc['matched_snapshot_exchange_clock']} (+{cc['median_lookahead_ms']}ms peek; end-of-bucket is a lower bound)"
    )
    print("-" * 78)
    if s3:
        print(
            f"[FAIL] Spot close vs Chainlink 60s TWAP ({s3['sample_window']})\n"
            f"       {s3['spot_vs_twap60_flips']} / {s3['comparable_rounds']} closes ({s3['flip_pct']}%) differ "
            f"({s3['narrow_5bps_flips']}/{s3['narrow_5bps_rounds']} = {s3['narrow_5bps_flip_pct']}% within <=5 bps post-hoc)\n"
            f"       Dec 18 cross-check: {sc['spot_vs_twap60_flips']}/{sc['comparable_rounds']} ({sc['flip_pct']}%)"
        )
    else:
        print(
            f"[FAIL] Spot close vs Chainlink 60s TWAP ({sc['sample_date']})\n"
            f"       {sc['spot_vs_twap60_flips']} / {sc['comparable_rounds']} rounds ({sc['flip_pct']}%) differ "
            f"({sc['narrow_5bps_flips']}/{sc['narrow_5bps_rounds']} = {sc['narrow_5bps_flip_pct']}% within <=5 bps)"
        )
    print("-" * 78)
    print(
        f"[INFO] L2 execution drag ({ec['markets']} markets · {ec['book_deltas']:,} deltas · "
        f"paired n={ec['paired_comparable_signals']}/{ec['triggered_signals']}, ${ec['notional_usd']} order)\n"
        f"       +{ec['horizon_s']}s markout: Last trade (no fee) {ec['last_trade_no_fee_cents']}c/sh -> "
        + " · ".join(
            f"{row['latency_ms']}ms {row['walk_500_net_cents']}c/sh"
            for row in ec["scenarios"]
            if row["latency_ms"] in (0, 205, 1000)
        )
    )
    print("-" * 78)
    print(
        f"[PASS] Live self-test: {len(suite.results)}/{len(suite.results)} bundled JSON vectors passed.\n"
        "Next:  polymarket-checks check your_trades.csv [--map columns.toml] [--book-events book_deltas.parquet]"
    )
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    latency = None if args.latency_ms < 0 else args.latency_ms
    required = [x.strip().lower() for x in args.require.split(",") if x.strip()] if args.require else []

    report = check_trades(
        args.input,
        column_map=args.map,
        book_events=args.book_events,
        requested_latency_ms=latency,
        default_order_type=args.order_type,
    )

    cov = report.metadata.get("coverage", {})
    missing_req = [
        cat
        for cat in required
        if cat not in cov
        or cov[cat]["status"] != "PASS"
        or cov[cat]["total"] == 0
        or cov[cat]["checked"] < cov[cat]["total"]
    ]
    partial_checked = [
        cat
        for cat, info in cov.items()
        if isinstance(info, dict) and 0 < info.get("checked", 0) < info.get("total", 0)
    ]
    verified = report.verified_trading_checks
    exit_code = 0
    if report.has_failures:
        exit_code = 1
    elif missing_req:
        exit_code = 1
    elif args.strict and (report.has_unknowns or report.has_warnings or verified == 0 or partial_checked):
        exit_code = 1
    elif verified == 0:
        exit_code = 2

    if args.json:
        payload = report.to_dict()
        payload["exit_code"] = exit_code
        payload["required_missing"] = missing_req
        print(json.dumps(payload, indent=2))
    else:
        c = report.counts
        print(
            f"{report.title} · rows={report.metadata.get('rows_read', 0)} · "
            f"PASS={c['PASS']} FAIL={c['FAIL']} WARN={c['WARN']} UNKNOWN={c['UNKNOWN']} SKIPPED={c['SKIPPED']}"
        )
        print("Check coverage:")
        for cat, info in cov.items():
            line = f"  {cat:<15} {info['checked']}/{info['total']}  {info['status']:<7}"
            if info["status"] in {"SKIPPED", "UNKNOWN"} and info.get("missing_hint"):
                line += f"  ({info['missing_hint']})"
            print(line)
        print("-" * 78)
        for res in report.results:
            print(f"[{res.status:<7}] {res.code}: {res.summary}")
        if missing_req:
            print(f"\nRequired check(s) not verified: {', '.join(missing_req)}", file=sys.stderr)
        elif verified == 0 and not report.has_failures:
            print(
                "\nNo trading assumptions were verified. Add claimed_fee/asset/period, decision_ts_ns/recv_ts_ns, "
                "or pass --map columns.toml (exit 2 prevents silent CI green)."
            )

    return exit_code


def _cmd_selftest(as_json: bool) -> int:
    suite = run_builtin_cases()
    if as_json:
        print(json.dumps(suite.to_dict(), indent=2))
    else:
        c = suite.counts
        print(f"{suite.title}: {c['PASS']}/{len(suite.results)} passed (FAIL={c['FAIL']})")
        for r in suite.results:
            if r.status != "PASS":
                print(f"  [FAIL] {r.summary}")
    return 1 if suite.has_failures else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polymarket-checks",
        description="Offline correctness checks for Polymarket backtests (validity, fees, V1/V2 identity, TWAP, clocks, L2 depth).",
    )
    sub = parser.add_subparsers(dest="command")

    p_demo = sub.add_parser("demo", help="Display recorded empirical benchmarks and self-verify bundled test vectors.")
    p_demo.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    p_check = sub.add_parser("check", help="Check an existing trade/signal CSV, JSONL, JSON, or Parquet file.")
    p_check.add_argument("input", help="Path to user trade/signal file (.csv, .jsonl, .json, .parquet, or '-' for stdin).")
    p_check.add_argument("--map", default=None, help="Optional TOML column-mapping file.")
    p_check.add_argument(
        "--book-events",
        default=None,
        help="Optional L2 book events (.json, .jsonl, or canonical book_deltas.parquet file/dir with [parquet]).",
    )
    p_check.add_argument(
        "--latency-ms",
        type=int,
        default=205,
        help="Target sub-second execution latency in ms (pass -1 to skip L2 latency check).",
    )
    p_check.add_argument("--order-type", choices=("FAK", "FOK"), default="FAK", help="Execution fill rule.")
    p_check.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 on any UNKNOWN, WARN, or zero verified trading checks.",
    )
    p_check.add_argument(
        "--require",
        default=None,
        help="Comma-separated check categories that must verify (e.g. fees,clocks,settlement,l2_execution).",
    )
    p_check.add_argument("--json", action="store_true", help="Emit machine-readable JSON report.")

    p_self = sub.add_parser("selftest", help="Execute all bundled cross-language JSON test vectors.")
    p_self.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in (None, "demo"):
        return _cmd_demo(getattr(args, "json", False))
    if args.command == "check":
        return _cmd_check(args)
    if args.command == "selftest":
        return _cmd_selftest(args.json)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
