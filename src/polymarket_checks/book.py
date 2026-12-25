"""Deterministic fixed-point L2 order-book state machine and execution cost verifier.

Design invariants:
  1. Internal prices use exact integer micro-units (`PRICE_SCALE = 1_000_000`, so `0.53` is
     `530_000` and `0.0025` quarter-cent ticks are `2_500`). Never truncate binary floats.
  2. Dynamic venue `tick_units` (`0.01`, `0.0025`, `0.001`) are tracked per token and updated
     on `TICK_CHANGE` events separately from `PRICE_SCALE`. Limit prices are tick-validated.
  3. Sequence tracking is scoped per `(token_id, epoch)` so binary sibling outcomes sharing an
     `(epoch, seq)` position never trigger false duplicate/gap errors, while any gap, regression,
     missing seq in a native epoch, conflicting duplicate seq, or epoch change invalidates that
     token's book until the next full `SNAPSHOT` with non-empty book arrays.
  4. Stale snapshots (`seq < last_seq` in the same epoch) are ignored. Consecutive simulated
     orders permanently deplete resting depth (`consumed` ledger); same-epoch snapshots preserve
     `consumed` and replenish only strictly added resting size (`new_sz - old_sz`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from ._resources import parse_decimal
from ._types import CheckResult
from .fees import FEE_QUANT, ZERO_FEE, calc_taker_fee

PRICE_SCALE = 1_000_000
SHARE_QUANT = Decimal("0.000001")
PRICE_QUANT = Decimal("0.000001")


def price_to_units(price: str | int | Decimal) -> int:
    """Convert an exact decimal price in (0, 1) to integer micro-units (1e-6)."""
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
    dec = parse_decimal(tick_size, "tick_size")
    if dec <= 0 or dec >= Decimal("0.5"):
        raise ValueError(f"Invalid tick_size: {dec}")
    scaled = dec * PRICE_SCALE
    integral = int(scaled.to_integral_value(rounding=ROUND_HALF_UP))
    if Decimal(integral) != scaled or integral <= 0:
        raise ValueError(f"tick_size {dec} cannot be represented in 1e-6 micro-units")
    return integral


@dataclass(slots=True)
class _TokenBook:
    tick_units: int
    anchored: bool = False
    native_seq_active: bool = False
    gap_reason: str | None = None
    epoch: str | None = None
    last_seq: int | None = None
    bids: dict[int, Decimal] = field(default_factory=dict)
    asks: dict[int, Decimal] = field(default_factory=dict)
    consumed_bids: dict[int, Decimal] = field(default_factory=dict)
    consumed_asks: dict[int, Decimal] = field(default_factory=dict)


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


def _extract_snapshot_pairs(event: dict[str, Any], side: str) -> tuple[bool, list[tuple[Any, Any]]]:
    """Extract snapshot levels from either JSON `bids`/`asks` or Parquet `bid_prices`/`bid_sizes`."""
    if side in event and event[side] is not None:
        return True, [(px, sz) for px, sz in event[side]]
    px_key = "bid_prices" if side == "bids" else "ask_prices"
    sz_key = "bid_sizes" if side == "bids" else "ask_sizes"
    if px_key in event and sz_key in event and event[px_key] is not None and event[sz_key] is not None:
        prices = list(event[px_key])
        sizes = list(event[sz_key])
        if len(prices) != len(sizes):
            raise ValueError(f"Mismatched lengths for {px_key} and {sz_key}")
        return True, list(zip(prices, sizes, strict=True))
    return False, []


def _reconcile_consumed(
    old_levels: dict[int, Decimal],
    new_levels: dict[int, Decimal],
    old_consumed: dict[int, Decimal],
) -> dict[int, Decimal]:
    """Preserve prior simulated depletion across same-epoch snapshots; replenish only added size."""
    out: dict[int, Decimal] = {}
    for px_u, new_sz in new_levels.items():
        prev_c = old_consumed.get(px_u, Decimal(0))
        if prev_c <= 0:
            continue
        old_sz = old_levels.get(px_u, Decimal(0))
        added = new_sz - old_sz if new_sz > old_sz else Decimal(0)
        rem_c = prev_c - added
        if rem_c > new_sz:
            rem_c = new_sz
        if rem_c > 0:
            out[px_u] = rem_c
    return out


class OrderBookVerifier:
    """Multi-token L2 order-book state machine with sequence and self-depletion tracking."""

    def __init__(self, *, default_tick_size: str | Decimal = "0.01") -> None:
        self._default_tick_units = tick_to_units(default_tick_size)
        self._books: dict[str, _TokenBook] = {}

    def _get(self, token_id: str) -> _TokenBook:
        bk = self._books.get(token_id)
        if bk is None:
            bk = _TokenBook(tick_units=self._default_tick_units)
            self._books[token_id] = bk
        return bk

    def _invalidate(self, bk: _TokenBook, reason: str) -> None:
        bk.anchored = False
        bk.native_seq_active = False
        bk.gap_reason = reason
        bk.bids.clear()
        bk.asks.clear()
        bk.consumed_bids.clear()
        bk.consumed_asks.clear()

    def apply_event(self, event: dict[str, Any]) -> CheckResult | None:
        """Apply a SNAPSHOT, DELTA, TICK_CHANGE, BBO, or GAP_RESET event.

        Returns a FAIL CheckResult immediately on structural rule violations (off-tick quotes,
        invalid side). Sequence/epoch violations invalidate the affected token's book so
        subsequent order checks before re-anchoring return UNKNOWN.
        """
        etype = str(event.get("type") or event.get("event_type") or "").strip().upper()
        token_id = str(event["token_id"])
        bk = self._get(token_id)
        epoch = str(event["epoch"]) if event.get("epoch") is not None else None
        seq = int(event["seq"]) if event.get("seq") is not None else None
        is_gap_reset = bool(event.get("gap_reset"))

        # Auxiliary quote-only rows never mutate resting levels or invalidate sequence state.
        if etype in {"BBO", "BEST_BID_ASK"} or (etype == "DELTA" and seq is None and event.get("price") is None):
            return None

        if etype == "GAP_RESET" or (is_gap_reset and etype != "SNAPSHOT"):
            self._invalidate(bk, "GAP_RESET")
            bk.epoch = epoch
            bk.last_seq = seq
            return None

        if etype == "SNAPSHOT":
            # Guard against out-of-order stale snapshots within the same epoch.
            if (
                bk.anchored
                and not is_gap_reset
                and epoch is not None
                and bk.epoch == epoch
                and seq is not None
                and bk.last_seq is not None
                and seq < bk.last_seq
            ):
                return None

            same_epoch_reanchor = bk.anchored and not is_gap_reset and epoch is not None and bk.epoch == epoch
            if is_gap_reset:
                self._invalidate(bk, "GAP_RESET")

            if event.get("tick_size") is not None:
                bk.tick_units = tick_to_units(event["tick_size"])

            has_bids, bid_pairs = _extract_snapshot_pairs(event, "bids")
            has_asks, ask_pairs = _extract_snapshot_pairs(event, "asks")
            if not has_bids and not has_asks:
                self._invalidate(bk, "EMPTY_SNAPSHOT_PAYLOAD")
                return None

            new_bids: dict[int, Decimal] = {}
            new_asks: dict[int, Decimal] = {}
            for px_raw, sz_raw in bid_pairs:
                px_u = price_to_units(px_raw)
                if px_u % bk.tick_units != 0:
                    return CheckResult(
                        status="FAIL",
                        code="OFF_TICK_PRICE",
                        summary=f"Bid {px_raw} violates tick_size ({bk.tick_units / PRICE_SCALE:g}).",
                        details={"token_id": token_id, "price": str(px_raw)},
                    )
                sz = parse_decimal(sz_raw, "bid_size")
                if sz > 0:
                    new_bids[px_u] = sz
            for px_raw, sz_raw in ask_pairs:
                px_u = price_to_units(px_raw)
                if px_u % bk.tick_units != 0:
                    return CheckResult(
                        status="FAIL",
                        code="OFF_TICK_PRICE",
                        summary=f"Ask {px_raw} violates tick_size ({bk.tick_units / PRICE_SCALE:g}).",
                        details={"token_id": token_id, "price": str(px_raw)},
                    )
                sz = parse_decimal(sz_raw, "ask_size")
                if sz > 0:
                    new_asks[px_u] = sz

            if same_epoch_reanchor:
                bk.consumed_bids = _reconcile_consumed(bk.bids, new_bids, bk.consumed_bids)
                bk.consumed_asks = _reconcile_consumed(bk.asks, new_asks, bk.consumed_asks)
            else:
                bk.consumed_bids.clear()
                bk.consumed_asks.clear()

            bk.bids = new_bids
            bk.asks = new_asks
            bk.anchored = True
            bk.gap_reason = None
            bk.epoch = epoch
            bk.last_seq = seq
            bk.native_seq_active = (epoch is not None and seq is not None)
            return None

        if etype not in {"TICK_CHANGE", "DELTA"}:
            raise ValueError(f"Unsupported book event type: {etype!r}")

        # Validate DELTA side before mutating sequence state so malformed inputs always FAIL loudly.
        side_u = ""
        if etype == "DELTA":
            side_u = str(event.get("side") or "").strip().upper()
            if side_u not in {"BID", "ASK"}:
                return CheckResult(
                    status="FAIL",
                    code="INVALID_BOOK_SIDE",
                    summary=f"Delta event side must be BID or ASK (got {event.get('side')!r}).",
                    details={"token_id": token_id, "side": str(event.get("side"))},
                )

        if bk.anchored and bk.native_seq_active:
            if epoch is None or seq is None:
                self._invalidate(bk, "MISSING_SEQ_IN_NATIVE_EPOCH")
                return None
            if epoch != bk.epoch:
                self._invalidate(bk, "EPOCH_CHANGED_WITHOUT_SNAPSHOT")
                return None
            if bk.last_seq is not None:
                if seq < bk.last_seq:
                    self._invalidate(bk, "SEQUENCE_REGRESSION")
                    return None
                if seq == bk.last_seq:
                    if etype == "DELTA":
                        px_u = price_to_units(event["price"])
                        new_sz = parse_decimal(event["new_size"], "new_size")
                        levels = bk.bids if side_u == "BID" else bk.asks
                        cur_sz = levels.get(px_u, Decimal(0))
                        if cur_sz == new_sz:
                            return None  # Idempotent duplicate
                        self._invalidate(bk, "CONFLICTING_DUPLICATE_SEQ")
                        return None
                    return None
                if seq > bk.last_seq + 1:
                    self._invalidate(bk, f"SEQUENCE_GAP_{bk.last_seq}_TO_{seq}")
                    return None
            bk.epoch = epoch
            bk.last_seq = seq

        if etype == "TICK_CHANGE":
            new_tick = event.get("new_tick_size") or event.get("tick_size")
            if new_tick is None:
                raise ValueError("TICK_CHANGE event missing new_tick_size")
            bk.tick_units = tick_to_units(new_tick)
            return None

        if not bk.anchored:
            return None

        px_raw = event["price"]
        px_u = price_to_units(px_raw)
        if px_u % bk.tick_units != 0:
            return CheckResult(
                status="FAIL",
                code="OFF_TICK_PRICE",
                summary=f"Delta price {px_raw} violates active tick_size ({bk.tick_units / PRICE_SCALE:g}).",
                details={"token_id": token_id, "price": str(px_raw)},
            )
        levels = bk.bids if side_u == "BID" else bk.asks
        consumed = bk.consumed_bids if side_u == "BID" else bk.consumed_asks
        cur_sz = levels.get(px_u, Decimal(0))
        if event.get("prev_size") is not None:
            prev_exp = parse_decimal(event["prev_size"], "prev_size")
            if abs(cur_sz - prev_exp) > SHARE_QUANT:
                self._invalidate(bk, "PREV_SIZE_CONFLICT")
                return None
        new_sz = parse_decimal(event["new_size"], "new_size")
        if new_sz <= 0:
            levels.pop(px_u, None)
            consumed.pop(px_u, None)
        else:
            if new_sz > cur_sz and px_u in consumed:
                added = new_sz - cur_sz
                rem_c = consumed[px_u] - added
                if rem_c <= 0:
                    consumed.pop(px_u, None)
                else:
                    consumed[px_u] = min(rem_c, new_sz)
            elif px_u in consumed and consumed[px_u] > new_sz:
                consumed[px_u] = new_sz
            levels[px_u] = new_sz
        return None

    def execute_order(
        self,
        *,
        order_id: str,
        token_id: str,
        side: str,
        shares: str | int | Decimal,
        limit_price: str | int | Decimal | None = None,
        order_type: str = "FAK",
        fee_rate: str | int | Decimal = "0.05",
        fee_exponent: int = 1,
        is_maker: bool = False,
    ) -> tuple[CheckResult, SimulatedFill | None]:
        """Simulate Taker execution against resting depth with per-level fees and self-depletion."""
        if is_maker:
            return (
                CheckResult(
                    status="UNKNOWN",
                    code="MAKER_QUEUE_UNMODELED",
                    summary=f"Order {order_id} is marked Maker; passive queue fill probability is out of scope.",
                    details={"order_id": order_id, "token_id": token_id},
                ),
                None,
            )

        bk = self._books.get(token_id)
        if bk is None or not bk.anchored:
            reason = bk.gap_reason if bk and bk.gap_reason else "UNANCHORED_BOOK"
            code = (
                "UNANCHORED_AFTER_SEQ_GAP"
                if (bk and bk.gap_reason and bk.gap_reason.startswith("SEQUENCE_"))
                else reason
            )
            return (
                CheckResult(
                    status="UNKNOWN",
                    code=code,
                    summary=f"Order {order_id} cannot be verified: book for {token_id} is unanchored ({reason}).",
                    details={"order_id": order_id, "token_id": token_id, "reason": reason},
                ),
                None,
            )

        req_sh = parse_decimal(shares, "shares")
        if req_sh <= 0:
            return (
                CheckResult(
                    status="FAIL",
                    code="INVALID_ORDER_QUANTITY",
                    summary=f"Order {order_id} shares must be positive (got {req_sh}).",
                    details={"order_id": order_id, "shares": str(req_sh)},
                ),
                None,
            )
        side_u = side.strip().upper()
        otype = order_type.strip().upper()
        if side_u not in {"BUY", "SELL"}:
            raise ValueError(f"side must be BUY or SELL (got {side!r})")
        if otype not in {"FAK", "FOK"}:
            raise ValueError(f"order_type must be FAK or FOK (got {order_type!r})")

        lim_u: int | None = None
        if limit_price is not None:
            lim_u = price_to_units(limit_price)
            if lim_u % bk.tick_units != 0:
                return (
                    CheckResult(
                        status="FAIL",
                        code="OFF_TICK_LIMIT_PRICE",
                        summary=(
                            f"Order {order_id} limit_price {limit_price} violates active "
                            f"tick_size ({bk.tick_units / PRICE_SCALE:g})."
                        ),
                        details={"order_id": order_id, "token_id": token_id, "limit_price": str(limit_price)},
                    ),
                    None,
                )

        if side_u == "BUY":
            ladder = sorted(bk.asks.items(), key=lambda kv: kv[0])
            consumed = bk.consumed_asks
            eligible = [(pu, sz - consumed.get(pu, Decimal(0))) for pu, sz in ladder if (lim_u is None or pu <= lim_u)]
        else:
            ladder = sorted(bk.bids.items(), key=lambda kv: kv[0], reverse=True)
            consumed = bk.consumed_bids
            eligible = [(pu, sz - consumed.get(pu, Decimal(0))) for pu, sz in ladder if (lim_u is None or pu >= lim_u)]

        eligible = [(pu, avail) for pu, avail in eligible if avail > 0]
        total_avail = sum((avail for _, avail in eligible), Decimal(0))

        if otype == "FOK" and total_avail < req_sh:
            fill = SimulatedFill(
                order_id=order_id,
                token_id=token_id,
                side=side_u,
                order_type=otype,
                requested_shares=req_sh,
                filled_shares=Decimal(0),
                unfilled_shares=req_sh,
                vwap=None,
                fee_usdc=ZERO_FEE,
                status="UNFILLED_FOK",
                reason="Insufficient resting depth within limit price for FOK order.",
            )
            return (
                CheckResult(
                    status="PASS",
                    code="FOK_REJECTED_INSUFFICIENT_DEPTH",
                    summary=f"FOK order {order_id} unfilled (available {total_avail} < requested {req_sh}).",
                    details=fill.to_dict(),
                ),
                fill,
            )

        rem = req_sh
        notional = Decimal(0)
        total_fee = ZERO_FEE
        filled = Decimal(0)
        for pu, avail in eligible:
            take = min(rem, avail)
            if take <= 0:
                continue
            px_dec = Decimal(pu) / Decimal(PRICE_SCALE)
            notional += take * px_dec
            total_fee += calc_taker_fee(take, px_dec, fee_rate, exponent=fee_exponent, is_maker=False)
            consumed[pu] = consumed.get(pu, Decimal(0)) + take
            filled += take
            rem -= take
            if rem <= 0:
                break

        vwap = (notional / filled).quantize(PRICE_QUANT, rounding=ROUND_HALF_UP) if filled > 0 else None
        f_status = "FILLED" if rem == 0 else ("PARTIAL" if filled > 0 else "UNFILLED")
        fill = SimulatedFill(
            order_id=order_id,
            token_id=token_id,
            side=side_u,
            order_type=otype,
            requested_shares=req_sh,
            filled_shares=filled,
            unfilled_shares=rem,
            vwap=vwap,
            fee_usdc=total_fee,
            status=f_status,
            reason="Executed against resting L2 ladder.",
        )
        return (
            CheckResult(
                status="PASS",
                code="BOOK_EXECUTION_OK",
                summary=f"Order {order_id} {f_status}: filled {filled}/{req_sh} shares (fee=${total_fee:.5f}).",
                details=fill.to_dict(),
            ),
            fill,
        )


def _ev_ts_ns(event: dict[str, Any]) -> int | None:
    if event.get("timestamp_ns") is not None:
        return int(event["timestamp_ns"])
    if event.get("recv_ts_ns") is not None:
        return int(event["recv_ts_ns"])
    if event.get("exchange_ts_ms") is not None:
        return int(event["exchange_ts_ms"]) * 1_000_000
    return None


def check_book_scenario(
    *,
    events: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    tick_size: str = "0.01",
    fee_rate: str = "0.05",
) -> tuple[CheckResult, list[SimulatedFill]]:
    """Replay L2 book events chronologically and evaluate candidate orders.

    When orders carry `timestamp_ns` (or `recv_ts_ns`), events are applied strictly up to
    each order's arrival timestamp so future quotes can never leak into earlier orders.
    """
    verifier = OrderBookVerifier(default_tick_size=tick_size)
    temporal = any(od.get("timestamp_ns") is not None for od in orders) and all(
        _ev_ts_ns(ev) is not None for ev in events
    )
    fills: list[SimulatedFill] = []

    if temporal:
        ev_stream = sorted(
            ((int(_ev_ts_ns(ev) or 0), idx, ev) for idx, ev in enumerate(events)),
            key=lambda x: (x[0], x[1]),
        )
        od_stream = sorted(
            ((int(od["timestamp_ns"]), idx, od) for idx, od in enumerate(orders)),
            key=lambda x: (x[0], x[1]),
        )
        ei = 0
        for od_ts, _, od in od_stream:
            while ei < len(ev_stream) and ev_stream[ei][0] <= od_ts:
                err = verifier.apply_event(ev_stream[ei][2])
                if err is not None:
                    return err, fills
                ei += 1
            res, fill = verifier.execute_order(
                order_id=str(od["order_id"]),
                token_id=str(od["token_id"]),
                side=str(od["side"]),
                shares=od["shares"],
                limit_price=od.get("limit_price"),
                order_type=str(od.get("order_type", "FAK")),
                fee_rate=fee_rate,
                is_maker=bool(od.get("is_maker", False)),
            )
            if res.status != "PASS":
                return res, fills
            if fill is not None:
                fills.append(fill)
        return (
            CheckResult(
                status="PASS",
                code="BOOK_SCENARIO_OK",
                summary=f"Chronologically replayed {ei}/{len(events)} book events across {len(fills)} order(s).",
                details={"fills": [f.to_dict() for f in fills]},
            ),
            fills,
        )

    for ev in events:
        err = verifier.apply_event(ev)
        if err is not None:
            return err, []

    for od in orders:
        res, fill = verifier.execute_order(
            order_id=str(od["order_id"]),
            token_id=str(od["token_id"]),
            side=str(od["side"]),
            shares=od["shares"],
            limit_price=od.get("limit_price"),
            order_type=str(od.get("order_type", "FAK")),
            fee_rate=fee_rate,
            is_maker=bool(od.get("is_maker", False)),
        )
        if res.status != "PASS":
            return res, fills
        if fill is not None:
            fills.append(fill)

    return (
        CheckResult(
            status="PASS",
            code="BOOK_SCENARIO_OK",
            summary=f"Replayed {len(events)} book events and verified {len(fills)} order(s).",
            details={"fills": [f.to_dict() for f in fills]},
        ),
        fills,
    )
