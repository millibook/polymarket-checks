"""Flexible trade/signal row loaders and immutable boundary parsers."""

from __future__ import annotations

import csv
import io
import json
import math
import sys
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from ._matching import PRICE_QUANT, price_to_units, tick_to_units
from ._resources import coerce_table_decimal, decimal_context, parse_decimal, parse_timestamp_ns
from ._types import CheckResult, LiquidityRole, _BookEvent, _TradeRecord
from .clocks import CLOCK_SKEW_TOLERANCE_NS, MIN_EPOCH_NS

# Conservative unambiguous default column aliases; ambiguous columns must be mapped explicitly.
DEFAULT_ALIASES: dict[str, tuple[str, ...]] = {
    "trade_id": ("trade_id", "fill_id", "id"),
    "order_id": ("order_id",),
    "trade_time": ("trade_time", "trade_ts", "timestamp", "ts"),
    "executed_at": ("executed_at", "execution_time", "fill_time"),
    "open_time": ("open_time", "market_open_time", "open_ts_ms"),
    "market_id": ("market_id",),
    "decision_ts_ns": ("decision_ts_ns", "signal_ts_ns", "signal_time"),
    "recv_ts_ns": ("recv_ts_ns", "book_recv_ts_ns"),
    "available_ts_ns": ("available_ts_ns",),
    "exchange_ts_ms": ("exchange_ts_ms", "book_exchange_ts_ms"),
    "bucket_start_ns": ("bucket_start_ns",),
    "bucket_width_ns": ("bucket_width_ns",),
    "close_ts_ms": ("close_ts_ms", "market_close_ts_ms"),
    "resolved_ts_ms": ("resolved_ts_ms", "market_resolved_ts_ms"),
    "uses_settlement_label": ("uses_settlement_label",),
    "is_post_resolution_snapshot": ("is_post_resolution_snapshot",),
    "clock_source": ("clock_source",),
    "domain": ("domain",),
    "category": ("category",),
    "asset": ("asset", "coin", "symbol"),
    "period": ("period", "timeframe"),
    "token_id": ("token_id", "asset_id"),
    "side": ("side", "taker_side", "direction"),
    "trader_side": ("trader_side", "liquidity_role", "role"),
    "is_maker": ("is_maker",),
    "shares": ("shares", "size", "quantity_shares"),
    "price": ("price",),
    "fill_price": ("fill_price", "claimed_fill_price"),
    "limit_price": ("limit_price", "order_limit_price"),
    "vwap": ("vwap", "avg_fill_price", "claimed_vwap"),
    "claimed_fee": ("claimed_fee", "claimed_fee_usdc", "fee", "fee_usdc", "taker_fee_usdc"),
    "explicit_rate": ("explicit_rate", "fee_schedule_rate"),
    "fee_exponent": ("fee_exponent",),
    "raw_clob_base_fee": ("raw_clob_base_fee", "raw_base_fee"),
    "version": ("version", "protocol_version"),
    "outcomes": ("outcomes",),
    "clob_token_ids": ("clob_token_ids", "clobTokenIds"),
    "position_ids": ("position_ids", "positionIds"),
    "target_outcome": ("target_outcome", "outcome"),
    "price_to_beat": ("price_to_beat", "strike"),
    "close_spot": ("close_spot", "spot_close"),
    "official_settlement_price": ("official_settlement_price", "settlement_price", "official_twap", "twap_close"),
    "claimed_winner": ("claimed_winner",),
    "claimed_formula": ("claimed_formula",),
    "claimed_window_seconds": ("claimed_window_seconds", "twap_window_sec"),
}

_TRUE_TOKENS = frozenset({"1", "true", "yes"})
_FALSE_TOKENS = frozenset({"0", "false", "no"})
_PARQUET_BOOK_COLS = (
    "market_id", "token_id", "event_type", "type", "exchange_ts_ms", "recv_ts_ns", "timestamp_ns",
    "epoch", "seq", "side", "price", "prev_size", "new_size", "tick_size", "new_tick_size",
    "gap_reset", "is_checkpoint", "bids", "asks", "bid_prices", "bid_sizes", "ask_prices", "ask_sizes",
)


def load_column_map(map_path: str | Path | None) -> dict[str, str]:
    """Load an optional TOML mapping `{canonical_field = "user_column_name"}`."""
    if map_path is None:
        return {}
    raw = Path(map_path).read_bytes()
    parsed = tomllib.loads(raw.decode("utf-8-sig"))
    section = parsed.get("columns", parsed)
    return {str(k): str(v) for k, v in section.items() if isinstance(v, str)}


def _is_missing(value: Any) -> bool:
    if value is None or value == "":
        return True
    return isinstance(value, float) and math.isnan(value)


def _iter_tabular_records(source: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract row dicts and original column names from Python iterables or DataFrames."""
    cls_mod = type(source).__module__.split(".")[0]
    cls_name = type(source).__name__
    if cls_mod == "polars" and hasattr(source, "iter_rows") and hasattr(source, "columns"):
        return list(source.iter_rows(named=True)), [str(c) for c in source.columns]
    if cls_mod == "pandas" and hasattr(source, "to_dict") and hasattr(source, "columns"):
        return list(source.to_dict(orient="records")), [str(c) for c in source.columns]
    if cls_mod == "pyarrow" and hasattr(source, "to_pylist") and hasattr(source, "column_names"):
        return list(source.to_pylist()), [str(c) for c in source.column_names]
    if cls_mod == "duckdb" or (cls_name == "DuckDBPyRelation" and hasattr(source, "fetchall")):
        cols = [str(c) for c in source.columns]
        return [dict(zip(cols, tup, strict=True)) for tup in source.fetchall()], cols

    raw_rows = list(source)
    cols: list[str] = []
    seen: set[str] = set()
    for row in raw_rows:
        if not isinstance(row, Mapping):
            raise TypeError(f"Expected Mapping rows, got {type(row).__name__}")
        for k in row.keys():
            ks = str(k)
            if ks not in seen:
                seen.add(ks)
                cols.append(ks)
    return [dict(r) for r in raw_rows], cols


def normalize_row(row: Mapping[str, Any], user_map: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Map a user dictionary/CSV row into canonical field names without fabricating defaults."""
    umap = user_map or {}
    out: dict[str, Any] = {}
    for canonical, aliases in DEFAULT_ALIASES.items():
        if canonical in umap:
            src_col = umap[canonical]
            if src_col in row and not _is_missing(row[src_col]):
                out[canonical] = row[src_col]
            continue
        for cand in aliases:
            if cand in row and not _is_missing(row[cand]):
                out[canonical] = row[cand]
                break
    return out


def _read_stdin_rows() -> tuple[list[Mapping[str, Any]], list[str]]:
    stdin_text = sys.stdin.read().lstrip("\ufeff")
    first = next((ln.lstrip() for ln in stdin_text.splitlines() if ln.strip()), "")
    if first.startswith("{"):
        rows = [json.loads(ln) for ln in stdin_text.splitlines() if ln.strip()]
        return rows, list(rows[0].keys()) if rows else []
    if first.startswith("["):
        rows = list(json.loads(stdin_text))
        return rows, list(rows[0].keys()) if rows else []
    reader = csv.DictReader(io.StringIO(stdin_text))
    return list(reader), list(reader.fieldnames or ())


def _read_file_rows(path: Path) -> tuple[list[Mapping[str, Any]], list[str]]:
    if not path.is_file():
        raise FileNotFoundError(f"Input file not found: {path}")
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            return list(reader), list(reader.fieldnames or ())
    if suffix in {".jsonl", ".ndjson"}:
        rows = [json.loads(ln) for ln in path.read_text(encoding="utf-8-sig").splitlines() if ln.strip()]
        return rows, list(rows[0].keys()) if rows else []
    if suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(payload, dict) and "rows" in payload:
            rows = list(payload["rows"])
        elif isinstance(payload, list):
            rows = payload
        else:
            raise ValueError("JSON input must be a list of objects or {'rows': [...]}")
        return rows, list(rows[0].keys()) if rows else []
    if suffix == ".parquet":
        try:
            import duckdb  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Reading .parquet files requires optional DuckDB support: pip install 'polymarket-checks[parquet]'"
            ) from exc
        con = duckdb.connect()
        try:
            rel = con.execute("SELECT * FROM read_parquet(?)", [str(path)])
            cols = [str(d[0]) for d in rel.description]
            return [dict(zip(cols, tup, strict=True)) for tup in rel.fetchall()], cols
        finally:
            con.close()
    raise ValueError(f"Unsupported input extension {suffix!r}; expected .csv, .jsonl, .json, or .parquet")


def load_rows_with_schema(
    source: str | Path | Iterable[Mapping[str, Any]] | Any,
    *,
    column_map: str | Path | Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Read rows plus raw column names without mutating caller inputs."""
    umap: Mapping[str, str] = load_column_map(column_map) if isinstance(column_map, (str, Path)) else (column_map or {})
    if not isinstance(source, (str, Path)):
        raw_rows, cols = _iter_tabular_records(source)
    elif str(source) == "-":
        raw_rows, cols = _read_stdin_rows()
    else:
        raw_rows, cols = _read_file_rows(Path(source))
    return [normalize_row(r, umap) for r in raw_rows], cols


def load_rows(
    source: str | Path | Iterable[Mapping[str, Any]] | Any,
    *,
    column_map: str | Path | Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Read normalized rows from CSV, JSONL, JSON, DataFrames, or optional Parquet."""
    rows, _ = load_rows_with_schema(source, column_map=column_map)
    return rows


def _parse_bool_strict(val: Any, field_name: str = "flag") -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in _TRUE_TOKENS:
            return True
        if norm in _FALSE_TOKENS:
            return False
    raise ValueError(f"Invalid boolean for {field_name}: {val!r} (expected true/false/yes/no/1/0)")


def _parse_role(row: Mapping[str, Any], row_id: str, errs: list[CheckResult]) -> LiquidityRole | None:
    maker_flag: bool | None = None
    trader_role: LiquidityRole | None = None
    if "is_maker" in row:
        try:
            maker_flag = _parse_bool_strict(row["is_maker"], "is_maker")
        except ValueError as exc:
            errs.append(CheckResult("FAIL", "INVALID_BOOLEAN_FLAG", f"[{row_id}] {exc}", {"row_id": row_id, "field": "is_maker"}))
    if "trader_side" in row:
        raw = str(row["trader_side"]).strip().upper()
        if raw in {"MAKER", "TAKER"}:
            trader_role = raw  # type: ignore[assignment]
        else:
            errs.append(
                CheckResult("FAIL", "INVALID_LIQUIDITY_ROLE", f"[{row_id}] trader_side must be MAKER or TAKER (got {row['trader_side']!r}).", {"row_id": row_id})
            )
    if maker_flag is not None and trader_role is not None:
        implied: LiquidityRole = "MAKER" if maker_flag else "TAKER"
        if implied != trader_role:
            errs.append(
                CheckResult("FAIL", "CONFLICTING_LIQUIDITY_ROLE", f"[{row_id}] trader_side={trader_role} conflicts with is_maker={maker_flag}.", {"row_id": row_id})
            )
            return None
        return trader_role
    if trader_role is not None:
        return trader_role
    if maker_flag is not None:
        return "MAKER" if maker_flag else "TAKER"
    return None


def _freeze_seq(val: Any) -> str | tuple[Any, ...] | None:
    if val is None:
        return None
    if isinstance(val, (list, tuple)):
        return tuple(val)
    return str(val)


def _parse_price_field(row: Mapping[str, Any], key: str, row_id: str, allow_float: bool, errs: list[CheckResult]) -> Decimal | None:
    if key not in row:
        return None
    try:
        px = coerce_table_decimal(row[key], key, allow_float=allow_float)
        if px <= 0 or px >= 1:
            errs.append(CheckResult("FAIL", "INVALID_PRICE_BOUNDS", f"[{row_id}] Binary market {key} must lie strictly in (0, 1) (got {px}).", {"row_id": row_id, "field": key, "price": str(px)}))
            return None
        return px
    except ValueError as exc:
        errs.append(CheckResult("FAIL", "INVALID_PRICE_BOUNDS", f"[{row_id}] {exc}", {"row_id": row_id, "field": key}))
        return None


def _parse_positive_int_opt(row: Mapping[str, Any], key: str, row_id: str, errs: list[CheckResult], err_code: str, *, allow_zero: bool = False) -> int | None:
    if key not in row:
        return None
    raw = row[key]
    try:
        if isinstance(raw, bool) or isinstance(raw, float):
            raise ValueError(f"{key} must be an integer (got {raw!r})")
        val = int(str(raw).strip())
        if val < (0 if allow_zero else 1):
            raise ValueError(f"{key} out of bounds (got {val})")
        return val
    except ValueError as exc:
        errs.append(CheckResult("FAIL", err_code, f"[{row_id}] {exc}", {"row_id": row_id, "field": key}))
        return None


def _parse_row_ids(
    idx: int, row: Mapping[str, Any], seen_trade_ids: set[str], seen_order_ids: set[str], errs: list[CheckResult]
) -> tuple[str, str | None, str | None]:
    trade_id = str(row["trade_id"]).strip() if "trade_id" in row else None
    order_id = str(row["order_id"]).strip() if "order_id" in row else None
    if trade_id is not None:
        row_id = trade_id
        if trade_id in seen_trade_ids:
            errs.append(CheckResult("FAIL", "DUPLICATE_TRADE_ID", f"[{row_id}] Duplicate trade identifier detected.", {"row_id": row_id}))
        seen_trade_ids.add(trade_id)
    elif order_id is not None:
        # Multiple partial fills can legitimately share one order_id.
        row_id = f"{order_id}#{idx}" if order_id in seen_order_ids else order_id
        seen_order_ids.add(order_id)
    else:
        row_id = f"row-{idx}"
    return row_id, trade_id, order_id


def _parse_row_prices(
    row: Mapping[str, Any],
    row_id: str,
    side: Literal["BUY", "SELL"] | None,
    allow_float: bool,
    errs: list[CheckResult],
) -> tuple[Decimal | None, Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
    shares: Decimal | None = None
    if "shares" in row:
        try:
            sh = coerce_table_decimal(row["shares"], "shares", allow_float=allow_float)
            if sh <= 0:
                errs.append(CheckResult("FAIL", "INVALID_SHARES", f"[{row_id}] shares must be strictly positive (got {sh}).", {"row_id": row_id, "shares": str(sh)}))
            else:
                shares = sh
        except ValueError as exc:
            errs.append(CheckResult("FAIL", "INVALID_SHARES", f"[{row_id}] {exc}", {"row_id": row_id}))

    price = _parse_price_field(row, "price", row_id, allow_float, errs)
    fill_price = _parse_price_field(row, "fill_price", row_id, allow_float, errs)
    limit_price = _parse_price_field(row, "limit_price", row_id, allow_float, errs)
    vwap = _parse_price_field(row, "vwap", row_id, allow_float, errs)

    with decimal_context():
        if limit_price is not None and side in {"BUY", "SELL"}:
            for fname, fval in (("fill_price", fill_price), ("vwap", vwap), ("price", price)):
                if fval is None:
                    continue
                breach = (side == "BUY" and fval > limit_price) or (side == "SELL" and fval < limit_price)
                if breach:
                    errs.append(
                        CheckResult(
                            "FAIL", "EXECUTION_EXCEEDS_LIMIT_PRICE",
                            f"[{row_id}] {fname} {fval} breaches {side} limit_price {limit_price}.",
                            {"row_id": row_id, "field": fname, "limit_price": str(limit_price), "execution_price": str(fval)},
                        )
                    )
        for ka, va, kb, vb in (
            ("fill_price", fill_price, "price", price),
            ("vwap", vwap, "fill_price", fill_price),
            ("vwap", vwap, "price", price),
        ):
            if va is not None and vb is not None and abs(va - vb) > PRICE_QUANT:
                errs.append(
                    CheckResult(
                        "FAIL", "CONFLICTING_EXECUTION_PRICES",
                        f"[{row_id}] {ka}={va} conflicts with {kb}={vb} (use limit_price for order limits).",
                        {"row_id": row_id, ka: str(va), kb: str(vb)},
                    )
                )
    return shares, price, fill_price, limit_price, vwap


def _parse_row_fees_and_role(
    row: Mapping[str, Any], row_id: str, allow_float: bool, errs: list[CheckResult]
) -> tuple[LiquidityRole | None, Decimal | None, Decimal | None, int | None, int | None, int | None, bool, bool]:
    role = _parse_role(row, row_id, errs)
    claimed_fee: Decimal | None = None
    if "claimed_fee" in row:
        try:
            fee = coerce_table_decimal(row["claimed_fee"], "claimed_fee", allow_float=allow_float)
            if fee < 0:
                errs.append(CheckResult("FAIL", "INVALID_FEE_VALUE", f"[{row_id}] claimed_fee must be non-negative (got {fee}).", {"row_id": row_id, "claimed_fee": str(fee)}))
            else:
                claimed_fee = fee
        except ValueError as exc:
            errs.append(CheckResult("FAIL", "INVALID_FEE_VALUE", f"[{row_id}] {exc}", {"row_id": row_id}))

    explicit_rate: Decimal | None = None
    if "explicit_rate" in row:
        try:
            er = coerce_table_decimal(row["explicit_rate"], "explicit_rate", allow_float=allow_float)
            if er < 0 or er >= 1:
                raise ValueError(f"explicit_rate must lie in [0, 1) (got {er})")
            explicit_rate = er
        except ValueError as exc:
            errs.append(CheckResult("FAIL", "INVALID_FEE_VALUE", f"[{row_id}] {exc}", {"row_id": row_id}))

    fee_exp = _parse_positive_int_opt(row, "fee_exponent", row_id, errs, "INVALID_FEE_VALUE")
    raw_base_fee = _parse_positive_int_opt(row, "raw_clob_base_fee", row_id, errs, "INVALID_FEE_VALUE", allow_zero=True)
    claimed_win_sec = _parse_positive_int_opt(row, "claimed_window_seconds", row_id, errs, "INVALID_SETTLEMENT_WINDOW", allow_zero=True)

    uses_label = False
    if "uses_settlement_label" in row:
        try:
            uses_label = _parse_bool_strict(row["uses_settlement_label"], "uses_settlement_label")
        except ValueError as exc:
            errs.append(CheckResult("FAIL", "INVALID_BOOLEAN_FLAG", f"[{row_id}] {exc}", {"row_id": row_id, "field": "uses_settlement_label"}))

    is_post_res = False
    if "is_post_resolution_snapshot" in row:
        try:
            is_post_res = _parse_bool_strict(row["is_post_resolution_snapshot"], "is_post_resolution_snapshot")
        except ValueError as exc:
            errs.append(CheckResult("FAIL", "INVALID_BOOLEAN_FLAG", f"[{row_id}] {exc}", {"row_id": row_id, "field": "is_post_resolution_snapshot"}))

    return role, claimed_fee, explicit_rate, fee_exp, raw_base_fee, claimed_win_sec, uses_label, is_post_res


def _parse_row_timestamps(
    row: Mapping[str, Any], row_id: str, errs: list[CheckResult]
) -> tuple[int | None, str | None, int | None, int | None, str | None]:
    tt_ns: int | None = None
    tt_res: str | None = None
    if "trade_time" in row:
        try:
            tt_ns, tt_res = parse_timestamp_ns(row["trade_time"], "trade_time")
        except ValueError as exc:
            errs.append(CheckResult("FAIL", "INVALID_TIMESTAMP", f"[{row_id}] {exc}", {"row_id": row_id}))

    ex_ns: int | None = None
    if "executed_at" in row:
        try:
            ex_ns, _ = parse_timestamp_ns(row["executed_at"], "executed_at")
        except ValueError as exc:
            errs.append(CheckResult("FAIL", "INVALID_TIMESTAMP", f"[{row_id}] {exc}", {"row_id": row_id}))

    dec_ns: int | None = None
    dec_res: str | None = None
    dec_raw = row.get("decision_ts_ns")
    if dec_raw is not None:
        try:
            dec_ns, dec_res = parse_timestamp_ns(dec_raw, "decision_ts_ns")
        except ValueError:
            # Leave dec_ns=None so clocks.py emits INVALID_CLOCK_UNIT_SCALE on out-of-band ints/strings.
            dec_ns = None

    return tt_ns, tt_res, ex_ns, dec_ns, dec_res


def _parse_trade_row(
    idx: int,
    row: Mapping[str, Any],
    seen_trade_ids: set[str],
    seen_order_ids: set[str],
    *,
    allow_float: bool,
) -> tuple[_TradeRecord | None, list[CheckResult]]:
    """Parse one normalized row into an immutable `_TradeRecord` with zero input mutation."""
    errs: list[CheckResult] = []
    row_id, trade_id, order_id = _parse_row_ids(idx, row, seen_trade_ids, seen_order_ids, errs)

    side: Literal["BUY", "SELL"] | None = None
    if "side" in row:
        s_u = str(row["side"]).strip().upper()
        if s_u in {"BUY", "SELL"}:
            side = s_u  # type: ignore[assignment]
        else:
            errs.append(CheckResult("FAIL", "INVALID_SIDE", f"[{row_id}] side must be BUY or SELL (got {row['side']!r}).", {"row_id": row_id, "side": str(row["side"])}))

    shares, price, fill_price, limit_price, vwap = _parse_row_prices(row, row_id, side, allow_float, errs)
    role, claimed_fee, explicit_rate, fee_exp, raw_base_fee, claimed_win_sec, uses_label, is_post_res = (
        _parse_row_fees_and_role(row, row_id, allow_float, errs)
    )
    tt_ns, tt_res, ex_ns, dec_ns, dec_res = _parse_row_timestamps(row, row_id, errs)

    if errs:
        return None, errs

    has_id_claim = (
        "outcomes" in row
        and "target_outcome" in row
        and any(k in row for k in ("clob_token_ids", "position_ids", "version"))
    )
    return _TradeRecord(
        row_index=idx,
        row_id=row_id,
        trade_id=trade_id,
        order_id=order_id,
        market_id=str(row["market_id"]).strip() if "market_id" in row else None,
        domain=str(row["domain"]).strip() if "domain" in row else None,
        category=str(row["category"]).strip() if "category" in row else None,
        asset=str(row["asset"]).strip() if "asset" in row else None,
        period=str(row["period"]).strip() if "period" in row else None,
        version=str(row["version"]).strip() if "version" in row else None,
        outcomes=_freeze_seq(row.get("outcomes")),
        clob_token_ids=_freeze_seq(row.get("clob_token_ids")),
        position_ids=_freeze_seq(row.get("position_ids")),
        has_identity_claim=has_id_claim,
        target_outcome=str(row["target_outcome"]) if "target_outcome" in row else None,
        token_id=str(row["token_id"]).strip() if "token_id" in row else None,
        side=side,
        liquidity_role=role,
        shares=shares,
        price=price,
        fill_price=fill_price,
        limit_price=limit_price,
        vwap=vwap,
        claimed_fee=claimed_fee,
        explicit_rate=explicit_rate,
        fee_exponent=fee_exp,
        raw_clob_base_fee=raw_base_fee,
        decision_ts_ns=dec_ns,
        decision_ts_raw=row.get("decision_ts_ns"),
        decision_ts_res=dec_res,
        trade_time_ns=tt_ns,
        trade_time_raw=row.get("trade_time"),
        trade_time_res=tt_res,
        executed_ts_ns=ex_ns,
        executed_raw=row.get("executed_at"),
        open_time_raw=row.get("open_time"),
        recv_ts_raw=row.get("recv_ts_ns"),
        available_ts_raw=row.get("available_ts_ns"),
        exchange_ts_raw=row.get("exchange_ts_ms"),
        bucket_start_raw=row.get("bucket_start_ns"),
        bucket_width_raw=row.get("bucket_width_ns"),
        close_ts_raw=row.get("close_ts_ms"),
        resolved_ts_raw=row.get("resolved_ts_ms"),
        clock_source=str(row["clock_source"]) if "clock_source" in row else None,
        uses_settlement_label=uses_label,
        is_post_resolution_snapshot=is_post_res,
        price_to_beat=str(row["price_to_beat"]) if "price_to_beat" in row else None,
        close_spot=str(row["close_spot"]) if "close_spot" in row else None,
        official_settlement_price=str(row["official_settlement_price"]) if "official_settlement_price" in row else None,
        claimed_winner=str(row["claimed_winner"]) if "claimed_winner" in row else None,
        claimed_formula=str(row["claimed_formula"]) if "claimed_formula" in row else None,
        claimed_window_seconds=claimed_win_sec,
    ), []


def _parse_ns_field(value: Any, field_name: str) -> int:
    ns_val, res = parse_timestamp_ns(value, field_name)
    if res not in {"ns", "iso_s", "iso_subsec"} or ns_val < MIN_EPOCH_NS:
        raise ValueError(f"{field_name} must be a UTC nanosecond timestamp (got {value!r}, scale={res})")
    return ns_val


def _parse_ms_field(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{field_name} must be an integer millisecond timestamp (got {value!r})")
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    raise ValueError(f"Invalid integer milliseconds for {field_name}: {value!r}")


def extract_event_clock_ns(event: Mapping[str, Any]) -> tuple[int | None, CheckResult | None]:
    """Validate and extract the physical receipt timestamp (ns) of a book event."""
    raw_recv, raw_ts, raw_ex = event.get("recv_ts_ns"), event.get("timestamp_ns"), event.get("exchange_ts_ms")
    recv_ns = ts_ns = ex_ms = None
    try:
        if raw_recv is not None and raw_recv != "":
            recv_ns = _parse_ns_field(raw_recv, "recv_ts_ns")
        if raw_ts is not None and raw_ts != "":
            ts_ns = _parse_ns_field(raw_ts, "timestamp_ns")
        if raw_ex is not None and raw_ex != "":
            ex_ms = _parse_ms_field(raw_ex, "exchange_ts_ms")
    except ValueError as exc:
        return None, CheckResult("FAIL", "INVALID_BOOK_EVENT_CLOCK", str(exc), {"token_id": str(event.get("token_id", ""))})

    if recv_ns is not None and ts_ns is not None and recv_ns != ts_ns:
        return None, CheckResult(
            "FAIL", "CONTRADICTORY_BOOK_EVENT_CLOCK",
            f"Book event carries conflicting timestamp_ns ({ts_ns}) and recv_ts_ns ({recv_ns}).",
            {"token_id": str(event.get("token_id", "")), "timestamp_ns": str(ts_ns), "recv_ts_ns": str(recv_ns)},
        )
    phys_ns = recv_ns if recv_ns is not None else ts_ns
    if phys_ns is not None and ex_ms is not None and ex_ms * 1_000_000 > phys_ns + CLOCK_SKEW_TOLERANCE_NS:
        return None, CheckResult(
            "FAIL", "BUCKET_LABEL_BOOK_EVENT_CLOCK",
            f"Book event exchange_ts_ms ({ex_ms}) exceeds physical receipt clock ({phys_ns / 1e6:.3f}ms); refusing bucket-label timestamps.",
            {"token_id": str(event.get("token_id", "")), "exchange_ts_ms": ex_ms, "recv_ts_ns": str(phys_ns)},
        )
    return phys_ns, None


_VALID_BOOK_EVENT_TYPES = frozenset({"SNAPSHOT", "DELTA", "TICK_CHANGE", "BBO", "BEST_BID_ASK", "GAP_RESET"})


def _coerce_book_decimal(value: Any, field_name: str) -> Decimal:
    return coerce_table_decimal(value, field_name, allow_float=True)


def _coerce_book_price_units(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("price cannot be a boolean")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite price in book event: {value!r}")
        return price_to_units(str(value))
    return price_to_units(value)


def _coerce_book_tick_units(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("tick_size cannot be a boolean")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite tick_size in book event: {value!r}")
        return tick_to_units(str(value))
    return tick_to_units(value)


def _parse_snapshot_side(event: Mapping[str, Any], side: Literal["bids", "asks"]) -> tuple[tuple[int, Decimal], ...] | None:
    raw_pairs: list[tuple[Any, Any]] | None = None
    if side in event and event[side] is not None:
        raw_pairs = [(px, sz) for px, sz in event[side]]
    else:
        px_k = "bid_prices" if side == "bids" else "ask_prices"
        sz_k = "bid_sizes" if side == "bids" else "ask_sizes"
        if px_k in event and sz_k in event and event[px_k] is not None and event[sz_k] is not None:
            prices, sizes = list(event[px_k]), list(event[sz_k])
            if len(prices) != len(sizes):
                raise ValueError(f"Mismatched lengths for {px_k} and {sz_k}")
            raw_pairs = list(zip(prices, sizes, strict=True))
    if raw_pairs is None:
        return None
    label = "bid_size" if side == "bids" else "ask_size"
    out: list[tuple[int, Decimal]] = []
    for px, sz in raw_pairs:
        dec_sz = _coerce_book_decimal(sz, label)
        if dec_sz < 0:
            raise ValueError(f"{label} must be non-negative (got {dec_sz})")
        out.append((_coerce_book_price_units(px), dec_sz))
    return tuple(out)


def _parse_book_event(event: Mapping[str, Any]) -> tuple[_BookEvent | None, CheckResult | None]:
    """Convert any raw book dict (Dict/JSON/JSONL/Parquet) into an immutable `_BookEvent`."""
    phys_ns, clk_err = extract_event_clock_ns(event)
    if clk_err is not None:
        return None, clk_err

    raw_tid = event.get("token_id")
    if raw_tid is None or isinstance(raw_tid, bool) or not str(raw_tid).strip():
        return None, CheckResult("FAIL", "MALFORMED_BOOK_EVENT", "Book event missing valid token_id.")
    token_id = str(raw_tid).strip()

    raw_t = event.get("type")
    raw_et = event.get("event_type")
    t_norm = str(raw_t).strip().upper() if raw_t is not None and str(raw_t).strip() else ""
    et_norm = str(raw_et).strip().upper() if raw_et is not None and str(raw_et).strip() else ""
    if t_norm and et_norm and t_norm != et_norm:
        return None, CheckResult(
            "FAIL", "MALFORMED_BOOK_EVENT",
            f"Book event carries conflicting type ({raw_t!r}) and event_type ({raw_et!r}).",
            {"token_id": token_id, "type": str(raw_t), "event_type": str(raw_et)},
        )
    etype = t_norm or et_norm
    if etype not in _VALID_BOOK_EVENT_TYPES:
        return None, CheckResult(
            "FAIL", "MALFORMED_BOOK_EVENT",
            f"Unsupported book event type: {etype!r}.",
            {"token_id": token_id, "event_type": etype},
        )

    raw_mkt = event.get("market_id")
    mkt_id = str(raw_mkt).strip() if raw_mkt is not None and str(raw_mkt).strip() else None
    epoch = str(event["epoch"]) if event.get("epoch") is not None else None
    raw_seq = event.get("seq")
    if raw_seq is None:
        seq: int | None = None
        invalid_seq = False
    elif isinstance(raw_seq, (bool, float)):
        seq = None
        invalid_seq = True
    elif isinstance(raw_seq, int):
        seq = raw_seq
        invalid_seq = False
    elif isinstance(raw_seq, str):
        s_seq = raw_seq.strip()
        if (s_seq.startswith("-") and s_seq[1:].isdigit()) or s_seq.isdigit():
            seq = int(s_seq)
            invalid_seq = False
        else:
            seq = None
            invalid_seq = True
    else:
        seq = None
        invalid_seq = True

    try:
        gap_reset = _parse_bool_strict(event["gap_reset"], "gap_reset") if event.get("gap_reset") is not None else False
        is_cp = _parse_bool_strict(event["is_checkpoint"], "is_checkpoint") if event.get("is_checkpoint") is not None else False
        tick_raw = event.get("new_tick_size") if event.get("new_tick_size") is not None else event.get("tick_size")
        tick_u = _coerce_book_tick_units(tick_raw) if tick_raw is not None else None
        tick_s = str(tick_raw) if tick_raw is not None else None

        if etype == "TICK_CHANGE" and tick_u is None:
            return None, CheckResult("FAIL", "MALFORMED_BOOK_EVENT", "TICK_CHANGE event missing new_tick_size.", {"token_id": token_id})

        if etype == "SNAPSHOT":
            bids = _parse_snapshot_side(event, "bids")
            asks = _parse_snapshot_side(event, "asks")
            return _BookEvent(
                event_type=etype, token_id=token_id, market_id=mkt_id, recv_ts_ns=phys_ns,
                epoch=epoch, seq=seq, invalid_seq=invalid_seq, gap_reset=gap_reset, is_checkpoint=is_cp,
                tick_units=tick_u, tick_raw=tick_s, bids=bids, asks=asks,
            ), None

        if etype == "DELTA" and not (seq is None and event.get("price") is None and event.get("new_size") is None):
            side_u = str(event.get("side") or "").strip().upper()
            if side_u not in {"BID", "ASK"}:
                return None, CheckResult(
                    "FAIL", "INVALID_BOOK_SIDE",
                    f"Delta event side must be BID or ASK (got {event.get('side')!r}).",
                    {"token_id": token_id, "side": str(event.get("side"))},
                )
            if "price" not in event or event["price"] is None:
                return None, CheckResult("FAIL", "MALFORMED_BOOK_EVENT", "Delta event missing price.", {"token_id": token_id})
            if "new_size" not in event or event["new_size"] is None:
                return None, CheckResult("FAIL", "MALFORMED_BOOK_EVENT", "Delta event missing new_size.", {"token_id": token_id})
            px_raw = event["price"]
            prev_sz = _coerce_book_decimal(event["prev_size"], "prev_size") if event.get("prev_size") is not None else None
            new_sz = _coerce_book_decimal(event["new_size"], "new_size")
            if (prev_sz is not None and prev_sz < 0) or new_sz < 0:
                return None, CheckResult("FAIL", "MALFORMED_BOOK_EVENT", "Delta size must be non-negative.", {"token_id": token_id})
            return _BookEvent(
                event_type=etype, token_id=token_id, market_id=mkt_id, recv_ts_ns=phys_ns,
                epoch=epoch, seq=seq, invalid_seq=invalid_seq, gap_reset=gap_reset, is_checkpoint=is_cp,
                side=side_u,  # type: ignore[arg-type]
                price_units=_coerce_book_price_units(px_raw), price_raw=str(px_raw),
                prev_size=prev_sz, new_size=new_sz, tick_units=tick_u, tick_raw=tick_s,
            ), None

        return _BookEvent(
            event_type=etype, token_id=token_id, market_id=mkt_id, recv_ts_ns=phys_ns,
            epoch=epoch, seq=seq, invalid_seq=invalid_seq, gap_reset=gap_reset, is_checkpoint=is_cp,
            tick_units=tick_u, tick_raw=tick_s,
        ), None
    except (KeyError, ValueError, TypeError) as exc:
        return None, CheckResult("FAIL", "MALFORMED_BOOK_EVENT", f"Invalid book event payload: {exc}", {"token_id": token_id})


def _float_to_str(val: Any) -> str | None:
    if val is None:
        return None
    return str(val)


def _pairs_float_to_str(pairs: Any) -> list[list[str | None]] | None:
    if pairs is None:
        return None
    return [[_float_to_str(px), _float_to_str(sz)] for px, sz in pairs]


def _parquet_row_to_event_dict(raw: Mapping[str, Any]) -> dict[str, Any]:
    ev: dict[str, Any] = {}
    if raw.get("token_id") is not None:
        ev["token_id"] = str(raw["token_id"])
    for k in ("event_type", "type", "market_id", "epoch", "side"):
        if raw.get(k) is not None:
            ev[k] = str(raw[k])
    # Preserve raw types for clock, seq, and boolean flags so validation stays identical across formats.
    for k in ("recv_ts_ns", "timestamp_ns", "exchange_ts_ms", "seq", "gap_reset", "is_checkpoint"):
        if raw.get(k) is not None:
            ev[k] = raw[k]
    for k in ("price", "prev_size", "new_size", "tick_size", "new_tick_size"):
        if raw.get(k) is not None:
            ev[k] = _float_to_str(raw[k])
    for k in ("bids", "asks"):
        if raw.get(k) is not None:
            ev[k] = _pairs_float_to_str(raw[k])
    for k in ("bid_prices", "bid_sizes", "ask_prices", "ask_sizes"):
        if raw.get(k) is not None:
            ev[k] = [_float_to_str(v) for v in raw[k]]
    return ev


def _parquet_clock_filter(avail_cols: set[str], order_ts_ns: list[int], max_latency_ms: int, warmup_ms: int | None) -> tuple[list[str], list[Any]]:
    if not order_ts_ns:
        return [], []
    clauses: list[str] = []
    params: list[Any] = []
    clock_cols = [c for c in ("recv_ts_ns", "timestamp_ns") if c in avail_cols]
    if not clock_cols:
        return [], []
    max_ns = max(order_ts_ns) + max(0, max_latency_ms) * 1_000_000
    upper_terms = [f"{c} <= ?" for c in clock_cols]
    null_terms = [f"{c} IS NULL" for c in clock_cols]
    # Use OR across clock columns so straddling conflicting timestamps still reach Python validation.
    clauses.append(f"({' OR '.join(null_terms + upper_terms)})")
    params.extend([max_ns] * len(clock_cols))
    if warmup_ms is not None and warmup_ms >= 0:
        min_ns = min(order_ts_ns) - warmup_ms * 1_000_000
        lower_terms = [f"{c} >= ?" for c in clock_cols]
        clauses.append(f"({' OR '.join(null_terms + lower_terms)})")
        params.extend([min_ns] * len(clock_cols))
    return clauses, params


def _stream_parquet_book_events(
    bp: Path, orders: list[Mapping[str, Any]], *, max_latency_ms: int, warmup_ms: int | None, batch_size: int
) -> Iterator[dict[str, Any]]:
    try:
        import duckdb  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Reading Parquet book_deltas requires optional DuckDB support: pip install 'polymarket-checks[parquet]'"
        ) from exc

    token_ids = sorted({str(od["token_id"]) for od in orders if od.get("token_id")})
    if not token_ids:
        return
    order_ts_ns: list[int] = []
    for od in orders:
        raw_t = od.get("decision_ts_ns") if od.get("decision_ts_ns") is not None else od.get("trade_time")
        if raw_t is None:
            continue
        try:
            tns, _ = parse_timestamp_ns(raw_t, "order_time")
            order_ts_ns.append(tns)
        except ValueError:
            continue

    target_glob = str(bp / "**" / "*.parquet") if bp.is_dir() else str(bp)
    con = duckdb.connect()
    try:
        schema_rows = con.execute("DESCRIBE SELECT * FROM read_parquet(?, union_by_name=true)", [target_glob]).fetchall()
        avail_cols = {str(r[0]) for r in schema_rows}
        select_cols = [c for c in _PARQUET_BOOK_COLS if c in avail_cols]
        if "token_id" not in select_cols or ("event_type" not in select_cols and "type" not in select_cols):
            raise ValueError("Parquet book source must contain 'token_id' and 'event_type' (or 'type') columns.")
        where_clauses = [f"token_id IN ({', '.join('?' for _ in token_ids)})"]
        params: list[Any] = [target_glob, *token_ids]
        clk_clauses, clk_params = _parquet_clock_filter(avail_cols, order_ts_ns, max_latency_ms, warmup_ms)
        where_clauses.extend(clk_clauses)
        params.extend(clk_params)

        if "recv_ts_ns" in avail_cols and "timestamp_ns" in avail_cols:
            order_by = "COALESCE(recv_ts_ns, timestamp_ns) ASC NULLS FIRST, filename ASC, file_row_number ASC"
        elif "recv_ts_ns" in avail_cols:
            order_by = "recv_ts_ns ASC NULLS FIRST, filename ASC, file_row_number ASC"
        elif "timestamp_ns" in avail_cols:
            order_by = "timestamp_ns ASC NULLS FIRST, filename ASC, file_row_number ASC"
        elif "exchange_ts_ms" in avail_cols:
            order_by = "exchange_ts_ms ASC NULLS FIRST, filename ASC, file_row_number ASC"
        else:
            order_by = "filename ASC, file_row_number ASC"

        sql = (
            f"SELECT {', '.join(select_cols)} "
            f"FROM read_parquet(?, union_by_name=true, filename=true, file_row_number=true) "
            f"WHERE {' AND '.join(where_clauses)} ORDER BY {order_by}"
        )
        cur = con.execute(sql, params)
        while batch := cur.fetchmany(batch_size):
            for tup in batch:
                yield _parquet_row_to_event_dict(dict(zip(select_cols, tup, strict=True)))
    finally:
        con.close()


def iter_book_events_for_orders(
    book_source: str | Path | Iterable[dict[str, Any]],
    orders: list[Mapping[str, Any]],
    *,
    max_latency_ms: int = 205,
    warmup_ms: int | None = None,
    batch_size: int = 20_000,
) -> Iterator[dict[str, Any]]:
    """Stream normalized L2 book events from JSON/JSONL or canonical Parquet (`book_deltas`)."""
    if not isinstance(book_source, (str, Path)):
        yield from book_source
        return
    bp = Path(book_source)
    if not bp.exists():
        raise FileNotFoundError(f"Book events source not found: {bp}")
    if bp.is_file() and bp.suffix.lower() in {".jsonl", ".ndjson"}:
        with bp.open("r", encoding="utf-8-sig") as fh:
            for line in fh:
                if line.strip():
                    yield json.loads(line)
        return
    if bp.is_file() and bp.suffix.lower() == ".json":
        payload = json.loads(bp.read_text(encoding="utf-8-sig"))
        items = payload["events"] if isinstance(payload, dict) and "events" in payload else list(payload)
        yield from items
        return
    if bp.is_dir() or bp.suffix.lower() == ".parquet":
        yield from _stream_parquet_book_events(bp, orders, max_latency_ms=max_latency_ms, warmup_ms=warmup_ms, batch_size=batch_size)
        return
    raise ValueError(f"Unsupported book events source {str(book_source)!r}; expected .json, .jsonl, .parquet, or dir")
