"""Verify all 50 bundled cross-language JSON test vectors and offline demo artifacts."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import polymarket_checks as pmc
from polymarket_checks import _selftest as selftest_mod


class BundledCaseVectorsTest(unittest.TestCase):
    def test_all_50_vectors_pass(self) -> None:
        report = pmc.run_builtin_cases()
        self.assertFalse(report.has_failures, msg=str([r for r in report.results if r.status != "PASS"]))
        self.assertEqual(len(report.results), 50)
        self.assertEqual(report.counts["PASS"], 50)
        self.assertEqual(report.counts["FAIL"], 0)

    def test_individual_suite_counts(self) -> None:
        expected_counts = {
            "fees": 15,
            "identity": 8,
            "settlement": 8,
            "clocks": 10,
            "book": 9,
        }
        for name, expected in expected_counts.items():
            suite = pmc.load_case_suite(name)
            self.assertEqual(len(suite["cases"]), expected, f"Unexpected vector count in {name}.json")

    def test_vector_runner_catches_tampered_expected_fields(self) -> None:
        """Meta-test proving mutating expected_rate or expected_formula breaks run_builtin_cases()."""
        orig_loader = selftest_mod.load_case_suite

        def mutate_rate(name: str):
            data = orig_loader(name)
            if name == "fees":
                data = {
                    **data,
                    "cases": [
                        {
                            **c,
                            "expected": {**c["expected"], "expected_rate": "0.99"} if idx == 0 else c["expected"],
                        }
                        for idx, c in enumerate(data["cases"])
                    ],
                }
            return data

        with patch.object(selftest_mod, "load_case_suite", side_effect=mutate_rate):
            rep = pmc.run_builtin_cases()
            self.assertTrue(rep.has_failures)
            self.assertEqual(rep.counts["FAIL"], 1)

        def mutate_formula(name: str):
            data = orig_loader(name)
            if name == "settlement":
                data = {
                    **data,
                    "cases": [
                        {
                            **c,
                            "expected": (
                                {**c["expected"], "expected_formula": "wrong_formula"} if idx == 0 else c["expected"]
                            ),
                        }
                        for idx, c in enumerate(data["cases"])
                    ],
                }
            return data

        with patch.object(selftest_mod, "load_case_suite", side_effect=mutate_formula):
            rep = pmc.run_builtin_cases()
            self.assertTrue(rep.has_failures)
            self.assertEqual(rep.counts["FAIL"], 1)

        def mutate_null_code(name: str):
            data = orig_loader(name)
            if name == "fees":
                data = {
                    **data,
                    "cases": [
                        {**c, "expected": {**c["expected"], "code": None} if idx == 0 else c["expected"]}
                        for idx, c in enumerate(data["cases"])
                    ],
                }
            return data

        with patch.object(selftest_mod, "load_case_suite", side_effect=mutate_null_code):
            rep = pmc.run_builtin_cases()
            self.assertTrue(rep.has_failures)
            self.assertEqual(rep.counts["FAIL"], 1)

        def inject_unknown_key(name: str):
            data = orig_loader(name)
            if name == "clocks":
                data = {
                    **data,
                    "cases": [
                        {**c, "expected": {**c["expected"], "typo_field": "x"} if idx == 0 else c["expected"]}
                        for idx, c in enumerate(data["cases"])
                    ],
                }
            return data

        with patch.object(selftest_mod, "load_case_suite", side_effect=inject_unknown_key):
            rep = pmc.run_builtin_cases()
            self.assertTrue(rep.has_failures)
            self.assertEqual(rep.counts["FAIL"], 1)

    def test_demo_summary_consistency(self) -> None:
        demo = pmc.load_case_suite("demo_summary")
        self.assertEqual(demo["fee_case"]["historical_fee_usdc"], "1.75000")
        self.assertEqual(demo["fee_case"]["current_metadata_fee_usdc"], "0.25000")
        self.assertEqual(demo["settlement_3d_case"]["comparable_rounds"], 863)
        self.assertEqual(demo["settlement_3d_case"]["spot_vs_twap60_flips"], 69)
        self.assertEqual(demo["execution_case"]["paired_comparable_signals"], 21)
        self.assertEqual(demo["settlement_case"]["spot_vs_twap60_flips"], 23)
        self.assertEqual(demo["settlement_case"]["comparable_rounds"], 287)


if __name__ == "__main__":
    unittest.main()
