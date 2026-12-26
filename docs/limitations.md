# Scope & Limitations

`polymarket-checks` is a deterministic audit tool, not a full strategy backtester or market simulator. Knowing what it **cannot** prove is as important as knowing what it catches.

1. **Counterfactual Market Impact Is Unobservable**
   - Chronological L2 replay with self-depletion prevents consecutive virtual orders from double-spending the same resting liquidity.
   - It cannot predict how competing makers would reprice or cancel quotes if a live order actually hit the matching engine.

2. **Missing L2 Depth or Ambiguous Roles Return `UNKNOWN`**
   - Without L2 events up to `decision_ts_ns + latency_ms`, execution feasibility is marked `UNKNOWN`. Constant-bps slippage assumptions fail across binary option prices (`$0.50` vs `$0.92`) and time-to-expiry (`T-240s` vs `T-10s`).
   - Rows omitting `trader_side` / `is_maker` (without `--default-role taker` / `maker`) compare Maker `0` vs Taker fees and return `UNKNOWN (AMBIGUOUS_LIQUIDITY_ROLE)` whenever only one side matches.

3. **Aggregate VWAP Fees & Uncertain Prior Depletion**
   - Without per-slice fill details or an L2 book stream, `check_vwap_fee()` can only reject fees above a rigorous unconditional concave bound (`2x` unrounded peak fee for unknown slice count) and otherwise returns `UNKNOWN (AGGREGATE_VWAP_FEE_REQUIRES_SLICES)`.
   - Shared liquidity depletion across `UP`/`DOWN` outcomes activates only for explicitly paired binary markets; unpaired cross-token orders in the same market return `UNKNOWN (UNVERIFIED_CROSS_OUTCOME_LIQUIDITY)`.
   - After an uncertain prior order, subsequent orders whose depth, VWAP, or slice breakdown differs between the optimistic and pessimistic depletion bounds return `UNKNOWN (PRIOR_UNCERTAIN_LIQUIDITY_DEPLETION)` rather than picking one history arbitrarily.

4. **Markout Is Not Realized Round-Trip PnL**
   - The bundled `demo` displays recorded empirical benchmarks (`2026-12-18` and `2026-12-21..23 UTC`) alongside a live self-test of all 50 test vectors; it does not re-scan 2.11M deltas on startup.
   - The 3-market Dec 18 L2 curve (`n = 21` paired signals) reports `+10s` mid-price markout to isolate execution drag, not live exit PnL or long-horizon alpha.

5. **Passive Maker Queue Fill Probability Is Out of Scope**
   - Orders marked `is_maker=true` are audited for `0.00000 USDC` platform fee rules and clock causality. Simulated fillability returns `UNKNOWN (MAKER_QUEUE_UNMODELED)`.

6. **Public `/v2/activity` Cannot Classify All Historical Makers**
   - On fee-free markets, Taker fills also show zero USDC residual. Cross-check `/v2/trades?taker_only=true` against `taker_only=false` first and leave ambiguous multi-leg transactions as `UNKNOWN`.

7. **Post-Nov-20 Non-BTC Live API Cross-Check**
   - Non-BTC short-horizon crypto (`ETH`, `SOL`, `XRP`, `BNB`, `DOGE`, `HYPE` 5m/15m) uses `rate = 0.01` per the official Polymarket fee schedule published for Nov 20, 2026. Run `scripts/probe_upstream.py` in a network-enabled environment to cross-check live per-market `feeSchedule.rate` values.
