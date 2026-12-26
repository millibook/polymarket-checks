"""Historical and current Polymarket trading fee verification.

Polymarket's Fee Structure V2 formula charges takers:
    fee_usdc = round(shares * rate * (price * (1 - price)) ** exponent, decimals)
Makers pay zero platform trading fee. Gamma API retroactively returns updated category
coefficients on archived pre-2026-11-20 markets, so historical backtests must resolve
fees by trade timestamp against a versioned rule ledger rather than live metadata.
"""

from __future__ import annotations

import decimal as dec_mod
from decimal import Decimal
from typing import Any

from ._resources import decimal_context, format_rate, load_polymarket_ledger, parse_decimal, parse_utc_timestamp_s
from ._types import CheckResult

FEE_QUANT = Decimal("0.00001")
ZERO_FEE = Decimal("0.00000")
_ROUNDING_MODES: dict[str, str] = {
    "ROUND_HALF_UP": dec_mod.ROUND_HALF_UP,
    "ROUND_HALF_EVEN": dec_mod.ROUND_HALF_EVEN,
    "ROUND_DOWN": dec_mod.ROUND_DOWN,
    "ROUND_UP": dec_mod.ROUND_UP,
}


def _precision_cfg(ledger: dict[str, Any] | None = None) -> tuple[Decimal, str]:
    data = ledger if ledger is not None else load_polymarket_ledger()
    cfg = data.get("fee_precision", {})
    decimals = int(cfg.get("decimals", 5))
    quant = Decimal(1).scaleb(-decimals)
    rname = str(cfg.get("rounding", "ROUND_HALF_UP"))
    if rname not in _ROUNDING_MODES:
        raise ValueError(f"Unsupported fee rounding mode in ledger: {rname!r}")
    return quant, _ROUNDING_MODES[rname]


def _eval_formula(
    formula: str,
    shares: Decimal,
    price: Decimal,
    rate: Decimal,
    exponent: int,
) -> Decimal | None:
    if formula == "shares_p_one_minus_p":
        return shares * rate * ((price * (Decimal(1) - price)) ** int(exponent))
    return None


def calc_taker_fee(
    shares: str | int | Decimal,
    price: str | int | Decimal,
    rate: str | int | Decimal,
    *,
    exponent: int = 1,
    is_maker: bool = False,
    formula: str = "shares_p_one_minus_p",
) -> Decimal:
    """Compute exact ledger-quantized Polymarket platform fee in USDC."""
    with decimal_context():
        quant, rounding = _precision_cfg()
        c = parse_decimal(shares, "shares")
        p = parse_decimal(price, "price")
        r = parse_decimal(rate, "rate")
        if c < 0:
            raise ValueError(f"shares must be non-negative (got {c})")
        if p <= 0 or p >= 1:
            raise ValueError(f"price must be strictly inside (0, 1) (got {p})")
        if r < 0:
            raise ValueError(f"rate must be non-negative (got {r})")
        if is_maker or c == 0 or r == 0:
            return ZERO_FEE.quantize(quant)
        raw = _eval_formula(formula, c, p, r, exponent)
        if raw is None:
            raise ValueError(f"Unsupported fee formula: {formula!r}")
        return raw.quantize(quant, rounding=rounding)


def lookup_fee_rule(
    trade_time: str | int,
    category: str,
    *,
    asset: str | None = None,
    period: str | None = None,
    ledger: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Find the unique matching historical fee rule for a trade timestamp and market scope.

    Raises RuntimeError if overlapping ledger intervals match the same query. When `asset`
    or `period` is omitted (`None`), only wildcard rules (`"*"`) match so asset-specific
    rates are never guessed silently.
    """
    ts_s = parse_utc_timestamp_s(trade_time)
    cat_norm = category.strip().lower()
    asset_norm = asset.strip().upper() if asset else None
    period_norm = period.strip().lower() if period else None

    data = ledger if ledger is not None else load_polymarket_ledger()
    matches: list[dict[str, Any]] = []
    for rule in data.get("fee_rules", ()):
        rule_cats = {rule["category"].lower(), *(a.lower() for a in rule.get("aliases", ()))}
        if cat_norm not in rule_cats:
            continue
        assets = [a.upper() for a in rule.get("assets", ["*"])]
        if "*" not in assets and (asset_norm is None or asset_norm not in assets):
            continue
        periods = [p.lower() for p in rule.get("periods", ["*"])]
        if "*" not in periods and (period_norm is None or period_norm not in periods):
            continue
        start_s = parse_utc_timestamp_s(rule["effective_from"])
        end_raw = rule.get("effective_to")
        end_s = parse_utc_timestamp_s(end_raw) if end_raw else None
        if ts_s >= start_s and (end_s is None or ts_s < end_s):
            matches.append(rule)

    if len(matches) > 1:
        ids = [str(m.get("id")) for m in matches]
        raise RuntimeError(f"Ambiguous overlapping fee rules for ({category}, {asset}, {period}) at {trade_time}: {ids}")
    return matches[0] if matches else None


def resolve_fee_parameters(
    *,
    trade_time: str | int | float | None,
    category: str = "crypto_updown_short",
    asset: str | None = None,
    period: str | None = None,
    is_maker: bool | None = False,
    explicit_rate: str | int | Decimal | None = None,
    explicit_exponent: int | None = None,
    ledger: dict[str, Any] | None = None,
) -> tuple[CheckResult | None, Decimal, int, str, str]:
    """Single source of truth for fee parameters across `check_fee` and L2 execution."""
    with decimal_context():
        if is_maker is True:
            return None, ZERO_FEE, 1, "shares_p_one_minus_p", "maker_zero"

        if explicit_rate is not None:
            exp_rate = parse_decimal(explicit_rate, "explicit_rate")
            if exp_rate < 0 or exp_rate >= 1:
                raise ValueError(f"explicit_rate must lie in [0, 1) (got {exp_rate})")
            exponent = int(explicit_exponent) if explicit_exponent is not None else 1
            if exponent < 1:
                raise ValueError(f"explicit_exponent must be >= 1 (got {exponent})")
            return None, exp_rate, exponent, "shares_p_one_minus_p", "explicit_rate"

        if trade_time is None:
            return (
                CheckResult(
                    status="UNKNOWN",
                    code="MISSING_FEE_TIMESTAMP",
                    summary="Cannot resolve historical fee rule without trade_time, decision_ts_ns, or explicit_rate.",
                    details={"expected_rate": None, "expected_fee": None},
                ),
                ZERO_FEE,
                1,
                "shares_p_one_minus_p",
                "missing",
            )

        rule = lookup_fee_rule(trade_time, category, asset=asset, period=period, ledger=ledger)
        if rule is None:
            return (
                CheckResult(
                    status="UNKNOWN",
                    code="UNMODELED_FEE_ERA",
                    summary=f"No verified historical fee rule covers ({category}, {asset}, {period}) at {trade_time}.",
                    details={"expected_rate": None, "expected_fee": None},
                ),
                ZERO_FEE,
                1,
                "shares_p_one_minus_p",
                "unmodeled",
            )

        exp_rate = Decimal(rule["rate"])
        exponent = int(rule.get("exponent", 1))
        formula = str(rule.get("formula", "shares_p_one_minus_p"))
        rule_id = str(rule["id"])
        if explicit_exponent is not None and int(explicit_exponent) != exponent:
            return (
                CheckResult(
                    status="FAIL",
                    code="HISTORICAL_FEE_EXPONENT_MISMATCH",
                    summary=f"Claimed fee_exponent={explicit_exponent} disagrees with historical rule {rule_id} (exponent={exponent}).",
                    details={
                        "rule_id": rule_id,
                        "expected_rate": format_rate(exp_rate),
                        "expected_exponent": exponent,
                        "claimed_exponent": int(explicit_exponent),
                    },
                ),
                exp_rate,
                exponent,
                formula,
                rule_id,
            )
        if _eval_formula(formula, Decimal(1), Decimal("0.5"), exp_rate, exponent) is None:
            return (
                CheckResult(
                    status="UNKNOWN",
                    code="UNSUPPORTED_FEE_FORMULA",
                    summary=f"Rule {rule_id} references unsupported fee formula {formula!r}.",
                    details={"rule_id": rule_id, "expected_rate": format_rate(exp_rate), "expected_fee": None},
                ),
                exp_rate,
                exponent,
                formula,
                rule_id,
            )
        return None, exp_rate, exponent, formula, rule_id


def _is_flag_1000_misuse(raw_clob_base_fee: int | None, claimed: Decimal, expected_fee: Decimal) -> bool:
    """Only attribute a mismatch to the legacy 1000 flag when fee magnitude matches multiplier misuse."""
    return raw_clob_base_fee == 1000 and expected_fee > ZERO_FEE and claimed >= expected_fee * Decimal(2)


def check_fee(
    *,
    shares: str | int | Decimal,
    price: str | int | Decimal,
    claimed_fee: str | int | Decimal,
    trade_time: str | int | None,
    category: str = "crypto_updown_short",
    asset: str | None = None,
    period: str | None = None,
    is_maker: bool | None = False,
    explicit_rate: str | int | Decimal | None = None,
    explicit_exponent: int | None = None,
    raw_clob_base_fee: int | None = None,
    tolerance: Decimal = Decimal("0.00000"),
) -> CheckResult:
    """Verify a backtest's claimed fee against explicit metadata or the versioned fee ledger."""
    with decimal_context():
        ledger = load_polymarket_ledger()
        quant, rounding = _precision_cfg(ledger)
        claimed = parse_decimal(claimed_fee, "claimed_fee").quantize(quant, rounding=rounding)
        tol = parse_decimal(tolerance, "tolerance")
        if tol < 0:
            raise ValueError(f"tolerance must be non-negative (got {tol})")

        if is_maker is True:
            zero_s = f"{ZERO_FEE.quantize(quant):.5f}"
            if claimed != ZERO_FEE:
                return CheckResult(
                    status="FAIL",
                    code="MAKER_CHARGED_TAKER_FEE",
                    summary=f"Maker fill charged {claimed:.5f} USDC; Polymarket charges 0 platform fee to makers.",
                    details={"expected_rate": "0.00", "expected_fee": zero_s, "claimed_fee": f"{claimed:.5f}"},
                )
            return CheckResult(
                status="PASS",
                code="FEE_OK",
                summary=f"Maker fill correctly charged {zero_s} USDC.",
                details={"expected_rate": "0.00", "expected_fee": zero_s, "claimed_fee": zero_s},
            )

        err, exp_rate, exponent, formula, rule_id = resolve_fee_parameters(
            trade_time=trade_time,
            category=category,
            asset=asset,
            period=period,
            is_maker=False,
            explicit_rate=explicit_rate,
            explicit_exponent=explicit_exponent,
            ledger=ledger,
        )
        if err is not None:
            return CheckResult(
                status=err.status,
                code=err.code,
                summary=err.summary,
                details={**err.details, "claimed_fee": f"{claimed:.5f}"},
            )

        taker_fee = calc_taker_fee(shares, price, exp_rate, exponent=exponent, is_maker=False, formula=formula)
        rate_s = format_rate(exp_rate)
        ok_taker = abs(claimed - taker_fee) <= tol
        ok_maker = abs(claimed - ZERO_FEE) <= tol

        if is_maker is None:
            if ok_taker and ok_maker:
                return CheckResult(
                    status="PASS",
                    code="FEE_OK",
                    summary=f"Fee ${claimed:.5f} matches both Maker and Taker ({rule_id}, rate={rate_s}).",
                    details={"rule_id": rule_id, "expected_rate": rate_s, "expected_fee": f"{taker_fee:.5f}", "claimed_fee": f"{claimed:.5f}"},
                )
            if ok_taker != ok_maker:
                side_hit = "MAKER" if ok_maker else "TAKER"
                return CheckResult(
                    status="UNKNOWN",
                    code="AMBIGUOUS_LIQUIDITY_ROLE",
                    summary=(
                        f"Fee ${claimed:.5f} matches {side_hit} only (Taker=${taker_fee:.5f}, Maker=$0.00000); "
                        "supply trader_side/is_maker or --default-role taker."
                    ),
                    details={"rule_id": rule_id, "expected_rate": rate_s, "expected_fee": f"{taker_fee:.5f}", "claimed_fee": f"{claimed:.5f}", "matched_role": side_hit},
                )

        if not ok_taker:
            diff = claimed - taker_fee
            pct = f"{(diff / taker_fee * Decimal(100)):+.1f}%" if taker_fee > ZERO_FEE else "n/a"
            extra_flag = {"raw_clob_base_fee": 1000} if raw_clob_base_fee == 1000 else {}
            if _is_flag_1000_misuse(raw_clob_base_fee, claimed, taker_fee):
                return CheckResult(
                    status="FAIL",
                    code="LEGACY_FEE_RATE_FLAG_MISUSE",
                    summary="CLOB /fee-rate base_fee=1000 is a deprecated boolean flag, not an executable fee rate.",
                    details={"rule_id": rule_id, "expected_rate": rate_s, "expected_fee": f"{taker_fee:.5f}", "claimed_fee": f"{claimed:.5f}", **extra_flag},
                )
            return CheckResult(
                status="FAIL",
                code="HISTORICAL_FEE_MISMATCH",
                summary=(
                    f"Claimed fee ${claimed:.5f} disagrees with historical rule {rule_id} "
                    f"(rate={rate_s} -> expected ${taker_fee:.5f}, delta {diff:+.5f} USDC / {pct})."
                ),
                details={"rule_id": rule_id, "expected_rate": rate_s, "expected_fee": f"{taker_fee:.5f}", "claimed_fee": f"{claimed:.5f}", "diff_usdc": f"{diff:+.5f}", **extra_flag},
            )

        return CheckResult(
            status="PASS",
            code="FEE_OK",
            summary=f"Fee ${claimed:.5f} matches rule {rule_id} (rate={rate_s}).",
            details={"rule_id": rule_id, "expected_rate": rate_s, "expected_fee": f"{taker_fee:.5f}", "claimed_fee": f"{claimed:.5f}"},
        )


def check_vwap_fee(
    *,
    shares: Decimal,
    vwap: Decimal,
    claimed_fee: Decimal,
    trade_time: str | int | None,
    category: str = "crypto_updown_short",
    asset: str | None = None,
    period: str | None = None,
    is_maker: bool | None = False,
    explicit_rate: Decimal | None = None,
    explicit_exponent: int | None = None,
    raw_clob_base_fee: int | None = None,
    simulated_fee: Decimal | None = None,
    fill_count: int | None = None,
    tolerance: Decimal = Decimal("0.00000"),
) -> CheckResult:
    """Verify aggregate VWAP orders against L2 simulated per-slice fees or rigorous concave bounds."""
    with decimal_context():
        ledger = load_polymarket_ledger()
        quant, rounding = _precision_cfg(ledger)
        claimed = claimed_fee.quantize(quant, rounding=rounding)
        if is_maker is True:
            return check_fee(
                shares=shares, price=vwap, claimed_fee=claimed, trade_time=trade_time,
                category=category, asset=asset, period=period, is_maker=True,
                explicit_rate=explicit_rate, explicit_exponent=explicit_exponent,
                raw_clob_base_fee=raw_clob_base_fee, tolerance=tolerance,
            )
        if simulated_fee is not None:
            sim_q = simulated_fee.quantize(quant, rounding=rounding)
            ok_sim = abs(claimed - sim_q) <= tolerance
            if is_maker is None and not ok_sim and abs(claimed - ZERO_FEE) <= tolerance:
                return CheckResult(
                    "UNKNOWN", "AMBIGUOUS_LIQUIDITY_ROLE",
                    f"Aggregate fee ${claimed:.5f} matches Maker ($0.00000) only; L2 Taker slice fee is ${sim_q:.5f}.",
                    {"expected_fee": f"{sim_q:.5f}", "claimed_fee": f"{claimed:.5f}"},
                )
            if ok_sim:
                return CheckResult(
                    "PASS", "FEE_OK",
                    f"Aggregate VWAP fee ${claimed:.5f} matches L2 per-slice fee ${sim_q:.5f}.",
                    {"expected_fee": f"{sim_q:.5f}", "claimed_fee": f"{claimed:.5f}"},
                )
            extra_flag = {"raw_clob_base_fee": 1000} if raw_clob_base_fee == 1000 else {}
            code = "LEGACY_FEE_RATE_FLAG_MISUSE" if _is_flag_1000_misuse(raw_clob_base_fee, claimed, sim_q) else "HISTORICAL_FEE_MISMATCH"
            return CheckResult(
                "FAIL", code,
                f"Aggregate VWAP fee ${claimed:.5f} disagrees with L2 per-slice fee ${sim_q:.5f}.",
                {"expected_fee": f"{sim_q:.5f}", "claimed_fee": f"{claimed:.5f}", **extra_flag},
            )

        err, exp_rate, exponent, formula, rule_id = resolve_fee_parameters(
            trade_time=trade_time, category=category, asset=asset, period=period,
            is_maker=False, explicit_rate=explicit_rate, explicit_exponent=explicit_exponent, ledger=ledger,
        )
        if err is not None:
            return CheckResult(err.status, err.code, err.summary, {**err.details, "claimed_fee": f"{claimed:.5f}"})
        if exp_rate == 0:
            return check_fee(
                shares=shares, price=vwap, claimed_fee=claimed, trade_time=trade_time,
                category=category, asset=asset, period=period, is_maker=is_maker,
                explicit_rate=exp_rate, explicit_exponent=exponent, raw_clob_base_fee=raw_clob_base_fee, tolerance=tolerance,
            )
        rate_s = format_rate(exp_rate)
        if exponent == 1 and formula == "shares_p_one_minus_p":
            exp_val = vwap.as_tuple().exponent
            decimals = max(0, -exp_val) if isinstance(exp_val, int) else 6
            half_step = Decimal(5).scaleb(-(decimals + 1))
            half = Decimal("0.5")
            lo_p = max(Decimal(0), vwap - half_step)
            hi_p = min(Decimal(1), vwap + half_step)
            p_upper = half if lo_p <= half <= hi_p else (hi_p if hi_p < half else lo_p)
            unrounded_upper = shares * exp_rate * p_upper * (Decimal(1) - p_upper)
            if fill_count is not None and fill_count >= 1:
                bound_raw = unrounded_upper + Decimal(fill_count) * (quant / Decimal(2))
            else:
                # For unknown slice count, round_half_up_5(u) <= 2u holds unconditionally for all u >= 0.
                bound_raw = Decimal(2) * unrounded_upper
            upper_fee = bound_raw.quantize(quant, rounding=dec_mod.ROUND_UP)
            if claimed > upper_fee + tolerance:
                extra_flag = {"raw_clob_base_fee": 1000} if raw_clob_base_fee == 1000 else {}
                code = "LEGACY_FEE_RATE_FLAG_MISUSE" if _is_flag_1000_misuse(raw_clob_base_fee, claimed, unrounded_upper) else "HISTORICAL_FEE_MISMATCH"
                return CheckResult(
                    "FAIL", code,
                    f"Aggregate VWAP fee ${claimed:.5f} exceeds rigorous concave upper bound ${upper_fee:.5f} (rate={rate_s}).",
                    {"rule_id": rule_id, "expected_rate": rate_s, "upper_bound_fee": f"{upper_fee:.5f}", "claimed_fee": f"{claimed:.5f}", **extra_flag},
                )
        return CheckResult(
            "UNKNOWN", "AGGREGATE_VWAP_FEE_REQUIRES_SLICES",
            f"Aggregate VWAP fee ${claimed:.5f} cannot be verified exactly without per-level fill slices or L2 book replay.",
            {"rule_id": rule_id, "expected_rate": rate_s, "claimed_fee": f"{claimed:.5f}"},
        )
