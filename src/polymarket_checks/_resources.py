"""Offline resource loading and strict UTC timestamp/decimal parsing (standard library only)."""

from __future__ import annotations

import datetime as dt
import importlib.resources
import json
import math
import tomllib
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any


@lru_cache(maxsize=1)
def load_polymarket_ledger() -> dict[str, Any]:
    """Load the bundled versioned Polymarket TOML rules ledger."""
    pkg = importlib.resources.files("polymarket_checks")
    raw = pkg.joinpath("rules/polymarket.toml").read_bytes()
    return tomllib.loads(raw.decode("utf-8"))


def _cases_dir() -> Path:
    """Locate bundled JSON test cases in both wheel installs and repo checkouts."""
    pkg_dir = Path(__file__).resolve().parent
    bundled = pkg_dir / "_bundled_cases"
    if bundled.is_dir():
        return bundled
    repo_cases = pkg_dir.parents[1] / "cases"
    if repo_cases.is_dir():
        return repo_cases
    raise FileNotFoundError("Bundled test cases directory was not found.")


def load_case_suite(name: str) -> dict[str, Any]:
    """Load a named JSON test vector file (e.g., 'fees', 'identity', 'demo_summary')."""
    filename = name if name.endswith(".json") else f"{name}.json"
    target = _cases_dir() / filename
    return json.loads(target.read_text(encoding="utf-8"))


def parse_timestamp_ns(value: str | int | float, field_name: str = "timestamp") -> tuple[int, str]:
    """Parse ISO-8601 UTC or epoch s/ms/us/ns into `(utc_ns, resolution)`.

    Rejects booleans, non-positive values, and ambiguous out-of-band integers.
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Unsupported {field_name} value: {value!r}")

    if isinstance(value, int):
        if value <= 0:
            raise ValueError(f"{field_name} must be positive (got {value})")
        if 10**9 <= value < 10**11:
            return value * 1_000_000_000, "s"
        if 10**12 <= value < 10**14:
            return value * 1_000_000, "ms"
        if 10**15 <= value < 10**17:
            return value * 1_000, "us"
        if 10**18 <= value < 10**20:
            return value, "ns"
        raise ValueError(f"Ambiguous epoch integer scale for {field_name}: {value}")

    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"Non-finite or non-positive {field_name}: {value!r}")
        if 10**9 <= value < 10**11:
            dec = Decimal(str(value))
            res = "s" if dec == dec.to_integral_value() else "iso_subsec"
            return int(dec * Decimal(1_000_000_000)), res
        if value.is_integer():
            return parse_timestamp_ns(int(value), field_name)
        raise ValueError(f"Refusing lossy float epoch {field_name}: {value!r}")

    if isinstance(value, dt.datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=dt.timezone.utc)
        utc_dt = aware.astimezone(dt.timezone.utc)
        whole_s = int(dt.datetime(utc_dt.year, utc_dt.month, utc_dt.day, utc_dt.hour, utc_dt.minute, utc_dt.second, tzinfo=dt.timezone.utc).timestamp())
        if utc_dt.microsecond:
            return whole_s * 1_000_000_000 + utc_dt.microsecond * 1_000, "iso_subsec"
        return whole_s * 1_000_000_000, "iso_s"

    if isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"Empty {field_name} string")
        if s.isdigit():
            return parse_timestamp_ns(int(s), field_name)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        has_frac = False
        frac_ns = 0
        # Preserve up to nanosecond precision on ISO-8601 fractional seconds without float drift.
        t_sep = "T" if "T" in s else (" " if " " in s else "")
        base_str = s
        if t_sep and "." in s.split(t_sep, 1)[1]:
            date_part, time_part = s.split(t_sep, 1)
            tz_idx = -1
            for ch in ("+", "-"):
                pos = time_part.rfind(ch)
                if pos > time_part.find("."):
                    tz_idx = pos
                    break
            tz_part = time_part[tz_idx:] if tz_idx != -1 else ""
            clock_part = time_part[:tz_idx] if tz_idx != -1 else time_part
            hms, frac = clock_part.split(".", 1)
            if not frac.isdigit():
                raise ValueError(f"Invalid fractional seconds in {field_name}: {value!r}")
            has_frac = any(ch != "0" for ch in frac)
            frac_ns = int(frac[:9].ljust(9, "0"))
            base_str = f"{date_part}{t_sep}{hms}{tz_part}"
        parsed = dt.datetime.fromisoformat(base_str)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        whole_s = int(parsed.astimezone(dt.timezone.utc).timestamp())
        return whole_s * 1_000_000_000 + frac_ns, ("iso_subsec" if has_frac else "iso_s")

    raise ValueError(f"Unsupported UTC timestamp representation for {field_name}: {value!r}")


def parse_utc_timestamp_s(value: str | int | float) -> int:
    """Parse an ISO-8601 UTC string or epoch seconds/ms/us/ns into UTC seconds."""
    ts_ns, _ = parse_timestamp_ns(value, "timestamp")
    return ts_ns // 1_000_000_000


def parse_decimal(value: str | int | Decimal, field_name: str) -> Decimal:
    """Parse a decimal value without binary floating-point conversion drift.

    Passing a binary float directly is rejected so callers convert from exact string
    representations rather than propagating IEEE-754 rounding artifacts.
    """
    if isinstance(value, bool):
        raise ValueError(f"{field_name} cannot be a boolean")
    if isinstance(value, float):
        raise ValueError(f"{field_name} must be passed as str, int, or Decimal (got float {value!r})")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{field_name} must be finite (got {value!r})")
        return value
    try:
        dec = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal for {field_name}: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{field_name} must be finite (got {value!r})")
    return dec


def coerce_table_decimal(value: Any, field_name: str, *, allow_float: bool = True) -> Decimal:
    """Coerce tabular/DataFrame numeric cells safely into finite Decimals."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} cannot be a boolean")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be finite (got {value!r})")
        if not allow_float:
            raise ValueError(f"{field_name} float values rejected in strict mode (got {value!r})")
        return Decimal(str(value))
    return parse_decimal(value, field_name)
