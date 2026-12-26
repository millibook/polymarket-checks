# Python API Reference

All CLI commands call the same pure-Python functions exported at package top level. Runtime core uses the Python 3.11+ standard library only and runs all decimal math inside an isolated 38-digit context (no traps).

## Quick Import Pattern

```python
import polymarket_checks as pmc

report = pmc.check_trades(
    rows,
    book_events="book_deltas.parquet",  # optional; requires polymarket-checks[parquet]
    requested_latency_ms=205,           # pass None to skip L2 execution check
    default_order_type="FAK",           # "FAK" or "FOK"
    default_role="taker",               # optional fallback: "taker", "maker", or None
    allow_float=True,                   # set False to reject binary floats in table cells
)
assert report.passed(require="fees")    # accepts "fees", "fees,clocks", or ["fees", "clocks"]
print(report.counts, report.exit_code(strict=True), report.verified_trading_checks)
```

## Core Functions

| Function | Purpose | Key Parameters | Return Type |
|---|---|---|---|
| `check_trades(source, ...)` | Batch audit with input sanity, fees, identity, clocks, settlement, and chronological L2 replay | `source` (path, `'-'`, iterable, Pandas/Polars/PyArrow/DuckDB), `column_map`, `book_events`, `requested_latency_ms`, `default_order_type`, `default_role`, `allow_float` | `SuiteReport` |
| `check_fee(...)` | Historical taker/maker fee check (default `is_maker=False` for direct single-call compatibility; pass `is_maker=None` to compare Maker `0` vs Taker) | `shares`, `price`, `claimed_fee`, `trade_time`, `category`, `asset`, `period`, `is_maker`, `explicit_rate`, `explicit_exponent`, `raw_clob_base_fee`, `tolerance` | `CheckResult` |
| `check_vwap_fee(...)` | Aggregate VWAP fee audit (`polymarket_checks.fees`) against L2 simulated per-slice fee or rigorous concave upper bound | `shares`, `vwap`, `claimed_fee`, `trade_time`, `simulated_fee`, `fill_count`, `is_maker`, `explicit_rate`, `explicit_exponent`, `tolerance` | `CheckResult` |
| `resolve_fee_parameters(...)` | Shared fee parameter resolver used by both `check_fee` and L2 replay (no `0.05` fallback; flags conflicting `explicit_exponent`) | `trade_time`, `category`, `asset`, `period`, `is_maker`, `explicit_rate`, `explicit_exponent` | `tuple[CheckResult \| None, Decimal, int, str, str]` |
| `calc_taker_fee(shares, price, rate, ...)` | Exact ledger-quantized taker fee (`ROUND_HALF_UP`, 5 decimals) | Strict `str`, `int`, or `Decimal` (rejects binary `float`) | `Decimal` |
| `lookup_fee_rule(trade_time, category, ...)` | Lookup unique active fee rule; returns an isolated mutable copy | `trade_time`, `category`, `asset`, `period` | `dict \| None` |
| `resolve_outcome_asset(...)` | Protocol V1 (`clobTokenIds`) vs V2 (`positionIds`) label-to-asset alignment | `version`, `outcomes`, `clob_token_ids`, `position_ids`, `target_outcome`, `claimed_asset_id` | `CheckResult` |
| `check_keyset_query(endpoint, query_params, ...)` | Audit Gamma `/markets/keyset` params for `offset`, `limit > 100`, or implicit V1 default | `endpoint`, `query_params`, `as_of` | `CheckResult` |
| `check_settlement(...)` | Check Spot / 30s TWAP / 60s TWAP regime and outcome flips | `open_time`, `domain`, `period`, `price_to_beat`, `close_spot`, `official_settlement_price`, `claimed_formula`, `claimed_window_seconds`, `claimed_winner` | `CheckResult` |
| `check_clock_causality(...)` | Six-clock point-in-time causality check (provable `FAIL` always precedes `UNKNOWN`; accepts ISO strings or `ns` ints/strings) | `decision_ts_ns`, `clock_source`, `exchange_ts_ms`, `recv_ts_ns`, `available_ts_ns`, `bucket_start_ns`, `bucket_width_ns`, `close_ts_ms`, `resolved_ts_ms`, `uses_settlement_label`, `is_post_resolution_snapshot`, `requested_latency_ms` | `CheckResult` |
| `OrderBookVerifier` | Stateful multi-market L2 verifier (`register_binary_pair(market_id, token_a, token_b)`, `apply_event(event)`, `execute_order(...)`) | `default_tick_size` | class |
| `check_book_scenario(...)` | Chronological multi-event L2 replay when any order or event carries `timestamp_ns`/`recv_ts_ns`/`decision_ts_ns` | `events`, `orders`, `tick_size`, `fee_rate` | `tuple[CheckResult, list[SimulatedFill]]` |
| `extract_event_clock_ns(event)` | Validate and extract physical receipt clock (`ns`), rejecting conflicting `timestamp_ns`/`recv_ts_ns` or bucket labels | `event` | `tuple[int \| None, CheckResult \| None]` |
| `load_rows(source, ...)` / `load_rows_with_schema(...)` | Normalize input rows into `list[dict]`. Since `v0.1.3`, `order_id`, `domain`, `executed_at`, and `fill_price` remain distinct keys instead of being merged into `trade_id`, `category`, `trade_time`, or `price`. | `source`, `column_map` | `list[dict]` / `tuple[list[dict], list[str]]` |
| `run_builtin_cases()` | Execute all 50 bundled cross-language JSON test vectors (rejects duplicate IDs, unknown input keys, null codes, and empty expected fills) | none | `SuiteReport` |
| `parse_timestamp_ns(value, field_name)` | Parse ISO-8601 or epoch `s`/`ms`/`us`/`ns` into `(utc_ns, resolution)` | `value`, `field_name` | `tuple[int, str]` |
| `coerce_table_decimal(value, field_name, ...)` | Convert tabular values into finite `Decimal` | `value`, `field_name`, `allow_float` | `Decimal` |

## DataFrame Integration

`check_trades()` accepts Pandas, Polars, PyArrow, and DuckDB objects directly without importing those libraries. Preserve 77-digit Polymarket asset IDs and nanosecond epochs as strings when reading CSVs:

```python
# Polars (keep 77-digit asset IDs beyond i128 lossless)
import polars as pl
df = pl.read_csv("my_trades.csv", infer_schema=False)
rep = pmc.check_trades(df, requested_latency_ms=None)

# Pandas (prevent nullable nanosecond columns from coercing to float64)
import pandas as pd
pdf = pd.read_csv("my_trades.csv", dtype="string")
rep = pmc.check_trades(pdf, requested_latency_ms=None)

# DuckDB (requires pip install 'polymarket-checks[parquet]')
import duckdb
rel = duckdb.sql("SELECT * FROM read_parquet('my_trades.parquet')")
rep = pmc.check_trades(rel, requested_latency_ms=None)
```

Low-level functions (`calc_taker_fee`, `price_to_units`, `OrderBookVerifier.execute_order`) strictly reject binary `float` values; pass `Decimal` or string literals.

## Result Schema, Helpers & Exit Codes

- `CheckResult`: `{status, code, summary, details}` where `status` is one of `PASS`, `FAIL`, `WARN`, `UNKNOWN`, `SKIPPED`.
- `SuiteReport`: `{title, total, counts, metadata, results}` with canonical helper methods shared by CLI and `pytest`:
  - `report.missing_required(require=...)`: returns requested categories that are not `PASS` across all rows (`checked == total > 0`).
  - `report.exit_code(strict=False, require=())`: returns `0`, `1`, or `2`.
  - `report.passed(strict=False, require=())`: returns `True` iff `exit_code(...) == 0`.
  - `metadata["rows_read"]`, `metadata["rows_valid"]`, `metadata["stream_errors"]`, `metadata["total_results"]`, `metadata["verified_trading_checks"]`.
  - `metadata["coverage"]`: per-category `{checked, total, status, missing_hint}` (sets `"partial": True` when `0 < checked < total`).
- Note on `run_builtin_cases()`: sets `verified_trading_checks` to the count of passing vectors, so `suite.passed()` is `True` (`exit_code() == 0`) when all 50 pass.
- Exit codes (`polymarket-checks check` and `report.exit_code()`):
  - `0`: zero `FAIL`s, all `--require` categories verified across every row, and at least one verified trading check.
  - `1`: at least one `FAIL`, missing `--require` category, or `--strict` violation (`UNKNOWN`, `WARN`, partial coverage, or zero verified checks). Also emitted on malformed/unreadable CLI inputs (`--json` outputs valid JSON with `code="INPUT_LOAD_ERROR"`).
  - `2`: zero `FAIL`s, zero verified trading checks (prevents silent green runs on unmapped slim CSVs).
