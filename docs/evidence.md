# Empirical Evidence & Reproduction

Every rule and default diagnostic in `polymarket-checks` traces back to official changelog timestamps, deterministic JSON test vectors in `cases/`, or reproducible public Parquet partitions.

## 1. Spot Close vs Chainlink 60s TWAP (3-Day HF Benchmark & Dec 18 Sample)

Two independent public UTC windows were verified without modifying labels:

| Public Window | Comparable Closes | Spot vs Official TWAP Disagreements | Overall Rate | Post-hoc `<= 5 bps` Close Calls |
|---|---:|---:|---:|---:|
| HF 3-day (`2026-12-21..23 UTC`) | 863 / 864 | 69 | 8.00% (95% block bootstrap CI: 6.26%–9.85%) | 64 / 248 (25.81%, CI: 20.09%–32.03%) |
| Starter 1-day (`2026-12-18 UTC`) | 287 / 288 | 23 | 8.01% | 20 / 63 (31.75%) |

- Across all 863 aligned closes in the 3-day Hugging Face dataset (`millibook/polymarket-btc-5m-l2-3d`), native `twap_60s >= price_to_beat` matched official `settlement_outcome` in 863 / 863 rounds.
- The `<= 5 bps` bucket is grouped post-hoc by final distance from `price_to_beat`; it does not imply an ex-ante `T-15s` tradable probability. On Dec 18 at `T-15s`, the prior completed 1s bucket (`ts_s - 1`) mid-price direction already matched final outcome in 99.30% of rounds (vs 98.95% for the 44–45s truncated TWAP estimate); that check uses the 1s exchange timestamp bucket and is not a physical `recv_ts_ns` proof.

## 2. The +998ms 1-Second Snapshot Bucket Clock Trap

- Checked on both the Dec 18 Starter sample (172,800 rows) and the 3-day HF benchmark (518,400 rows): `recv_ts_ns == ts_s * 1_000_000_000` labels the `[ts_s, ts_s + 1s)` bucket start while storing end-of-second state (`exchange_ts_ms` median offset **+998ms** on every day).
- Cross-matching 1,800 Dec 18 1-second snapshots across three markets against raw millisecond `book_deltas` (picking the earliest matching physical delta when multiple candidates share `(token_id, exchange_ts_ms, best_bid, best_ask)`, which occurred in 560 of 1,800 groups) showed median physical delta receipt at **+1,001.96ms** past `ts_s`:
  - 1,256 / 1,800 matched events had **not** arrived yet at `ts_s + 1.000s`.
  - 320 / 1,800 had still not arrived at `ts_s + 1.004s`.
- Practical rule: `(ts_s + 1) * 1e9` is only a **lower bound** on bar completion. Live visibility also requires wire and aggregation transit lag, so sub-second execution cannot be verified from 1-second snapshots.

## 3. Retroactive Gamma `feeSchedule` Drift (Aug 14, 2026 Case Study)

- **Target market**: `btc-updown-5m-1786665600` (`2026-08-14 00:00–00:05 UTC`, `condition_id = 0x184a2caec5c86b813a4eaa0f58546630673da8ca0baebefc8908f5b448351e6c`).
- **Observed Gamma metadata**: querying `GET /markets/slug/btc-updown-5m-1786665600` returns `feeSchedule: {"rate": 0.01, "exponent": 1, "takerOnly": true}` ($0.25000 on 100 sh at $0.50).
- **Sampled August fills**: checking `usdc_size - shares * price` across 122 sampled mid-book taker fills from Data API v2 `/v2/activity` across two August BTC 5m rounds (for example, 20 shares at $0.25 settled at $5.26250 USDC, fee $0.26250) yields **`rate = 0.07000`** ($1.75000 on 100 sh at $0.50).
- **Scope note**: 0.01 vs 0.07 is an 85.7% understatement on that archived slug (0.05 vs 0.07 would be 28.6%). Do not generalize one archived slug without auditing per-fill `/v2/activity` residuals for the specific markets in your backtest.
- **Deprecated CLOB flag**: `GET /fee-rate` returning `base_fee = 1000` is a boolean fee-enabled flag (officially deprecated Dec 9, 2026), never a basis-point multiplier.

## 4. L2 Depth & Latency Drag (3-Market Dec 18 Illustration, n = 21 Paired)

- **Dataset**: 3 contiguous BTC 5m markets on `2026-12-18 UTC` (2,110,904 `book_deltas` events) from `millibook/polymarket-l2-starter` (`examples/06_latency_and_fee_reality_check.py`).
- **Exact signal & execution parameters in `06`**:
  - Trigger: bidirectional `abs(binance_1s_return) >= 1.5 bps` with a 3-second cooldown.
  - Denominator: 37 triggered signals; all 37 had a preceding last-trade benchmark; **21 paired signals** had valid causal entry and +10s markout books across every latency tier (15 lacked complete entry depth, 1 lacked the +10s markout book).
  - Order sizing & fees: $500 notional buy walked across integer-scaled asks (`PRICE_SCALE = 1_000_000`), `rate = 0.05`, `exponent = 1`, per-level fees.
  - Script limitation disclosed: `06` replays each latency slice independently from `recv_ts_ns`-ordered state and does **not** run `epoch/seq`/`prev_size` checks or cross-order self-depletion (`01_reconstruct_l2_book.py` demonstrates strict sequence replay, and `polymarket-checks` enforces both invariants in `OrderBookVerifier`).
- **Paired +10s mid-price markout (cents/share, identical n = 21)**:

| Scenario | +10s Mean Markout | Per-Market Breakdown at 205ms ($500) |
|---|---:|---|
| Last trade price, zero fees | +2.24¢ | — |
| L1 ask + fee, 0ms | +1.15¢ | — |
| L1 ask + fee, 100ms | +0.71¢ | — |
| L1 ask + fee, 205ms | +0.45¢ | — |
| L1 ask + fee, 1000ms | -1.19¢ | — |
| $500 L2 walk + fee, 0ms | -0.12¢ | — |
| $500 L2 walk + fee, 100ms | -0.64¢ | — |
| $500 L2 walk + fee, 205ms | -0.86¢ | Mkt 1 (n=8): -1.874¢ · Mkt 2 (n=6): +0.293¢ · Mkt 3 (n=7): -0.685¢ |
| $500 L2 walk + fee, 500ms | -1.36¢ | — |
| $500 L2 walk + fee, 1000ms | -1.65¢ | — |

Three markets (n = 21) illustrate execution mechanics only: moving from last trade (+2.24¢) to 0ms $500 L2 net (-0.12¢) removes spread, depth impact, and fees; adding 205ms latency adds -0.74¢ further drag. One of the three markets remained positive at 205ms, so a full 864-market sweep is needed before claiming general strategy alpha.
