"""Deterministic fixed-point L2 order-book state machine and execution cost verifier.

Design invariants:
  1. Internal prices use exact integer micro-units (`PRICE_SCALE = 1_000_000`, so `0.53` is
     `530_000` and `0.0025` quarter-cent ticks are `2_500`). Never truncate binary floats.
  2. Dynamic venue `tick_units` (`0.01`, `0.0025`, `0.001`) are tracked per `(market_id, token_id)`
     book and updated on `TICK_CHANGE` events separately from `PRICE_SCALE`. Both unsequenced
     auxiliary `TICK_CHANGE` (as emitted by live Polymarket feeds) and inline-sequenced
     `TICK_CHANGE` are supported. Limit prices are tick-validated.
  3. Native `(epoch, seq)` defines structural state dependency; physical `recv_ts_ns` defines
     causal visibility. State books are keyed by `(market_id, token_id)` so a shared publisher
     `epoch` UUID reused across concurrent markets never collides. Late calibration snapshots
     (`seq < last_seq`) never roll back newer applied deltas or cause false gaps; forward gaps
     buffer out-of-order events in `pending_events` and return UNKNOWN until bridged or
     re-anchored by a newer complete `SNAPSHOT`.
  4. Simulated Taker orders permanently deplete resting depth (`consumed` ledger). Because
     historical snapshots and deltas already include market-side additions, `consumed` stays
     clamped to `min(prev_consumed, new_size)` rather than subtracting additions twice.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from ._resources import parse_decimal, parse_timestamp_ns
from ._types import CheckResult
from .clocks import CLOCK_SKEW_TOLERANCE_NS, MIN_EPOCH_NS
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


def _parse_ns_field(value: Any, field_name: str) -> int:
    ns_val, res = parse_timestamp_ns(value, field_name)
    if res not in {"ns", "iso_s", "iso_subsec"} or ns_val < MIN_EPOCH_NS:
        raise ValueError(f"{field_name} must be a UTC nanosecond timestamp (got {value!r}, scale={res})")
    return ns_val


def _parse_ms_field(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{field_name} must be an integer millisecond timestamp (got {value!r})")
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    raise ValueError(f"Invalid integer milliseconds for {field_name}: {value!r}")


def extract_event_clock_ns(event: Mapping[str, Any]) -> tuple[int | None, CheckResult | None]:
    """Validate and extract the physical receipt timestamp (ns) of a book event.

    Rejects contradictory `recv_ts_ns` vs `timestamp_ns`, invalid clock units, and
    bucket-label timestamps where `exchange_ts_ms` lies after physical receipt.
    """
    raw_recv = event.get("recv_ts_ns")
    raw_ts = event.get("timestamp_ns")
    raw_ex = event.get("exchange_ts_ms")

    recv_ns: int | None = None
    ts_ns: int | None = None
    ex_ms: int | None = None

    try:
        if raw_recv is not None and raw_recv != "":
            recv_ns = _parse_ns_field(raw_recv, "recv_ts_ns")
        if raw_ts is not None and raw_ts != "":
            ts_ns = _parse_ns_field(raw_ts, "timestamp_ns")
        if raw_ex is not None and raw_ex != "":
            ex_ms = _parse_ms_field(raw_ex, "exchange_ts_ms")
    except ValueError as exc:
        return (
            None,
            CheckResult(
                status="FAIL",
                code="INVALID_BOOK_EVENT_CLOCK",
                summary=str(exc),
                details={"token_id": str(event.get("token_id", ""))},
            ),
        )

    if recv_ns is not None and ts_ns is not None and recv_ns != ts_ns:
        return (
            None,
            CheckResult(
                status="FAIL",
                code="CONTRADICTORY_BOOK_EVENT_CLOCK",
                summary=(
                    f"Book event carries conflicting timestamp_ns ({ts_ns}) and recv_ts_ns ({recv_ns})."
                ),
                details={
                    "token_id": str(event.get("token_id", "")),
                    "timestamp_ns": str(ts_ns),
                    "recv_ts_ns": str(recv_ns),
                },
            ),
        )

    phys_ns = recv_ns if recv_ns is not None else ts_ns
    if phys_ns is not None and ex_ms is not None and ex_ms * 1_000_000 > phys_ns + CLOCK_SKEW_TOLERANCE_NS:
        return (
            None,
            CheckResult(
                status="FAIL",
                code="BUCKET_LABEL_BOOK_EVENT_CLOCK",
                summary=(
                    f"Book event exchange_ts_ms ({ex_ms}) exceeds physical receipt clock "
                    f"({phys_ns / 1e6:.3f}ms); refusing bucket-label timestamps."
                ),
                details={
                    "token_id": str(event.get("token_id", "")),
                    "exchange_ts_ms": ex_ms,
                    "recv_ts_ns": str(phys_ns),
                },
            ),
        )

    return phys_ns, None


@dataclass(slots=True)
class _TokenBook:
    market_id: str | None
    tick_units: int
    anchored: bool = False
    native_seq_active: bool = False
    hard_invalidated: bool = False
    gap_reason: str | None = None
    epoch: str | None = None
    anchor_seq: int | None = None
    last_seq: int | None = None
    max_seen_seq: int | None = None
    pending_events: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    level_at_last_seq: dict[tuple[str, int], Decimal] = field(default_factory=dict)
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
    new_levels: dict[int, Decimal],
    old_consumed: dict[int, Decimal],
) -> dict[int, Decimal]:
    """Preserve prior simulated self-depletion across snapshots without double-counting additions."""
    out: dict[int, Decimal] = {}
    for px_u, new_sz in new_levels.items():
        prev_c = old_consumed.get(px_u, Decimal(0))
        if prev_c > 0 and new_sz > 0:
            out[px_u] = min(prev_c, new_sz)
    return out


class OrderBookVerifier:
    """Multi-market, multi-token L2 state machine with native `(epoch, seq)` and self-depletion."""

    def __init__(self, *, default_tick_size: str | Decimal = "0.01") -> None:
        self._default_tick_units = tick_to_units(default_tick_size)
        self._books: dict[tuple[str | None, str], _TokenBook] = {}
        self._token_markets: dict[str, set[str]] = {}

    def _resolve_book_for_event(self, ev_mkt: str | None, token_id: str) -> _TokenBook:
        if ev_mkt is not None:
            mkts = self._token_markets.setdefault(token_id, set())
            mkts.add(ev_mkt)
            key = (ev_mkt, token_id)
            bk = self._books.get(key)
            if bk is None:
                unscoped = self._books.pop((None, token_id), None)
                if unscoped is not None:
                    unscoped.market_id = ev_mkt
                    self._books[key] = unscoped
                    return unscoped
                bk = _TokenBook(market_id=ev_mkt, tick_units=self._default_tick_units)
                self._books[key] = bk
            return bk

        mkts = self._token_markets.get(token_id)
        if mkts and len(mkts) == 1:
            key = (next(iter(mkts)), token_id)
            return self._books[key]

        key = (None, token_id)
        bk = self._books.get(key)
        if bk is None:
            bk = _TokenBook(market_id=None, tick_units=self._default_tick_units)
            self._books[key] = bk
        return bk

    def _resolve_book_for_order(
        self, ord_mkt: str | None, token_id: str
    ) -> tuple[_TokenBook | None, CheckResult | None]:
        mkts = self._token_markets.get(token_id) or set()
        if ord_mkt is not None:
            bk = self._books.get((ord_mkt, token_id))
            if bk is not None:
                return bk, None
            if mkts and ord_mkt not in mkts:
                return (
                    None,
                    CheckResult(
                        status="FAIL",
                        code="TOKEN_MARKET_MISMATCH",
                        summary=(
                            f"Order references market_id {ord_mkt!r} for token {token_id}, "
                            f"but book events belong to {sorted(mkts)!r}."
                        ),
                        details={"token_id": token_id, "order_market_id": ord_mkt, "book_markets": sorted(mkts)},
                    ),
                )
            return self._books.get((None, token_id)), None

        if len(mkts) > 1:
            return (
                None,
                CheckResult(
                    status="UNKNOWN",
                    code="AMBIGUOUS_TOKEN_MARKET",
                    summary=f"Token {token_id} appears in multiple markets {sorted(mkts)!r}; supply market_id.",
                    details={"token_id": token_id, "book_markets": sorted(mkts)},
                ),
            )
        if len(mkts) == 1:
            return self._books.get((next(iter(mkts)), token_id)), None
        return self._books.get((None, token_id)), None

    def _hard_invalidate(self, bk: _TokenBook, reason: str, *, clear_pending: bool = True) -> None:
        bk.anchored = False
        bk.hard_invalidated = True
        bk.gap_reason = reason
        bk.bids.clear()
        bk.asks.clear()
        bk.consumed_bids.clear()
        bk.consumed_asks.clear()
        bk.level_at_last_seq.clear()
        if clear_pending:
            bk.pending_events.clear()

    def _update_gap_reason(self, bk: _TokenBook) -> None:
        if not bk.anchored or bk.hard_invalidated:
            return
        if bk.pending_events and bk.last_seq is not None:
            bk.gap_reason = f"SEQUENCE_GAP_{bk.last_seq}_TO_{min(bk.pending_events)}"
        else:
            bk.gap_reason = None

    def _apply_delta_payload(
        self,
        bk: _TokenBook,
        token_id: str,
        side_u: str,
        event: dict[str, Any],
    ) -> tuple[bool, CheckResult | None]:
        px_raw = event["price"]
        px_u = price_to_units(px_raw)
        if px_u % bk.tick_units != 0:
            return (
                False,
                CheckResult(
                    status="FAIL",
                    code="OFF_TICK_PRICE",
                    summary=f"Delta price {px_raw} violates active tick_size ({bk.tick_units / PRICE_SCALE:g}).",
                    details={"token_id": token_id, "price": str(px_raw)},
                ),
            )
        levels = bk.bids if side_u == "BID" else bk.asks
        consumed = bk.consumed_bids if side_u == "BID" else bk.consumed_asks
        cur_sz = levels.get(px_u, Decimal(0))
        if event.get("prev_size") is not None:
            prev_exp = parse_decimal(event["prev_size"], "prev_size")
            if abs(cur_sz - prev_exp) > SHARE_QUANT:
                self._hard_invalidate(bk, "PREV_SIZE_CONFLICT")
                return False, None
        new_sz = parse_decimal(event["new_size"], "new_size")
        if new_sz <= 0:
            levels.pop(px_u, None)
            consumed.pop(px_u, None)
        else:
            if px_u in consumed:
                consumed[px_u] = min(consumed[px_u], new_sz)
            levels[px_u] = new_sz
        return True, None

    def _drain_pending(self, bk: _TokenBook, token_id: str) -> CheckResult | None:
        while bk.anchored and not bk.hard_invalidated and bk.last_seq is not None and (bk.last_seq + 1) in bk.pending_events:
            next_seq = bk.last_seq + 1
            evs = bk.pending_events.pop(next_seq)
            seen_levels: dict[tuple[str, int], Decimal] = {}
            for pev in evs:
                pet = str(pev.get("type") or pev.get("event_type") or "").strip().upper()
                if pet == "TICK_CHANGE":
                    new_tick = pev.get("new_tick_size") or pev.get("tick_size")
                    if new_tick is None:
                        raise ValueError("TICK_CHANGE event missing new_tick_size")
                    bk.tick_units = tick_to_units(new_tick)
                    continue
                if pet == "DELTA":
                    side_u = str(pev.get("side") or "").strip().upper()
                    px_u = price_to_units(pev["price"])
                    new_sz = parse_decimal(pev["new_size"], "new_size")
                    lkey = (side_u, px_u)
                    if lkey in seen_levels:
                        if seen_levels[lkey] == new_sz:
                            continue
                        self._hard_invalidate(bk, "CONFLICTING_DUPLICATE_SEQ")
                        return None
                    ok, err = self._apply_delta_payload(bk, token_id, side_u, pev)
                    if err is not None:
                        return err
                    if not ok:
                        return None
                    seen_levels[lkey] = new_sz
            bk.last_seq = next_seq
            bk.level_at_last_seq = seen_levels
        self._update_gap_reason(bk)
        return None

    def apply_event(self, event: dict[str, Any]) -> CheckResult | None:
        """Apply a SNAPSHOT, DELTA, TICK_CHANGE, BBO, or GAP_RESET event."""
        etype = str(event.get("type") or event.get("event_type") or "").strip().upper()
        token_id = str(event["token_id"])
        raw_mkt = event.get("market_id")
        ev_mkt = str(raw_mkt).strip() if raw_mkt is not None and str(raw_mkt).strip() else None
        bk = self._resolve_book_for_event(ev_mkt, token_id)

        epoch = str(event["epoch"]) if event.get("epoch") is not None else None
        raw_seq = event.get("seq")
        if raw_seq is not None and isinstance(raw_seq, (bool, float)):
            self._hard_invalidate(bk, "MISSING_SEQ_IN_NATIVE_EPOCH")
            return None
        seq = int(raw_seq) if raw_seq is not None else None
        is_gap_reset = bool(event.get("gap_reset"))

        if etype in {"BBO", "BEST_BID_ASK"} or (etype == "DELTA" and seq is None and event.get("price") is None):
            return None

        if etype == "TICK_CHANGE":
            new_tick = event.get("new_tick_size") or event.get("tick_size")
            if new_tick is None:
                raise ValueError("TICK_CHANGE event missing new_tick_size")
            if (epoch is None) != (seq is None) or (seq is not None and seq < 0):
                self._hard_invalidate(bk, "MISSING_SEQ_IN_NATIVE_EPOCH")
                return None
            # Unsequenced auxiliary TICK_CHANGE (live Polymarket feed) updates tick immediately.
            if epoch is None and seq is None:
                bk.tick_units = tick_to_units(new_tick)
                return None
            # Inline-sequenced TICK_CHANGE preserves (epoch, seq) ordering.
            if bk.anchored and bk.native_seq_active and epoch == bk.epoch and bk.last_seq is not None:
                bk.max_seen_seq = seq if bk.max_seen_seq is None else max(bk.max_seen_seq, seq)
                if seq == bk.last_seq + 1 and not bk.pending_events:
                    bk.tick_units = tick_to_units(new_tick)
                    bk.last_seq = seq
                    bk.level_at_last_seq.clear()
                    return self._drain_pending(bk, token_id)
                if seq > bk.last_seq + 1:
                    bk.pending_events.setdefault(seq, []).append(event)
                    if bk.gap_reason is None:
                        bk.gap_reason = f"SEQUENCE_GAP_{bk.last_seq}_TO_{seq}"
                    return None
                if seq < bk.last_seq:
                    return None
            bk.tick_units = tick_to_units(new_tick)
            return None

        if etype == "GAP_RESET" or (is_gap_reset and etype != "SNAPSHOT"):
            bk.anchored = False
            bk.hard_invalidated = False
            bk.gap_reason = "GAP_RESET"
            bk.epoch = epoch
            bk.anchor_seq = None
            bk.last_seq = seq
            bk.max_seen_seq = seq
            bk.bids.clear()
            bk.asks.clear()
            bk.consumed_bids.clear()
            bk.consumed_asks.clear()
            bk.pending_events.clear()
            bk.level_at_last_seq.clear()
            bk.native_seq_active = (epoch is not None and seq is not None)
            return None

        if etype not in {"SNAPSHOT", "DELTA"}:
            raise ValueError(f"Unsupported book event type: {etype!r}")

        if etype == "DELTA":
            side_u = str(event.get("side") or "").strip().upper()
            if side_u not in {"BID", "ASK"}:
                return CheckResult(
                    status="FAIL",
                    code="INVALID_BOOK_SIDE",
                    summary=f"Delta event side must be BID or ASK (got {event.get('side')!r}).",
                    details={"token_id": token_id, "side": str(event.get("side"))},
                )
        else:
            side_u = ""

        # Enforce complete native sequence identity on SNAPSHOT/DELTA.
        if (epoch is None) != (seq is None) or (seq is not None and seq < 0):
            self._hard_invalidate(bk, "MISSING_SEQ_IN_NATIVE_EPOCH")
            return None
        if bk.native_seq_active and not is_gap_reset and (epoch is None or seq is None):
            self._hard_invalidate(bk, "MISSING_SEQ_IN_NATIVE_EPOCH")
            return None

        if etype == "SNAPSHOT":
            new_tick_u = tick_to_units(event["tick_size"]) if event.get("tick_size") is not None else bk.tick_units
            has_bids, bid_pairs = _extract_snapshot_pairs(event, "bids")
            has_asks, ask_pairs = _extract_snapshot_pairs(event, "asks")
            if not has_bids and not has_asks:
                self._hard_invalidate(bk, "EMPTY_SNAPSHOT_PAYLOAD")
                return None

            new_bids: dict[int, Decimal] = {}
            new_asks: dict[int, Decimal] = {}
            for px_raw, sz_raw in bid_pairs:
                px_u = price_to_units(px_raw)
                if px_u % new_tick_u != 0:
                    return CheckResult(
                        status="FAIL",
                        code="OFF_TICK_PRICE",
                        summary=f"Bid {px_raw} violates tick_size ({new_tick_u / PRICE_SCALE:g}).",
                        details={"token_id": token_id, "price": str(px_raw)},
                    )
                sz = parse_decimal(sz_raw, "bid_size")
                if sz > 0:
                    new_bids[px_u] = sz
            for px_raw, sz_raw in ask_pairs:
                px_u = price_to_units(px_raw)
                if px_u % new_tick_u != 0:
                    return CheckResult(
                        status="FAIL",
                        code="OFF_TICK_PRICE",
                        summary=f"Ask {px_raw} violates tick_size ({new_tick_u / PRICE_SCALE:g}).",
                        details={"token_id": token_id, "price": str(px_raw)},
                    )
                sz = parse_decimal(sz_raw, "ask_size")
                if sz > 0:
                    new_asks[px_u] = sz

            epoch_changed = epoch is not None and bk.epoch is not None and epoch != bk.epoch
            if is_gap_reset or epoch_changed:
                bk.consumed_bids.clear()
                bk.consumed_asks.clear()
                bk.pending_events.clear()
                bk.level_at_last_seq.clear()
                bk.tick_units = new_tick_u
                bk.bids = new_bids
                bk.asks = new_asks
                bk.anchored = True
                bk.hard_invalidated = False
                bk.gap_reason = None
                bk.epoch = epoch
                bk.anchor_seq = seq
                bk.last_seq = seq
                bk.max_seen_seq = seq
                bk.native_seq_active = (epoch is not None and seq is not None)
                return None

            if epoch is not None and seq is not None:
                # Never roll back newer applied deltas or re-anchor at/before a corrupted sequence.
                if bk.last_seq is not None and seq < bk.last_seq:
                    return None
                if bk.hard_invalidated and bk.max_seen_seq is not None and seq <= bk.max_seen_seq:
                    return None

                if (
                    bk.anchored
                    and not bk.pending_events
                    and not bk.hard_invalidated
                    and bk.last_seq is not None
                    and seq == bk.last_seq
                ):
                    if new_bids == bk.bids and new_asks == bk.asks:
                        return None  # Idempotent same-seq calibration snapshot
                    self._hard_invalidate(bk, "CONFLICTING_DUPLICATE_SEQ")
                    return None

                same_epoch_prev = bk.epoch == epoch and (bk.bids or bk.asks or bk.consumed_bids or bk.consumed_asks)
                if same_epoch_prev and not bk.hard_invalidated:
                    bk.consumed_bids = _reconcile_consumed(new_bids, bk.consumed_bids)
                    bk.consumed_asks = _reconcile_consumed(new_asks, bk.consumed_asks)
                else:
                    bk.consumed_bids.clear()
                    bk.consumed_asks.clear()

                bk.tick_units = new_tick_u
                bk.bids = new_bids
                bk.asks = new_asks
                bk.anchored = True
                bk.hard_invalidated = False
                bk.epoch = epoch
                bk.native_seq_active = True
                bk.anchor_seq = seq
                bk.last_seq = seq
                bk.max_seen_seq = max(seq, bk.max_seen_seq) if bk.max_seen_seq is not None else seq
                bk.level_at_last_seq.clear()

                stale_keys = [k for k in bk.pending_events if k <= seq]
                for k in stale_keys:
                    bk.pending_events.pop(k, None)
                return self._drain_pending(bk, token_id)

            # Epoch-free simplified self-recorded snapshot mode (compatible when no native seq exists).
            if bk.anchored:
                bk.consumed_bids = _reconcile_consumed(new_bids, bk.consumed_bids)
                bk.consumed_asks = _reconcile_consumed(new_asks, bk.consumed_asks)
            else:
                bk.consumed_bids.clear()
                bk.consumed_asks.clear()
            bk.tick_units = new_tick_u
            bk.bids = new_bids
            bk.asks = new_asks
            bk.anchored = True
            bk.hard_invalidated = False
            bk.gap_reason = None
            return None

        # DELTA path
        if epoch is not None and seq is not None:
            if bk.epoch is not None and epoch != bk.epoch:
                bk.anchored = False
                bk.hard_invalidated = False
                bk.bids.clear()
                bk.asks.clear()
                bk.consumed_bids.clear()
                bk.consumed_asks.clear()
                bk.pending_events.clear()
                bk.level_at_last_seq.clear()
                bk.epoch = epoch
                bk.native_seq_active = True
                bk.anchor_seq = None
                bk.last_seq = None
                bk.max_seen_seq = seq
                bk.gap_reason = "EPOCH_CHANGED_WITHOUT_SNAPSHOT"
                bk.pending_events[seq] = [event]
                return None

            bk.epoch = epoch
            bk.native_seq_active = True
            bk.max_seen_seq = seq if bk.max_seen_seq is None else max(bk.max_seen_seq, seq)

            if bk.hard_invalidated:
                return None

            if not bk.anchored:
                bk.pending_events.setdefault(seq, []).append(event)
                return None

            if bk.anchor_seq is not None and seq < bk.anchor_seq:
                return None  # Late pre-anchor backfill superseded by snapshot

            if bk.last_seq is not None and seq < bk.last_seq:
                self._hard_invalidate(bk, "SEQUENCE_REGRESSION")
                return None

            if bk.last_seq is not None and seq == bk.last_seq:
                px_u = price_to_units(event["price"])
                new_sz = parse_decimal(event["new_size"], "new_size")
                lkey = (side_u, px_u)
                if lkey in bk.level_at_last_seq:
                    if bk.level_at_last_seq[lkey] == new_sz:
                        return None
                    self._hard_invalidate(bk, "CONFLICTING_DUPLICATE_SEQ")
                    return None
                ok, err = self._apply_delta_payload(bk, token_id, side_u, event)
                if err is not None:
                    return err
                if ok:
                    bk.level_at_last_seq[lkey] = new_sz
                return None

            if bk.last_seq is not None and seq > bk.last_seq + 1:
                bk.pending_events.setdefault(seq, []).append(event)
                if bk.gap_reason is None:
                    bk.gap_reason = f"SEQUENCE_GAP_{bk.last_seq}_TO_{seq}"
                return None

            # seq == bk.last_seq + 1
            ok, err = self._apply_delta_payload(bk, token_id, side_u, event)
            if err is not None:
                return err
            if not ok:
                return None
            px_u = price_to_units(event["price"])
            new_sz = parse_decimal(event["new_size"], "new_size")
            bk.last_seq = seq
            bk.level_at_last_seq = {(side_u, px_u): new_sz}
            return self._drain_pending(bk, token_id)

        # Epoch-free simplified delta path
        if not bk.anchored:
            return None
        _, err = self._apply_delta_payload(bk, token_id, side_u, event)
        return err

    def execute_order(
        self,
        *,
        order_id: str,
        token_id: str,
        side: str,
        shares: str | int | Decimal,
        market_id: str | None = None,
        limit_price: str | int | Decimal | None = None,
        order_type: str = "FAK",
        fee_rate: str | int | Decimal = "0.05",
        fee_exponent: int = 1,
        fee_formula: str = "shares_p_one_minus_p",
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

        ord_mkt = str(market_id).strip() if market_id is not None and str(market_id).strip() else None
        bk, mkt_err = self._resolve_book_for_order(ord_mkt, token_id)
        if mkt_err is not None:
            return mkt_err, None

        if bk is None or not bk.anchored or bk.hard_invalidated or bk.pending_events or bk.gap_reason is not None:
            reason = bk.gap_reason if bk and bk.gap_reason else "UNANCHORED_BOOK"
            if bk and bk.pending_events and (not bk.gap_reason):
                reason = f"SEQUENCE_GAP_PENDING_{min(bk.pending_events)}"
            code = "UNANCHORED_AFTER_SEQ_GAP" if reason.startswith("SEQUENCE_") else reason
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
            total_fee += calc_taker_fee(
                take, px_dec, fee_rate, exponent=fee_exponent, is_maker=False, formula=fee_formula
            )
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


def _extract_order_clock_ns(order: Mapping[str, Any]) -> int | None:
    for key in ("arrival_ts_ns", "timestamp_ns", "recv_ts_ns", "decision_ts_ns"):
        val = order.get(key)
        if val is not None and val != "":
            return _parse_ns_field(val, key)
    return None


def check_book_scenario(
    *,
    events: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    tick_size: str = "0.01",
    fee_rate: str = "0.05",
) -> tuple[CheckResult, list[SimulatedFill]]:
    """Replay L2 book events chronologically and evaluate candidate orders.

    Never degrades a mixed timed/untimed stream into static preload. When any order or event
    carries a timestamp (`timestamp_ns`, `recv_ts_ns`, `arrival_ts_ns`, or `decision_ts_ns`),
    every event and order must carry a valid non-contradictory clock.
    """
    verifier = OrderBookVerifier(default_tick_size=tick_size)
    ev_clocks: list[int | None] = []
    for ev in events:
        clk, err = extract_event_clock_ns(ev)
        if err is not None:
            return err, []
        ev_clocks.append(clk)

    try:
        od_clocks = [_extract_order_clock_ns(od) for od in orders]
    except ValueError as exc:
        return CheckResult(status="FAIL", code="INVALID_ORDER_CLOCK", summary=str(exc)), []

    any_clock = any(c is not None for c in ev_clocks) or any(c is not None for c in od_clocks)
    fills: list[SimulatedFill] = []

    if any_clock:
        if any(c is None for c in ev_clocks):
            return (
                CheckResult(
                    status="UNKNOWN",
                    code="MISSING_BOOK_EVENT_CLOCK",
                    summary="Mixed timed/untimed book scenario rejected; every event requires recv_ts_ns or timestamp_ns.",
                ),
                [],
            )
        if any(c is None for c in od_clocks):
            return (
                CheckResult(
                    status="UNKNOWN",
                    code="MISSING_ORDER_CLOCK",
                    summary="Timed book scenario requires every order to carry timestamp_ns, recv_ts_ns, or decision_ts_ns.",
                ),
                [],
            )
        ev_stream = sorted(
            ((int(ev_clocks[i] or 0), i, events[i]) for i in range(len(events))),
            key=lambda x: (x[0], x[1]),
        )
        od_stream = sorted(
            ((int(od_clocks[i] or 0), i, orders[i]) for i in range(len(orders))),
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
                market_id=str(od["market_id"]) if od.get("market_id") is not None else None,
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

    # Purely untimed deterministic test-vector mode (zero clocks supplied on either side).
    for ev in events:
        err = verifier.apply_event(ev)
        if err is not None:
            return err, []

    for od in orders:
        res, fill = verifier.execute_order(
            order_id=str(od["order_id"]),
            market_id=str(od["market_id"]) if od.get("market_id") is not None else None,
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
