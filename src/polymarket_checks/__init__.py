"""Offline correctness checks and cross-language test vectors for Polymarket research."""

from ._resources import (
    coerce_table_decimal,
    load_case_suite,
    load_polymarket_ledger,
    parse_timestamp_ns,
)
from ._types import CheckResult, Status, SuiteReport
from .book import OrderBookVerifier, SimulatedFill, check_book_scenario, extract_event_clock_ns, price_to_units, tick_to_units
from .checks import check_trades, run_builtin_cases
from .clocks import check_clock_causality
from .fees import calc_taker_fee, check_fee, lookup_fee_rule, resolve_fee_parameters
from .identity import check_keyset_query, resolve_outcome_asset
from .inputs import iter_book_events_for_orders, load_column_map, load_rows, load_rows_with_schema
from .settlement import check_settlement, infer_grid_open_time_s, lookup_settlement_rule

__version__ = "0.1.2"

__all__ = [
    "__version__",
    "CheckResult",
    "OrderBookVerifier",
    "SimulatedFill",
    "Status",
    "SuiteReport",
    "calc_taker_fee",
    "check_book_scenario",
    "check_clock_causality",
    "check_fee",
    "check_keyset_query",
    "check_settlement",
    "check_trades",
    "coerce_table_decimal",
    "extract_event_clock_ns",
    "infer_grid_open_time_s",
    "iter_book_events_for_orders",
    "load_case_suite",
    "load_column_map",
    "load_polymarket_ledger",
    "load_rows",
    "load_rows_with_schema",
    "lookup_fee_rule",
    "lookup_settlement_rule",
    "parse_timestamp_ns",
    "price_to_units",
    "resolve_fee_parameters",
    "resolve_outcome_asset",
    "run_builtin_cases",
    "tick_to_units",
]
