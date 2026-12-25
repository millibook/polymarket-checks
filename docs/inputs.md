# Input Formats & Column Mapping

`polymarket-checks` works directly on existing backtest exports, DataFrames, or canonical `book_deltas.parquet` files without requiring strategy rewrites.

## Supported Input Formats

1. **CSV** (`.csv`, UTF-8 header row)
2. **JSON Lines** (`.jsonl` / `.ndjson`) or JSON array (`.json`)
3. **Standard Input** (`cat trades.csv | polymarket-checks check -`)
4. **Parquet** (`.parquet`, requires `pip install 'polymarket-checks[parquet]'`)
5. **In-memory Python objects**: `list[dict]`, Pandas `DataFrame`, Polars `DataFrame`, PyArrow `Table`, DuckDB `Relation`

## Check Coverage on Slim CSVs

Rows do not need every column. Check #0 (`input_validity`) always runs on every row (negative shares, price outside `(0, 1)`, invalid `side`, duplicate `trade_id`, bad timestamps). Categories lacking required columns are explicitly reported as `SKIPPED` or `UNKNOWN` instead of silently passing.

- If zero trading checks (`fees`, `identity`, `clocks`, `settlement`, `l2_execution`) verify, CLI exits **`2`** so CI pipelines never treat an unmapped CSV as green.
- Use `--strict` to exit `1` on any `UNKNOWN`/`WARN`/zero-verified run, or `--require fees,clocks` to require specific categories.

## Built-In Field Aliases

| Canonical Field | Purpose | Recognized Aliases |
|---|---|---|
| `trade_id` | Row identifier | `trade_id`, `order_id`, `id` |
| `trade_time` | Trade UTC timestamp (ISO-8601 or epoch `s`/`ms`/`us`/`ns`) | `trade_time`, `trade_ts`, `timestamp`, `signal_time`, `executed_at`, `ts` |
| `open_time` | Explicit market open UTC time (used for settlement era lookup) | `open_time`, `market_open_time`, `open_ts_ms` |
| `category` | Fee category (`crypto_updown_short`, `crypto_other`, `sports`, `standard_005`, `standard_001`, `geopolitics`) | `category`, `domain` |
| `asset` | Underlying coin (`BTC`, `ETH`, `SOL`, …) — required after Nov 20, 2026 | `asset`, `coin`, `symbol` |
| `period` | Market duration (`5m`, `15m`, `1h`, `4h`, `1d`) | `period`, `timeframe` |
| `side` | `BUY` or `SELL` | `side`, `taker_side`, `direction` |
| `shares` | Order quantity (> 0) | `shares`, `size`, `quantity_shares` |
| `price` | Claimed or limit price strictly in `(0, 1)` | `price`, `fill_price`, `claimed_fill_price` |
| `claimed_fee` | Fee deducted by your backtest (`USDC`) | `claimed_fee`, `claimed_fee_usdc`, `fee`, `fee_usdc`, `taker_fee_usdc` |
| `explicit_rate` | Optional per-market fee rate overriding the static ledger (e.g. `0.025`) | `explicit_rate`, `fee_schedule_rate` |
| `fee_exponent` | Optional per-market fee exponent (`>= 1`, default `1`) | `fee_exponent` |
| `is_maker` | Strict boolean (`true`/`false`/`yes`/`no`/`1`/`0`) | `is_maker` |
| `raw_clob_base_fee` | Raw value read from `/fee-rate` (flags `1000` misuse) | `raw_clob_base_fee`, `raw_base_fee` |
| `version` | Gamma protocol version (`v1` or `v2`) | `version`, `protocol_version` |
| `outcomes` | JSON list string or array (`["Down", "Up"]`) | `outcomes` |
| `clob_token_ids` | V1 token IDs JSON string or list | `clob_token_ids`, `clobTokenIds` |
| `position_ids` | V2 position IDs list (required when `version="v2"`) | `position_ids`, `positionIds` |
| `target_outcome` | Desired outcome label | `target_outcome`, `outcome` |
| `token_id` | Claimed or executed asset ID | `token_id`, `asset_id` |
| `decision_ts_ns` | Strategy decision clock (`ns` integer or decimal string) | `decision_ts_ns`, `signal_ts_ns` |
| `recv_ts_ns` | Physical receipt clock (`ns`) | `recv_ts_ns`, `book_recv_ts_ns` |
| `available_ts_ns` | Earliest causal availability (`ns`, must be `>= recv_ts_ns`) | `available_ts_ns` |
| `exchange_ts_ms` | Upstream event clock (`ms`) | `exchange_ts_ms`, `book_exchange_ts_ms` |
| `bucket_start_ns` / `bucket_width_ns` | Bar / 1s snapshot bounds (`ns`) | `bucket_start_ns`, `bucket_width_ns` |
| `price_to_beat` | Opening strike / anchor price | `price_to_beat`, `strike` |
| `close_spot` | Instantaneous 1s spot price at `close_ts` | `close_spot`, `spot_close` |
| `official_settlement_price` | Official Chainlink settlement value | `official_settlement_price`, `settlement_price`, `official_twap`, `twap_close` |
| `claimed_winner` | Winner settled by your backtest (`UP` / `DOWN`) | `claimed_winner` |

## Replaying Against L2 Books (`--book-events`)

`--book-events` accepts JSON/JSONL event logs **or** canonical `book_deltas.parquet` files/directories (requires `polymarket-checks[parquet]`):

```bash
polymarket-checks check my_trades.csv \
  --book-events ./data/book_deltas/ \
  --latency-ms 205 \
  --order-type FAK
```

DuckDB pushes `token_id` and upper-bound arrival timestamp filters down into Parquet while preserving deterministic `(recv_ts_ns, filename, file_row_number)` order (opening anchors and unsequenced `TICK_CHANGE` rows before the order window are retained by default). The state machine separates structural dependency (`(epoch, seq)` keyed by `(market_id, token_id)`) from causal visibility (`recv_ts_ns`), so late calibration snapshots never roll back applied deltas, and self-recorded books without `epoch`/`seq` remain compatible as long as events carry `recv_ts_ns` or `timestamp_ns`. Pass `--latency-ms -1` to skip L2 execution checks cleanly.

## Custom Column Mapping (`--map columns.toml`)

```toml
[columns]
trade_id = "my_id"
trade_time = "exec_utc"
shares = "contracts"
price = "entry_px"
claimed_fee = "commission_usd"
```
