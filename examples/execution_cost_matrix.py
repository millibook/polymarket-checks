"""Simulate integer-tick L2 depth walk, per-level taker fees, and counterfactual self-depletion."""

from __future__ import annotations

import polymarket_checks as pmc


def main() -> None:
    verifier = pmc.OrderBookVerifier(default_tick_size="0.01")
    verifier.apply_event(
        {
            "type": "SNAPSHOT",
            "token_id": "token_btc5m_up",
            "epoch": "ep-1",
            "seq": 100,
            "bids": [("0.49", "400"), ("0.48", "900")],
            "asks": [("0.50", "180"), ("0.51", "320"), ("0.52", "600"), ("0.54", "1000")],
        }
    )

    print("Sequential FAK BUY orders against the same L2 ladder (fee_rate=0.05, self-depletion active)")
    print("-" * 90)
    for idx, req_shares in enumerate(["100", "300", "800"], start=1):
        res, fill = verifier.execute_order(
            order_id=f"ord_{idx}",
            token_id="token_btc5m_up",
            side="BUY",
            shares=req_shares,
            limit_price="0.53",
            order_type="FAK",
            fee_rate="0.05",
        )
        assert fill is not None
        vwap_str = f"{fill.vwap:.6f}" if fill.vwap is not None else "n/a"
        print(
            f"Order #{idx} ({req_shares:>4} sh, limit 0.53) -> [{res.status}] "
            f"status={fill.status:<8} filled={fill.filled_shares:<10} "
            f"vwap={vwap_str} fee=${fill.fee_usdc:.5f} USDC"
        )


if __name__ == "__main__":
    main()
