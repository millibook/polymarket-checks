"""Orthogonal L2 order-book state components: sequence gate, visible book, consumption ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from ._matching import PRICE_SCALE, SHARE_QUANT
from ._resources import decimal_context
from ._types import _BookEvent

MAX_PENDING_EVENTS = 20_000
BookSide = Literal["BID", "ASK"]


@dataclass(slots=True)
class _SequenceGate:
    """Tracks `(epoch, seq)` dependencies, retired epochs, and bounded out-of-order buffers."""

    active_epoch: str | None = None
    active_epoch_explicit_reset: bool = False
    retired_epochs: set[str] = field(default_factory=set)
    native_seq_active: bool = False
    anchor_seq: int | None = None
    last_seq: int | None = None
    max_seen_seq: int | None = None
    pending_events: dict[int, list[_BookEvent]] = field(default_factory=dict)
    level_at_last_seq: dict[tuple[str, int], Decimal] = field(default_factory=dict)
    hard_invalidated: bool = False
    gap_reason: str | None = None

    def clear_buffers(self) -> None:
        self.pending_events.clear()
        self.level_at_last_seq.clear()

    def buffer_pending(self, seq: int, event: _BookEvent) -> bool:
        """Buffer an out-of-order event; returns False if buffer cap was exceeded."""
        total = sum(len(v) for v in self.pending_events.values())
        if total >= MAX_PENDING_EVENTS:
            return False
        self.pending_events.setdefault(seq, []).append(event)
        if self.gap_reason is None and self.last_seq is not None:
            self.gap_reason = f"SEQUENCE_GAP_{self.last_seq}_TO_{seq}"
        return True

    def update_gap_reason(self, anchored: bool) -> None:
        if not anchored or self.hard_invalidated:
            return
        if self.pending_events and self.last_seq is not None:
            self.gap_reason = f"SEQUENCE_GAP_{self.last_seq}_TO_{min(self.pending_events)}"
        else:
            self.gap_reason = None

    def record_transition(
        self, new_epoch: str, *, explicit_reset: bool
    ) -> Literal["INITIAL", "SAME", "SWITCH", "RETIRED_DROP", "RETIRED_INVALID"]:
        """Evaluate epoch transitions without allowing retired epochs to resurrect old depth."""
        if self.active_epoch is None:
            self.active_epoch = new_epoch
            self.active_epoch_explicit_reset = explicit_reset
            return "INITIAL"
        if new_epoch == self.active_epoch:
            if explicit_reset:
                self.active_epoch_explicit_reset = True
            return "SAME"
        if new_epoch in self.retired_epochs:
            return "RETIRED_DROP" if self.active_epoch_explicit_reset else "RETIRED_INVALID"
        self.retired_epochs.add(self.active_epoch)
        self.active_epoch = new_epoch
        self.active_epoch_explicit_reset = explicit_reset
        return "SWITCH"


@dataclass(slots=True)
class _TokenBook:
    """Single-token physical visible order book (never merges opposite-side resting quotes)."""

    market_id: str | None
    token_id: str
    tick_units: int
    anchored: bool = False
    has_bids_known: bool = False
    has_asks_known: bool = False
    bids: dict[int, Decimal] = field(default_factory=dict)
    asks: dict[int, Decimal] = field(default_factory=dict)
    gate: _SequenceGate = field(default_factory=_SequenceGate)

    def invalidate(self, reason: str, *, clear_pending: bool = True) -> None:
        self.anchored = False
        self.has_bids_known = False
        self.has_asks_known = False
        self.gate.hard_invalidated = True
        self.gate.gap_reason = reason
        self.bids.clear()
        self.asks.clear()
        self.gate.level_at_last_seq.clear()
        if clear_pending:
            self.gate.pending_events.clear()

    def apply_delta_level(
        self, side: BookSide, px_u: int, prev_size: Decimal | None, new_size: Decimal
    ) -> bool:
        """Apply one validated delta level; returns False on prev_size conflict."""
        with decimal_context():
            levels = self.bids if side == "BID" else self.asks
            cur_sz = levels.get(px_u, Decimal(0))
            if prev_size is not None and abs(cur_sz - prev_size) > SHARE_QUANT:
                self.invalidate("PREV_SIZE_CONFLICT")
                return False
            if new_size <= 0:
                levels.pop(px_u, None)
            else:
                levels[px_u] = new_size
            return True


@dataclass(slots=True)
class _ConsumptionEntry:
    amount: Decimal
    origin_epoch: str | None
    origin_seq: int | None
    uncertain: bool


def _mirror_side(side: BookSide) -> BookSide:
    return "BID" if side == "ASK" else "ASK"


def _can_clamp_entry(entry: _ConsumptionEntry, epoch: str | None, seq: int | None) -> bool:
    """Only clamp consumption entries whose origin sequence is not ahead of the incoming frame."""
    if entry.origin_epoch is None or epoch is None:
        return True
    if entry.origin_epoch != epoch:
        return True
    if entry.origin_seq is None or seq is None:
        return True
    return seq >= entry.origin_seq


class _ConsumptionLedger:
    """Tracks confirmed and uncertain depletion across explicitly paired binary markets."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str | None, str, BookSide, int], list[_ConsumptionEntry]] = {}
        self._binary_pairs: dict[str, tuple[str, str]] = {}
        self._conflicted_markets: set[str] = set()
        self._ordered_tokens_by_market: dict[str, set[str]] = {}
        self._unscoped_ordered_tokens: set[str] = set()

    def register_binary_pair(self, market_id: str, token_a: str, token_b: str) -> None:
        """Register explicit binary outcome pairing and mirror any prior single-side depletion."""
        mkt = market_id.strip()
        ta, tb = token_a.strip(), token_b.strip()
        if not mkt or not ta or not tb or ta == tb:
            self._conflicted_markets.add(mkt)
            return
        canon = (ta, tb) if ta < tb else (tb, ta)
        existing = self._binary_pairs.get(mkt)
        if existing is not None:
            if existing != canon:
                self._conflicted_markets.add(mkt)
            return
        self._binary_pairs[mkt] = canon
        self._project_prior_entries(mkt, ta, tb)

    def _project_prior_entries(self, market_id: str, token_a: str, token_b: str) -> None:
        snapshot = list(self._entries.items())
        for (mkt, tok, side, px_u), elist in snapshot:
            if mkt != market_id or tok not in (token_a, token_b):
                continue
            other = token_b if tok == token_a else token_a
            m_key = (market_id, other, _mirror_side(side), PRICE_SCALE - px_u)
            dest = self._entries.setdefault(m_key, [])
            for entry in elist:
                dest.append(
                    _ConsumptionEntry(
                        amount=entry.amount,
                        origin_epoch=entry.origin_epoch,
                        origin_seq=entry.origin_seq,
                        uncertain=entry.uncertain,
                    )
                )

    def migrate_unscoped_token(self, token_id: str, market_id: str) -> None:
        """Promote unscoped `(None, token_id)` consumption and order history when market_id binds."""
        unscoped_keys = [k for k in self._entries if k[0] is None and k[1] == token_id]
        pair = None if market_id in self._conflicted_markets else self._binary_pairs.get(market_id)
        for key in unscoped_keys:
            _, _, side, px_u = key
            moved = self._entries.pop(key)
            dest = self._entries.setdefault((market_id, token_id, side, px_u), [])
            dest.extend(moved)
            if pair is not None and token_id in pair:
                other = pair[1] if token_id == pair[0] else pair[0]
                m_dest = self._entries.setdefault((market_id, other, _mirror_side(side), PRICE_SCALE - px_u), [])
                for entry in moved:
                    m_dest.append(
                        _ConsumptionEntry(
                            amount=entry.amount,
                            origin_epoch=entry.origin_epoch,
                            origin_seq=entry.origin_seq,
                            uncertain=entry.uncertain,
                        )
                    )
        if token_id in self._unscoped_ordered_tokens:
            self._unscoped_ordered_tokens.discard(token_id)
            self._ordered_tokens_by_market.setdefault(market_id, set()).add(token_id)

    def record_order_token(self, market_id: str | None, token_id: str) -> bool:
        """Return False if multiple outcomes in one market lack explicit binary pairing."""
        if market_id is None:
            self._unscoped_ordered_tokens.add(token_id)
            return True
        toks = self._ordered_tokens_by_market.setdefault(market_id, set())
        toks.add(token_id)
        if len(toks) <= 1:
            return True
        if market_id in self._conflicted_markets:
            return False
        pair = self._binary_pairs.get(market_id)
        return pair is not None and toks.issubset(pair)

    def totals(self, market_id: str | None, token_id: str, side: BookSide, px_u: int) -> tuple[Decimal, Decimal]:
        """Return `(confirmed_consumed, uncertain_consumed)` for one resting level."""
        elist = self._entries.get((market_id, token_id, side, px_u))
        if not elist:
            return Decimal(0), Decimal(0)
        with decimal_context():
            confirmed = Decimal(0)
            uncertain = Decimal(0)
            for entry in elist:
                if entry.uncertain:
                    uncertain += entry.amount
                else:
                    confirmed += entry.amount
            return confirmed, uncertain

    def record_interval_depletion(
        self,
        market_id: str | None,
        token_id: str,
        side: BookSide,
        level_deltas: list[tuple[int, Decimal, Decimal]],
        *,
        origin_epoch: str | None,
        origin_seq: int | None,
    ) -> None:
        """Propagate monotone `(add_confirmed, target_uncertain)` bounds across self and mirror side."""
        if not level_deltas:
            return
        targets: list[tuple[str, BookSide, bool]] = [(token_id, side, False)]
        if market_id is not None and market_id not in self._conflicted_markets:
            pair = self._binary_pairs.get(market_id)
            if pair is not None and token_id in pair:
                other = pair[1] if token_id == pair[0] else pair[0]
                targets.append((other, _mirror_side(side), True))
        with decimal_context():
            for px_u, add_confirmed, target_uncertain in level_deltas:
                for tgt_tok, tgt_side, mirror_px in targets:
                    tgt_px = PRICE_SCALE - px_u if mirror_px else px_u
                    key = (market_id, tgt_tok, tgt_side, tgt_px)
                    elist = self._entries.get(key)
                    if add_confirmed > 0:
                        if elist:
                            rem = add_confirmed
                            kept: list[_ConsumptionEntry] = []
                            for entry in elist:
                                if entry.uncertain and rem > 0:
                                    cut = min(entry.amount, rem)
                                    entry.amount -= cut
                                    rem -= cut
                                if entry.amount > 0:
                                    kept.append(entry)
                            elist = kept
                            if elist:
                                self._entries[key] = elist
                            else:
                                self._entries.pop(key, None)
                                elist = None
                        if elist is None:
                            elist = []
                            self._entries[key] = elist
                        elist.append(
                            _ConsumptionEntry(
                                amount=add_confirmed,
                                origin_epoch=origin_epoch,
                                origin_seq=origin_seq,
                                uncertain=False,
                            )
                        )
                    cur_unc = sum((e.amount for e in (elist or ()) if e.uncertain), Decimal(0))
                    if target_uncertain > cur_unc:
                        if elist is None:
                            elist = []
                            self._entries[key] = elist
                        elist.append(
                            _ConsumptionEntry(
                                amount=target_uncertain - cur_unc,
                                origin_epoch=origin_epoch,
                                origin_seq=origin_seq,
                                uncertain=True,
                            )
                        )
                    elif elist and cur_unc > target_uncertain:
                        drop = cur_unc - target_uncertain
                        kept_u: list[_ConsumptionEntry] = []
                        for entry in elist:
                            if entry.uncertain and drop > 0:
                                cut = min(entry.amount, drop)
                                entry.amount -= cut
                                drop -= cut
                            if entry.amount > 0:
                                kept_u.append(entry)
                        if kept_u:
                            self._entries[key] = kept_u
                        else:
                            self._entries.pop(key, None)

    def clear_token(self, market_id: str | None, token_id: str) -> None:
        """Drop depletion entries owned by `(market_id, token_id)` after reset/invalidation."""
        drop_keys = [k for k in self._entries if k[0] == market_id and k[1] == token_id]
        for k in drop_keys:
            self._entries.pop(k, None)

    def clamp_level(
        self,
        market_id: str | None,
        token_id: str,
        side: BookSide,
        px_u: int,
        new_sz: Decimal,
        *,
        epoch: str | None,
        seq: int | None,
    ) -> None:
        """Clamp eligible entries to `new_sz` without wiping newer cross-side fills on stale frames."""
        key = (market_id, token_id, side, px_u)
        elist = self._entries.get(key)
        if not elist:
            return
        with decimal_context():
            kept_future: list[_ConsumptionEntry] = []
            eligible: list[_ConsumptionEntry] = []
            for entry in elist:
                if _can_clamp_entry(entry, epoch, seq):
                    eligible.append(entry)
                else:
                    kept_future.append(entry)
            if not eligible:
                return
            if new_sz <= 0:
                if kept_future:
                    self._entries[key] = kept_future
                else:
                    self._entries.pop(key, None)
                return
            budget_c = new_sz
            clamped: list[_ConsumptionEntry] = []
            for entry in eligible:
                if not entry.uncertain:
                    amt = min(entry.amount, budget_c)
                    if amt > 0:
                        budget_c -= amt
                        entry.amount = amt
                        clamped.append(entry)
            budget_u = max(Decimal(0), budget_c)
            for entry in eligible:
                if entry.uncertain:
                    amt = min(entry.amount, budget_u)
                    if amt > 0:
                        budget_u -= amt
                        entry.amount = amt
                        clamped.append(entry)
            combined = kept_future + clamped
            if combined:
                self._entries[key] = combined
            else:
                self._entries.pop(key, None)

    def reconcile_snapshot(
        self,
        market_id: str | None,
        token_id: str,
        side: BookSide,
        new_levels: dict[int, Decimal],
        *,
        epoch: str | None,
        seq: int | None,
    ) -> None:
        """Clamp every tracked level for `(market_id, token_id, side)` against a fresh snapshot."""
        keys = [k for k in self._entries if k[0] == market_id and k[1] == token_id and k[2] == side]
        for _, _, _, px_u in keys:
            self.clamp_level(
                market_id, token_id, side, px_u, new_levels.get(px_u, Decimal(0)), epoch=epoch, seq=seq
            )
