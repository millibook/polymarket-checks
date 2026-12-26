"""Stateless fixed-point L2 matching math and price/tick micro-unit conversion."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from ._resources import decimal_context, parse_decimal
from .fees import FEE_QUANT, ZERO_FEE, calc_taker_fee

PRICE_SCALE = 1_000_000
SHARE_QUANT = Decimal("0.000001")
PRICE_QUANT = Decimal("0.000001")


def price_to_units(price: str | int | Decimal) -> int:
    """Convert an exact decimal price in (0, 1) to integer micro-units (1e-6)."""
    with decimal_context():
        dec = parse_decimal(price, "price")
        if dec <= 0 or dec >= 1:
            raise ValueError(f"Order-book price must lie strictly in (0, 1) (got {dec})")
        scaled = dec * PRICE_SCALE
        integral = int(scaled.to_integral_value(rounding=ROUND_HALF_UP))
        if Decimal(integral) != scaled:
            raise ValueError(f"Price {dec} has finer precision than 1e-6 micro-units")
        return integral


def tick_to_units(tick_size: str | int | Decimal) -> int:
    """Convert a market minimum tick size (e.g. '0.01', '0.0025', '0.001') to micro-units."""
    with decimal_context():
        dec = parse_decimal(tick_size, "tick_size")
        if dec <= 0 or dec >= Decimal("0.5"):
            raise ValueError(f"Invalid tick_size: {dec}")
        scaled = dec * PRICE_SCALE
        integral = int(scaled.to_integral_value(rounding=ROUND_HALF_UP))
        if Decimal(integral) != scaled or integral <= 0:
            raise ValueError(f"tick_size {dec} cannot be represented in 1e-6 micro-units")
        return integral


@dataclass(frozen=True, slots=True)
class SimulatedFill:
    order_id: str
    token_id: str
    side: str
    order_type: str
    requested_shares: Decimal
    filled_shares: Decimal
    unfilled_shares: Decimal
    vwap: Decimal | None
    fee_usdc: Decimal
    status: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        with decimal_context():
            return {
                "order_id": self.order_id,
                "token_id": self.token_id,
                "side": self.side,
                "order_type": self.order_type,
                "filled_shares": f"{self.filled_shares.quantize(SHARE_QUANT):.6f}",
                "unfilled_shares": f"{self.unfilled_shares.quantize(SHARE_QUANT):.6f}",
                "vwap": f"{self.vwap.quantize(PRICE_QUANT):.6f}" if self.vwap is not None else None,
                "fee_usdc": f"{self.fee_usdc.quantize(FEE_QUANT):.5f}",
                "status": self.status,
                "reason": self.reason,
            }


def match_taker_order(
    eligible: list[tuple[int, Decimal]],
    *,
    order_id: str,
    token_id: str,
    side: str,
    requested_shares: Decimal,
    order_type: str,
    fee_rate: str | int | Decimal = "0.05",
    fee_exponent: int = 1,
    fee_formula: str = "shares_p_one_minus_p",
    compute_fee: bool = True,
) -> tuple[SimulatedFill, tuple[tuple[int, Decimal], ...]]:
    """Pure matching kernel over pre-sorted `(price_units, avail_shares)` resting depth."""
    with decimal_context():
        total_avail = sum((avail for _, avail in eligible), Decimal(0))
        if order_type == "FOK" and total_avail < requested_shares:
            fill = SimulatedFill(
                order_id=order_id,
                token_id=token_id,
                side=side,
                order_type=order_type,
                requested_shares=requested_shares,
                filled_shares=Decimal(0),
                unfilled_shares=requested_shares,
                vwap=None,
                fee_usdc=ZERO_FEE,
                status="UNFILLED_FOK",
                reason="Insufficient resting depth within limit price for FOK order.",
            )
            return fill, ()

        rem = requested_shares
        notional = Decimal(0)
        total_fee = ZERO_FEE
        filled = Decimal(0)
        taken_slices: list[tuple[int, Decimal]] = []
        for px_u, avail in eligible:
            take = min(rem, avail)
            if take <= 0:
                continue
            px_dec = Decimal(px_u) / Decimal(PRICE_SCALE)
            notional += take * px_dec
            if compute_fee:
                total_fee += calc_taker_fee(
                    take, px_dec, fee_rate, exponent=fee_exponent, is_maker=False, formula=fee_formula
                )
            taken_slices.append((px_u, take))
            filled += take
            rem -= take
            if rem <= 0:
                break

        vwap = (notional / filled).quantize(PRICE_QUANT, rounding=ROUND_HALF_UP) if filled > 0 else None
        status = "FILLED" if rem == 0 else ("PARTIAL" if filled > 0 else "UNFILLED")
        fill = SimulatedFill(
            order_id=order_id,
            token_id=token_id,
            side=side,
            order_type=order_type,
            requested_shares=requested_shares,
            filled_shares=filled,
            unfilled_shares=rem,
            vwap=vwap,
            fee_usdc=total_fee,
            status=status,
            reason="Executed against resting L2 ladder.",
        )
        return fill, tuple(taken_slices)
