"""Core numerical, temporal, protocol, sequence, probe, safety, and skill invariants."""

from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path
import unittest

import polymarket_checks as pmc

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script_module(name: str, rel_path: str):
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class CoreInvariantsTest(unittest.TestCase):
    def test_binary_floats_rejected(self) -> None:
        with self.assertRaises(ValueError):
            pmc.calc_taker_fee(100, 0.5, "0.05")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            pmc.price_to_units(0.53)  # type: ignore[arg-type]

    def test_timestamp_bands_including_microseconds(self) -> None:
        ns_s, res_s = pmc.parse_timestamp_ns(1797552001)
        ns_ms, res_ms = pmc.parse_timestamp_ns(1797552001250)
        ns_us, res_us = pmc.parse_timestamp_ns(1797552001250500)
        ns_ns, res_ns = pmc.parse_timestamp_ns(1797552001250500123)
        self.assertEqual((ns_s, res_s), (1_797_552_001_000_000_000, "s"))
        self.assertEqual((ns_ms, res_ms), (1_797_552_001_250_000_000, "ms"))
        self.assertEqual((ns_us, res_us), (1_797_552_001_250_500_000, "us"))
        self.assertEqual((ns_ns, res_ns), (1_797_552_001_250_500_123, "ns"))
        with self.assertRaises(ValueError):
            pmc.parse_timestamp_ns(123456)  # Out-of-band integer

    def test_quarter_cent_tick_and_dynamic_tick_change(self) -> None:
        self.assertEqual(pmc.tick_to_units("0.0025"), 2500)
        self.assertEqual(pmc.price_to_units("0.5025"), 502500)

        verifier = pmc.OrderBookVerifier(default_tick_size="0.01")
        off_tick = verifier.apply_event(
            {
                "type": "SNAPSHOT",
                "token_id": "wc_yes",
                "epoch": "e1",
                "seq": 1,
                "bids": [("0.5025", "100")],
                "asks": [("0.5100", "100")],
            }
        )
        self.assertIsNotNone(off_tick)
        assert off_tick is not None
        self.assertEqual((off_tick.status, off_tick.code), ("FAIL", "OFF_TICK_PRICE"))

        self.assertIsNone(
            verifier.apply_event({"type": "TICK_CHANGE", "token_id": "wc_yes", "new_tick_size": "0.0025"})
        )
        self.assertIsNone(
            verifier.apply_event(
                {
                    "type": "SNAPSHOT",
                    "token_id": "wc_yes",
                    "epoch": "e1",
                    "seq": 2,
                    "bids": [("0.5025", "100")],
                    "asks": [("0.5050", "100")],
                }
            )
        )

    def test_multilevel_per_slice_fee_strictly_below_vwap_fee(self) -> None:
        verifier = pmc.OrderBookVerifier(default_tick_size="0.01")
        verifier.apply_event(
            {
                "type": "SNAPSHOT",
                "token_id": "tok_a",
                "epoch": "e1",
                "seq": 1,
                "bids": [],
                "asks": [("0.20", "50"), ("0.80", "50")],
            }
        )
        res, fill = verifier.execute_order(
            order_id="o1",
            token_id="tok_a",
            side="BUY",
            shares="100",
            order_type="FAK",
            fee_rate="0.05",
        )
        self.assertEqual(res.status, "PASS")
        assert fill is not None
        self.assertEqual(fill.vwap, Decimal("0.500000"))
        self.assertEqual(fill.fee_usdc, Decimal("0.80000"))

    def test_exact_fee_tolerance_and_non_btc_post_nov20(self) -> None:
        # 1 unit off (0.00001) must FAIL under default zero tolerance.
        res_off = pmc.check_fee(
            shares="100",
            price="0.50",
            claimed_fee="1.25001",
            trade_time="2026-12-21T12:00:00Z",
            category="crypto_updown_short",
            asset="BTC",
            period="5m",
        )
        self.assertEqual(res_off.status, "FAIL")

        # Post-Nov-20 non-BTC short-horizon markets use 0.01 per official schedule.
        for coin in ("ETH", "SOL", "XRP"):
            res_alt = pmc.check_fee(
                shares="100",
                price="0.50",
                claimed_fee="0.25000",
                trade_time="2026-12-21T12:00:00Z",
                category="crypto_updown_short",
                asset=coin,
                period="5m",
            )
            self.assertEqual(res_alt.status, "PASS")
            self.assertEqual(res_alt.details["expected_rate"], "0.01")

        # Missing asset on post-Nov-20 crypto_updown_short must return UNKNOWN, never guess BTC.
        res_missing = pmc.check_fee(
            shares="100",
            price="0.50",
            claimed_fee="1.25000",
            trade_time="2026-12-21T12:00:00Z",
            category="crypto_updown_short",
            asset=None,
            period="5m",
        )
        self.assertEqual((res_missing.status, res_missing.code), ("UNKNOWN", "UNMODELED_FEE_ERA"))

        # raw_clob_base_fee=1000 on unmodeled era returns UNKNOWN (zero speculation).
        res_flag = pmc.check_fee(
            shares="100",
            price="0.50",
            claimed_fee="5.00000",
            trade_time="2026-01-15T12:00:00Z",
            category="crypto_updown_short",
            asset="BTC",
            period="5m",
            raw_clob_base_fee=1000,
        )
        self.assertEqual((res_flag.status, res_flag.code), ("UNKNOWN", "UNMODELED_FEE_ERA"))
        self.assertIsNone(res_flag.details["expected_rate"])

        # raw_clob_base_fee=1000 on modeled era with exact correct fee passes cleanly.
        res_flag_ok = pmc.check_fee(
            shares="100",
            price="0.50",
            claimed_fee="1.25000",
            trade_time="2026-12-21T12:00:00Z",
            category="crypto_updown_short",
            asset="BTC",
            period="5m",
            raw_clob_base_fee=1000,
        )
        self.assertEqual((res_flag_ok.status, res_flag_ok.code), ("PASS", "FEE_OK"))

    def test_identity_settlement_and_clock_fail_closed(self) -> None:
        dup_id = pmc.resolve_outcome_asset(
            version="v1",
            outcomes=["Up", "Down"],
            clob_token_ids=["111", "111"],
            target_outcome="Up",
        )
        self.assertEqual((dup_id.status, dup_id.code), ("FAIL", "MALFORMED_OUTCOME_PAIRING"))

        v2_miss = pmc.resolve_outcome_asset(
            version="v2",
            outcomes=["Up", "Down"],
            clob_token_ids=["111", "222"],
            position_ids=None,
            target_outcome="Up",
        )
        self.assertEqual((v2_miss.status, v2_miss.code), ("UNKNOWN", "MISSING_V2_POSITION_IDS"))

        s_no_anchor = pmc.check_settlement(
            open_time="2026-12-21T10:00:00Z",
            domain="crypto_updown",
            period="5m",
            price_to_beat=None,
            official_settlement_price="104000",
            claimed_winner="UP",
        )
        self.assertEqual((s_no_anchor.status, s_no_anchor.code), ("UNKNOWN", "MISSING_SETTLEMENT_ANCHOR"))

        c_avail = pmc.check_clock_causality(
            decision_ts_ns="1797552005050000000",
            recv_ts_ns="1797552005200000000",
            available_ts_ns="1797552005010000000",
        )
        self.assertEqual((c_avail.status, c_avail.code), ("FAIL", "AVAILABLE_PRECEDES_RECEIPT"))

        c_unit = pmc.check_clock_causality(
            decision_ts_ns=1797552005,
            recv_ts_ns="1797552005000000000",
        )
        self.assertEqual((c_unit.status, c_unit.code), ("FAIL", "INVALID_CLOCK_UNIT_SCALE"))

    def test_book_edge_guards_stale_dup_seq_side_tick_maker_depletion(self) -> None:
        v = pmc.OrderBookVerifier(default_tick_size="0.01")
        v.apply_event(
            {"type": "SNAPSHOT", "token_id": "t", "epoch": "e1", "seq": 10, "bids": [["0.49", "50"]], "asks": [["0.51", "50"]]}
        )
        # Stale snapshot (seq 9 < 10) must be ignored.
        self.assertIsNone(
            v.apply_event(
                {"type": "SNAPSHOT", "token_id": "t", "epoch": "e1", "seq": 9, "bids": [["0.49", "50"]], "asks": [["0.45", "500"]]}
            )
        )
        res_ok, fill = v.execute_order(order_id="o1", token_id="t", side="BUY", shares="20", limit_price="0.51")
        assert fill is not None
        self.assertEqual(res_ok.status, "PASS")
        self.assertEqual(fill.vwap, Decimal("0.510000"))

        # Duplicate identical snapshot must preserve consumed=20 (only 30 left).
        v.apply_event(
            {"type": "SNAPSHOT", "token_id": "t", "epoch": "e1", "seq": 10, "bids": [["0.49", "50"]], "asks": [["0.51", "50"]]}
        )
        _, fill2 = v.execute_order(order_id="o2", token_id="t", side="BUY", shares="50", limit_price="0.51")
        assert fill2 is not None
        self.assertEqual(fill2.filled_shares, Decimal("30"))

        # Off-tick limit price fails closed.
        off_lim, _ = v.execute_order(order_id="o3", token_id="t", side="BUY", shares="10", limit_price="0.501")
        self.assertEqual((off_lim.status, off_lim.code), ("FAIL", "OFF_TICK_LIMIT_PRICE"))

        # Maker order returns UNKNOWN (never simulates Taker fill).
        mk_res, mk_fill = v.execute_order(order_id="m1", token_id="t", side="BUY", shares="10", is_maker=True)
        self.assertEqual((mk_res.status, mk_res.code), ("UNKNOWN", "MAKER_QUEUE_UNMODELED"))
        self.assertIsNone(mk_fill)

        # Invalid side fails loudly.
        bad_side = v.apply_event({"type": "DELTA", "token_id": "t", "epoch": "e1", "seq": 11, "side": "AASK", "price": "0.52", "new_size": "10"})
        self.assertIsNotNone(bad_side)
        assert bad_side is not None
        self.assertEqual((bad_side.status, bad_side.code), ("FAIL", "INVALID_BOOK_SIDE"))

        # Missing seq while native seq active invalidates book.
        v.apply_event({"type": "DELTA", "token_id": "t", "epoch": "e1", "seq": None, "side": "ASK", "price": "0.52", "new_size": "10"})
        miss_res, _ = v.execute_order(order_id="o4", token_id="t", side="BUY", shares="5")
        self.assertEqual((miss_res.status, miss_res.code), ("UNKNOWN", "MISSING_SEQ_IN_NATIVE_EPOCH"))

    def test_upstream_probe_rejects_silent_drift(self) -> None:
        probe = _load_script_module("probe_upstream", "scripts/probe_upstream.py")

        def broken_http(url: str):
            if "/markets/keyset" in url:
                return 200, {"markets": []}
            if "data-api.polymarket.com/trades" in url:
                return 410, None
            if "data-api.polymarket.com/v2/trades" in url:
                return 200, [{"id": "bare_list"}]
            if "btc-updown-5m-1786665600" in url:
                return 200, {"feeSchedule": {"rate": 999}}
            return 200, []

        errs = probe.run_probe(http_get=broken_http)
        self.assertGreaterEqual(len(errs), 4)

    def test_safety_scanner_has_zero_plaintext_leaks_and_blocks_samples(self) -> None:
        safety = _load_script_module("check_public_safety", "scripts/check_public_safety.py")
        # Construct forbidden fixtures dynamically so this test file stays clean.
        bad_ip = ".".join(("198", "51", "100", "9"))
        bad_wallet = "0x" + ("ab" * 20)
        bad_email = "dev@" + "gmail" + ".com"
        self.assertTrue(safety.scan_text(bad_ip))
        self.assertTrue(safety.scan_text(bad_wallet))
        self.assertTrue(safety.scan_text(bad_email))
        # Ensure matched literal text is never echoed in error strings.
        for msg in safety.scan_text(f"{bad_ip} {bad_wallet} {bad_email}"):
            self.assertNotIn(bad_ip, msg)
            self.assertNotIn(bad_wallet, msg)
            self.assertNotIn(bad_email, msg)
        # Verify repo self-scan passes including check_public_safety.py itself.
        self.assertEqual(safety.main(), 0)

    def test_sibling_tokens_share_seq_without_false_gap_and_fok_preserves_depth(self) -> None:
        verifier = pmc.OrderBookVerifier(default_tick_size="0.01")
        for tid in ("tok_up", "tok_dn"):
            self.assertIsNone(
                verifier.apply_event(
                    {
                        "type": "SNAPSHOT",
                        "token_id": tid,
                        "epoch": "shared-ep",
                        "seq": 10,
                        "bids": [("0.49", "100")],
                        "asks": [("0.51", "100")],
                    }
                )
            )
            self.assertIsNone(
                verifier.apply_event(
                    {
                        "type": "DELTA",
                        "token_id": tid,
                        "epoch": "shared-ep",
                        "seq": 11,
                        "side": "ASK",
                        "price": "0.51",
                        "prev_size": "100",
                        "new_size": "120",
                    }
                )
            )

        fok_res, fok_fill = verifier.execute_order(
            order_id="fok_big", token_id="tok_up", side="BUY", shares="150", limit_price="0.51", order_type="FOK"
        )
        self.assertEqual(fok_res.status, "PASS")
        assert fok_fill is not None
        self.assertEqual(fok_fill.filled_shares, Decimal(0))

        fak1_res, fak1_fill = verifier.execute_order(
            order_id="fak_1", token_id="tok_up", side="BUY", shares="120", limit_price="0.51", order_type="FAK"
        )
        self.assertEqual(fak1_res.status, "PASS")
        assert fak1_fill is not None
        self.assertEqual(fak1_fill.filled_shares, Decimal("120"))

        verifier.apply_event(
            {"type": "DELTA", "token_id": "tok_up", "epoch": "shared-ep", "seq": 15, "side": "ASK", "price": "0.51", "new_size": "200"}
        )
        gap_res, _ = verifier.execute_order(order_id="after_gap", token_id="tok_up", side="BUY", shares="10")
        self.assertEqual((gap_res.status, gap_res.code), ("UNKNOWN", "UNANCHORED_AFTER_SEQ_GAP"))
        ok_dn, dn_fill = verifier.execute_order(order_id="dn_ok", token_id="tok_dn", side="BUY", shares="50")
        self.assertEqual(ok_dn.status, "PASS")
        assert dn_fill is not None
        self.assertEqual(dn_fill.filled_shares, Decimal("50"))

    def test_causal_late_snapshot_gap_recovery_tick_and_truncation_invariance(self) -> None:
        """Mirror real 2026-12-18 scenarios: late snapshots, gap recovery, unsequenced TICK_CHANGE, and truncation invariance."""
        base_ns = 1_797_629_540_000_000_000
        # 1. Late same-seq calibration snapshot (235435) must NOT mask DELTA 235444 depth drop (1972.01 -> 1932.01).
        ev_235435 = [
            {"market_id": "7890247", "token_id": "UP", "type": "SNAPSHOT", "epoch": "ep", "seq": 235435, "recv_ts_ns": base_ns + 1, "bids": [], "asks": [["0.95", "1972.01"]]},
            {"market_id": "7890247", "token_id": "UP", "type": "DELTA", "epoch": "ep", "seq": 235436, "recv_ts_ns": base_ns + 2, "side": "ASK", "price": "0.99", "prev_size": "0", "new_size": "100"},
            {"market_id": "7890247", "token_id": "UP", "type": "DELTA", "epoch": "ep", "seq": 235437, "recv_ts_ns": base_ns + 3, "side": "ASK", "price": "0.95", "prev_size": "1972.01", "new_size": "1932.01"},
            # Late duplicate snapshot arrives after DELTA 235437
            {"market_id": "7890247", "token_id": "UP", "type": "SNAPSHOT", "epoch": "ep", "seq": 235435, "recv_ts_ns": base_ns + 75_000_000, "bids": [], "asks": [["0.95", "1972.01"]]},
        ]
        # Before delta 235437 -> PASS 1950; after delta (and even after late snapshot) -> FAIL FOK 0.
        od_before = {"trade_id": "o1", "market_id": "7890247", "token_id": "UP", "side": "BUY", "trader_side": "TAKER", "shares": "1950", "price": "0.95", "asset": "BTC", "period": "5m", "decision_ts_ns": base_ns + 2, "trade_time": base_ns + 2}
        od_after = {**od_before, "trade_id": "o2", "decision_ts_ns": base_ns + 80_000_000, "trade_time": base_ns + 80_000_000}

        rep_full_b = pmc.check_trades([od_before], book_events=ev_235435, requested_latency_ms=0, default_order_type="FOK")
        rep_trunc_b = pmc.check_trades([od_before], book_events=[e for e in ev_235435 if e["recv_ts_ns"] <= od_before["decision_ts_ns"]], requested_latency_ms=0, default_order_type="FOK")
        l2_full_b = [r for r in rep_full_b.results if r.code == "BOOK_EXECUTION_OK"][0]
        l2_trunc_b = [r for r in rep_trunc_b.results if r.code == "BOOK_EXECUTION_OK"][0]
        self.assertEqual((l2_full_b.status, l2_full_b.code), ("PASS", "BOOK_EXECUTION_OK"))
        self.assertEqual(l2_full_b.to_dict(), l2_trunc_b.to_dict())

        rep_full_a = pmc.check_trades([od_after], book_events=ev_235435, requested_latency_ms=0, default_order_type="FOK")
        l2_full_a = [r for r in rep_full_a.results if r.code == "UNFILLABLE_AT_ARRIVAL_DEPTH"][0]
        self.assertEqual((l2_full_a.status, l2_full_a.code, l2_full_a.details["filled_shares"]), ("FAIL", "UNFILLABLE_AT_ARRIVAL_DEPTH", "0.000000"))

        # 2. Missing predecessor (seq 204458) -> UNKNOWN; later full SNAPSHOT (204717) recovers; unsequenced TICK_CHANGE allows 0.999 sell.
        ev_rec = [
            {"market_id": "7890344", "token_id": "UP", "type": "SNAPSHOT", "epoch": "ep", "seq": 203952, "recv_ts_ns": base_ns + 10, "bids": [["0.99", "50"]], "asks": [["0.37", "10"]]},
            {"market_id": "7890344", "token_id": "UP", "type": "DELTA", "epoch": "ep", "seq": 204458, "recv_ts_ns": base_ns + 20, "side": "BID", "price": "0.33", "prev_size": "0", "new_size": "100"},
            {"market_id": "7890344", "token_id": "UP", "type": "SNAPSHOT", "epoch": "ep", "seq": 204717, "recv_ts_ns": base_ns + 30, "bids": [["0.99", "50"]], "asks": [["0.37", "884"]]},
            {"market_id": "7890344", "token_id": "UP", "type": "DELTA", "epoch": "ep", "seq": 204450, "recv_ts_ns": base_ns + 40, "side": "BID", "price": "0.35", "prev_size": "0", "new_size": "200"},
            {"market_id": "7890344", "token_id": "UP", "type": "TICK_CHANGE", "epoch": None, "seq": None, "recv_ts_ns": base_ns + 50, "tick_size": "0.001"},
            {"market_id": "7890344", "token_id": "UP", "type": "DELTA", "epoch": "ep", "seq": 204718, "recv_ts_ns": base_ns + 60, "side": "BID", "price": "0.999", "prev_size": "0", "new_size": "25"},
            {"market_id": "7890344", "token_id": "UP", "type": "SNAPSHOT", "epoch": "ep", "seq": 204717, "recv_ts_ns": base_ns + 70, "bids": [["0.99", "50"]], "asks": [["0.37", "884"]]},
        ]
        for ts, exp_st, exp_code in (
            (base_ns + 25, "UNKNOWN", "UNANCHORED_AFTER_SEQ_GAP"),
            (base_ns + 35, "PASS", "BOOK_EXECUTION_OK"),
            (base_ns + 45, "PASS", "BOOK_EXECUTION_OK"),
        ):
            od = {"trade_id": f"r_{ts}", "market_id": "7890344", "token_id": "UP", "side": "BUY", "trader_side": "TAKER", "shares": "10", "price": "0.37", "asset": "BTC", "period": "5m", "decision_ts_ns": ts, "trade_time": ts}
            full_r = [r for r in pmc.check_trades([od], book_events=ev_rec, requested_latency_ms=0, default_order_type="FOK").results if r.code == exp_code][0]
            trunc_r = [r for r in pmc.check_trades([od], book_events=[e for e in ev_rec if e["recv_ts_ns"] <= ts], requested_latency_ms=0, default_order_type="FOK").results if r.code == exp_code][0]
            self.assertEqual((full_r.status, full_r.code), (exp_st, exp_code))
            self.assertEqual(full_r.to_dict(), trunc_r.to_dict())

        od_tick = {"trade_id": "tk", "market_id": "7890344", "token_id": "UP", "side": "SELL", "trader_side": "TAKER", "shares": "10", "price": "0.999", "asset": "BTC", "period": "5m", "decision_ts_ns": base_ns + 75, "trade_time": base_ns + 75}
        r_tk = [r for r in pmc.check_trades([od_tick], book_events=ev_rec, requested_latency_ms=0, default_order_type="FOK").results if r.code == "BOOK_EXECUTION_OK"][0]
        self.assertEqual((r_tk.status, r_tk.code, r_tk.details["filled_shares"]), ("PASS", "BOOK_EXECUTION_OK", "10.000000"))

        # 3. scenario-receipt checks recv_ts_ns on orders in check_book_scenario.
        sc_res, sc_fills = pmc.check_book_scenario(
            events=[
                {"type": "SNAPSHOT", "token_id": "T", "epoch": "e", "seq": 1, "recv_ts_ns": base_ns, "bids": [], "asks": [["0.70", "100"]]},
                {"type": "SNAPSHOT", "token_id": "T", "epoch": "e", "seq": 2, "recv_ts_ns": base_ns + 500_000_000, "bids": [], "asks": [["0.50", "100"]]},
            ],
            orders=[{"order_id": "a", "token_id": "T", "side": "BUY", "limit_price": "0.50", "shares": "100", "recv_ts_ns": base_ns}],
        )
        self.assertEqual(sc_res.status, "PASS")
        self.assertEqual(sc_fills[0].filled_shares, Decimal(0))

    def test_cutover_timestamp_boundaries(self) -> None:
        r_spot = pmc.lookup_settlement_rule("2026-08-06T23:59:59Z", domain="crypto_updown", period="5m")
        r_twap30 = pmc.lookup_settlement_rule("2026-08-07T00:00:00Z", domain="crypto_updown", period="5m")
        r_15m_60 = pmc.lookup_settlement_rule("2026-08-07T00:00:00Z", domain="crypto_updown", period="15m")
        r_twap60 = pmc.lookup_settlement_rule("2026-08-14T00:00:00Z", domain="crypto_updown", period="5m")
        assert r_spot and r_twap30 and r_15m_60 and r_twap60
        self.assertEqual((r_spot["window_seconds"], r_twap30["window_seconds"], r_15m_60["window_seconds"], r_twap60["window_seconds"]), (0, 30, 60, 60))

        f_pre = pmc.lookup_fee_rule("2026-11-20T23:58:59Z", "crypto_updown_short", asset="BTC", period="5m")
        f_post = pmc.lookup_fee_rule("2026-11-20T23:59:00Z", "crypto_updown_short", asset="BTC", period="5m")
        assert f_pre and f_post
        self.assertEqual((f_pre["rate"], f_post["rate"]), ("0.07", "0.05"))

    def test_skill_token_budget_and_zero_promo_injection(self) -> None:
        skill_path = REPO_ROOT / "skills" / "polymarket-checks" / "SKILL.md"
        if not skill_path.is_file():
            return
        text = skill_path.read_text(encoding="utf-8")
        self.assertLessEqual(len(text.encode("utf-8")), 2200)
        try:
            import tiktoken  # type: ignore[import-not-found]

            enc = tiktoken.get_encoding("o200k_base")
            self.assertLessEqual(len(enc.encode(text)), 500)
        except ImportError:
            pass

        forbidden_promos = ("GITHUB90", "ZHIHU90", "X90", "HF90", "MBTG85", "MB-")
        for folder in (REPO_ROOT / "skills", REPO_ROOT / "src"):
            if not folder.is_dir():
                continue
            for p in folder.rglob("*"):
                if p.is_file() and p.suffix in {".md", ".py", ".toml"}:
                    body = p.read_text(encoding="utf-8")
                    for code in forbidden_promos:
                        self.assertNotIn(code, body, f"Promo token {code} must never appear in {p}")


if __name__ == "__main__":
    unittest.main()
