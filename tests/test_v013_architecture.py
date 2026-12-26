"""Comprehensive v0.1.3 architecture, sandbox, parity, probe, and usability tests."""

from __future__ import annotations

import copy
import decimal
import importlib.util
import json
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

import polymarket_checks as pmc
from polymarket_checks.book import OrderBookVerifier
from polymarket_checks.clocks import check_clock_causality
from polymarket_checks.fees import check_fee
from polymarket_checks.inputs import _parse_book_event

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_probe():
    spec = importlib.util.spec_from_file_location("probe_upstream", REPO_ROOT / "scripts" / "probe_upstream.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _has_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


class V013ArchitectureAndRegressionTest(unittest.TestCase):
    def test_public_api_surface_exact_30_symbols_and_no_input_mutation(self) -> None:
        self.assertEqual(len(pmc.__all__), 30)
        rows = [
            {
                "order_id": "r1",
                "domain": "crypto_updown",
                "asset": "BTC",
                "period": "5m",
                "trade_time": "2026-12-18T12:00:00Z",
                "side": "BUY",
                "trader_side": "TAKER",
                "shares": "100",
                "price": "0.50",
                "claimed_fee": "1.25000",
            }
        ]
        snap = copy.deepcopy(rows)
        rep = pmc.check_trades(rows, requested_latency_ms=None)
        self.assertEqual(rows, snap)
        self.assertTrue(rep.passed())

    def test_decimal_sandbox_frozen_ledger_and_exact_rate_formatting(self) -> None:
        # Mutating returned ledger must never affect subsequent lookups.
        ledger = pmc.load_polymarket_ledger()
        ledger["fee_rules"][0]["rate"] = "0.99"
        rule = pmc.lookup_fee_rule("2026-08-14T00:03:00Z", "crypto_updown_short", asset="BTC", period="5m")
        assert rule is not None
        self.assertEqual(rule["rate"], "0.07")
        rule["rate"] = "0.88"
        rule2 = pmc.lookup_fee_rule("2026-08-14T00:03:00Z", "crypto_updown_short", asset="BTC", period="5m")
        assert rule2 is not None
        self.assertEqual(rule2["rate"], "0.07")

        # Host decimal context prec=2 and ROUND_FLOOR must not corrupt calculations.
        with decimal.localcontext() as ctx:
            ctx.prec = 2
            ctx.rounding = decimal.ROUND_FLOOR
            res = check_fee(
                shares="100",
                price="0.50",
                claimed_fee="0.62500",
                trade_time="2026-12-18T12:00:00Z",
                explicit_rate="0.025",
            )
            self.assertEqual(res.status, "PASS")
            self.assertEqual(res.details["expected_rate"], "0.025")
            self.assertEqual(res.details["expected_fee"], "0.62500")
            self.assertIn("rate=0.025", res.summary)

    def test_honest_liquidity_role_and_domain_separation(self) -> None:
        # Missing role on non-zero fee-bearing market:
        base = {
            "trade_id": "t1", "asset": "BTC", "period": "5m",
            "trade_time": "2026-12-18T12:00:00Z", "side": "BUY", "shares": "100", "price": "0.50",
        }
        r_amb_t = pmc.check_trades([{**base, "claimed_fee": "1.25000"}], requested_latency_ms=None)
        self.assertEqual(r_amb_t.results[0].code, "AMBIGUOUS_LIQUIDITY_ROLE")
        self.assertFalse(r_amb_t.passed())

        r_amb_m = pmc.check_trades([{**base, "claimed_fee": "0.00000"}], requested_latency_ms=None)
        self.assertEqual(r_amb_m.results[0].code, "AMBIGUOUS_LIQUIDITY_ROLE")

        r_both_bad = pmc.check_trades([{**base, "claimed_fee": "0.25000"}], requested_latency_ms=None)
        self.assertEqual((r_both_bad.results[0].status, r_both_bad.results[0].code), ("FAIL", "HISTORICAL_FEE_MISMATCH"))

        # Fee-free geopolitics matches both roles (0 == 0) -> PASS cleanly even without role.
        r_free = pmc.check_trades(
            [{"category": "geopolitics", "trade_time": "2026-12-18T12:00:00Z", "side": "BUY", "shares": "100", "price": "0.50", "claimed_fee": "0.00000"}],
            requested_latency_ms=None,
        )
        self.assertEqual((r_free.results[0].status, r_free.results[0].code), ("PASS", "FEE_OK"))

        # Conflicting trader_side and is_maker fails input validity.
        r_conf = pmc.check_trades([{**base, "trader_side": "MAKER", "is_maker": False, "claimed_fee": "0"}], requested_latency_ms=None)
        self.assertEqual(r_conf.results[0].code, "CONFLICTING_LIQUIDITY_ROLE")

        # domain="sports" must never default to crypto_updown 5m TWAP.
        r_sports = pmc.check_trades(
            [{"domain": "sports", "timestamp": 1797629541045, "claimed_formula": "chainlink_twap"}],
            requested_latency_ms=None,
        )
        self.assertEqual((r_sports.results[0].status, r_sports.results[0].code), ("UNKNOWN", "UNMODELED_SETTLEMENT_REGIME"))
        self.assertFalse(r_sports.passed(strict=True, require=["settlement"]))

        # Identity without token_id must return UNKNOWN and not count as verified.
        r_id = pmc.check_trades(
            [{"outcomes": '["Up","Down"]', "clobTokenIds": '["111","222"]', "target_outcome": "Up"}],
            requested_latency_ms=None,
        )
        self.assertEqual((r_id.results[0].status, r_id.results[0].code), ("UNKNOWN", "MISSING_CLAIMED_ASSET_ID"))
        self.assertEqual(r_id.verified_trading_checks, 0)
        self.assertFalse(r_id.passed())

        # executed_at works for fee era lookup, NOT as decision_ts_ns for L2 latency.
        r_exec = pmc.check_trades(
            [{
                "executed_at": "2026-12-18T12:00:00Z", "asset": "BTC", "period": "5m",
                "token_id": "T", "side": "BUY", "trader_side": "TAKER", "shares": "10", "price": "0.50", "claimed_fee": "0.12500",
            }],
            book_events=[{"type": "SNAPSHOT", "token_id": "T", "recv_ts_ns": 1_797_595_200_000_000_000, "bids": [], "asks": [["0.50", "50"]]}],
            requested_latency_ms=205,
        )
        codes = {r.code for r in r_exec.results}
        self.assertIn("FEE_OK", codes)
        self.assertIn("MISSING_DECISION_CLOCK_FOR_L2", codes)

    def test_clock_bucket_semantics_and_missing_resolved_ts(self) -> None:
        # uses_settlement_label=True without resolved_ts_ms -> UNKNOWN (never FAIL).
        c_res = check_clock_causality(decision_ts_ns=1_797_629_541_045_000_000, uses_settlement_label=True, resolved_ts_ms=None)
        self.assertEqual((c_res.status, c_res.code), ("UNKNOWN", "MISSING_RESOLUTION_TIMESTAMP"))

        # Closed 1s bucket with exchange_ts_ms inside [ts_s, ts_s+1s) must PASS at bucket close (0 false positives).
        t0 = 1_797_552_000_000_000_000
        c_closed = check_clock_causality(
            decision_ts_ns=t0 + 1_000_000_000,
            clock_source="OBSERVED",
            recv_ts_ns=t0,
            exchange_ts_ms=t0 // 1_000_000 + 998,
            bucket_start_ns=t0,
            bucket_width_ns=1_000_000_000,
        )
        self.assertEqual((c_closed.status, c_closed.code), ("PASS", "CLOCK_OK"))

        # Unclosed bucket read at ts_s (even when exchange_ts_ms is within first 5ms) must FAIL.
        c_open = check_clock_causality(
            decision_ts_ns=t0,
            clock_source="OBSERVED",
            recv_ts_ns=t0,
            exchange_ts_ms=t0 // 1_000_000 + 2,
            bucket_start_ns=t0,
            bucket_width_ns=1_000_000_000,
        )
        self.assertEqual((c_open.status, c_open.code), ("FAIL", "UNCLOSED_BUCKET_LOOKAHEAD"))

    def test_book_state_machine_epoch_gap_side_binary_mirror_and_uncertain_interval(self) -> None:
        t0 = 1_797_629_400_000_000_000
        # 1. Retired epoch A cannot resurrect emptied epoch B book.
        v = OrderBookVerifier()
        v.apply_event({"type": "SNAPSHOT", "token_id": "T1", "epoch": "epA", "seq": 1, "asks": [["0.50", "100"]], "bids": [["0.49", "100"]]})
        v.apply_event({"type": "SNAPSHOT", "token_id": "T1", "epoch": "epB", "seq": 1, "asks": [], "bids": [["0.49", "100"]]})
        v.apply_event({"type": "SNAPSHOT", "token_id": "T1", "epoch": "epA", "seq": 2, "asks": [["0.50", "100"]], "bids": [["0.49", "100"]]})
        r_ep, _ = v.execute_order(order_id="e1", token_id="T1", side="BUY", shares="10")
        self.assertEqual((r_ep.status, r_ep.code), ("UNKNOWN", "RETIRED_EPOCH_REAPPEARED"))

        # 2. BBO with gap_reset=True must clear book (never ignored).
        vb = OrderBookVerifier()
        vb.apply_event({"type": "SNAPSHOT", "token_id": "T", "epoch": "e1", "seq": 1, "asks": [["0.50", "100"]], "bids": [["0.49", "100"]]})
        vb.apply_event({"type": "BBO", "token_id": "T", "epoch": "e1", "seq": 2, "gap_reset": True})
        r_bbo, _ = vb.execute_order(order_id="b1", token_id="T", side="BUY", shares="10")
        self.assertEqual((r_bbo.status, r_bbo.code), ("UNKNOWN", "GAP_RESET"))

        # 3. Sequenced TICK_CHANGE seq=2 drains buffered DELTA seq=3 cleanly.
        vt = OrderBookVerifier(default_tick_size="0.01")
        vt.apply_event({"type": "SNAPSHOT", "token_id": "T", "epoch": "e1", "seq": 1, "asks": [["0.52", "50"]], "bids": [["0.50", "50"]]})
        vt.apply_event({"type": "DELTA", "token_id": "T", "epoch": "e1", "seq": 3, "side": "ASK", "price": "0.515", "new_size": "80"})
        vt.apply_event({"type": "TICK_CHANGE", "token_id": "T", "epoch": "e1", "seq": 2, "new_tick_size": "0.001"})
        r_tk, f_tk = vt.execute_order(order_id="tk1", token_id="T", side="BUY", shares="50", limit_price="0.515")
        self.assertEqual(r_tk.status, "PASS")
        assert f_tk is not None
        self.assertEqual(f_tk.vwap, Decimal("0.515000"))

        # 4. Snapshot omitting `asks` returns UNKNOWN INCOMPLETE_SNAPSHOT_SIDES (not FAIL).
        vs = OrderBookVerifier()
        vs.apply_event({"type": "SNAPSHOT", "token_id": "T", "bids": [["0.49", "100"]]})
        r_side, _ = vs.execute_order(order_id="s1", token_id="T", side="BUY", shares="10")
        self.assertEqual((r_side.status, r_side.code), ("UNKNOWN", "INCOMPLETE_SNAPSHOT_SIDES"))

        # 5. Stream FAIL event invalidates book AND sets coverage.l2_execution = FAIL.
        orders = [{"order_id": "o1", "token_id": "T", "side": "BUY", "trader_side": "TAKER", "shares": "10", "price": "0.50", "decision_ts_ns": str(t0 + 200), "explicit_rate": "0.05"}]
        bad_evs = [
            {"type": "SNAPSHOT", "token_id": "T", "recv_ts_ns": t0, "asks": [["0.50", "100"]], "bids": [["0.49", "100"]]},
            {"type": "DELTA", "token_id": "T", "side": "X", "price": "0.50", "new_size": "0", "recv_ts_ns": t0 + 100},
        ]
        r_bad = pmc.check_trades(orders, book_events=bad_evs, requested_latency_ms=0)
        self.assertEqual(r_bad.metadata["coverage"]["l2_execution"]["status"], "FAIL")
        self.assertNotIn("BOOK_EXECUTION_OK", [r.code for r in r_bad.results])

        # 6. Explicit binary pair shares liquidity across UP ASK 0.95 & DOWN BID 0.05, and origin_seq resists stale cross-side frame.
        vm = OrderBookVerifier()
        vm.apply_event({"market_id": "M", "token_id": "UP", "type": "SNAPSHOT", "epoch": "e", "seq": 10, "asks": [["0.95", "1932.01"]], "bids": []})
        vm.apply_event({"market_id": "M", "token_id": "DN", "type": "SNAPSHOT", "epoch": "e", "seq": 10, "asks": [], "bids": [["0.05", "1932.01"]]})
        # Consume BEFORE registering binary pair -> must still project retroactively upon registration!
        rm1, fm1 = vm.execute_order(order_id="m1", market_id="M", token_id="UP", side="BUY", shares="1500", limit_price="0.95", order_type="FOK")
        self.assertEqual(rm1.status, "PASS")
        assert fm1 is not None and fm1.filled_shares == Decimal("1500")
        vm.register_binary_pair("M", "UP", "DN")
        # Stale frame on DN with seq=9 (< origin_seq=10) must NOT wipe the projected depletion!
        vm.apply_event({"market_id": "M", "token_id": "DN", "type": "SNAPSHOT", "epoch": "e", "seq": 9, "asks": [], "bids": [["0.05", "1932.01"]]})
        rm2, fm2 = vm.execute_order(order_id="m2", market_id="M", token_id="DN", side="SELL", shares="1500", limit_price="0.05", order_type="FOK")
        assert fm2 is not None and fm2.filled_shares == Decimal(0)
        self.assertEqual(rm2.code, "FOK_REJECTED_INSUFFICIENT_DEPTH")

        # 7. Unpaired cross-token orders in same market return UNKNOWN.
        vu = OrderBookVerifier()
        vu.apply_event({"market_id": "M2", "token_id": "A", "type": "SNAPSHOT", "asks": [["0.50", "100"]], "bids": []})
        vu.apply_event({"market_id": "M2", "token_id": "B", "type": "SNAPSHOT", "asks": [], "bids": [["0.50", "100"]]})
        self.assertEqual(vu.execute_order(order_id="u1", market_id="M2", token_id="A", side="BUY", shares="10")[0].status, "PASS")
        ru2, _ = vu.execute_order(order_id="u2", market_id="M2", token_id="B", side="SELL", shares="10")
        self.assertEqual((ru2.status, ru2.code), ("UNKNOWN", "UNVERIFIED_CROSS_OUTCOME_LIQUIDITY"))

        # 8. Prior UNKNOWN role order creates uncertain_consumed interval:
        # 100 sh book -> q0 (60 unknown, unc=60) -> q1 (50 FOK hits interval [40,50], unc+=50 -> cap 100)
        # -> q3 (110 FOK fails even with unc=0); and fresh 100 sh book: 60 unknown -> 30 PASS (<=40) -> 80 FAIL!
        vi = OrderBookVerifier()
        vi.apply_event({"market_id": "M3", "token_id": "T", "type": "SNAPSHOT", "asks": [["0.50", "100"]], "bids": []})
        self.assertEqual(vi.execute_order(order_id="q0", token_id="T", side="BUY", shares="60", is_maker=None, market_id="M3")[0].code, "AMBIGUOUS_LIQUIDITY_ROLE")
        self.assertEqual(vi.execute_order(order_id="q1", token_id="T", side="BUY", shares="50", order_type="FOK", market_id="M3")[0].code, "PRIOR_UNCERTAIN_LIQUIDITY_DEPLETION")
        self.assertEqual(vi.execute_order(order_id="q_over", token_id="T", side="BUY", shares="110", order_type="FOK", market_id="M3")[0].code, "FOK_REJECTED_INSUFFICIENT_DEPTH")
        vi2 = OrderBookVerifier()
        vi2.apply_event({"market_id": "M4", "token_id": "T", "type": "SNAPSHOT", "asks": [["0.50", "100"]], "bids": []})
        self.assertEqual(vi2.execute_order(order_id="q0", token_id="T", side="BUY", shares="60", is_maker=None, market_id="M4")[0].code, "AMBIGUOUS_LIQUIDITY_ROLE")
        self.assertEqual(vi2.execute_order(order_id="q2", token_id="T", side="BUY", shares="30", order_type="FOK", market_id="M4")[0].status, "PASS")
        self.assertEqual(vi2.execute_order(order_id="q3", token_id="T", side="BUY", shares="80", order_type="FOK", market_id="M4")[0].code, "FOK_REJECTED_INSUFFICIENT_DEPTH")

    def test_book_001_vwap_fee_composition_consistency(self) -> None:
        # book-001: 100 @ 0.50 + 200 @ 0.52 = 300 sh, vwap=0.513333, per-slice fee=3.74600 (rate=0.05)
        t0 = 1_797_629_400_000_000_000
        evs = [{"type": "SNAPSHOT", "token_id": "T_UP", "epoch": "e1", "seq": 1, "recv_ts_ns": t0, "bids": [["0.49", "500"]], "asks": [["0.50", "100"], ["0.52", "400"]]}]
        base_row = {
            "order_id": "o1", "asset": "BTC", "period": "5m", "trade_time": "2026-12-18T21:30:00Z",
            "decision_ts_ns": str(t0), "token_id": "T_UP", "side": "BUY", "trader_side": "TAKER",
            "shares": "300", "limit_price": "0.55", "vwap": "0.513333", "claimed_fee": "3.74600",
        }
        # With L2 book: exact slice fee verified PASS!
        r_with = pmc.check_trades([base_row], book_events=evs, requested_latency_ms=0)
        fee_r = [r for r in r_with.results if r.code == "FEE_OK"]
        self.assertEqual(len(fee_r), 1)
        self.assertEqual(fee_r[0].details["expected_fee"], "3.74600")
        # Without L2 book: below concave upper bound (3.74734) -> UNKNOWN (not falsely rejected!)
        r_no_l2 = pmc.check_trades([base_row], requested_latency_ms=None)
        self.assertEqual(r_no_l2.results[0].code, "AGGREGATE_VWAP_FEE_REQUIRES_SLICES")
        # Above unconditional 2x concave upper bound ($7.49467) without L2 -> FAIL!
        r_over = pmc.check_trades([{**base_row, "claimed_fee": "10.00000"}], requested_latency_ms=None)
        self.assertEqual((r_over.results[0].status, r_over.results[0].code), ("FAIL", "HISTORICAL_FEE_MISMATCH"))
        # Moderate overshoot ($5.00000) with unknown slice count stays honest UNKNOWN.
        r_mid = pmc.check_trades([{**base_row, "claimed_fee": "5.00000"}], requested_latency_ms=None)
        self.assertEqual((r_mid.results[0].status, r_mid.results[0].code), ("UNKNOWN", "AGGREGATE_VWAP_FEE_REQUIRES_SLICES"))

    @unittest.skipUnless(_has_module("duckdb"), "optional duckdb not installed")
    def test_four_format_book_event_equivalence_including_null_clock(self) -> None:
        import duckdb

        t0 = 1_797_629_400_000_000_000
        raw_evs = [
            {"token_id": "T1", "type": "SNAPSHOT", "recv_ts_ns": t0, "bids": [["0.49", "100"]], "asks": [["0.50", "100"]]},
            {"token_id": "T1", "type": "DELTA", "recv_ts_ns": None, "side": "ASK", "price": "0.50", "new_size": "0"},
        ]
        orders = [{
            "order_id": "o1", "token_id": "T1", "side": "BUY", "trader_side": "TAKER",
            "shares": "10", "price": "0.50", "decision_ts_ns": str(t0 + 1_000_000_000), "explicit_rate": "0.05",
        }]
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            p_json = td / "b.json"
            p_jsonl = td / "b.jsonl"
            p_pq = td / "b.parquet"
            p_json.write_text(json.dumps(raw_evs), encoding="utf-8")
            p_jsonl.write_text("\n".join(json.dumps(e) for e in raw_evs) + "\n", encoding="utf-8")
            con = duckdb.connect()
            con.execute(
                f"""
                COPY (
                    SELECT 'T1' AS token_id, 'SNAPSHOT' AS type, {t0}::BIGINT AS recv_ts_ns,
                           NULL::VARCHAR AS side, NULL::DOUBLE AS price, NULL::DOUBLE AS new_size,
                           [struct_pack(px := 0.49, sz := 100.0)] AS bids_s,
                           [0.49]::DOUBLE[] AS bid_prices, [100.0]::DOUBLE[] AS bid_sizes,
                           [0.50]::DOUBLE[] AS ask_prices, [100.0]::DOUBLE[] AS ask_sizes
                    UNION ALL
                    SELECT 'T1', 'DELTA', NULL::BIGINT, 'ASK', 0.50, 0.0, NULL, NULL, NULL, NULL, NULL
                ) TO '{p_pq}' (FORMAT PARQUET)
                """
            )
            con.close()

            reports = [pmc.check_trades(orders, book_events=src, requested_latency_ms=0) for src in (raw_evs, p_json, p_jsonl, p_pq)]
            sigs = [([(r.status, r.code) for r in rep.results], rep.metadata["coverage"]["l2_execution"]["status"]) for rep in reports]
            for sig in sigs:
                self.assertEqual(sig, ([("UNKNOWN", "MISSING_AVAILABLE_CLOCK"), ("UNKNOWN", "MISSING_BOOK_EVENT_CLOCK")], "UNKNOWN"))

        # Verify _parse_book_event preserves None vs empty tuple ().
        ev_missing, _ = _parse_book_event({"type": "SNAPSHOT", "token_id": "T", "bids": [["0.49", "10"]]})
        ev_empty, _ = _parse_book_event({"type": "SNAPSHOT", "token_id": "T", "bids": [["0.49", "10"]], "asks": []})
        assert ev_missing is not None and ev_empty is not None
        self.assertIsNone(ev_missing.asks)
        self.assertEqual(ev_empty.asks, ())

    def test_upstream_probe_20_isolated_scenarios(self) -> None:
        probe = _load_probe()

        def ok_http(url: str):
            if "markets/keyset" in url and "after_cursor" not in url:
                ver = "v2" if "version=v2" in url else "v1"
                key = "positionIds" if ver == "v2" else "clobTokenIds"
                return 200, {"markets": [{"id": "m1", "version": ver, "enableOrderBook": True, "outcomes": ["Up", "Down"], key: ["1", "2"]}], "next_cursor": "c1"}
            if "markets/keyset" in url and "after_cursor=c1" in url:
                return 200, {"markets": [{"id": "m2", "enableOrderBook": True}], "next_cursor": "c2"}
            if "data-api.polymarket.com/trades" in url:
                return 410, None
            if "data-api.polymarket.com/v2/trades" in url:
                return 200, {"data": [{"id": "t1"}], "pagination": {"has_more": True}}
            if "btc-updown-5m-1786665600" in url:
                return 200, {"feeSchedule": {"rate": 0.01}}
            if "markets/slug/" in url:
                rate = 0.05 if "btc-" in url else 0.01
                return 200, {"conditionId": f"cid-{url.split('/')[-1]}", "feesEnabled": True, "feeSchedule": {"rate": rate, "exponent": 1, "takerOnly": True}}
            if "clob-markets/" in url:
                rate = 0.05 if "btc-" in url else 0.01
                return 200, {"mts": 0.01, "fd": {"r": rate, "e": 1, "to": True}}
            return 404, None

        self.assertEqual(probe.run_probe(http_get=ok_http), [])

        mutations = [
            ("keyset_empty", lambda u, s, p: (200, {"markets": []}) if "keyset" in u else (s, p)),
            ("keyset_no_book", lambda u, s, p: (200, {"markets": [{"id": "m1", "enableOrderBook": False}]}) if "keyset" in u and "after_cursor" not in u else (s, p)),
            ("keyset_empty_ids", lambda u, s, p: (200, {"markets": [{"id": "m1", "version": "v2", "enableOrderBook": True, "outcomes": ["U", "D"], "positionIds": []}]}) if "version=v2" in u else (s, p)),
            ("keyset_null_id", lambda u, s, p: (200, {"markets": [{"id": "m1", "version": "v2", "enableOrderBook": True, "outcomes": ["U", "D"], "positionIds": [None, ""]}]}) if "version=v2" in u else (s, p)),
            ("keyset_v2_returns_v1", lambda u, s, p: (200, {"markets": [{"id": "m1", "version": "v1", "enableOrderBook": True, "outcomes": ["U", "D"], "positionIds": ["1", "2"]}]}) if "version=v2" in u else (s, p)),
            ("keyset_p2_empty", lambda u, s, p: (200, {"markets": []}) if "after_cursor" in u else (s, p)),
            ("keyset_p2_overlap", lambda u, s, p: (200, {"markets": [{"id": "m1"}], "next_cursor": "c2"}) if "after_cursor" in u else (s, p)),
            ("keyset_same_cursor", lambda u, s, p: (200, {"markets": [{"id": "m2"}], "next_cursor": "c1"}) if "after_cursor" in u else (s, p)),
            ("v1_not_410", lambda u, s, p: (200, {}) if "data-api.polymarket.com/trades" in u else (s, p)),
            ("v2_trades_empty", lambda u, s, p: (200, {"data": [], "pagination": {}}) if "/v2/trades" in u else (s, p)),
            ("v2_pagination_null", lambda u, s, p: (200, {"data": [{"id": "1"}], "pagination": None}) if "/v2/trades" in u else (s, p)),
            ("v2_data_null_elem", lambda u, s, p: (200, {"data": [None], "pagination": {}}) if "/v2/trades" in u else (s, p)),
            ("hist_rate_nan", lambda u, s, p: (200, {"feeSchedule": {"rate": "NaN"}}) if "1786665600" in u else (s, p)),
            ("gamma_rate_inf", lambda u, s, p: (200, {**p, "feeSchedule": {"rate": "Inf", "exponent": 1, "takerOnly": True}}) if "btc-updown-5m-" in u and "1786665600" not in u and "clob-markets" not in u else (s, p)),
            ("gamma_fees_disabled", lambda u, s, p: (200, {**p, "feesEnabled": False}) if "btc-updown-5m-" in u and "1786665600" not in u and "clob-markets" not in u else (s, p)),
            ("clob_nan", lambda u, s, p: (200, {**p, "fd": {"r": "NaN", "e": 1, "to": True}}) if "clob-markets" in u and "btc-" in u else (s, p)),
            ("clob_bad_str", lambda u, s, p: (200, {**p, "fd": {"r": "bad", "e": 1, "to": True}}) if "clob-markets" in u and "btc-" in u else (s, p)),
            ("clob_bool_exp", lambda u, s, p: (200, {**p, "fd": {"r": 0.05, "e": True, "to": True}}) if "clob-markets" in u and "btc-" in u else (s, p)),
            ("clob_missing_mts", lambda u, s, p: (200, {"fd": {"r": 0.05, "e": 1, "to": True}}) if "clob-markets" in u and "btc-" in u else (s, p)),
        ]
        self.assertEqual(len(mutations), 19)
        for name, fn in mutations:
            def wrapped(url: str, _fn=fn):
                st, pl = ok_http(url)
                return _fn(url, st, pl)

            errs = probe.run_probe(http_get=wrapped)
            self.assertTrue(errs, f"Mutation {name} unexpectedly passed probe!")

    def test_eight_user_usability_scenarios(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            # 1. 3-column minimal CSV -> exit code 2, passed() False.
            p_min = td / "min.csv"
            p_min.write_text("timestamp,shares,price\n2026-12-18T10:00:00Z,50,0.40\n", encoding="utf-8")
            r1 = pmc.check_trades(p_min, requested_latency_ms=None)
            self.assertEqual(r1.exit_code(), 2)
            self.assertFalse(r1.passed())

            # 2. --map custom column headers.
            p_ext = td / "ext.csv"
            p_map = td / "map.toml"
            p_ext.write_text("t,qty,px,f,coin,win,role\n2026-12-18T10:00:00Z,100,0.50,1.25,BTC,5m,TAKER\n", encoding="utf-8")
            p_map.write_text('[columns]\ntrade_time="t"\nshares="qty"\nprice="px"\nclaimed_fee="f"\nasset="coin"\nperiod="win"\ntrader_side="role"\n', encoding="utf-8")
            r2 = pmc.check_trades(p_ext, column_map=p_map, requested_latency_ms=None)
            self.assertTrue(r2.passed())

            # 3. Direct Pandas/Polars DataFrames when installed.
            row_list = [{"trade_time": "2026-12-18T10:00:00Z", "asset": "BTC", "period": "5m", "trader_side": "TAKER", "shares": 100.0, "price": 0.5, "claimed_fee": 1.25}]
            if _has_module("pandas"):
                import pandas as pd

                self.assertTrue(pmc.check_trades(pd.DataFrame(row_list), requested_latency_ms=None).passed())
            if _has_module("polars"):
                import polars as pl

                self.assertTrue(pmc.check_trades(pl.DataFrame(row_list), requested_latency_ms=None).passed())

            # 4. Explicit default_role="taker" on role-less row.
            r4 = pmc.check_trades(
                [{"trade_time": "2026-12-18T10:00:00Z", "asset": "BTC", "period": "5m", "shares": 100, "price": 0.5, "claimed_fee": 1.25}],
                requested_latency_ms=None, default_role="taker",
            )
            self.assertTrue(r4.passed())

            # 5. Standalone calc_taker_fee import.
            self.assertEqual(pmc.calc_taker_fee("100", "0.50", "0.05"), Decimal("1.25000"))

            # 6. Epoch-free self-recorded JSONL book events.
            t0 = 1_797_588_000_000_000_000
            p_jl = td / "self.jsonl"
            p_jl.write_text(json.dumps({"type": "SNAPSHOT", "token_id": "T", "recv_ts_ns": t0, "bids": [["0.49", "50"]], "asks": [["0.50", "50"]]}) + "\n", encoding="utf-8")
            r6 = pmc.check_trades(
                [{"token_id": "T", "side": "BUY", "trader_side": "TAKER", "shares": 10, "price": 0.5, "decision_ts_ns": str(t0), "explicit_rate": "0.05"}],
                book_events=p_jl, requested_latency_ms=0,
            )
            self.assertTrue(r6.passed())

            # 7. Missing fee era still detects L2 UNFILLABLE depth FAIL independently!
            p_jl2 = td / "shallow.jsonl"
            p_jl2.write_text(json.dumps({"type": "SNAPSHOT", "token_id": "T", "recv_ts_ns": t0, "bids": [["0.49", "50"]], "asks": [["0.50", "5"]]}) + "\n", encoding="utf-8")
            r7 = pmc.check_trades(
                [{"token_id": "T", "side": "BUY", "trader_side": "TAKER", "shares": 50, "price": 0.5, "trade_time": "2026-01-15T00:00:00Z", "decision_ts_ns": str(t0)}],
                book_events=p_jl2, requested_latency_ms=0, default_order_type="FOK",
            )
            l2_r7 = [r for r in r7.results if r.code == "UNFILLABLE_AT_ARRIVAL_DEPTH"]
            self.assertEqual(len(l2_r7), 1)
            self.assertEqual(l2_r7[0].status, "FAIL")

            # 8. Zero verified trading checks -> exit_code 2 and passed() False.
            r8 = pmc.check_trades([{"trade_id": "x", "side": "BUY", "shares": 10, "price": 0.5}], requested_latency_ms=None)
            self.assertEqual(r8.exit_code(), 2)
            self.assertFalse(r8.passed())
            self.assertFalse(r8.passed(strict=True))

    def test_v013_red_team_regressions_state_interval_prices_clocks_and_api(self) -> None:
        import contextlib
        import io
        import typing
        from unittest.mock import patch
        from polymarket_checks import _selftest as selftest_mod
        from polymarket_checks.cli import main as cli_main

        t = 1_797_629_400_000_000_000
        base = {"type": "SNAPSHOT", "token_id": "X", "epoch": "E", "seq": 1, "recv_ts_ns": t, "asks": [[".5", "10"]], "bids": []}
        buy = {"token_id": "X", "trade_time": t + 100, "side": "BUY", "shares": 10, "trader_side": "TAKER", "explicit_rate": ".05"}

        # 1. Cold-start late snapshot preserves buffered deltas (complete -> FAIL; missing first -> UNKNOWN).
        cold_full = [
            {"type": "DELTA", "token_id": "X", "epoch": "E", "seq": 2, "recv_ts_ns": t - 2, "side": "ASK", "price": ".5", "prev_size": "10", "new_size": "0"},
            base,
        ]
        self.assertEqual(pmc.check_trades([buy], book_events=cold_full, requested_latency_ms=0, default_order_type="FOK").metadata["coverage"]["l2_execution"]["status"], "FAIL")
        cold_gap = [
            {"type": "DELTA", "token_id": "X", "epoch": "E", "seq": 3, "recv_ts_ns": t - 2, "side": "ASK", "price": ".5", "prev_size": "10", "new_size": "0"},
            base,
        ]
        self.assertEqual(pmc.check_trades([buy], book_events=cold_gap, requested_latency_ms=0, default_order_type="FOK").metadata["coverage"]["l2_execution"]["status"], "UNKNOWN")

        # 2. Asynchronous first snapshot on paired DOWN token preserves mirrored UP depletion.
        vp = OrderBookVerifier()
        vp.register_binary_pair("M", "UP", "DN")
        vp.apply_event({"market_id": "M", "token_id": "UP", "type": "SNAPSHOT", "epoch": "E", "seq": 10, "asks": [["0.14", "47"]], "bids": []})
        self.assertEqual(vp.execute_order(order_id="a", market_id="M", token_id="UP", side="BUY", shares="35", limit_price="0.14", order_type="FOK")[0].status, "PASS")
        vp.apply_event({"market_id": "M", "token_id": "DN", "type": "SNAPSHOT", "epoch": "E", "seq": 10, "asks": [], "bids": [["0.86", "47"]]})
        _, f_dn = vp.execute_order(order_id="b", market_id="M", token_id="DN", side="SELL", shares="35", limit_price="0.86", order_type="FOK")
        assert f_dn is not None
        self.assertEqual(f_dn.filled_shares, Decimal(0))

        # 3. Unscoped -> scoped market binding migrates prior consumption.
        bind_evs = [base, {"type": "BBO", "market_id": "M", "token_id": "X", "recv_ts_ns": t + 101}]
        r_bind = pmc.check_trades([buy, {**buy, "market_id": "M", "trade_time": t + 102}], book_events=bind_evs, requested_latency_ms=0, default_order_type="FOK")
        self.assertEqual(r_bind.metadata["coverage"]["l2_execution"]["status"], "FAIL")

        # 4. Multi-level uncertain consumption stays conservative across 3 orders (FAK and FOK).
        for otype in ("FAK", "FOK"):
            orders3 = [{**buy, "trader_side": None}, {**buy, "trade_time": t + 101}, {**buy, "trade_time": t + 102}]
            r3 = pmc.check_trades(orders3, book_events=[{**base, "asks": [[".5", 10], [".6", 10]]}], requested_latency_ms=0, default_order_type=otype)
            self.assertEqual([x.code for x in r3.results if x.details.get("row_id") == "row-3"], ["PRIOR_UNCERTAIN_LIQUIDITY_DEPLETION"])

        # 5. Retired-epoch TICK_CHANGE ignored, gap_reset="false" not reset, malformed delta invalidates book.
        evs_tick = [
            base,
            {**base, "epoch": "F", "gap_reset": True, "recv_ts_ns": t + 1},
            {"type": "TICK_CHANGE", "token_id": "X", "epoch": "E", "seq": 2, "new_tick_size": ".001", "recv_ts_ns": t + 2},
        ]
        self.assertEqual(pmc.check_trades([{**buy, "limit_price": ".505"}], book_events=evs_tick, requested_latency_ms=0, default_order_type="FOK").metadata["coverage"]["l2_execution"]["status"], "FAIL")
        r_gf = pmc.check_trades([buy], book_events=[base, {"type": "BBO", "token_id": "X", "recv_ts_ns": t + 1, "gap_reset": "false"}], requested_latency_ms=0, default_order_type="FOK")
        self.assertTrue(r_gf.passed(strict=True))
        vd = OrderBookVerifier()
        vd.apply_event(base)
        bad_d = vd.apply_event({"type": "DELTA", "token_id": "X", "epoch": "E", "seq": 2, "side": "ASK", "price": ".5", "new_size": "nan"})
        self.assertIsNotNone(bad_d)
        self.assertEqual(vd.execute_order(order_id="o", token_id="X", side="BUY", shares=10)[0].code, "CORRUPTED_BOOK_STREAM")

        # 6. Decimal sandbox (prec=2, ROUND_FLOOR, Inexact trap) produces identical FAILs.
        trapped_ctx = decimal.Context(prec=2, rounding=decimal.ROUND_FLOOR, traps=[decimal.Inexact])
        with decimal.localcontext(trapped_ctx):
            r_dec = pmc.check_trades([{**buy, "fill_price": ".532"}], book_events=[{**base, "asks": [[".53", 6], [".54", 4]]}], requested_latency_ms=0, default_order_type="FOK")
            self.assertEqual(r_dec.metadata["coverage"]["l2_execution"]["status"], "FAIL")

        # 7. Price limit breach, impossible VWAP without fee, repeated order_id, 4-level VWAP rounding, flag=1000 restraint.
        self.assertIn("EXECUTION_EXCEEDS_LIMIT_PRICE", [x.code for x in pmc.check_trades([{**buy, "limit_price": ".50", "fill_price": ".90", "claimed_fee": ".045"}], book_events=[base], requested_latency_ms=0).results])
        self.assertIn("CLAIMED_VWAP_UNATTAINABLE", [x.code for x in pmc.check_trades([{**buy, "vwap": ".10"}], book_events=[base], requested_latency_ms=0).results])
        r_dup_ord = pmc.check_trades(
            [{"order_id": "same", "price": ".5", "claimed_fee": ".125", **buy}, {"order_id": "same", "price": ".6", "claimed_fee": ".12", **buy}],
            requested_latency_ms=None,
        )
        self.assertTrue(r_dup_ord.passed(strict=True))
        ord4 = {**buy, "shares": "14", "vwap": ".0145", "claimed_fee": ".01002"}
        ev4 = {**base, "tick_size": ".001", "asks": [[p, "3.5"] for p in (".013", ".014", ".015", ".016")]}
        self.assertTrue(pmc.check_trades([ord4], book_events=[ev4], requested_latency_ms=0, default_order_type="FOK").passed(strict=True))
        self.assertFalse(pmc.check_trades([ord4], requested_latency_ms=None).has_failures)
        self.assertEqual(check_fee(shares=100, price=".5", claimed_fee="1.24999", trade_time=t, asset="BTC", period="5m", raw_clob_base_fee=1000).code, "HISTORICAL_FEE_MISMATCH")
        self.assertEqual(check_fee(shares=100, price=".5", claimed_fee="1.25", trade_time=t, asset="BTC", period="5m", explicit_exponent=2).code, "HISTORICAL_FEE_EXPONENT_MISMATCH")

        # 8. Clock precedence (FAIL before UNKNOWN), scale bounds, missing close/resolved, and ISO signal_time.
        self.assertEqual(check_clock_causality(decision_ts_ns=t, recv_ts_ns=t + 1, uses_settlement_label=True).status, "FAIL")
        self.assertEqual(check_clock_causality(decision_ts_ns=t, available_ts_ns=t, exchange_ts_ms=t // 1_000_000 + 1000).status, "FAIL")
        self.assertEqual(check_clock_causality(decision_ts_ns=t, recv_ts_ns=t, uses_settlement_label=True, resolved_ts_ms=t // 10**9 + 3600).code, "INVALID_CLOCK_UNIT_SCALE")
        self.assertEqual(check_clock_causality(decision_ts_ns=t, recv_ts_ns=t, is_post_resolution_snapshot=True).code, "MISSING_RESOLUTION_TIMESTAMP")
        r_iso_sig = pmc.check_trades([{"signal_time": "2026-12-18T10:00:00Z", "recv_ts_ns": 1_797_587_999_000_000_000}], requested_latency_ms=None)
        self.assertEqual(r_iso_sig.results[0].code, "CLOCK_OK")

        # 9. Type hints, require="fees", run_builtin_cases().passed(), UTF-8 BOM CSV, and CLI JSON error handling.
        hints = typing.get_type_hints(pmc.check_trades)
        self.assertIn("source", hints)
        r_req_str = pmc.check_trades([{**buy, "price": ".50", "claimed_fee": ".125"}], requested_latency_ms=None)
        self.assertTrue(r_req_str.passed(require="fees"))
        self.assertTrue(pmc.run_builtin_cases().passed())
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            p_bom = td / "bom.csv"
            p_bom.write_text("\ufeffshares,price,fee,explicit_rate,trader_side\n100,.50,1.25,.05,TAKER\n", encoding="utf-8")
            self.assertTrue(pmc.check_trades(p_bom, requested_latency_ms=None).passed())
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["check", str(td / "missing.csv"), "--json", "--latency-ms", "-1"])
            self.assertEqual(rc, 1)
            err_payload = json.loads(buf.getvalue())
            self.assertEqual(err_payload["results"][0]["code"], "INPUT_LOAD_ERROR")

        # 10. Selftest rejects duplicate IDs, empty expected fills, and unknown input keys.
        orig_loader = selftest_mod.load_case_suite
        suites = {k: orig_loader(k) for k in ("book", "clocks", "fees", "identity", "settlement")}
        for kind in ("dup", "emptyfill", "input"):
            mutated = copy.deepcopy(suites)
            if kind == "dup":
                mutated["book"]["cases"][0]["id"] = mutated["fees"]["cases"][0]["id"]
            elif kind == "emptyfill":
                mutated["book"]["cases"][0]["expected"]["fills"] = [{}]
            else:
                mutated["fees"]["cases"][0]["input"]["typo_in"] = "x"
            with patch.object(selftest_mod, "load_case_suite", side_effect=lambda name, _m=mutated: _m[name]):
                self.assertGreaterEqual(pmc.run_builtin_cases().counts["FAIL"], 1)

        # 11. Probe rejects 6 additional malformed upstream payloads.
        probe = _load_probe()

        def ok_http(url: str):
            if "markets/keyset" in url and "after_cursor" not in url:
                ver = "v2" if "version=v2" in url else "v1"
                key = "positionIds" if ver == "v2" else "clobTokenIds"
                return 200, {"markets": [{"id": "m1", "version": ver, "enableOrderBook": True, "outcomes": ["Up", "Down"], key: ["1", "2"]}], "next_cursor": "c1"}
            if "markets/keyset" in url and "after_cursor=c1" in url:
                return 200, {"markets": [{"id": "m2", "enableOrderBook": True}], "next_cursor": "c2"}
            if "data-api.polymarket.com/trades" in url:
                return 410, None
            if "data-api.polymarket.com/v2/trades" in url:
                return 200, {"data": [{"id": "t1"}], "pagination": {"has_more": True}}
            if "btc-updown-5m-1786665600" in url:
                return 200, {"feeSchedule": {"rate": 0.01}}
            if "markets/slug/" in url:
                rate = 0.05 if "btc-" in url else 0.01
                return 200, {"conditionId": f"cid-{url.split('/')[-1]}", "feesEnabled": True, "feeSchedule": {"rate": rate, "exponent": 1, "takerOnly": True}}
            if "clob-markets/" in url:
                rate = 0.05 if "btc-" in url else 0.01
                return 200, {"mts": 0.01, "fd": {"r": rate, "e": 1, "to": True}}
            return 404, None

        for name in ("p2null", "p2empty_dict", "enable_strfalse", "2outcome_1id", "dupe_ids", "v2data_empty_obj", "badcursor"):
            def handle(url: str, _n=name):
                s, b = ok_http(url)
                if "after_cursor" in url:
                    if _n == "p2null":
                        b["markets"] = [None]
                    elif _n == "p2empty_dict":
                        b["markets"] = [{}]
                elif "keyset" in url:
                    m = b["markets"][0]
                    if _n == "enable_strfalse":
                        m["enableOrderBook"] = "false"
                    elif _n == "badcursor":
                        b["next_cursor"] = True
                    elif "positionIds" in m and _n == "2outcome_1id":
                        m["positionIds"] = ["a"]
                    elif "positionIds" in m and _n == "dupe_ids":
                        m["positionIds"] = ["a", "a"]
                elif "/v2/trades" in url and _n == "v2data_empty_obj":
                    b = {"data": [{}], "pagination": {}}
                return s, b

            self.assertTrue(probe.run_probe(http_get=handle), f"Probe unexpectedly passed {name}")

        # 12. Safety scanner catches uppercase 0X wallets and sibling-prefix symlinks.
        spec = importlib.util.spec_from_file_location("check_public_safety", REPO_ROOT / "scripts" / "check_public_safety.py")
        assert spec and spec.loader
        safe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(safe)
        self.assertTrue(safe.scan_text("0X" + ("ab" * 20)))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "pack"
            sib = Path(tmp).resolve() / "pack-other"
            root.mkdir()
            sib.mkdir()
            (root / "same-prefix").symlink_to(sib)
            with self.assertRaises(RuntimeError):
                safe.iter_repo_files(root)


if __name__ == "__main__":
    unittest.main()
