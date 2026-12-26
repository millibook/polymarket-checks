"""Offline resource loading, frozen ledger isolation, and exact decimal/UTC parsing."""

from __future__ import annotations

import contextlib
import datetime as dt
import decimal as dec_mod
import importlib.resources
import json
import math
import tomllib
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

# Fixed high-precision context with zero traps so host decimal.getcontext() mutations never affect checks.
PMC_DECIMAL_CONTEXT = dec_mod.Context(prec=38, rounding=dec_mod.ROUND_HALF_EVEN, traps=[])


@contextlib.contextmanager
def decimal_context() -> Iterator[dec_mod.Context]:
    """Run decimal arithmetic under a fixed, host-isolated 38-digit context."""
    with dec_mod.localcontext(PMC_DECIMAL_CONTEXT) as ctx:
        yield ctx


def format_rate(rate: Decimal) -> str:
    """Format a fee rate without truncating significant decimals (min 2 fraction digits)."""
    with decimal_context():
        norm = rate.normalize()
        if norm == 0:
            return "0.00"
        text = format(norm, "f")
        if "." not in text:
            return f"{text}.00"
        whole, frac = text.split(".", 1)
        if len(frac) < 2:
            frac = frac.ljust(2, "0")
        return f"{whole}.{frac}"


def _freeze(obj: Any) -> Any:
    if isinstance(obj, dict):
        return MappingProxyType({k: _freeze(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return tuple(_freeze(x) for x in obj)
    return obj


def _thaw_copy(obj: Any) -> Any:
    if isinstance(obj, (dict, MappingProxyType)):
        return {k: _thaw_copy(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_thaw_copy(x) for x in obj]
    return obj


@lru_cache(maxsize=1)
def _frozen_polymarket_ledger() -> MappingProxyType[str, Any]:
    pkg = importlib.resources.files("polymarket_checks")
    raw = pkg.joinpath("rules/polymarket.toml").read_bytes()
    return _freeze(tomllib.loads(raw.decode("utf-8")))


def load_polymarket_ledger() -> dict[str, Any]:
    """Return an isolated mutable copy of the bundled versioned Polymarket TOML ledger."""
    return _thaw_copy(_frozen_polymarket_ledger())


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
    return json.loads(target.read_text(encoding="utf-8-sig"))


def _parse_int_epoch_ns(value: int, field_name: str) -> tuple[int, str]:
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


def _parse_iso_ns(raw_str: str, field_name: str) -> tuple[int, str]:
    s = raw_str[:-1] + "+00:00" if raw_str.endswith("Z") else raw_str
    has_frac = False
    frac_ns = 0
    t_sep = "T" if "T" in s else (" " if " " in s else "")
    base_str = s
    if t_sep and "." in s.split(t_sep, 1)[1]:
        date_part, time_part = s.split(t_sep, 1)
        tz_idx = max(
            (time_part.rfind(ch) for ch in ("+", "-") if time_part.rfind(ch) > time_part.find(".")),
            default=-1,
        )
        tz_part = time_part[tz_idx:] if tz_idx != -1 else ""
        clock_part = time_part[:tz_idx] if tz_idx != -1 else time_part
        hms, frac = clock_part.split(".", 1)
        if not frac.isdigit():
            raise ValueError(f"Invalid fractional seconds in {field_name}: {raw_str!r}")
        has_frac = any(ch != "0" for ch in frac)
        frac_ns = int(frac[:9].ljust(9, "0"))
        base_str = f"{date_part}{t_sep}{hms}{tz_part}"
    parsed = dt.datetime.fromisoformat(base_str)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    whole_s = int(parsed.astimezone(dt.timezone.utc).timestamp())
    return whole_s * 1_000_000_000 + frac_ns, ("iso_subsec" if has_frac else "iso_s")


def parse_timestamp_ns(value: str | int | float, field_name: str = "timestamp") -> tuple[int, str]:
    """Parse ISO-8601 UTC or epoch s/ms/us/ns into `(utc_ns, resolution)`.

    Rejects booleans, non-positive values, and ambiguous out-of-band integers.
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Unsupported {field_name} value: {value!r}")

    if isinstance(value, int):
        return _parse_int_epoch_ns(value, field_name)

    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"Non-finite or non-positive {field_name}: {value!r}")
        if 10**9 <= value < 10**11:
            with decimal_context():
                dec = Decimal(str(value))
                res = "s" if dec == dec.to_integral_value() else "iso_subsec"
                return int(dec * Decimal(1_000_000_000)), res
        if value.is_integer():
            return _parse_int_epoch_ns(int(value), field_name)
        raise ValueError(f"Refusing lossy float epoch {field_name}: {value!r}")

    if isinstance(value, dt.datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=dt.timezone.utc)
        utc_dt = aware.astimezone(dt.timezone.utc)
        whole_s = int(
            dt.datetime(
                utc_dt.year, utc_dt.month, utc_dt.day,
                utc_dt.hour, utc_dt.minute, utc_dt.second,
                tzinfo=dt.timezone.utc,
            ).timestamp()
        )
        if utc_dt.microsecond:
            return whole_s * 1_000_000_000 + utc_dt.microsecond * 1_000, "iso_subsec"
        return whole_s * 1_000_000_000, "iso_s"

    if isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"Empty {field_name} string")
        if s.isdigit():
            return _parse_int_epoch_ns(int(s), field_name)
        return _parse_iso_ns(s, field_name)

    raise ValueError(f"Unsupported UTC timestamp representation for {field_name}: {value!r}")


def parse_utc_timestamp_s(value: str | int | float) -> int:
    """Parse an ISO-8601 UTC string or epoch seconds/ms/us/ns into UTC seconds."""
    ts_ns, _ = parse_timestamp_ns(value, "timestamp")
    return ts_ns // 1_000_000_000


def parse_decimal(value: str | int | Decimal, field_name: str) -> Decimal:
    """Parse a decimal value without binary floating-point conversion drift."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} cannot be a boolean")
    if isinstance(value, float):
        raise ValueError(f"{field_name} must be passed as str, int, or Decimal (got float {value!r})")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{field_name} must be finite (got {value!r})")
        return value
    with decimal_context():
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
        with decimal_context():
            return Decimal(str(value))
    return parse_decimal(value, field_name)
