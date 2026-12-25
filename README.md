# polymarket-checks

**English** | [简体中文](https://github.com/millibook/polymarket-checks/blob/main/README.zh-CN.md)

**Offline correctness checks for existing Polymarket backtests and trade logs. Audit historical fees, timestamps, V1/V2 asset pairing, TWAP settlement labels, and chronological L2 fills without rewriting your strategy.**

[![CI](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml/badge.svg)](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/polymarket-checks.svg)](https://pypi.org/project/polymarket-checks/)
[![License: MIT](https://img.shields.io/badge/license-MIT-475569.svg)](https://github.com/millibook/polymarket-checks/blob/main/LICENSE)

## Quickstart

Requires Python 3.11+ with zero runtime dependencies. Run the recorded empirical benchmarks plus a live self-test of all 50 regression vectors:

```bash
uvx polymarket-checks demo
```

Audit your own CSV, JSONL, JSON, stdin pipe, or Parquet trade export (add `--book-events` with `polymarket-checks[parquet]` to replay directly against canonical `book_deltas.parquet`):

```bash
uvx polymarket-checks check my_trades.csv
uvx --from 'polymarket-checks[parquet]' polymarket-checks check my_trades.csv --book-events book_deltas.parquet --latency-ms 205
```

- [Check my own trades](https://github.com/millibook/polymarket-checks/blob/main/docs/inputs.md) · [Python API & DataFrames](https://github.com/millibook/polymarket-checks/blob/main/docs/api.md)
- [Reproduce on 93 MiB Starter](https://github.com/millibook/polymarket-l2-starter) (Dec 18, 2026 UTC, MIT code)
- [Explore 864 BTC 5m Markets on Hugging Face](https://huggingface.co/datasets/millibook/polymarket-btc-5m-l2-3d) (Dec 21–23, 2026 UTC, 587M deltas, CC BY 4.0)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg">
  <img alt="Polymarket backtest checks: 1s bucket clock leak, linear L2 latency decay, and 60s TWAP settlement flips" src="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg" width="100%">
</picture>

## Sample Coverage Output

When a slim CSV omits fee, clock, or settlement columns, `polymarket-checks` reports exactly what ran and exits `2` if zero trading assumptions were verified (never a silent green run):

```text
Polymarket Backtest Verification Report · rows=2 · PASS=0 FAIL=0 WARN=0 UNKNOWN=1 SKIPPED=0
Check coverage:
  input_validity  2/2  PASS
  fees            0/2  SKIPPED  (Add claimed_fee, shares, price, trade_time, asset, period)
  identity        0/2  SKIPPED  (Add outcomes, target_outcome, clobTokenIds/positionIds)
  clocks          0/2  SKIPPED  (Add decision_ts_ns and recv_ts_ns/available_ts_ns)
  settlement      0/2  SKIPPED  (Add claimed_winner, price_to_beat, official_settlement_price)
  l2_execution    0/2  UNKNOWN  (Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet))
```

Exit codes: `0` clean (at least one verified trading check), `1` failure or `--strict`/`--require` miss, `2` zero trading checks verified.

## What Gets Checked

| Check | What It Catches | Module |
|---|---|---|
| Input validity | Negative shares, price outside (0, 1), invalid side, duplicate `trade_id`, bad timestamps | `checks.py` |
| Historical fees | Gamma retroactive `feeSchedule` drift, `/fee-rate` `1000` flag misuse, Maker charged Taker fee, post-Nov-20 BTC (0.05) vs non-BTC (0.01) | `fees.py` |
| Protocol V1/V2 identity | Blind index-0 lookup on reversed `outcomes`, duplicate asset IDs, missing V2 `positionIds`, `/markets/keyset` implicit V1 filtering | `identity.py` |
| Settlement regimes | Chainlink spot vs 30s TWAP vs 60s TWAP cutovers, missing strike/TWAP anchors returning `UNKNOWN`, spot-vs-TWAP flips | `settlement.py` |
| Six-clock causality | 1s bucket labels disguised as receipt clocks (+998ms), `available_ts_ns < recv_ts_ns`, wrong epoch units, premature resolution labels | `clocks.py` |
| Chronological L2 replay | Future-quote leakage, stale/duplicate snapshots resetting self-depletion, off-tick limits, sequence gaps, invalid delta sides | `book.py` |

## Agent Skill & Cross-Language Vectors

Install the concise skill (`<= 500` tokens) plus three reference docs into your coding agent:

```bash
# Claude Code
mkdir -p ~/.claude/skills && cp -r skills/polymarket-checks ~/.claude/skills/

# Codex
mkdir -p ~/.codex/skills && cp -r skills/polymarket-checks ~/.codex/skills/

# Cursor (project-local rule/skill copy)
mkdir -p .cursor/skills && cp -r skills/polymarket-checks .cursor/skills/
```

All 50 language-agnostic JSON vectors under `cases/` serialize 64-bit nanosecond values as decimal strings so TypeScript/JavaScript `JSON.parse`, Go, Rust, and Python match identically:

```bash
uvx polymarket-checks selftest --json
```

## Research Coverage & Limits

| Metric | Current Public Evidence | Status |
|---|---|---|
| BTC 5m TWAP settlement flips | 69 / 863 closes (8.00%) on HF Dec 21–23 · 23 / 287 (8.01%) on Dec 18 | Verified, 4 days total |
| 1s snapshot clock offset | +998ms median across 518,400 HF snapshots & 172,800 Dec 18 snapshots | Verified, end-of-bucket is lower bound |
| Millisecond L2 latency sweep | 3 markets, n=21 paired signals (205ms $500 walk: -0.86¢/sh +10s markout) | Illustrative small sample |
| Multi-month fee/regime stability | Requires multi-month continuous archives across market regimes | Unknown on 3-day slice |
| Passive Maker queue fill probability | Returns `UNKNOWN (MAKER_QUEUE_UNMODELED)` | Out of scope in v0.1 |

Read [evidence.md](https://github.com/millibook/polymarket-checks/blob/main/docs/evidence.md) for exact reproduction parameters and [limitations.md](https://github.com/millibook/polymarket-checks/blob/main/docs/limitations.md) for scope boundaries.

## Maintenance & License

Maintained by [Millibook](https://millibook.com). Works completely offline on your own data with zero telemetry, zero API keys, and zero account requirements.

- For multi-month historical archives beyond the free 3-day Hugging Face benchmark and 93 MiB Starter sample, see [millibook.com/en/pricing](https://millibook.com/en/pricing) and table start dates at [millibook.com/en/quality](https://millibook.com/en/quality).
- Bug reports or upstream Polymarket rule changes: [open an issue](https://github.com/millibook/polymarket-checks/issues).
- Code, docs, and test vectors are released under the [MIT License](https://github.com/millibook/polymarket-checks/blob/main/LICENSE).
