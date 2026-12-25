"""Audit an existing list of Polymarket backtest trades without rewriting your strategy."""

from __future__ import annotations

import polymarket_checks as pmc

my_backtest_rows = [
    {
        "order_id": "aug_btc5m_1",
        "category": "crypto_updown_short",
        "asset": "BTC",
        "period": "5m",
        "trade_time": "2026-08-14T00:02:10Z",
        "side": "BUY",
        "shares": "100",
        "price": "0.50",
        # Bug 1: Backtest queried Gamma's current feeSchedule.rate (0.01 -> $0.25)
        # instead of the actual August 2026 BTC 5m rate (0.07 -> $1.75).
        "claimed_fee": "0.25000",
    },
    {
        "order_id": "dec_btc5m_2",
        "category": "crypto_updown_short",
        "asset": "BTC",
        "period": "5m",
        "trade_time": "2026-12-18T12:00:01Z",
        "side": "BUY",
        "shares": "200",
        "price": "0.50",
        "claimed_fee": "2.50000",
        # Bug 2: Signal at 12:00:01.004 matched 1s snapshot bucket 12:00:01
        # whose exchange_ts_ms closed at 12:00:01.998 (+994ms look-ahead).
        "decision_ts_ns": 1_797_595_201_004_000_000,
        "recv_ts_ns": 1_797_595_201_000_000_000,
        "exchange_ts_ms": 1_797_595_201_998,
        # Bug 3: Settled on 1s spot close (> strike) instead of Chainlink 60s TWAP (< strike).
        "price_to_beat": "104500.00",
        "close_spot": "104501.80",
        "official_settlement_price": "104496.20",
        "claimed_winner": "UP",
    },
]

report = pmc.check_trades(my_backtest_rows)
print(f"{report.title} · counts={report.counts}")
for item in report.results:
    print(f"  [{item.status:<7}] {item.code}: {item.summary}")
