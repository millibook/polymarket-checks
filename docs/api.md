# Python API Reference

All CLI commands call the same pure-Python functions exported at package top level. Runtime core uses the Python 3.11+ standard library only.

## Quick Import Pattern

```python
from decimal import Decimal
import polymarket_checks as pmc

report = pmc.check_trades(
    rows,
    book_events="book_deltas.parquet",  # optional; requires polymarket-checks[parquet]
    requested_latency_ms=205,           # pass None to skip L2 execution check
    default_order_type="FAK",           # "FAK" or "FOK"
    allow_float=True,                   # set False to reject binary floats in table cells
)
print(report.counts, report.has_failures, report.verified_trading_checks)
```

## Core Functions

| Function | Purpose | Key Parameters | Return Type |
|---|---|---|---|
| `check_trades(source, ...)` | Batch audit with input sanity, fees, identity, clocks, settlement, and chronological L2 replay | `source` (path, `'-'`, iterable, Pandas/Polars/PyArrow/DuckDB), `column_map`, `book_events`, `requested_latency_ms`, `default_order_type`, `allow_float` | `SuiteReport` |
| `check_fee(...)` | Historical taker/maker fee check (per-market `explicit_rate` overrides `rules/polymarket.toml`) | `shares`, `price`, `claimed_fee`, `trade_time`, `category`, `asset`, `period`, `is_maker`, `explicit_rate`, `explicit_exponent`, `raw_clob_base_fee`, `tolerance` | `CheckResult` |
| `resolve_fee_parameters(...)` | Shared fee parameter resolver used by both `check_fee` and L2 replay (no `0.05` fallback) | `trade_time`, `category`, `asset`, `period`, `is_maker`, `explicit_rate`, `explicit_exponent` | `tuple[CheckResult \| None, Decimal, int, str, str]` |
| `calc_taker_fee(shares, price, rate, ...)` | Exact ledger-quantized taker fee (`ROUND_HALF_UP`, 5 decimals) | Strict `str`, `int`, or `Decimal` (rejects binary `float`) | `Decimal` |
| `lookup_fee_rule(trade_time, category, ...)` | Lookup unique active fee rule; raises on overlapping rules | `trade_time`, `category`, `asset`, `period` | `dict \| None` |
| `resolve_outcome_asset(...)` | Protocol V1 (`clobTokenIds`) vs V2 (`positionIds`) label-to-asset alignment | `version`, `outcomes`, `clob_token_ids`, `position_ids`, `target_outcome`, `claimed_asset_id` | `CheckResult` |
| `check_keyset_query(endpoint, query_params, ...)` | Audit Gamma `/markets/keyset` params for `offset`, `limit > 100`, or implicit V1 default | `endpoint`, `query_params`, `as_of` | `CheckResult` |
| `check_settlement(...)` | Check Spot / 30s TWAP / 60s TWAP regime and outcome flips | `open_time`, `domain`, `period`, `price_to_beat`, `close_spot`, `official_settlement_price`, `claimed_formula`, `claimed_window_seconds`, `claimed_winner` | `CheckResult` |
| `check_clock_causality(...)` | Six-clock point-in-time causality check (nanosecond integer or string inputs) | `decision_ts_ns`, `clock_source`, `exchange_ts_ms`, `recv_ts_ns`, `available_ts_ns`, `bucket_start_ns`, `bucket_width_ns`, `close_ts_ms`, `resolved_ts_ms` | `CheckResult` |
| `check_book_scenario(...)` | Chronological multi-event L2 replay when any order or event carries `timestamp_ns`/`recv_ts_ns`/`decision_ts_ns` (never degrades mixed streams to static preload) | `events`, `orders`, `tick_size`, `fee_rate` | `tuple[CheckResult, list[SimulatedFill]]` |
| `extract_event_clock_ns(event)` | Validate and extract physical receipt clock (`ns`), rejecting conflicting `timestamp_ns`/`recv_ts_ns` or bucket labels | `event` | `tuple[int \| None, CheckResult \| None]` |
| `run_builtin_cases()` | Execute all 50 bundled cross-language JSON test vectors | none | `SuiteReport` |
| `parse_timestamp_ns(value, field_name)` | Parse ISO-8601 or epoch `s`/`ms`/`us`/`ns` into `(utc_ns, resolution)` | `value`, `field_name` | `tuple[int, str]` |
| `coerce_table_decimal(value, field_name, ...)` | Convert tabular values into finite `Decimal` | `value`, `field_name`, `allow_float` | `Decimal` |

## DataFrame Integration

`check_trades()` accepts Pandas, Polars, PyArrow, and DuckDB objects directly without importing those libraries:

```python
# Polars
import polars as pl
df = pl.read_csv("my_trades.csv")
rep = pmc.check_trades(df, requested_latency_ms=None)

# Pandas
import pandas as pd
pdf = pd.read_csv("my_trades.csv")
rep = pmc.check_trades(pdf, requested_latency_ms=None)

# DuckDB (requires pip install 'polymarket-checks[parquet]')
import duckdb
rel = duckdb.sql("SELECT * FROM read_parquet('my_trades.parquet')")
rep = pmc.check_trades(rel, requested_latency_ms=None)
```

Low-level functions (`calc_taker_fee`, `price_to_units`, `OrderBookVerifier.execute_order`) strictly reject binary `float` values; pass `Decimal` or string literals.

## Result Schema & Exit Codes

- `CheckResult`: `{status, code, summary, details}` where `status` is one of `PASS`, `FAIL`, `WARN`, `UNKNOWN`, `SKIPPED`.
- `SuiteReport`: `{title, total, counts, metadata, results}`.
  - `metadata["coverage"]`: per-category `{checked, total, status, missing_hint}`.
  - `metadata["verified_trading_checks"]`: count of verified (`PASS` or `FAIL`) checks across fees, identity, clocks, settlement, and L2 execution.
- CLI exit codes (`polymarket-checks check`):
  - `0`: zero `FAIL`s and at least one verified trading check (and `--strict`/`--require` satisfied).
  - `1`: at least one `FAIL`, missing `--require` category, or `--strict` violation (`UNKNOWN`/`WARN`/zero verified checks).
  - `2`: zero `FAIL`s, zero verified trading checks (prevents silent green runs on unmapped slim CSVs).
