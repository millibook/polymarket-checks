# polymarket-checks

**English** | [简体中文](https://github.com/millibook/polymarket-checks/blob/main/README.zh-CN.md)

`polymarket-checks` is a lightweight diagnostic tool (CLI and Python library) that checks **Polymarket backtest outputs for calculation bugs and hidden data leaks**.

[![CI](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml/badge.svg)](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/polymarket-checks.svg)](https://pypi.org/project/polymarket-checks/)
[![License: MIT](https://img.shields.io/badge/license-MIT-475569.svg)](https://github.com/millibook/polymarket-checks/blob/main/LICENSE)

## What Backtest Bugs It Catches

Pass exported backtest trades into the tool to check offline for the five most common sources of inflated Polymarket backtest PnL:

1. **Historical fee errors**: Polymarket has changed fee schedules multiple times. In August 2026 BTC 5-minute taker fills paid `0.07`, whereas querying Gamma today returns `0.01`, understating fees by 85.7%. Other bots misread `/fee-rate`'s `1000` boolean flag as a fee multiplier.
2. **1-second snapshot look-ahead**: Many 1-second snapshot feeds timestamp rows with the start of the second while storing the end-of-second order book (+998 ms median lag), letting signals at the start of a second peek at end-of-second quotes.
3. **Settlement regime flips**: BTC 5-minute markets switched to Chainlink 60-second TWAP on Aug 14, 2026. On narrow closes, instantaneous spot prices frequently disagree with official TWAP settlement (8.00% across 863 public rounds).
4. **Reversed outcome or V2 token IDs**: Some markets reverse `outcomes` ordering, and Protocol V2 markets move IDs to `positionIds`. Hardcoding index `0` silently buys the wrong side.
5. **Latency-blind fills and reused liquidity**: Evaluating fills at last trade prints or 0 ms resting quotes misses liquidity swept within 200 ms and double-spends resting size across sequential orders.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg">
  <img alt="Polymarket backtest diagnostics: 1s bucket clock leak, millisecond latency decay, and 60s TWAP settlement flips" src="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg" width="100%">
</picture>

## Lightweight and Easy to Drop In

- **Standalone, no strategy changes**: Built on the Python 3.11+ standard library and runs offline. Existing backtest or bot code stays untouched; only the exported trade records are checked.
- **Works with partial data**: Checks run strictly on whichever columns are present. A plain trade table (with no order-book file) covers fees, clocks, asset mapping, and settlement labels. Adding millisecond L2 books (self-recorded WebSocket logs or Parquet files) unlocks arrival-depth and self-depletion replay. Missing fields are skipped with clear reasons instead of crashing.
- **Compatible with existing exports**: Reads CSV, JSONL, Parquet, Pandas, Polars, PyArrow, and DuckDB directly. Automatically maps common column aliases across 45 canonical fields (such as `size`, `fee`, and `timestamp`), ordinary floats, UTF-8 BOM files, and `s`/`ms`/`us`/`ns` epoch timestamps, with an optional 4-line TOML `--map` file for custom headers. Independent of any specific data vendor.

## Quickstart

### 10-Second Input-to-Output Example

Two real BTC 5-minute market records checked with zero order-book files, using everyday column names (`fee`, `settlement_price`) and plain Python floats:

```python
import polymarket_checks as pmc

trades = [
    # Real market btc-updown-5m-1786665600 (Aug 14, 2026): backtest used live Gamma 0.01 -> 0.0375 USDC
    {
        "order_id": "aug14_1",
        "category": "crypto_updown_short",
        "asset": "BTC",
        "period": "5m",
        "trade_time": "2026-08-14T00:03:00Z",
        "side": "BUY",
        "trader_side": "TAKER",
        "shares": 20,
        "price": 0.25,
        "fee": 0.0375,
    },
    # Real market btc-updown-5m-1797591600 (Dec 18, 2026): close spot 44609.36 > strike, backtest claimed UP
    {
        "order_id": "dec18_2",
        "category": "crypto_updown_short",
        "asset": "BTC",
        "period": "5m",
        "trade_time": "2026-12-18T11:03:44.525Z",
        "side": "BUY",
        "trader_side": "TAKER",
        "shares": 200,
        "price": 0.53,
        "fee": 2.491,
        "price_to_beat": 44581.97787573429,
        "close_spot": 44609.3571891702,
        "settlement_price": 44577.06682363082,
        "claimed_winner": "UP",
    },
]

report = pmc.check_trades(trades, requested_latency_ms=None)
for r in report.results:
    print(f"[{r.status:<4}] {r.code}: {r.summary}")
```

Output flags the exact rows and discrepancies:

```text
[FAIL] HISTORICAL_FEE_MISMATCH: [aug14_1] Claimed fee $0.03750 disagrees with historical rule crypto-updown-short-pre-20261120 (rate=0.07 -> expected $0.26250, delta -0.22500 USDC / -85.7%).
[PASS] FEE_OK: [dec18_2] Fee $2.49100 matches rule btc-updown-short-20261120 (rate=0.05).
[FAIL] SPOT_VS_TWAP_SETTLEMENT_FLIP: [dec18_2] Claimed winner UP contradicts official 60s TWAP outcome DOWN (price_to_beat=44581.97787573429, settlement_price=44577.06682363082).
```

DataFrames can be passed straight in without writing intermediate CSVs:

```python
import polars as pl
import polymarket_checks as pmc

# Keep 77-digit Polymarket asset IDs as strings (exceeds Polars i128)
df = pl.read_csv("examples/sample_trades.csv", infer_schema=False)
report = pmc.check_trades(df, requested_latency_ms=None)
print(report.counts)
# {'PASS': 14, 'FAIL': 4, 'WARN': 0, 'UNKNOWN': 0, 'SKIPPED': 0}
```

### Install and Run via CLI

```bash
# Run directly with uvx
uvx polymarket-checks check my_trades.csv
uvx polymarket-checks demo                 # Recorded empirical benchmarks + 50 regression vectors

# Or install via pip (add [parquet] to read Parquet L2 books)
pip install polymarket-checks
pip install 'polymarket-checks[parquet]'
```

## Full CLI Walkthrough

`examples/sample_trades.csv` holds six real Polymarket BTC 5-minute market records from public Gamma markets and the 2026-12-18 UTC Parquet archive:

| Record ID | Market slug | Date | Scenario |
|---|---|---|---|
| `mkt3555764_aug14_fee` | `btc-updown-5m-1786665600` | Aug 14, 2026 | Gamma returns `rate = 0.01`, actual fills paid `0.07` |
| `mkt7890247_1s_bucket` | `btc-updown-5m-1797629400` | Dec 18, 2026 | 1s bucket `ts_s = 1797629400` stores end-of-second `1797629400999` quote |
| `mkt7878648_twap_flip` | `btc-updown-5m-1797591600` | Dec 18, 2026 | Close spot 44,609.36 exceeded strike; 60s TWAP 44,577.07 settled `DOWN` |
| `mkt7890314_index0_bug` | `btc-updown-5m-1797629700` | Dec 18, 2026 | V2 market targeted `Down`, code wrongly picked `positionIds[0]` |
| `mkt7890344_l2_swept` | `btc-updown-5m-1797630000` | Dec 18, 2026 | 104 shares rested at 0.46, swept to 0.52 within 180 ms |
| `mkt7890247_clean_pass` | `btc-updown-5m-1797629400` | Dec 18, 2026 | Limit 0.57 buy for 100 shares, depth available past +205 ms |

Running against the trade CSV alone exits `1`:

```bash
polymarket-checks check examples/sample_trades.csv
```

Summary output:

```text
Polymarket Backtest Verification Report · rows=6 · PASS=14 FAIL=4 WARN=0 UNKNOWN=1 SKIPPED=0
Check coverage:
  input_validity  6/6  PASS   
  fees            6/6  FAIL   
  identity        4/6  FAIL   
  clocks          4/6  FAIL   
  settlement      4/6  FAIL   
  l2_execution    0/6  UNKNOWN  (Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet))
```

<details>
<summary>Expand full verbatim 25-line CLI output</summary>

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

</details>

Passing a millisecond L2 book stream (self-recorded JSON/JSONL or Parquet) checks arrival depth at `decision_ts_ns + 205ms`:

```bash
uvx --from 'polymarket-checks[parquet]' polymarket-checks check examples/sample_trades.csv \
  --book-events book_deltas/2026-12-18.parquet \
  --latency-ms 205 \
  --order-type FOK
```

The four rows missing `token_id` or sub-second clock precision stay `UNKNOWN`, while the two fully timed orders produce:

```text
[PASS   ] BOOK_EXECUTION_OK: [mkt7890247_clean_pass] Order mkt7890247_clean_pass FILLED: filled 100/100 shares (fee=$1.23200).
[FAIL   ] UNFILLABLE_AT_ARRIVAL_DEPTH: [mkt7890344_l2_swept] Claimed 100 sh at limit 0.46, but only 0 sh available at +205ms (UNFILLED_FOK).
```

## Progressive Checks and Exit Codes

Tables do not need every column upfront. Each check group turns on automatically based on available fields:

| Columns or Flags Present | Checks Enabled | Remaining Groups |
|---|---|---|
| Minimal trade log: `trade_time`, `side`, `shares`, `price` | Input validity (negative shares, price outside (0, 1), bad side, duplicate `trade_id`, bad timestamps) | `SKIPPED` |
| Add `claimed_fee` (or `fee`), `asset`, `period` | Historical fee schedule, `/fee-rate` `1000` flag check, Maker fee rule | Remaining `SKIPPED` |
| Add `outcomes`, `target_outcome`, `clobTokenIds` or `positionIds` | V1/V2 outcome-to-asset alignment | Remaining `SKIPPED` |
| Add `decision_ts_ns`, `recv_ts_ns`, `exchange_ts_ms` | Six-clock causality and 1s bucket-label look-ahead | Remaining `SKIPPED` |
| Add `price_to_beat`, `official_settlement_price`, `claimed_winner` | Chainlink spot, 30s/60s TWAP cutovers, outcome flip check | Missing anchors return `UNKNOWN` |
| Pass `--book-events` | Arrival depth, self-depletion, tick checks, gap recovery | Streams without `epoch`/`seq` work if `recv_ts_ns` or `timestamp_ns` is present |

On a two-row minimal CSV lacking fee, identity, clock, and settlement columns, the CLI reports what was skipped, suggests the missing column names, and exits `2` so CI never mistakes an empty run for a pass:

```text
Polymarket Backtest Verification Report · rows=2 · PASS=0 FAIL=0 WARN=0 UNKNOWN=1 SKIPPED=0
Check coverage:
  input_validity  2/2  PASS   
  fees            0/2  SKIPPED  (Add claimed_fee, shares, price, trade_time, asset, period, trader_side (or --default-role taker))
  identity        0/2  SKIPPED  (Add outcomes, target_outcome, token_id, clobTokenIds/positionIds)
  clocks          0/2  SKIPPED  (Add decision_ts_ns and recv_ts_ns/available_ts_ns)
  settlement      0/2  SKIPPED  (Add claimed_winner, domain/category, period, price_to_beat, official_settlement_price)
  l2_execution    0/2  UNKNOWN  (Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet))
------------------------------------------------------------------------------
[UNKNOWN] MISSING_MILLISECOND_L2_BOOK: Execution feasibility at +205ms cannot be verified from trade rows or 1s snapshots alone; supply millisecond L2 events (--book-events).

No trading assumptions were verified. Add claimed_fee/asset/period, trader_side (or --default-role taker), or pass --map columns.toml (exit 2 prevents silent CI green).
```

- Exit `0`: zero failures and at least one verified trading check.
- Exit `1`: failure detected, or `--strict` / `--require fees,clocks` not met.
- Exit `2`: zero failures, but zero trading checks verified.
- Flags: `--default-role taker` (when rows omit `trader_side`/`is_maker`), `--map columns.toml` for custom column headers, `--json` for structured output, `--latency-ms -1` to skip L2 execution checks. Full alias list in [docs/inputs.md](https://github.com/millibook/polymarket-checks/blob/main/docs/inputs.md).

## Modules, Agent Skill, and Test Vectors

Every CLI check invokes the same Python functions. Full signatures live in [docs/api.md](https://github.com/millibook/polymarket-checks/blob/main/docs/api.md):

| Module | Scope | Entry Points | File |
|---|---|---|---|
| Batch audit | Input validity plus all rules below | `check_trades()` | `checks.py` |
| Historical fees | Gamma drift, `/fee-rate` `1000` flag misuse, Maker fee rule, post-Nov-20 BTC vs non-BTC tiers | `check_fee()`, `calc_taker_fee()`, `resolve_fee_parameters()` | `fees.py` |
| V1/V2 identity | Reversed `outcomes`, index-0 bugs, duplicate IDs, missing V2 `positionIds`, keyset defaults | `resolve_outcome_asset()`, `check_keyset_query()` | `identity.py` |
| Settlement regimes | Chainlink spot, 30s and 60s TWAP cutovers, missing anchors, outcome flips | `check_settlement()` | `settlement.py` |
| Six-clock causality | 1s bucket start labels, `available_ts_ns < recv_ts_ns`, epoch unit mismatches, early settlement labels | `check_clock_causality()`, `parse_timestamp_ns()` | `clocks.py` |
| L2 order-book replay | Native `(epoch, seq)` dependencies separated from `recv_ts_ns` visibility, late snapshots, self-depletion, gap recovery | `OrderBookVerifier`, `check_book_scenario()` | `book.py` |

More runnable examples live in `examples/check_my_data.py` and `examples/execution_cost_matrix.py`.

`cases/` contains 50 language-agnostic JSON test vectors with 64-bit nanosecond values serialized as decimal strings so JS/TS `JSON.parse` stays lossless. Run `uvx polymarket-checks selftest --json` to execute them.

`skills/polymarket-checks` packages a concise coding-agent skill (under 500 tokens) plus three reference docs:

```bash
# Claude Code
mkdir -p ~/.claude/skills && cp -r skills/polymarket-checks ~/.claude/skills/

# Codex
mkdir -p ~/.codex/skills && cp -r skills/polymarket-checks ~/.codex/skills/

# Cursor
mkdir -p .cursor/skills && cp -r skills/polymarket-checks .cursor/skills/
```

## Optional Public Test Datasets, Limits, and License

Auditing local backtests requires no external dataset. If no recorded millisecond L2 stream is on hand, two free public datasets let users test L2 replay end to end:

- [polymarket-l2-starter](https://github.com/millibook/polymarket-l2-starter): 93 MiB single-day Parquet sample from Dec 18, 2026 UTC with replay scripts (MIT code).
- [Hugging Face 3-day BTC 5m benchmark](https://huggingface.co/datasets/millibook/polymarket-btc-5m-l2-3d): 864 settled BTC 5m rounds from Dec 21–23, 2026 UTC with 587M `book_deltas` (CC BY 4.0).

Current empirical coverage and v0.1 boundaries (reproduction details in [docs/evidence.md](https://github.com/millibook/polymarket-checks/blob/main/docs/evidence.md), full limits in [docs/limitations.md](https://github.com/millibook/polymarket-checks/blob/main/docs/limitations.md)):

| Metric | Public Evidence | Status |
|---|---|---|
| BTC 5m TWAP settlement flips | 69 / 863 closes (8.00%) on HF Dec 21–23 · 23 / 287 (8.01%) on Dec 18 | Verified, 4 days total |
| 1s snapshot clock offset | +998 ms median across 518,400 HF snapshots and 172,800 Dec 18 snapshots | Verified, end-of-bucket is lower bound |
| Millisecond L2 latency sweep | 3 markets, n=21 paired signals (205 ms, 500 USDC walk: -0.86 cents/sh +10s markout) | Illustrative small sample |
| Multi-month fee and regime stability | Requires continuous multi-month archives across regimes | Outside 3-day slice |
| Passive Maker queue fill probability | `is_maker=true` returns `UNKNOWN` | Out of scope in v0.1 |

Maintained by [Millibook](https://millibook.com). Specifications and table start dates for extended multi-month archives are listed at [millibook.com/en/pricing](https://millibook.com/en/pricing) and [millibook.com/en/quality](https://millibook.com/en/quality).

Report bugs or upstream Polymarket rule changes via [GitHub Issues](https://github.com/millibook/polymarket-checks/issues). Code, docs, and test vectors are released under the [MIT License](https://github.com/millibook/polymarket-checks/blob/main/LICENSE).
