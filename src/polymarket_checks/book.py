"""Deterministic fixed-point L2 order-book verifier facade."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from ._book_state import BookSide, _ConsumptionLedger, _TokenBook
from ._matching import PRICE_QUANT, PRICE_SCALE, SHARE_QUANT, SimulatedFill, match_taker_order, price_to_units, tick_to_units
from ._resources import decimal_context, parse_decimal
from ._types import CheckResult, _BookEvent
from .clocks import CLOCK_SKEW_TOLERANCE_NS, MIN_EPOCH_NS
from .inputs import _parse_book_event, extract_event_clock_ns

__all__ = [
    "OrderBookVerifier",
    "PRICE_QUANT",
    "PRICE_SCALE",
    "SHARE_QUANT",
    "SimulatedFill",
    "check_book_scenario",
    "extract_event_clock_ns",
    "price_to_units",
    "tick_to_units",
]


class OrderBookVerifier:
    """Multi-market, multi-token L2 verifier composing sequence gate, visible book, and ledger."""

    def __init__(self, *, default_tick_size: str | Decimal = "0.01") -> None:
        self._default_tick_units = tick_to_units(default_tick_size)
        self._books: dict[tuple[str | None, str], _TokenBook] = {}
        self._token_markets: dict[str, set[str]] = {}
        self._ledger = _ConsumptionLedger()

    def register_binary_pair(self, market_id: str, token_a: str, token_b: str) -> None:
        """Declare an explicit binary complementary market pair for shared depth depletion."""
        self._ledger.register_binary_pair(market_id, token_a, token_b)

    def _resolve_book_for_event(self, ev_mkt: str | None, token_id: str) -> _TokenBook:
        if ev_mkt is not None:
            self._token_markets.setdefault(token_id, set()).add(ev_mkt)
            key = (ev_mkt, token_id)
            bk = self._books.get(key)
            if bk is None:
                unscoped = self._books.pop((None, token_id), None)
                if unscoped is not None:
                    unscoped.market_id = ev_mkt
                    self._books[key] = unscoped
                    self._ledger.migrate_unscoped_token(token_id, ev_mkt)
                    return unscoped
                bk = _TokenBook(market_id=ev_mkt, token_id=token_id, tick_units=self._default_tick_units)
                self._books[key] = bk
            return bk
        mkts = self._token_markets.get(token_id)
        if mkts and len(mkts) == 1:
            return self._books[(next(iter(mkts)), token_id)]
        key = (None, token_id)
        if key not in self._books:
            self._books[key] = _TokenBook(market_id=None, token_id=token_id, tick_units=self._default_tick_units)
        return self._books[key]

    def _resolve_book_for_order(
        self, ord_mkt: str | None, token_id: str
    ) -> tuple[_TokenBook | None, CheckResult | None]:
        mkts = self._token_markets.get(token_id) or set()
        if ord_mkt is not None:
            bk = self._books.get((ord_mkt, token_id))
            if bk is not None:
                return bk, None
            if mkts and ord_mkt not in mkts:
                return None, CheckResult(
                    status="FAIL",
                    code="TOKEN_MARKET_MISMATCH",
                    summary=f"Order references market_id {ord_mkt!r} for token {token_id}, but book belongs to {sorted(mkts)!r}.",
                    details={"token_id": token_id, "order_market_id": ord_mkt, "book_markets": sorted(mkts)},
                )
            return self._books.get((None, token_id)), None
        if len(mkts) > 1:
            return None, CheckResult(
                status="UNKNOWN",
                code="AMBIGUOUS_TOKEN_MARKET",
                summary=f"Token {token_id} appears in multiple markets {sorted(mkts)!r}; supply market_id.",
                details={"token_id": token_id, "book_markets": sorted(mkts)},
            )
        if len(mkts) == 1:
            return self._books.get((next(iter(mkts)), token_id)), None
        return self._books.get((None, token_id)), None

    def _invalidate_book(self, bk: _TokenBook, reason: str, *, clear_pending: bool = True) -> None:
        bk.invalidate(reason, clear_pending=clear_pending)
        self._ledger.clear_token(bk.market_id, bk.token_id)

    def _reset_for_new_epoch(self, bk: _TokenBook, token_id: str, epoch: str, seq: int | None, reason: str) -> None:
        bk.anchored = False
        bk.has_bids_known = False
        bk.has_asks_known = False
        bk.bids.clear()
        bk.asks.clear()
        bk.gate.hard_invalidated = False
        bk.gate.anchor_seq = None
        bk.gate.last_seq = None
        bk.gate.max_seen_seq = seq
        bk.gate.native_seq_active = seq is not None
        bk.gate.gap_reason = reason
        bk.gate.clear_buffers()
        self._ledger.clear_token(bk.market_id, token_id)

    def _on_gap_reset(self, bk: _TokenBook, ev: _BookEvent) -> CheckResult | None:
        if ev.epoch is not None:
            tr = bk.gate.record_transition(ev.epoch, explicit_reset=True)
            if tr == "RETIRED_DROP":
                return None
        bk.anchored = False
        bk.has_bids_known = False
        bk.has_asks_known = False
        bk.bids.clear()
        bk.asks.clear()
        bk.gate.hard_invalidated = False
        bk.gate.gap_reason = "GAP_RESET"
        bk.gate.anchor_seq = None
        bk.gate.last_seq = ev.seq
        bk.gate.max_seen_seq = ev.seq
        bk.gate.native_seq_active = ev.epoch is not None and ev.seq is not None
        bk.gate.clear_buffers()
        self._ledger.clear_token(bk.market_id, ev.token_id)
        return None

    def _on_tick_change(self, bk: _TokenBook, ev: _BookEvent) -> CheckResult | None:
        if ev.tick_units is None:
            self._invalidate_book(bk, "CORRUPTED_BOOK_STREAM")
            return CheckResult(
                status="FAIL",
                code="MALFORMED_BOOK_EVENT",
                summary="TICK_CHANGE event missing new_tick_size.",
                details={"token_id": ev.token_id},
            )
        if ev.invalid_seq or (ev.epoch is None) != (ev.seq is None) or (ev.seq is not None and ev.seq < 0):
            self._invalidate_book(bk, "MISSING_SEQ_IN_NATIVE_EPOCH")
            return None
        if ev.epoch is None and ev.seq is None:
            # Update tick_units without clearing hard_invalidated so recovery SNAPSHOT uses the new tick.
            bk.tick_units = ev.tick_units
            return None
        assert ev.epoch is not None and ev.seq is not None
        gate = bk.gate
        tr = gate.record_transition(ev.epoch, explicit_reset=ev.gap_reset)
        if tr == "RETIRED_DROP":
            return None
        if tr == "RETIRED_INVALID":
            self._invalidate_book(bk, "RETIRED_EPOCH_REAPPEARED")
            return None
        if tr == "SWITCH":
            self._reset_for_new_epoch(bk, ev.token_id, ev.epoch, ev.seq, "EPOCH_CHANGED_WITHOUT_SNAPSHOT")
            gate.buffer_pending(ev.seq, ev)
            return None
        gate.native_seq_active = True
        gate.max_seen_seq = ev.seq if gate.max_seen_seq is None else max(gate.max_seen_seq, ev.seq)
        if tr == "INITIAL":
            if not gate.buffer_pending(ev.seq, ev):
                self._invalidate_book(bk, "PENDING_BUFFER_OVERFLOW")
            return None
        if gate.hard_invalidated:
            return None
        if not bk.anchored or (gate.last_seq is not None and ev.seq > gate.last_seq + 1):
            if not gate.buffer_pending(ev.seq, ev):
                self._invalidate_book(bk, "PENDING_BUFFER_OVERFLOW")
            return None
        if gate.anchor_seq is not None and ev.seq < gate.anchor_seq:
            return None
        if gate.last_seq is not None and ev.seq < gate.last_seq:
            self._invalidate_book(bk, "SEQUENCE_REGRESSION")
            return None
        if gate.last_seq == ev.seq:
            if bk.tick_units != ev.tick_units:
                self._invalidate_book(bk, "CONFLICTING_DUPLICATE_SEQ")
            return None
        bk.tick_units = ev.tick_units
        gate.last_seq = ev.seq
        gate.level_at_last_seq.clear()
        return self._drain_pending(bk, ev.token_id)

    def _check_seq_contract(self, bk: _TokenBook, ev: _BookEvent) -> bool:
        if ev.invalid_seq or (ev.epoch is None) != (ev.seq is None) or (ev.seq is not None and ev.seq < 0):
            self._invalidate_book(bk, "MISSING_SEQ_IN_NATIVE_EPOCH")
            return False
        if bk.gate.native_seq_active and not ev.gap_reset and (ev.epoch is None or ev.seq is None):
            self._invalidate_book(bk, "MISSING_SEQ_IN_NATIVE_EPOCH")
            return False
        return True

    def _build_snapshot_levels(
        self, pairs: tuple[tuple[int, Decimal], ...] | None, tick_u: int, token_id: str, label: str
    ) -> tuple[bool, dict[int, Decimal], CheckResult | None]:
        if pairs is None:
            return False, {}, None
        levels: dict[int, Decimal] = {}
        for px_u, sz in pairs:
            if px_u % tick_u != 0:
                return False, {}, CheckResult(
                    status="FAIL",
                    code="OFF_TICK_PRICE",
                    summary=f"{label} {Decimal(px_u) / Decimal(PRICE_SCALE):g} violates tick_size ({tick_u / PRICE_SCALE:g}).",
                    details={"token_id": token_id, "price": str(Decimal(px_u) / Decimal(PRICE_SCALE))},
                )
            if sz > 0:
                levels[px_u] = sz
        return True, levels, None

    def _commit_snapshot(
        self,
        bk: _TokenBook,
        ev: _BookEvent,
        tick_u: int,
        has_bids: bool,
        new_bids: dict[int, Decimal],
        has_asks: bool,
        new_asks: dict[int, Decimal],
        *,
        reset_ledger: bool,
        clear_pending: bool,
    ) -> None:
        if reset_ledger:
            self._ledger.clear_token(bk.market_id, ev.token_id)
        else:
            if has_bids:
                self._ledger.reconcile_snapshot(bk.market_id, ev.token_id, "BID", new_bids, epoch=ev.epoch, seq=ev.seq)
            if has_asks:
                self._ledger.reconcile_snapshot(bk.market_id, ev.token_id, "ASK", new_asks, epoch=ev.epoch, seq=ev.seq)
        if clear_pending:
            bk.gate.clear_buffers()
        else:
            bk.gate.level_at_last_seq.clear()
        bk.tick_units = tick_u
        bk.bids = new_bids
        bk.asks = new_asks
        bk.has_bids_known = has_bids
        bk.has_asks_known = has_asks
        bk.anchored = True
        bk.gate.hard_invalidated = False
        bk.gate.gap_reason = None

    def _on_snapshot(self, bk: _TokenBook, ev: _BookEvent) -> CheckResult | None:
        if not self._check_seq_contract(bk, ev):
            return None
        if ev.bids is None and ev.asks is None:
            self._invalidate_book(bk, "EMPTY_SNAPSHOT_PAYLOAD")
            return None
        tick_u = ev.tick_units if ev.tick_units is not None else bk.tick_units
        hb, new_bids, err_b = self._build_snapshot_levels(ev.bids, tick_u, ev.token_id, "Bid")
        if err_b is not None:
            self._invalidate_book(bk, "CORRUPTED_BOOK_STREAM")
            return err_b
        ha, new_asks, err_a = self._build_snapshot_levels(ev.asks, tick_u, ev.token_id, "Ask")
        if err_a is not None:
            self._invalidate_book(bk, "CORRUPTED_BOOK_STREAM")
            return err_a

        if ev.epoch is not None and ev.seq is not None:
            return self._apply_sequenced_snapshot(bk, ev, tick_u, hb, new_bids, ha, new_asks)
        self._commit_snapshot(bk, ev, tick_u, hb, new_bids, ha, new_asks, reset_ledger=False, clear_pending=False)
        return None

    def _apply_sequenced_snapshot(
        self,
        bk: _TokenBook,
        ev: _BookEvent,
        tick_u: int,
        hb: bool,
        new_bids: dict[int, Decimal],
        ha: bool,
        new_asks: dict[int, Decimal],
    ) -> CheckResult | None:
        assert ev.epoch is not None and ev.seq is not None
        gate = bk.gate
        tr = gate.record_transition(ev.epoch, explicit_reset=ev.gap_reset)
        if tr == "RETIRED_DROP":
            return None
        if tr == "RETIRED_INVALID":
            self._invalidate_book(bk, "RETIRED_EPOCH_REAPPEARED")
            return None
        if ev.gap_reset or tr == "SWITCH":
            self._commit_snapshot(bk, ev, tick_u, hb, new_bids, ha, new_asks, reset_ledger=True, clear_pending=True)
            gate.anchor_seq = gate.last_seq = gate.max_seen_seq = ev.seq
            gate.native_seq_active = True
            return None
        if gate.last_seq is not None and ev.seq < gate.last_seq:
            return None
        if gate.hard_invalidated and gate.max_seen_seq is not None and ev.seq <= gate.max_seen_seq:
            return None
        if bk.anchored and not gate.pending_events and not gate.hard_invalidated and ev.seq == gate.last_seq:
            if new_bids == bk.bids and new_asks == bk.asks and hb == bk.has_bids_known and ha == bk.has_asks_known:
                if hb:
                    self._ledger.reconcile_snapshot(bk.market_id, ev.token_id, "BID", new_bids, epoch=ev.epoch, seq=ev.seq)
                if ha:
                    self._ledger.reconcile_snapshot(bk.market_id, ev.token_id, "ASK", new_asks, epoch=ev.epoch, seq=ev.seq)
                return None
            self._invalidate_book(bk, "CONFLICTING_DUPLICATE_SEQ")
            return None
        self._commit_snapshot(
            bk, ev, tick_u, hb, new_bids, ha, new_asks, reset_ledger=gate.hard_invalidated, clear_pending=False
        )
        gate.native_seq_active = True
        gate.anchor_seq = gate.last_seq = ev.seq
        gate.max_seen_seq = max(ev.seq, gate.max_seen_seq) if gate.max_seen_seq is not None else ev.seq
        for k in [k for k in gate.pending_events if k <= ev.seq]:
            gate.pending_events.pop(k, None)
        return self._drain_pending(bk, ev.token_id)

    def _apply_delta_checked(self, bk: _TokenBook, ev: _BookEvent) -> tuple[bool, CheckResult | None]:
        assert ev.side is not None and ev.price_units is not None and ev.new_size is not None
        if ev.price_units % bk.tick_units != 0:
            self._invalidate_book(bk, "CORRUPTED_BOOK_STREAM")
            return False, CheckResult(
                status="FAIL",
                code="OFF_TICK_PRICE",
                summary=f"Delta price {ev.price_raw} violates active tick_size ({bk.tick_units / PRICE_SCALE:g}).",
                details={"token_id": ev.token_id, "price": str(ev.price_raw)},
            )
        if not bk.apply_delta_level(ev.side, ev.price_units, ev.prev_size, ev.new_size):
            self._ledger.clear_token(bk.market_id, ev.token_id)
            return False, None
        self._ledger.clamp_level(
            bk.market_id, ev.token_id, ev.side, ev.price_units, ev.new_size, epoch=ev.epoch, seq=ev.seq
        )
        return True, None

    def _drain_pending(self, bk: _TokenBook, token_id: str) -> CheckResult | None:
        gate = bk.gate
        while bk.anchored and not gate.hard_invalidated and gate.last_seq is not None and (gate.last_seq + 1) in gate.pending_events:
            next_seq = gate.last_seq + 1
            seen: dict[tuple[str, int], Decimal] = {}
            for pev in gate.pending_events.pop(next_seq):
                if pev.event_type == "TICK_CHANGE":
                    if pev.tick_units is None:
                        self._invalidate_book(bk, "CORRUPTED_BOOK_STREAM")
                        return CheckResult("FAIL", "MALFORMED_BOOK_EVENT", "TICK_CHANGE event missing new_tick_size.", {"token_id": pev.token_id})
                    bk.tick_units = pev.tick_units
                    continue
                assert pev.side is not None and pev.price_units is not None and pev.new_size is not None
                lkey = (pev.side, pev.price_units)
                if lkey in seen:
                    if seen[lkey] == pev.new_size:
                        continue
                    self._invalidate_book(bk, "CONFLICTING_DUPLICATE_SEQ")
                    return None
                ok, err = self._apply_delta_checked(bk, pev)
                if err is not None or not ok:
                    return err
                seen[lkey] = pev.new_size
            gate.last_seq = next_seq
            gate.level_at_last_seq = seen
        gate.update_gap_reason(bk.anchored)
        return None

    def _on_delta(self, bk: _TokenBook, ev: _BookEvent) -> CheckResult | None:
        if not self._check_seq_contract(bk, ev):
            return None
        if ev.epoch is not None and ev.seq is not None:
            return self._apply_sequenced_delta(bk, ev)
        if not bk.anchored:
            return None
        _, err = self._apply_delta_checked(bk, ev)
        return err

    def _apply_sequenced_delta(self, bk: _TokenBook, ev: _BookEvent) -> CheckResult | None:
        assert ev.epoch is not None and ev.seq is not None
        gate = bk.gate
        tr = gate.record_transition(ev.epoch, explicit_reset=False)
        if tr == "RETIRED_DROP":
            return None
        if tr == "RETIRED_INVALID":
            self._invalidate_book(bk, "RETIRED_EPOCH_REAPPEARED")
            return None
        if tr == "SWITCH":
            self._reset_for_new_epoch(bk, ev.token_id, ev.epoch, ev.seq, "EPOCH_CHANGED_WITHOUT_SNAPSHOT")
            gate.buffer_pending(ev.seq, ev)
            return None
        gate.native_seq_active = True
        gate.max_seen_seq = ev.seq if gate.max_seen_seq is None else max(gate.max_seen_seq, ev.seq)
        if tr == "INITIAL":
            if not gate.buffer_pending(ev.seq, ev):
                self._invalidate_book(bk, "PENDING_BUFFER_OVERFLOW")
            return None
        if gate.hard_invalidated:
            return None
        if not bk.anchored or (gate.last_seq is not None and ev.seq > gate.last_seq + 1):
            if not gate.buffer_pending(ev.seq, ev):
                self._invalidate_book(bk, "PENDING_BUFFER_OVERFLOW")
            return None
        if gate.anchor_seq is not None and ev.seq < gate.anchor_seq:
            return None
        if gate.last_seq is not None and ev.seq < gate.last_seq:
            self._invalidate_book(bk, "SEQUENCE_REGRESSION")
            return None
        return self._commit_in_order_delta(bk, ev)

    def _commit_in_order_delta(self, bk: _TokenBook, ev: _BookEvent) -> CheckResult | None:
        assert ev.side is not None and ev.price_units is not None and ev.new_size is not None and ev.seq is not None
        gate = bk.gate
        lkey = (ev.side, ev.price_units)
        if gate.last_seq == ev.seq:
            if lkey in gate.level_at_last_seq:
                if gate.level_at_last_seq[lkey] == ev.new_size:
                    return None
                self._invalidate_book(bk, "CONFLICTING_DUPLICATE_SEQ")
                return None
            ok, err = self._apply_delta_checked(bk, ev)
            if ok and err is None:
                gate.level_at_last_seq[lkey] = ev.new_size
            return err
        ok, err = self._apply_delta_checked(bk, ev)
        if err is not None or not ok:
            return err
        gate.last_seq = ev.seq
        gate.level_at_last_seq = {lkey: ev.new_size}
        return self._drain_pending(bk, ev.token_id)

    def apply_parsed_event(self, ev: _BookEvent) -> CheckResult | None:
        """Apply a pre-parsed immutable `_BookEvent` through its typed handler."""
        bk = self._resolve_book_for_event(ev.market_id, ev.token_id)
        if ev.event_type == "GAP_RESET" or (ev.gap_reset and ev.event_type != "SNAPSHOT"):
            return self._on_gap_reset(bk, ev)
        if ev.event_type in {"BBO", "BEST_BID_ASK"} or (
            ev.event_type == "DELTA" and ev.seq is None and ev.price_units is None and ev.new_size is None
        ):
            return None
        if ev.event_type == "TICK_CHANGE":
            return self._on_tick_change(bk, ev)
        if ev.event_type == "SNAPSHOT":
            return self._on_snapshot(bk, ev)
        if ev.event_type == "DELTA":
            return self._on_delta(bk, ev)
        raise ValueError(f"Unsupported book event type: {ev.event_type!r}")

    def apply_event(self, event: Mapping[str, Any] | _BookEvent) -> CheckResult | None:
        """Parse and apply a SNAPSHOT, DELTA, TICK_CHANGE, BBO, or GAP_RESET event."""
        with decimal_context():
            if isinstance(event, _BookEvent):
                return self.apply_parsed_event(event)
            tid = str(event.get("token_id") or "").strip() if isinstance(event, Mapping) else ""
            raw_mkt = event.get("market_id") if isinstance(event, Mapping) else None
            ev_mkt = str(raw_mkt).strip() if raw_mkt is not None and str(raw_mkt).strip() else None
            try:
                parsed, err = _parse_book_event(event)
            except (KeyError, ValueError, TypeError) as exc:
                if tid:
                    self._invalidate_book(self._resolve_book_for_event(ev_mkt, tid), "CORRUPTED_BOOK_STREAM")
                return CheckResult(
                    status="FAIL",
                    code="MALFORMED_BOOK_EVENT",
                    summary=f"Malformed book event: {exc}",
                    details={"token_id": tid},
                )
            if err is not None:
                if tid:
                    self._invalidate_book(self._resolve_book_for_event(ev_mkt, tid), "CORRUPTED_BOOK_STREAM")
                return err
            assert parsed is not None
            return self.apply_parsed_event(parsed)

    def _build_ladders(
        self, bk: _TokenBook, side_u: str, lim_u: int | None
    ) -> list[tuple[int, Decimal, Decimal, Decimal]]:
        book_side: BookSide = "ASK" if side_u == "BUY" else "BID"
        raw_map = bk.asks if side_u == "BUY" else bk.bids
        items = sorted(raw_map.items(), key=lambda kv: kv[0], reverse=(side_u == "SELL"))
        levels: list[tuple[int, Decimal, Decimal, Decimal]] = []
        with decimal_context():
            for pu, sz in items:
                if lim_u is not None and ((side_u == "BUY" and pu > lim_u) or (side_u == "SELL" and pu < lim_u)):
                    continue
                conf, unc = self._ledger.totals(bk.market_id, bk.token_id, book_side, pu)
                avail_opt = max(Decimal(0), sz - conf)
                avail_pess = max(Decimal(0), avail_opt - unc)
                levels.append((pu, sz, avail_opt, avail_pess))
        return levels

    def _check_book_ready(
        self, ord_mkt: str | None, token_id: str, order_id: str, side_u: str
    ) -> tuple[_TokenBook | None, CheckResult | None]:
        bk, mkt_err = self._resolve_book_for_order(ord_mkt, token_id)
        if mkt_err is not None:
            return None, mkt_err
        if bk is None or not bk.anchored or bk.gate.hard_invalidated or bk.gate.pending_events or bk.gate.gap_reason is not None:
            reason = bk.gate.gap_reason if bk and bk.gate.gap_reason else "UNANCHORED_BOOK"
            if bk and bk.gate.pending_events and not bk.gate.gap_reason:
                reason = f"SEQUENCE_GAP_PENDING_{min(bk.gate.pending_events)}"
            code = "UNANCHORED_AFTER_SEQ_GAP" if reason.startswith("SEQUENCE_") else reason
            return None, CheckResult(
                status="UNKNOWN",
                code=code,
                summary=f"Order {order_id} cannot be verified: book for {token_id} is unanchored ({reason}).",
                details={"order_id": order_id, "token_id": token_id, "reason": reason},
            )
        if (side_u == "BUY" and not bk.has_asks_known) or (side_u == "SELL" and not bk.has_bids_known):
            return None, CheckResult(
                status="UNKNOWN",
                code="INCOMPLETE_SNAPSHOT_SIDES",
                summary=f"Order {order_id} cannot verify {side_u} depth: latest snapshot omitted opposite side.",
                details={"order_id": order_id, "token_id": token_id, "side": side_u},
            )
        return bk, None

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
        is_maker: bool | None = False,
        fee_unknown_error: CheckResult | None = None,
    ) -> tuple[CheckResult, SimulatedFill | None]:
        """Simulate Taker execution with self-depletion, binary mirroring, and uncertain bounds."""
        with decimal_context():
            side_u = side.strip().upper()
            otype = order_type.strip().upper()
            if side_u not in {"BUY", "SELL"}:
                raise ValueError(f"side must be BUY or SELL (got {side!r})")
            if otype not in {"FAK", "FOK"}:
                raise ValueError(f"order_type must be FAK or FOK (got {order_type!r})")
            if is_maker is True:
                return CheckResult(
                    status="UNKNOWN",
                    code="MAKER_QUEUE_UNMODELED",
                    summary=f"Order {order_id} is marked Maker; passive queue fill probability is out of scope.",
                    details={"order_id": order_id, "token_id": token_id},
                ), None

            ord_mkt = str(market_id).strip() if market_id is not None and str(market_id).strip() else None
            bk, ready_err = self._check_book_ready(ord_mkt, token_id, order_id, side_u)
            if ready_err is not None:
                return ready_err, None
            assert bk is not None

            req_sh = parse_decimal(shares, "shares")
            if req_sh <= 0:
                return CheckResult(
                    status="FAIL",
                    code="INVALID_ORDER_QUANTITY",
                    summary=f"Order {order_id} shares must be positive (got {req_sh}).",
                    details={"order_id": order_id, "shares": str(req_sh)},
                ), None

            lim_u = price_to_units(limit_price) if limit_price is not None else None
            if lim_u is not None and lim_u % bk.tick_units != 0:
                return CheckResult(
                    status="FAIL",
                    code="OFF_TICK_LIMIT_PRICE",
                    summary=f"Order {order_id} limit_price {limit_price} violates active tick_size ({bk.tick_units / PRICE_SCALE:g}).",
                    details={"order_id": order_id, "token_id": token_id, "limit_price": str(limit_price)},
                ), None

            return self._evaluate_depth_interval(
                bk, order_id=order_id, token_id=token_id, side_u=side_u, req_sh=req_sh,
                lim_u=lim_u, otype=otype, fee_rate=fee_rate, fee_exponent=fee_exponent,
                fee_formula=fee_formula, is_maker=is_maker, fee_unknown_error=fee_unknown_error,
            )

    def _evaluate_depth_interval(
        self,
        bk: _TokenBook,
        *,
        order_id: str,
        token_id: str,
        side_u: str,
        req_sh: Decimal,
        lim_u: int | None,
        otype: str,
        fee_rate: str | int | Decimal,
        fee_exponent: int,
        fee_formula: str,
        is_maker: bool | None,
        fee_unknown_error: CheckResult | None,
    ) -> tuple[CheckResult, SimulatedFill | None]:
        book_side: BookSide = "ASK" if side_u == "BUY" else "BID"
        levels = self._build_ladders(bk, side_u, lim_u)
        opt_lad = [(pu, opt_av) for pu, _, opt_av, _ in levels if opt_av > 0]
        pess_lad = [(pu, pess_av) for pu, _, _, pess_av in levels if pess_av > 0]
        compute_fee = fee_unknown_error is None
        fill_opt, slices_opt = match_taker_order(
            opt_lad, order_id=order_id, token_id=token_id, side=side_u, requested_shares=req_sh,
            order_type=otype, fee_rate=fee_rate, fee_exponent=fee_exponent, fee_formula=fee_formula,
            compute_fee=compute_fee,
        )
        fill_pess, slices_pess = match_taker_order(
            pess_lad, order_id=order_id, token_id=token_id, side=side_u, requested_shares=req_sh,
            order_type=otype, fee_rate=fee_rate, fee_exponent=fee_exponent, fee_formula=fee_formula,
            compute_fee=compute_fee,
        )
        cross_ok = self._ledger.record_order_token(bk.market_id, token_id)
        role_uncertain = (not cross_ok) or (is_maker is None)
        guaranteed_exec = (not role_uncertain) and not (otype == "FOK" and fill_pess.filled_shares < req_sh)

        level_deltas: list[tuple[int, Decimal, Decimal]] = []
        opt_prefix = Decimal(0)
        pess_prefix = Decimal(0)
        for pu, sz, opt_av, pess_av in levels:
            old_conf = sz - opt_av
            old_unc = opt_av - pess_av
            max_spill = max(Decimal(0), req_sh - pess_prefix) if fill_opt.filled_shares > 0 else Decimal(0)
            min_spill = max(Decimal(0), req_sh - opt_prefix) if guaranteed_exec else Decimal(0)
            c_lo = min(sz, old_conf + min_spill)
            c_hi = min(sz, old_conf + old_unc + max_spill)
            add_conf = max(Decimal(0), c_lo - old_conf)
            target_unc = max(Decimal(0), c_hi - c_lo)
            level_deltas.append((pu, add_conf, target_unc))
            opt_prefix += opt_av
            pess_prefix += pess_av

        self._ledger.record_interval_depletion(
            bk.market_id, token_id, book_side, level_deltas,
            origin_epoch=bk.gate.active_epoch, origin_seq=bk.gate.last_seq,
        )

        if not cross_ok:
            return CheckResult(
                status="UNKNOWN",
                code="UNVERIFIED_CROSS_OUTCOME_LIQUIDITY",
                summary=f"Order {order_id} trades another token in market {bk.market_id} without explicit binary pairing.",
                details={"order_id": order_id, "market_id": bk.market_id, "token_id": token_id},
            ), None

        if is_maker is None:
            return CheckResult(
                status="UNKNOWN",
                code="AMBIGUOUS_LIQUIDITY_ROLE",
                summary=f"Order {order_id} lacks trader_side/is_maker; refusing to assume Taker depletion (pass --default-role taker).",
                details={"order_id": order_id, "token_id": token_id},
            ), None

        if slices_opt != slices_pess:
            return CheckResult(
                status="UNKNOWN",
                code="PRIOR_UNCERTAIN_LIQUIDITY_DEPLETION",
                summary=(
                    f"Order {order_id} execution depends on prior uncertain liquidity depletion "
                    f"(filled shares in [{fill_pess.filled_shares}, {fill_opt.filled_shares}])."
                ),
                details={
                    "order_id": order_id,
                    "optimistic_filled": str(fill_opt.filled_shares),
                    "pessimistic_filled": str(fill_pess.filled_shares),
                    "optimistic_vwap": str(fill_opt.vwap) if fill_opt.vwap is not None else None,
                    "pessimistic_vwap": str(fill_pess.vwap) if fill_pess.vwap is not None else None,
                },
            ), None

        if fill_opt.filled_shares < req_sh:
            code = "FOK_REJECTED_INSUFFICIENT_DEPTH" if otype == "FOK" else "BOOK_EXECUTION_OK"
            return CheckResult(
                status="PASS",
                code=code,
                summary=f"Order {order_id} {fill_opt.status}: filled {fill_opt.filled_shares}/{req_sh} shares.",
                details=fill_opt.to_dict(),
            ), fill_opt

        if fee_unknown_error is not None:
            return fee_unknown_error, None
        return CheckResult(
            status="PASS",
            code="BOOK_EXECUTION_OK",
            summary=f"Order {order_id} {fill_opt.status}: filled {fill_opt.filled_shares}/{req_sh} shares (fee=${fill_opt.fee_usdc:.5f}).",
            details=fill_opt.to_dict(),
        ), fill_opt


def _extract_order_clock_ns(order: Mapping[str, Any]) -> int | None:
    from ._resources import parse_timestamp_ns

    for key in ("arrival_ts_ns", "timestamp_ns", "recv_ts_ns", "decision_ts_ns"):
        val = order.get(key)
        if val is not None and val != "":
            ns_val, res = parse_timestamp_ns(val, key)
            if res not in {"ns", "iso_s", "iso_subsec"} or ns_val < MIN_EPOCH_NS:
                raise ValueError(f"{key} must be a UTC nanosecond timestamp (got {val!r})")
            return ns_val
    return None


def _run_scenario_orders(
    verifier: OrderBookVerifier, orders: list[dict[str, Any]], fee_rate: str
) -> tuple[CheckResult, list[SimulatedFill]]:
    fills: list[SimulatedFill] = []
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
    return CheckResult(
        status="PASS",
        code="BOOK_SCENARIO_OK",
        summary=f"Verified {len(fills)} order(s) against L2 book scenario.",
        details={"fills": [f.to_dict() for f in fills]},
    ), fills


def check_book_scenario(
    *,
    events: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    tick_size: str = "0.01",
    fee_rate: str = "0.05",
) -> tuple[CheckResult, list[SimulatedFill]]:
    """Replay L2 book events chronologically and evaluate candidate orders."""
    with decimal_context():
        verifier = OrderBookVerifier(default_tick_size=tick_size)
        parsed_evs: list[tuple[int | None, int, _BookEvent]] = []
        for idx, raw_ev in enumerate(events):
            pev, err = _parse_book_event(raw_ev)
            if err is not None:
                return err, []
            assert pev is not None
            parsed_evs.append((pev.recv_ts_ns, idx, pev))

        try:
            od_clocks = [_extract_order_clock_ns(od) for od in orders]
        except ValueError as exc:
            return CheckResult(status="FAIL", code="INVALID_ORDER_CLOCK", summary=str(exc)), []

        any_clock = any(c is not None for c, _, _ in parsed_evs) or any(c is not None for c in od_clocks)
        if not any_clock:
            for _, _, pev in parsed_evs:
                err = verifier.apply_parsed_event(pev)
                if err is not None:
                    return err, []
            return _run_scenario_orders(verifier, orders, fee_rate)

        if any(c is None for c, _, _ in parsed_evs):
            return CheckResult(
                status="UNKNOWN", code="MISSING_BOOK_EVENT_CLOCK",
                summary="Mixed timed/untimed book scenario rejected; every event requires recv_ts_ns or timestamp_ns.",
            ), []
        if any(c is None for c in od_clocks):
            return CheckResult(
                status="UNKNOWN", code="MISSING_ORDER_CLOCK",
                summary="Timed book scenario requires every order to carry timestamp_ns, recv_ts_ns, or decision_ts_ns.",
            ), []

        parsed_evs.sort(key=lambda x: (int(x[0] or 0), x[1]))
        od_stream = sorted(((int(od_clocks[i] or 0), i, orders[i]) for i in range(len(orders))), key=lambda x: (x[0], x[1]))
        ei = 0
        fills: list[SimulatedFill] = []
        for od_ts, _, od in od_stream:
            while ei < len(parsed_evs) and int(parsed_evs[ei][0] or 0) <= od_ts:
                err = verifier.apply_parsed_event(parsed_evs[ei][2])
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
        return CheckResult(
            status="PASS",
            code="BOOK_SCENARIO_OK",
            summary=f"Chronologically replayed {ei}/{len(events)} book events across {len(fills)} order(s).",
            details={"fills": [f.to_dict() for f in fills]},
        ), fills
