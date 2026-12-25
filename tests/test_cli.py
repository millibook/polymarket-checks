"""CLI integration tests: demo, selftest, temporal L2 replay, slim CSVs, strict mode, and external maps."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from polymarket_checks.cli import main

REPO_ROOT = Path(__file__).resolve().parents[1]


class CliIntegrationTest(unittest.TestCase):
    def _run_cli(self, argv: list[str], stdin_data: str | None = None) -> tuple[int, str]:
        buf = io.StringIO()
        old_stdin = io.StringIO(stdin_data) if stdin_data is not None else None
        with contextlib.redirect_stdout(buf):
            if old_stdin is not None:
                import sys

                prev = sys.stdin
                sys.stdin = old_stdin
                try:
                    rc = main(argv)
                finally:
                    sys.stdin = prev
            else:
                rc = main(argv)
        return rc, buf.getvalue()

    def test_demo_and_selftest_json(self) -> None:
        rc_demo, out_demo = self._run_cli(["demo", "--json"])
        self.assertEqual(rc_demo, 0)
        payload = json.loads(out_demo)
        self.assertEqual(payload["vector_suite"]["total"], 50)
        self.assertEqual(payload["vector_suite"]["counts"]["FAIL"], 0)

        rc_self, out_self = self._run_cli(["selftest", "--json"])
        self.assertEqual(rc_self, 0)
        s_payload = json.loads(out_self)
        self.assertEqual(s_payload["counts"]["PASS"], 50)

    def test_temporal_500ms_future_book_counterexample(self) -> None:
        """At t=0 ask is 0.70, dropping to 0.50 at +500ms. Order limit 0.50 must FAIL at 0/205ms, PASS at 1000ms, SKIP at -1ms."""
        events = [
            {
                "type": "SNAPSHOT",
                "recv_ts_ns": 1_797_552_000_000_000_000,
                "token_id": "tok_yes",
                "epoch": "e1",
                "seq": 1,
                "bids": [["0.68", "200"]],
                "asks": [["0.70", "200"]],
            },
            {
                "type": "DELTA",
                "recv_ts_ns": 1_797_552_000_500_000_000,
                "token_id": "tok_yes",
                "epoch": "e1",
                "seq": 2,
                "side": "ASK",
                "price": "0.50",
                "prev_size": "0",
                "new_size": "200",
            },
        ]
        order = (
            json.dumps(
                {
                    "trade_id": "cx_1",
                    "decision_ts_ns": 1_797_552_000_000_000_000,
                    "trade_time": "2026-12-18T00:00:00Z",
                    "category": "crypto_updown_short",
                    "asset": "BTC",
                    "period": "5m",
                    "token_id": "tok_yes",
                    "side": "BUY",
                    "shares": "100",
                    "price": "0.50",
                    "claimed_fee": "1.25000",
                }
            )
            + "\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            bp = Path(tmp) / "events.json"
            bp.write_text(json.dumps(events), encoding="utf-8")

            for lat, exp_rc, exp_l2_code in (
                (0, 1, "UNFILLABLE_AT_ARRIVAL_DEPTH"),
                (205, 1, "UNFILLABLE_AT_ARRIVAL_DEPTH"),
                (1000, 0, "BOOK_EXECUTION_OK"),
            ):
                rc, out = self._run_cli(["check", "-", "--book-events", str(bp), "--latency-ms", str(lat), "--json"], stdin_data=order)
                self.assertEqual(rc, exp_rc, f"lat={lat}: {out}")
                codes = [r["code"] for r in json.loads(out)["results"]]
                self.assertIn(exp_l2_code, codes)

            # Disabling latency check (-1) must NOT run book replay at all.
            rc_skip, out_skip = self._run_cli(["check", "-", "--book-events", str(bp), "--latency-ms", "-1", "--json"], stdin_data=order)
            self.assertEqual(rc_skip, 0)
            rep_skip = json.loads(out_skip)
            self.assertEqual(rep_skip["metadata"]["coverage"]["l2_execution"]["status"], "SKIPPED")
            self.assertNotIn("BOOK_EXECUTION_OK", [r["code"] for r in rep_skip["results"]])

    def test_slim_and_dirty_csvs_never_false_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Slim valid CSV with zero verifiable trading columns -> exit code 2 (not 0!).
            slim = Path(tmp) / "slim.csv"
            slim.write_text(
                "timestamp,token_id,side,shares,price,pnl\n"
                "2026-12-18T10:00:00Z,tok_a,BUY,100,0.50,2.5\n",
                encoding="utf-8",
            )
            rc_slim, out_slim = self._run_cli(["check", str(slim), "--json"])
            self.assertEqual(rc_slim, 2)
            rep = json.loads(out_slim)
            self.assertEqual(rep["metadata"]["coverage"]["input_validity"]["status"], "PASS")
            self.assertEqual(rep["metadata"]["coverage"]["fees"]["status"], "SKIPPED")

            # 2. Dirty CSV with negative shares and price > 1 -> exit code 1 (FAIL!).
            dirty = Path(tmp) / "dirty.csv"
            dirty.write_text(
                "timestamp,token_id,side,shares,price\n"
                "2026-12-18T10:00:00Z,tok_a,BUY,-50,1.12\n",
                encoding="utf-8",
            )
            rc_dirty, out_dirty = self._run_cli(["check", str(dirty), "--json"])
            self.assertEqual(rc_dirty, 1)
            codes = [r["code"] for r in json.loads(out_dirty)["results"]]
            self.assertIn("INVALID_SHARES", codes)
            self.assertIn("INVALID_PRICE_BOUNDS", codes)

            # 3. --require fees fails exit code 1 when fee column absent.
            rc_req, _ = self._run_cli(["check", str(slim), "--require", "fees", "--json"])
            self.assertEqual(rc_req, 1)

    def test_external_third_party_csv_with_custom_toml_map(self) -> None:
        external_csv = (
            "ext_tx,exec_iso,mkt_group,ticker,window_str,order_dir,contracts,fill_px,commission_usd\n"
            "bot_001,2026-07-05T18:00:00Z,sports,NBA,match,BUY,200,0.40,1.44000\n"
            "bot_002,2026-07-12T18:00:00Z,sports,NBA,match,BUY,200,0.40,1.44000\n"
        )
        mapping_toml = (
            "[columns]\n"
            'trade_id = "ext_tx"\n'
            'trade_time = "exec_iso"\n'
            'category = "mkt_group"\n'
            'asset = "ticker"\n'
            'period = "window_str"\n'
            'side = "order_dir"\n'
            'shares = "contracts"\n'
            'price = "fill_px"\n'
            'claimed_fee = "commission_usd"\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            csv_p = tdir / "third_party_bot.csv"
            map_p = tdir / "columns.toml"
            csv_p.write_text(external_csv, encoding="utf-8")
            map_p.write_text(mapping_toml, encoding="utf-8")

            rc, out = self._run_cli(["check", str(csv_p), "--map", str(map_p), "--latency-ms", "-1", "--json"])
            self.assertEqual(rc, 1)
            rep = json.loads(out)
            self.assertEqual(rep["counts"]["PASS"], 1)
            self.assertEqual(rep["counts"]["FAIL"], 1)
            codes = [r["code"] for r in rep["results"]]
            self.assertEqual(codes, ["FEE_OK", "HISTORICAL_FEE_MISMATCH"])

    def test_stdin_jsonl_and_l2_book_events_replay_and_float_coercion(self) -> None:
        book_events = [
            {
                "type": "SNAPSHOT",
                "token_id": "tok_yes",
                "epoch": "e1",
                "seq": 1,
                "bids": [["0.48", "200"]],
                "asks": [["0.50", "150"]],
            }
        ]
        jsonl_rows = (
            json.dumps(
                {
                    "trade_id": "stdin_1",
                    "trade_time": "2026-12-18T10:00:00Z",
                    "category": "crypto_updown_short",
                    "asset": "BTC",
                    "period": "5m",
                    "token_id": "tok_yes",
                    "side": "BUY",
                    "shares": 100.0,
                    "price": 0.5,
                    "claimed_fee": 1.25,
                }
            )
            + "\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            book_p = Path(tmp) / "l2.json"
            book_p.write_text(json.dumps(book_events), encoding="utf-8")
            rc, out = self._run_cli(
                ["check", "-", "--book-events", str(book_p), "--json"],
                stdin_data=jsonl_rows,
            )
            self.assertEqual(rc, 0)
            rep = json.loads(out)
            self.assertEqual(rep["counts"]["FAIL"], 0)
            self.assertEqual(rep["counts"]["UNKNOWN"], 0)
            self.assertEqual(rep["counts"]["PASS"], 2)


if __name__ == "__main__":
    unittest.main()
