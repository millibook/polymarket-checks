# polymarket-checks

**English** | [简体中文](https://github.com/millibook/polymarket-checks/blob/main/README.zh-CN.md)

Offline correctness checks for Polymarket backtests and trade logs. Bring your own CSV, JSONL, Parquet, or DataFrame export. No strategy rewrite, no API key, no network calls, and zero runtime dependencies on Python 3.11+.

[![CI](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml/badge.svg)](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/polymarket-checks.svg)](https://pypi.org/project/polymarket-checks/)
[![License: MIT](https://img.shields.io/badge/license-MIT-475569.svg)](https://github.com/millibook/polymarket-checks/blob/main/LICENSE)

You do not need any external dataset to use this tool. It audits your own exported trades directly and never locks you to a specific data vendor.

```bash
# Audit your own trade export offline (no order-book file required)
uvx polymarket-checks check my_trades.csv

# Run recorded empirical benchmarks + live self-test of all 50 regression vectors
uvx polymarket-checks demo
```

## Real Market Walkthrough

`examples/sample_trades.csv` holds six rows taken from real Polymarket BTC 5-minute markets. Every `market_id`, 77-digit token ID, timestamp, strike, and settlement value maps to a public Gamma market or the 2026-12-18 UTC Parquet archive:

- Market `3555764` (`btc-updown-5m-1786665600`, Aug 14, 2026): Gamma currently returns `feeSchedule.rate = 0.01`, which estimates 0.03750 USDC on a 20-share fill at 0.25. Verified `/v2/activity` taker fills from that round paid `rate = 0.07`, or 0.26250 USDC, an 85.7% understatement.
- Market `7890247` (`btc-updown-5m-1797629400`, Dec 18, 2026): The 1-second snapshot bucket labeled `ts_s = 1797629400` stores the end-of-second book at `exchange_ts_ms = 1797629400999`. Matching it at 21:30:00.050Z peeks 949.0 ms ahead.
- Market `7878648` (`btc-updown-5m-1797591600`, Dec 18, 2026): Close spot finished at 44,609.36, above the 44,581.98 strike. Official Chainlink 60s TWAP settled at 44,577.07, flipping the outcome to `DOWN`.
- Market `7890314` (`btc-updown-5m-1797629700`, Dec 18, 2026): Protocol V2 market where the strategy targeted `Down` but hardcoded `positionIds[0]`, buying the `Up` asset instead.
- Market `7890344` (`btc-updown-5m-1797630000`, Dec 18, 2026): 104 shares rested at 0.46 at decision time, then got swept to 0.52 within 180 ms.
- Market `7890247` (`btc-updown-5m-1797629400`, Dec 18, 2026): Clean control order at limit 0.57 for 100 shares, where depth stayed available past +205 ms.

Running `polymarket-checks check examples/sample_trades.csv` without any order-book file catches the first four bugs immediately and exits `1`:

```text
Polymarket Backtest Verification Report · rows=6 · PASS=14 FAIL=4 WARN=0 UNKNOWN=1 SKIPPED=0
Check coverage:
  input_validity  6/6  PASS   
  fees            6/6  FAIL   
  identity        4/6  FAIL   
  clocks          4/6  FAIL   
  settlement      4/6  FAIL   
  l2_execution    0/6  UNKNOWN  (Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet))
------------------------------------------------------------------------------
[FAIL   ] HISTORICAL_FEE_MISMATCH: [mkt3555764_aug14_fee] Claimed fee $0.03750 disagrees with historical rule crypto-updown-short-pre-20261120 (rate=0.07 -> expected $0.26250, delta -0.22500 USDC / -85.7%).
[PASS   ] IDENTITY_OK: [mkt3555764_aug14_fee] Outcome 'Up' correctly paired to V1 asset 20356824558111971780809458318199542639522366615809700941384893309703068841941.
[PASS   ] FEE_OK: [mkt7890247_1s_bucket] Fee $1.23750 matches rule btc-updown-short-20261120 (rate=0.05).
[FAIL   ] BUCKET_LABEL_LOOKAHEAD: [mkt7890247_1s_bucket] exchange_ts_ms (1797629400999) is 999.0ms after recv_ts_ns; recv_ts_ns acts as a bucket start label (leaks +949.0ms vs decision).
[PASS   ] FEE_OK: [mkt7878648_twap_flip] Fee $2.49100 matches rule btc-updown-short-20261120 (rate=0.05).
[PASS   ] CLOCK_OK: [mkt7878648_twap_flip] Observation arrived at or before decision_ts_ns.
[FAIL   ] SPOT_VS_TWAP_SETTLEMENT_FLIP: [mkt7878648_twap_flip] Claimed winner UP contradicts official 60s TWAP outcome DOWN (price_to_beat=44581.97787573429, settlement_price=44577.06682363082).
[PASS   ] FEE_OK: [mkt7890314_index0_bug] Fee $1.24800 matches rule btc-updown-short-20261120 (rate=0.05).
[FAIL   ] OUTCOME_TOKEN_INVERTED: [mkt7890314_index0_bug] Claimed asset 771301495076620825416730520647888693355158827407184816380741681498147520512 does not match outcome 'Down' (expected 771301495076620825416730520647888693355158827407184816380741681498147520513; check reversed outcomes ordering or index-0 assumption).
[PASS   ] SETTLEMENT_OK: [mkt7890314_index0_bug] Settlement matches crypto-updown-5m-twap60-20260814 (chainlink_twap, window=60s).
[PASS   ] FEE_OK: [mkt7890344_l2_swept] Fee $1.24200 matches rule btc-updown-short-20261120 (rate=0.05).
[PASS   ] IDENTITY_OK: [mkt7890344_l2_swept] Outcome 'Up' correctly paired to V2 asset 666199620850827486025005777222852713347112568184377599928942197620600733696.
[PASS   ] CLOCK_OK: [mkt7890344_l2_swept] Observation arrived at or before decision_ts_ns.
[PASS   ] SETTLEMENT_OK: [mkt7890344_l2_swept] Settlement matches crypto-updown-5m-twap60-20260814 (chainlink_twap, window=60s).
[PASS   ] FEE_OK: [mkt7890247_clean_pass] Fee $1.22550 matches rule btc-updown-short-20261120 (rate=0.05).
[PASS   ] IDENTITY_OK: [mkt7890247_clean_pass] Outcome 'Up' correctly paired to V2 asset 690518075000092047563060646196251348795614108763873862258491280818463309824.
[PASS   ] CLOCK_OK: [mkt7890247_clean_pass] Observation arrived at or before decision_ts_ns.
[PASS   ] SETTLEMENT_OK: [mkt7890247_clean_pass] Settlement matches crypto-updown-5m-twap60-20260814 (chainlink_twap, window=60s).
[UNKNOWN] MISSING_MILLISECOND_L2_BOOK: Execution feasibility at +205ms cannot be verified from trade rows or 1s snapshots alone; supply millisecond L2 events (--book-events).
```

Adding your own WebSocket JSONL or Parquet order-book stream checks chronological arrival depth and self-depletion:

```bash
uvx --from 'polymarket-checks[parquet]' polymarket-checks check examples/sample_trades.csv \
  --book-events book_deltas/2026-12-18.parquet \
  --latency-ms 205 \
  --order-type FOK
```

With the real 2026-12-18 L2 replay, the `l2_execution` section flips from `UNKNOWN` to `6/6 FAIL` (the four rows missing `token_id` or sub-second clock precision stay explicitly `UNKNOWN`):

```text
[PASS   ] BOOK_EXECUTION_OK: [mkt7890247_clean_pass] Order mkt7890247_clean_pass FILLED: filled 100/100 shares (fee=$1.23200).
[FAIL   ] UNFILLABLE_AT_ARRIVAL_DEPTH: [mkt7890344_l2_swept] Claimed 100 sh at limit 0.46, but only 0 sh available at +205ms (UNFILLED_FOK).
```

Calling from Python accepts Pandas, Polars, PyArrow, or DuckDB tables directly with no intermediate CSV export:

```python
import polars as pl
import polymarket_checks as pmc

# Keep 77-digit Polymarket token IDs as strings (exceeds Polars i128)
df = pl.read_csv("examples/sample_trades.csv", infer_schema=False)
report = pmc.check_trades(df, requested_latency_ms=None)
print(report.counts)
# {'PASS': 14, 'FAIL': 4, 'WARN': 0, 'UNKNOWN': 0, 'SKIPPED': 0}
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg">
  <img alt="Polymarket backtest checks: 1s bucket clock leak, linear L2 latency decay, and 60s TWAP settlement flips" src="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg" width="100%">
</picture>

## Input Compatibility and Progressive Checks

You do not need every column on day one. Check coverage scales with whatever fields your export already has:

| Columns Present | Checks That Run | What Missing Columns Produce |
|---|---|---|
| Minimal trade log (`trade_time`, `side`, `shares`, `price`) | Input validity: negative shares, price outside (0, 1), invalid side, duplicate `trade_id`, bad timestamps | Unchecked groups stay `SKIPPED` |
| Add `claimed_fee`, `asset`, `period` | Historical fee schedule lookup, `/fee-rate` `1000` flag misuse, Maker fee check | Other groups stay `SKIPPED` |
| Add `outcomes`, `target_outcome`, `clobTokenIds` or `positionIds` | V1/V2 outcome-to-asset alignment and duplicate or missing ID checks | Other groups stay `SKIPPED` |
| Add `decision_ts_ns`, `recv_ts_ns`, `exchange_ts_ms` | Six-clock causality, 1s bucket-label look-ahead, future receipt leaks | Other groups stay `SKIPPED` |
| Add `price_to_beat`, `official_settlement_price`, `claimed_winner` | Chainlink spot vs 30s/60s TWAP cutovers and outcome flip detection | Missing anchors return `UNKNOWN` |
| Pass `--book-events` (JSON, JSONL, or Parquet) | Chronological L2 arrival replay, self-depletion, tick checks, gap handling | Self-recorded books without `epoch`/`seq` work if they carry `recv_ts_ns` or `timestamp_ns` |

Practical defaults designed for existing pipelines:

- **Input formats**: CSV, JSONL, NDJSON, JSON array, `stdin` pipes (`check -`), Parquet (with optional `polymarket-checks[parquet]`), `list[dict]`, Pandas `DataFrame`, Polars `DataFrame`, PyArrow `Table`, and DuckDB `Relation`.
- **Zero-rename headers**: Recognizes 38 canonical fields with conservative aliases (`size`, `fee`, `timestamp`, `coin`, `timeframe`, and more). Unusual headers take a 4-line TOML file via `--map columns.toml`.
- **Safe type parsing**: Table ingestion converts ordinary Python floats to exact `Decimal` values (`allow_float=False` disables this). Timestamps auto-detect ISO-8601 plus integer epoch seconds, milliseconds, microseconds, and nanoseconds. Per-market `explicit_rate` and `fee_exponent` override the static ledger when provided.
- **No silent green CI**: A slim CSV missing fee, identity, clock, and settlement columns prints exactly what ran and exits `2` rather than returning `0`. Add `--strict` or `--require fees,clocks` to fail CI on incomplete coverage.

```text
Polymarket Backtest Verification Report · rows=2 · PASS=0 FAIL=0 WARN=0 UNKNOWN=1 SKIPPED=0
Check coverage:
  input_validity  2/2  PASS   
  fees            0/2  SKIPPED  (Add claimed_fee, shares, price, trade_time, asset, period)
  identity        0/2  SKIPPED  (Add outcomes, target_outcome, clobTokenIds/positionIds)
  clocks          0/2  SKIPPED  (Add decision_ts_ns and recv_ts_ns/available_ts_ns)
  settlement      0/2  SKIPPED  (Add claimed_winner, price_to_beat, official_settlement_price)
  l2_execution    0/2  UNKNOWN  (Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet))
------------------------------------------------------------------------------
[UNKNOWN] MISSING_MILLISECOND_L2_BOOK: Execution feasibility at +205ms cannot be verified from trade rows or 1s snapshots alone; supply millisecond L2 events (--book-events).

No trading assumptions were verified. Add claimed_fee/asset/period, decision_ts_ns/recv_ts_ns, or pass --map columns.toml (exit 2 prevents silent CI green).
```

Exit codes: `0` clean with at least one verified trading check, `1` failure or `--strict`/`--require` miss, `2` zero trading checks verified.

## Modules and Standalone Functions

Every CLI check calls the same exported Python functions. Full signatures live in [docs/api.md](https://github.com/millibook/polymarket-checks/blob/main/docs/api.md) and column aliases in [docs/inputs.md](https://github.com/millibook/polymarket-checks/blob/main/docs/inputs.md).

| Area | What It Checks | Python Entry Point | Module |
|---|---|---|---|
| Batch audit | Full table check across input sanity and all rules below | `check_trades()` | `checks.py` |
| Historical fees | Gamma `feeSchedule` drift, `/fee-rate` `1000` flag misuse, Maker charged Taker fee, post-Nov-20 BTC vs non-BTC tiers | `check_fee()`, `calc_taker_fee()`, `resolve_fee_parameters()` | `fees.py` |
| V1/V2 identity | Reversed `outcomes`, index-0 bugs, duplicate asset IDs, missing V2 `positionIds`, `/markets/keyset` defaults | `resolve_outcome_asset()`, `check_keyset_query()` | `identity.py` |
| Settlement regimes | Chainlink spot, 30s TWAP, and 60s TWAP cutovers, missing anchors, spot-vs-TWAP flips | `check_settlement()` | `settlement.py` |
| Six-clock causality | 1s bucket labels posing as receipt clocks, `available_ts_ns < recv_ts_ns`, epoch unit mismatches, early settlement labels | `check_clock_causality()`, `parse_timestamp_ns()` | `clocks.py` |
| Chronological L2 replay | Native `(epoch, seq)` dependencies separated from `recv_ts_ns` visibility, late snapshots, self-depletion, tick checks, gap recovery | `OrderBookVerifier`, `check_book_scenario()` | `book.py` |

See `examples/check_my_data.py` and `examples/execution_cost_matrix.py` for runnable scripts.

## Agent Skill and Cross-Language Vectors

Copy the concise rule pack (under 500 tokens) and three reference docs into your coding agent:

```bash
# Claude Code
mkdir -p ~/.claude/skills && cp -r skills/polymarket-checks ~/.claude/skills/

# Codex
mkdir -p ~/.codex/skills && cp -r skills/polymarket-checks ~/.codex/skills/

# Cursor
mkdir -p .cursor/skills && cp -r skills/polymarket-checks .cursor/skills/
```

The 50 JSON test vectors in `cases/` serialize 64-bit nanosecond values as decimal strings so TypeScript, JavaScript, Go, Rust, and Python implementations match without precision loss:

```bash
uvx polymarket-checks selftest --json
```

## Research Coverage and Limits

| Metric | Current Public Evidence | Status |
|---|---|---|
| BTC 5m TWAP settlement flips | 69 / 863 closes (8.00%) on HF Dec 21–23 · 23 / 287 (8.01%) on Dec 18 | Verified, 4 days total |
| 1s snapshot clock offset | +998 ms median across 518,400 HF snapshots and 172,800 Dec 18 snapshots | Verified, end-of-bucket is lower bound |
| Millisecond L2 latency sweep | 3 markets, n=21 paired signals (205 ms, 500 USDC walk: -0.86¢/sh +10s markout) | Illustrative small sample |
| Multi-month fee and regime stability | Requires continuous archives spanning multiple market regimes | Unknown on 3-day slice |
| Passive Maker queue fill probability | `is_maker=true` returns `UNKNOWN (MAKER_QUEUE_UNMODELED)` | Out of scope in v0.1 |

Exact reproduction steps are in [docs/evidence.md](https://github.com/millibook/polymarket-checks/blob/main/docs/evidence.md) and explicit boundaries in [docs/limitations.md](https://github.com/millibook/polymarket-checks/blob/main/docs/limitations.md).

## Optional Public Benchmarks and License

`polymarket-checks` works standalone on your own data. If you do not yet have recorded historical L2 order-book streams locally, two free public datasets let you test replay end to end:

- [polymarket-l2-starter](https://github.com/millibook/polymarket-l2-starter): 93 MiB single-day sample from Dec 18, 2026 UTC with Python replay scripts (MIT code).
- [Hugging Face 3-day BTC 5m benchmark](https://huggingface.co/datasets/millibook/polymarket-btc-5m-l2-3d): 864 settled BTC 5m rounds from Dec 21–23, 2026 UTC with 587M `book_deltas` (CC BY 4.0).

Maintained by [Millibook](https://millibook.com). Zero telemetry, zero accounts, zero API keys. Multi-month archives beyond those free slices are listed at [millibook.com/en/pricing](https://millibook.com/en/pricing) with per-table start dates at [millibook.com/en/quality](https://millibook.com/en/quality).

Report bugs or upstream Polymarket rule changes via [GitHub Issues](https://github.com/millibook/polymarket-checks/issues). Code, docs, and test vectors are released under the [MIT License](https://github.com/millibook/polymarket-checks/blob/main/LICENSE).
