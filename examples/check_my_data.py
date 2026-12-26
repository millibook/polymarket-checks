"""Audit real Polymarket market records without rewriting your strategy."""

from __future__ import annotations

import polymarket_checks as pmc

my_backtest_rows = [
    {
        # Real market 3555764 (btc-updown-5m-1786665600, 2026-08-14 UTC):
        # Gamma currently returns feeSchedule.rate=0.01 ($0.03750 on 20 sh @ $0.25),
        # while verified /v2/activity taker fills paid rate=0.07 ($0.26250).
        "order_id": "mkt3555764_aug14_fee",
        "market_id": "3555764",
        "category": "crypto_updown_short",
        "asset": "BTC",
        "period": "5m",
        "trade_time": "2026-08-14T00:03:00Z",
        "side": "BUY",
        "trader_side": "TAKER",
        "shares": "20",
        "price": "0.25",
        "claimed_fee": "0.03750",
        "version": "v1",
        "outcomes": '["Up","Down"]',
        "clob_token_ids": (
            '["20356824558111971780809458318199542639522366615809700941384893309703068841941",'
            '"25259211973073364610497502199098799929643102210704553395959655914409929431995"]'
        ),
        "target_outcome": "Up",
        "token_id": "20356824558111971780809458318199542639522366615809700941384893309703068841941",
    },
    {
        # Real market 7890247 (btc-updown-5m-1797629400, 2026-12-18 UTC):
        # 1s snapshot row ts_s=1797629400 stores end-of-second book (exchange_ts_ms=1797629400999);
        # matching it at 21:30:00.050Z peeks +949.0ms ahead.
        "order_id": "mkt7890247_1s_bucket",
        "market_id": "7890247",
        "category": "crypto_updown_short",
        "asset": "BTC",
        "period": "5m",
        "trade_time": "2026-12-18T21:30:00.050Z",
        "side": "BUY",
        "trader_side": "TAKER",
        "shares": "100",
        "price": "0.55",
        "claimed_fee": "1.23750",
        "decision_ts_ns": "1797629400050000000",
        "recv_ts_ns": "1797629400000000000",
        "exchange_ts_ms": "1797629400999",
    },
    {
        # Real market 7878648 (btc-updown-5m-1797591600, 2026-12-18 UTC):
        # close_spot (44609.36) finished above price_to_beat (44581.98),
        # but official Chainlink 60s TWAP settled at 44577.07 (DOWN).
        "order_id": "mkt7878648_twap_flip",
        "market_id": "7878648",
        "category": "crypto_updown_short",
        "asset": "BTC",
        "period": "5m",
        "trade_time": "2026-12-18T11:03:44.525Z",
        "side": "BUY",
        "trader_side": "TAKER",
        "shares": "200",
        "price": "0.53",
        "claimed_fee": "2.49100",
        "decision_ts_ns": "1797591824530000000",
        "recv_ts_ns": "1797591824529138955",
        "exchange_ts_ms": "1797591824525",
        "price_to_beat": "44581.97787573429",
        "close_spot": "44609.3571891702",
        "official_settlement_price": "44577.06682363082",
        "claimed_winner": "UP",
    },
]

report = pmc.check_trades(my_backtest_rows)
print(f"{report.title} · counts={report.counts}")
for item in report.results:
    print(f"  [{item.status:<7}] {item.code}: {item.summary}")
