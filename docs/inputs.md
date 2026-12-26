# Input Formats & Column Mapping

`polymarket-checks` works directly on existing backtest exports, DataFrames, or canonical `book_deltas.parquet` files without requiring strategy rewrites.

## Supported Input Formats

1. **CSV** (`.csv`, UTF-8 or UTF-8 with BOM from Excel)
2. **JSON Lines** (`.jsonl` / `.ndjson`) or JSON array (`.json`)
3. **Standard Input** (`cat trades.csv | polymarket-checks check -`)
4. **Parquet** (`.parquet`, requires `pip install 'polymarket-checks[parquet]'`)
5. **In-memory Python objects**: `list[dict]`, Pandas `DataFrame`, Polars `DataFrame`, PyArrow `Table`, DuckDB `Relation` (caller dicts are never mutated)

## Check Coverage on Slim CSVs

Rows do not need every column. Check #0 (`input_validity`) always runs on every row (negative shares, price outside `(0, 1)`, conflicting execution or limit prices, invalid `side`, duplicate `trade_id`, bad timestamps). Multiple partial fills sharing the same `order_id` without a duplicate `trade_id` are allowed. Categories lacking required columns are explicitly reported as `SKIPPED` or `UNKNOWN` instead of silently passing.

- If zero trading checks (`fees`, `identity`, `clocks`, `settlement`, `l2_execution`) verify, CLI exits **`2`** so CI pipelines never treat an unmapped CSV as green.
- Use `--default-role taker` (or `maker`) when rows omit `trader_side` and `is_maker`; by default (`none`), role-less rows compare Maker `0` vs Taker and return `UNKNOWN (AMBIGUOUS_LIQUIDITY_ROLE)` if only one matches.
- Use `--strict` to exit `1` on any `UNKNOWN`, `WARN`, partial coverage, or zero-verified run, or `--require fees,clocks` to require specific categories.

## Built-In Field Aliases (45 Canonical Fields)

Since `v0.1.3`, ambiguous fields stay distinct instead of silently merging (`order_id` != `trade_id`, `domain` != `category`, `executed_at` != `trade_time` != `decision_ts_ns`, `fill_price` != `limit_price` != `vwap` != `price`):

| Canonical Field | Purpose | Recognized Aliases |
|---|---|---|
| `trade_id` | Unique fill/trade identifier (checked for duplicates) | `trade_id`, `fill_id`, `id` |
| `order_id` | Parent order identifier (may repeat across partial fills) | `order_id` |
| `trade_time` | Trade UTC timestamp (ISO-8601 or epoch `s`/`ms`/`us`/`ns`) | `trade_time`, `trade_ts`, `timestamp`, `ts` |
| `executed_at` | Fill timestamp for fee/settlement era lookup (never used as `decision_ts_ns` for L2 latency) | `executed_at`, `execution_time`, `fill_time` |
| `open_time` | Explicit market open UTC time (used for settlement era lookup) | `open_time`, `market_open_time`, `open_ts_ms` |
| `market_id` | Market identifier used to scope books and binary outcome pairs | `market_id` |
| `decision_ts_ns` | Strategy decision clock (ISO-8601 or `ns` integer/string) | `decision_ts_ns`, `signal_ts_ns`, `signal_time` |
| `recv_ts_ns` | Physical receipt clock (`ns`) | `recv_ts_ns`, `book_recv_ts_ns` |
| `available_ts_ns` | Earliest causal availability (`ns`, must be `>= recv_ts_ns`) | `available_ts_ns` |
| `exchange_ts_ms` | Upstream event clock (`ms`) | `exchange_ts_ms`, `book_exchange_ts_ms` |
| `bucket_start_ns` / `bucket_width_ns` | Bar / 1s snapshot bounds (`ns`); closed bucket passes at `start + width <= decision_ts_ns` | `bucket_start_ns`, `bucket_width_ns` |
| `close_ts_ms` / `resolved_ts_ms` | Market close and final resolution timestamps (`ms`) | `close_ts_ms`, `market_close_ts_ms`, `resolved_ts_ms`, `market_resolved_ts_ms` |
| `uses_settlement_label` / `is_post_resolution_snapshot` | Strict booleans gating resolution-time causality | `uses_settlement_label`, `is_post_resolution_snapshot` |
| `clock_source` | `OBSERVED`, `BUCKET_LABEL`, `DERIVED_BOUND`, or `UNKNOWN` | `clock_source` |
| `domain` | Settlement domain (e.g. `crypto_updown`, `sports`) | `domain` |
| `category` | Fee schedule category (`crypto_updown_short`, `crypto_other`, `sports`, `geopolitics`, …) | `category` |
| `asset` | Underlying coin (`BTC`, `ETH`, `SOL`, …) — required after Nov 20, 2026 | `asset`, `coin`, `symbol` |
| `period` | Market duration (`5m`, `15m`, `1h`, `4h`, `1d`) | `period`, `timeframe` |
| `token_id` | Claimed or executed asset ID | `token_id`, `asset_id` |
| `side` | `BUY` or `SELL` | `side`, `taker_side`, `direction` |
| `trader_side` | Explicit liquidity role (`MAKER` or `TAKER`) | `trader_side`, `liquidity_role`, `role` |
| `is_maker` | Strict boolean (`true`/`false`/`yes`/`no`/`1`/`0`) | `is_maker` |
| `shares` | Order quantity (`> 0`) | `shares`, `size`, `quantity_shares` |
| `price` | Generic single-fill trade price strictly in `(0, 1)` | `price` |
| `fill_price` | Claimed single-fill execution price in `(0, 1)` | `fill_price`, `claimed_fill_price` |
| `limit_price` | Order limit price cap/floor in `(0, 1)` | `limit_price`, `order_limit_price` |
| `vwap` | Aggregate multi-slice average fill price in `(0, 1)` | `vwap`, `avg_fill_price`, `claimed_vwap` |
| `claimed_fee` | Fee deducted by your backtest (`USDC`) | `claimed_fee`, `claimed_fee_usdc`, `fee`, `fee_usdc`, `taker_fee_usdc` |
| `explicit_rate` | Optional per-market fee rate overriding the static ledger (e.g. `0.025`) | `explicit_rate`, `fee_schedule_rate` |
| `fee_exponent` | Optional per-market fee exponent (`>= 1`, checked against rule ledger if no `explicit_rate`) | `fee_exponent` |
| `raw_clob_base_fee` | Raw value read from `/fee-rate` (flags `1000` misuse when mismatch magnitude fits) | `raw_clob_base_fee`, `raw_base_fee` |
| `version` | Gamma protocol version (`v1` or `v2`) | `version`, `protocol_version` |
| `outcomes` | JSON list string or array (`["Down", "Up"]`) | `outcomes` |
| `clob_token_ids` | V1 token IDs JSON string or list | `clob_token_ids`, `clobTokenIds` |
| `position_ids` | V2 position IDs list (required when `version="v2"`) | `position_ids`, `positionIds` |
| `target_outcome` | Desired outcome label | `target_outcome`, `outcome` |
| `price_to_beat` | Opening strike / anchor price | `price_to_beat`, `strike` |
| `close_spot` | Instantaneous 1s spot price at `close_ts` | `close_spot`, `spot_close` |
| `official_settlement_price` | Official Chainlink settlement value | `official_settlement_price`, `settlement_price`, `official_twap`, `twap_close` |
| `claimed_winner` | Winner settled by your backtest (`UP` / `DOWN`) | `claimed_winner` |
| `claimed_formula` | Settlement formula claimed (`chainlink_spot` / `chainlink_twap`) | `claimed_formula` |
| `claimed_window_seconds` | TWAP window claimed (`0`, `30`, `60`) | `claimed_window_seconds`, `twap_window_sec` |

## Replaying Against L2 Books (`--book-events`)

`--book-events` accepts Dict/JSON/JSONL event logs **or** canonical `book_deltas.parquet` files/directories (requires `polymarket-checks[parquet]`):

```bash
polymarket-checks check my_trades.csv \
  --book-events ./data/book_deltas/ \
  --latency-ms 205 \
  --order-type FAK \
  --default-role taker
```

All four formats share identical scoping, clock, and schema validation:

- Only events for candidate order tokens (plus explicitly paired binary counterpart tokens) and with physical arrival `<= max_arrival_ns` are replayed; straddling conflicting clocks (`recv_ts_ns <= cutoff` and `timestamp_ns > cutoff`) are preserved and flagged `FAIL`.
- The state machine separates structural dependency (`(epoch, seq)` keyed by `(market_id, token_id)`) from physical visibility (`recv_ts_ns`). Late calibration snapshots retain buffered future deltas and drain them in order; omitted snapshot sides (`None`) return `UNKNOWN (INCOMPLETE_SNAPSHOT_SIDES)`, whereas explicit empty arrays (`[]`) represent zero resting depth.
- Shared binary liquidity depletion activates only when an explicit 2-outcome binary pair is declared (`outcomes` + token/position IDs in `check_trades`, or `OrderBookVerifier.register_binary_pair`).
- Self-recorded books without `epoch`/`seq` remain compatible as long as events carry `recv_ts_ns` or `timestamp_ns`; finite JSON floats in book levels are accepted. Pass `--latency-ms -1` to skip L2 execution checks cleanly.

## Custom Column Mapping (`--map columns.toml`)

```toml
[columns]
trade_id = "my_id"
trade_time = "exec_utc"
shares = "contracts"
price = "entry_px"
claimed_fee = "commission_usd"
trader_side = "role"
```
