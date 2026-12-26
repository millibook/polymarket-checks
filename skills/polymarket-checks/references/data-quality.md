# Polymarket Historical Data & Clock Causality Checklist

## 1. The Six Timestamps Every Backtest Must Separate

| Clock Field | Typical Unit | Meaning | Allowed Use |
|---|---|---|---|
| `bucket_start_ns` (`ts_s * 1e9`) | `ns` / `s` | Bar or 1-second grid label | Grouping only — **never** treat as arrival time if bar aggregates events through `ts_s + 999ms` |
| `exchange_ts_ms` | `ms` | Matching-engine event clock | Event ordering within venue; cannot arrive at trader before `recv_ts_ns` |
| `recv_ts_ns` | `ns` | Recorder physical wire receipt | Earliest physical visibility at recorder |
| `available_ts_ns` | `ns` | `max(recv_ts_ns, bucket_close_ns)` | **Causal gate**: feature/book row is valid iff `available_ts_ns <= decision_ts_ns` |
| `decision_ts_ns` | `ns` | Strategy signal emission clock | Order leaves strategy; reaches book at `decision_ts_ns + latency_ns` |
| `resolved_ts_ms` | `ms` | On-chain payout resolution | Earliest safe timestamp to recycle settled collateral (`>= close_ts_ms`) |

### The `+998ms` 1-Second Snapshot Trap

Many 1-second snapshot tables store `ts_s = floor(exchange_ts_ms / 1000)` and set `recv_ts_ns = ts_s * 1_000_000_000`, while storing the **end-of-second** book state (`median(exchange_ts_ms - ts_s * 1000) == +998ms`).
- If a signal fires at `12:00:01.004` and looks up `snapshot[ts_s == 12:00:01]`, it trades against the book from `12:00:01.998` (`+994ms` in the future).
- Fix: Treat `(ts_s + 1) * 1e9` only as a **lower bound** on bar availability (wire/aggregation transit adds delay), or replay event-level L2 `book_deltas` filtered strictly by `recv_ts_ns <= decision_ts_ns + latency_ns`.

## 2. Order-Book Replay Integrity Rules

1. **Per-Token Sequence Tracking**: Track `(epoch, seq)` per `asset_id` (`token_id`). In binary markets, mirrored updates across `Up` and `Down` tokens can share sequence numbers, and publisher restarts rotate `epoch` UUIDs (never lexicographically sort UUID epochs).
2. **Fail-Closed on Sequence Gaps & Missing Sides**: If `next_seq != prev_seq + 1` or `gap_reset=true`, invalidate/hold the book and return `UNKNOWN` until a valid `SNAPSHOT` re-anchors continuity (drain buffered deltas `> snapshot.seq`; omit `is_checkpoint` reliance since recovery snapshots do not always set it). Distinguish omitted snapshot sides (`None` -> `UNKNOWN / INCOMPLETE_SNAPSHOT_SIDES`) from explicit empty arrays (`[]` -> zero resting depth). Never match simulated orders against a gapped book.
3. **Counterfactual Self-Depletion**: If a strategy fires multiple orders against the same price level before fresh resting liquidity arrives, subtract prior simulated fills from available depth so the same resting shares are never filled twice.
4. **Denominator Discipline**: When comparing latency scenarios (`0ms`, `100ms`, `250ms`, `1000ms`), report:
   - `raw_signals` (all triggered intents),
   - `comparable_paired` (signals with valid book state across every compared scenario),
   - `filled` / `partial` / `unfilled` / `unknown` counts separately.
   Never compare average PnL per *filled* order across latencies when higher latency drops losing fills.
