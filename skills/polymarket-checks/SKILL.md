---
name: polymarket-checks
description: Audit Polymarket backtests for fee drift, V1/V2 inversions, TWAP flips, 1s bucket leaks, and chronological L2 fills.
---

# Polymarket Backtest Checks

Run offline before trusting Polymarket PnL (replace `trades.csv`; add `--map columns.toml` or `--book-events book_deltas.parquet`):

```bash
uvx polymarket-checks check trades.csv --default-role taker --json
```

Exit codes: `0` pass (`--strict`/`--require` met), `1` fail/miss, `2` zero verified. Always surface `UNKNOWN`/`SKIPPED` columns.

## Five Rules

1. **Fees**: `round(shares * rate * p * (1 - p), 5)` (`ROUND_HALF_UP`); Makers pay 0. Ignore `/fee-rate` (`1000` is a flag). Never apply live Gamma rates to past eras. Post-2026-11-20: BTC 5m/15m `0.05`, others `0.01`. Keep `limit_price`/`fill_price`/`vwap` distinct. See `references/market-rules.md`.
2. **V1/V2**: Zip `outcomes` with `positionIds` (`v2`) or `clobTokenIds` (`v1`). Reject missing V2 `positionIds`, duplicates, or index-0 assumptions. See `references/api-gotchas.md`.
3. **Settlement**: 5m used Chainlink spot through 2026-08-06, 30s TWAP Aug 07–13, 60s TWAP from Aug 14 (`final >= strike` = UP). Check `resolutionSource` for 1h/1d/strike. See `references/market-rules.md`.
4. **Clocks**: Require `max(recv_ts_ns, available_ts_ns) <= decision_ts_ns`. Bar close is only a lower bound. Recycle collateral after `resolved_ts_ms`. See `references/data-quality.md`.
5. **L2**: Advance books to `decision_ts_ns + latency_ms` in micro-units (`1_000_000`) with per-slice fees and self-depletion. Return `UNKNOWN` without L2 or for Maker queues.
