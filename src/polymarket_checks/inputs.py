"""Flexible trade/signal row loaders (CSV, JSONL, JSON, DataFrames, optional DuckDB Parquet)."""

from __future__ import annotations

import csv
import io
import json
import math
import sys
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from ._resources import parse_timestamp_ns

# Conservative unambiguous default column aliases; ambiguous columns must be mapped explicitly.
DEFAULT_ALIASES: dict[str, tuple[str, ...]] = {
    "trade_id": ("trade_id", "order_id", "id"),
    "trade_time": ("trade_time", "trade_ts", "timestamp", "signal_time", "executed_at", "ts"),
    "open_time": ("open_time", "market_open_time", "open_ts_ms"),
    "market_id": ("market_id",),
    "decision_ts_ns": ("decision_ts_ns", "signal_ts_ns"),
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
    "category": ("category", "domain"),
    "asset": ("asset", "coin", "symbol"),
    "period": ("period", "timeframe"),
    "token_id": ("token_id", "asset_id"),
    "side": ("side", "taker_side", "direction"),
    "shares": ("shares", "size", "quantity_shares"),
    "price": ("price", "fill_price", "claimed_fill_price"),
    "claimed_fee": ("claimed_fee", "claimed_fee_usdc", "fee", "fee_usdc", "taker_fee_usdc"),
    "explicit_rate": ("explicit_rate", "fee_schedule_rate"),
    "fee_exponent": ("fee_exponent",),
    "raw_clob_base_fee": ("raw_clob_base_fee", "raw_base_fee"),
    "is_maker": ("is_maker",),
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


def load_column_map(map_path: str | Path | None) -> dict[str, str]:
    """Load an optional TOML mapping `{canonical_field = "user_column_name"}`."""
    if map_path is None:
        return {}
    raw = Path(map_path).read_bytes()
    parsed = tomllib.loads(raw.decode("utf-8"))
    section = parsed.get("columns", parsed)
    return {str(k): str(v) for k, v in section.items() if isinstance(v, str)}


def _is_missing(value: Any) -> bool:
    if value is None or value == "":
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    return False


def _iter_tabular_records(source: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract row dicts and original column names from Python iterables or DataFrames."""
    cls_mod = type(source).__module__.split(".")[0]
    cls_name = type(source).__name__

    # Polars DataFrame
    if cls_mod == "polars" and hasattr(source, "iter_rows") and hasattr(source, "columns"):
        return list(source.iter_rows(named=True)), [str(c) for c in source.columns]

    # Pandas DataFrame
    if cls_mod == "pandas" and hasattr(source, "to_dict") and hasattr(source, "columns"):
        return list(source.to_dict(orient="records")), [str(c) for c in source.columns]

    # PyArrow Table / RecordBatch
    if cls_mod == "pyarrow" and hasattr(source, "to_pylist") and hasattr(source, "column_names"):
        return list(source.to_pylist()), [str(c) for c in source.column_names]

    # DuckDB Relation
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
    """Map a user dictionary/CSV row into canonical field names without fabricating missing values."""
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


def load_rows_with_schema(
    source: str | Path | Iterable[Mapping[str, Any]] | Any,
    *,
    column_map: str | Path | Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Read rows plus raw column names from CSV, JSONL, JSON, DataFrames, or Parquet."""
    if isinstance(column_map, (str, Path)):
        umap: Mapping[str, str] = load_column_map(column_map)
    else:
        umap = column_map or {}

    if not isinstance(source, (str, Path)):
        raw_rows, cols = _iter_tabular_records(source)
        return [normalize_row(r, umap) for r in raw_rows], cols

    if str(source) == "-":
        stdin_text = sys.stdin.read()
        first = next((ln.lstrip() for ln in stdin_text.splitlines() if ln.strip()), "")
        if first.startswith("{"):
            raw_rows = [json.loads(ln) for ln in stdin_text.splitlines() if ln.strip()]
            cols = list(raw_rows[0].keys()) if raw_rows else []
        elif first.startswith("["):
            raw_rows = list(json.loads(stdin_text))
            cols = list(raw_rows[0].keys()) if raw_rows else []
        else:
            reader = csv.DictReader(io.StringIO(stdin_text))
            cols = list(reader.fieldnames or ())
            raw_rows = list(reader)
        return [normalize_row(r, umap) for r in raw_rows], cols

    path = Path(source)
    if not path.is_file():
        raise FileNotFoundError(f"Input file not found: {path}")

    suffix = path.suffix.lower()
    raw_rows: list[Mapping[str, Any]]
    cols = []
    if suffix == ".csv":
        with path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            cols = list(reader.fieldnames or ())
            raw_rows = list(reader)
    elif suffix in {".jsonl", ".ndjson"}:
        raw_rows = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        cols = list(raw_rows[0].keys()) if raw_rows else []
    elif suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and "rows" in payload:
            raw_rows = list(payload["rows"])
        elif isinstance(payload, list):
            raw_rows = payload
        else:
            raise ValueError("JSON input must be a list of objects or {'rows': [...]}")
        cols = list(raw_rows[0].keys()) if raw_rows else []
    elif suffix == ".parquet":
        try:
            import duckdb  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Reading .parquet files requires optional DuckDB support: "
                "pip install 'polymarket-checks[parquet]'"
            ) from exc
        con = duckdb.connect()
        try:
            rel = con.execute("SELECT * FROM read_parquet(?)", [str(path)])
            cols = [str(d[0]) for d in rel.description]
            raw_rows = [dict(zip(cols, tup, strict=True)) for tup in rel.fetchall()]
        finally:
            con.close()
    else:
        raise ValueError(f"Unsupported input extension {suffix!r}; expected .csv, .jsonl, .json, or .parquet")

    return [normalize_row(r, umap) for r in raw_rows], cols


def load_rows(
    source: str | Path | Iterable[Mapping[str, Any]] | Any,
    *,
    column_map: str | Path | Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Read normalized rows from CSV, JSONL, JSON, DataFrames, or optional Parquet."""
    rows, _ = load_rows_with_schema(source, column_map=column_map)
    return rows


def _float_list_to_str(values: Any) -> list[str] | None:
    if values is None:
        return None
    out: list[str] = []
    for v in values:
        if isinstance(v, float):
            if not math.isfinite(v):
                raise ValueError(f"Non-finite float in book array: {v!r}")
            out.append(str(v))
        else:
            out.append(str(v))
    return out


def _float_opt_to_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float in book event: {value!r}")
        return str(value)
    return str(value)


def _parquet_glob(path: Path) -> str:
    if path.is_dir():
        return str(path / "**" / "*.parquet")
    return str(path)


def iter_book_events_for_orders(
    book_source: str | Path | Iterable[dict[str, Any]],
    orders: list[Mapping[str, Any]],
    *,
    max_latency_ms: int = 205,
    warmup_ms: int | None = None,
    batch_size: int = 20_000,
) -> Iterator[dict[str, Any]]:
    """Stream normalized L2 book events from JSON/JSONL or canonical Parquet (`book_deltas`).

    For `.parquet` files or directories, pushes `token_id` and upper-bound arrival window filters
    down into DuckDB while preserving deterministic `(recv_ts_ns, filename, file_row_number)` order.
    Opening anchors and `TICK_CHANGE` events before `warmup_ms` are kept by default (`warmup_ms=None`).
    """
    if not isinstance(book_source, (str, Path)):
        for ev in book_source:
            yield ev
        return

    bp = Path(book_source)
    if not bp.exists():
        raise FileNotFoundError(f"Book events source not found: {bp}")

    if bp.is_file() and bp.suffix.lower() in {".jsonl", ".ndjson"}:
        with bp.open("r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    yield json.loads(line)
        return

    if bp.is_file() and bp.suffix.lower() == ".json":
        payload = json.loads(bp.read_text(encoding="utf-8"))
        items = payload["events"] if isinstance(payload, dict) and "events" in payload else list(payload)
        for ev in items:
            yield ev
        return

    if bp.is_dir() or bp.suffix.lower() == ".parquet":
        try:
            import duckdb  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Reading Parquet book_deltas requires optional DuckDB support: "
                "pip install 'polymarket-checks[parquet]'"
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

        target_glob = _parquet_glob(bp)
        where_clauses = [f"token_id IN ({', '.join('?' for _ in token_ids)})"]
        params: list[Any] = [target_glob, *token_ids]

        con = duckdb.connect()
        try:
            # Inspect schema first so both canonical Parquet v2.0 and trimmed files work cleanly.
            schema_rows = con.execute("DESCRIBE SELECT * FROM read_parquet(?, union_by_name=true)", [target_glob]).fetchall()
            avail_cols = {str(r[0]) for r in schema_rows}
            if order_ts_ns and "recv_ts_ns" in avail_cols:
                if warmup_ms is not None and warmup_ms >= 0:
                    min_ns = min(order_ts_ns) - warmup_ms * 1_000_000
                    where_clauses.append("recv_ts_ns >= ?")
                    params.append(min_ns)
                max_ns = max(order_ts_ns) + max(0, max_latency_ms) * 1_000_000
                where_clauses.append("recv_ts_ns <= ?")
                params.append(max_ns)

            want = [
                "market_id", "token_id", "event_type", "exchange_ts_ms", "recv_ts_ns", "epoch", "seq",
                "side", "price", "prev_size", "new_size", "tick_size", "gap_reset",
                "is_checkpoint", "bid_prices", "bid_sizes", "ask_prices", "ask_sizes",
            ]
            select_cols = [c for c in want if c in avail_cols]
            if "token_id" not in select_cols or "event_type" not in select_cols:
                raise ValueError("Parquet book source must contain at least 'token_id' and 'event_type' columns.")
            order_by = (
                "recv_ts_ns ASC, filename ASC, file_row_number ASC"
                if "recv_ts_ns" in avail_cols
                else "exchange_ts_ms ASC, filename ASC, file_row_number ASC"
            )
            sql = (
                f"SELECT {', '.join(select_cols)} "
                f"FROM read_parquet(?, union_by_name=true, filename=true, file_row_number=true) "
                f"WHERE {' AND '.join(where_clauses)} ORDER BY {order_by}"
            )
            cur = con.execute(sql, params)
            while True:
                batch = cur.fetchmany(batch_size)
                if not batch:
                    break
                for tup in batch:
                    raw = dict(zip(select_cols, tup, strict=True))
                    ev: dict[str, Any] = {
                        "token_id": str(raw["token_id"]),
                        "type": str(raw["event_type"]),
                    }
                    if "market_id" in raw and raw["market_id"] is not None:
                        ev["market_id"] = str(raw["market_id"])
                    if "recv_ts_ns" in raw and raw["recv_ts_ns"] is not None:
                        ev["recv_ts_ns"] = int(raw["recv_ts_ns"])
                    if "exchange_ts_ms" in raw and raw["exchange_ts_ms"] is not None:
                        ev["exchange_ts_ms"] = int(raw["exchange_ts_ms"])
                    if "epoch" in raw and raw["epoch"] is not None:
                        ev["epoch"] = str(raw["epoch"])
                    if "seq" in raw and raw["seq"] is not None:
                        ev["seq"] = int(raw["seq"])
                    if "side" in raw and raw["side"] is not None:
                        ev["side"] = str(raw["side"])
                    if "price" in raw and raw["price"] is not None:
                        ev["price"] = _float_opt_to_str(raw["price"])
                    if "prev_size" in raw and raw["prev_size"] is not None:
                        ev["prev_size"] = _float_opt_to_str(raw["prev_size"])
                    if "new_size" in raw and raw["new_size"] is not None:
                        ev["new_size"] = _float_opt_to_str(raw["new_size"])
                    if "tick_size" in raw and raw["tick_size"] is not None:
                        ev["tick_size"] = _float_opt_to_str(raw["tick_size"])
                    if "gap_reset" in raw and raw["gap_reset"] is not None:
                        ev["gap_reset"] = bool(raw["gap_reset"])
                    if "is_checkpoint" in raw and raw["is_checkpoint"] is not None:
                        ev["is_checkpoint"] = bool(raw["is_checkpoint"])
                    if "bid_prices" in raw and raw["bid_prices"] is not None:
                        ev["bid_prices"] = _float_list_to_str(raw["bid_prices"])
                    if "bid_sizes" in raw and raw["bid_sizes"] is not None:
                        ev["bid_sizes"] = _float_list_to_str(raw["bid_sizes"])
                    if "ask_prices" in raw and raw["ask_prices"] is not None:
                        ev["ask_prices"] = _float_list_to_str(raw["ask_prices"])
                    if "ask_sizes" in raw and raw["ask_sizes"] is not None:
                        ev["ask_sizes"] = _float_list_to_str(raw["ask_sizes"])
                    yield ev
        finally:
            con.close()
        return

    raise ValueError(f"Unsupported book events source {str(book_source)!r}; expected .json, .jsonl, .parquet, or dir")
