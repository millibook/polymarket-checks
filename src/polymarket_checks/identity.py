"""Protocol V1 (clobTokenIds) vs Protocol V2 (positionIds) market identity checks."""

from __future__ import annotations

import json
from typing import Any

from ._resources import load_polymarket_ledger, parse_utc_timestamp_s
from ._types import CheckResult


def _coerce_id_elem(value: Any, field_name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"Invalid element in {field_name}: {value!r}")
    text = str(value).strip()
    if not text:
        raise ValueError(f"Empty element in {field_name}")
    return text


def _parse_str_list(raw: str | list[Any] | tuple[Any, ...] | None, field_name: str) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        parsed = json.loads(s)
        if not isinstance(parsed, list):
            raise ValueError(f"{field_name} JSON string did not decode to a list")
        return [_coerce_id_elem(x, field_name) for x in parsed]
    if isinstance(raw, (list, tuple)):
        return [_coerce_id_elem(x, field_name) for x in raw]
    raise ValueError(f"Unsupported {field_name} container: {type(raw).__name__}")


def resolve_outcome_asset(
    *,
    version: str | None,
    outcomes: str | list[str] | None,
    clob_token_ids: str | list[str] | None = None,
    position_ids: str | list[str] | None = None,
    target_outcome: str,
    claimed_asset_id: str | None = None,
) -> CheckResult:
    """Resolve and verify an outcome's tradable asset identifier across Protocol V1 and V2."""
    ver = (version or "v1").strip().lower()
    if ver not in {"v1", "v2"}:
        return CheckResult(
            status="UNKNOWN",
            code="UNSUPPORTED_PROTOCOL_VERSION",
            summary=f"Protocol version {version!r} is not recognized by V1/V2 identity rules.",
            details={"resolved_asset_id": None, "version": version},
        )

    try:
        out_list = _parse_str_list(outcomes, "outcomes")
        v1_ids = _parse_str_list(clob_token_ids, "clobTokenIds")
        v2_ids = _parse_str_list(position_ids, "positionIds")
    except (ValueError, json.JSONDecodeError) as exc:
        return CheckResult(
            status="FAIL",
            code="MALFORMED_OUTCOME_PAIRING",
            summary=f"Failed to decode outcomes or asset identifiers: {exc}",
            details={"resolved_asset_id": None},
        )

    if ver == "v2":
        if v2_ids is None:
            return CheckResult(
                status="UNKNOWN",
                code="MISSING_V2_POSITION_IDS",
                summary="Protocol V2 market requires explicit positionIds; refusing to fall back to V1 clobTokenIds.",
                details={"resolved_asset_id": None, "version": ver},
            )
        if v1_ids is not None and v1_ids != v2_ids:
            return CheckResult(
                status="FAIL",
                code="CONFLICTING_ASSET_IDS",
                summary="Protocol V2 market carries conflicting clobTokenIds and positionIds arrays.",
                details={"resolved_asset_id": None, "clobTokenIds": v1_ids, "positionIds": v2_ids},
            )
        active_ids = v2_ids
    else:
        active_ids = v1_ids

    if (
        not out_list
        or not active_ids
        or len(out_list) != len(active_ids)
        or len(set(o.strip().lower() for o in out_list)) != len(out_list)
        or len(set(active_ids)) != len(active_ids)
        or any(not aid.strip() for aid in active_ids)
    ):
        return CheckResult(
            status="FAIL",
            code="MALFORMED_OUTCOME_PAIRING",
            summary="Outcomes and asset identifier arrays must be non-empty, unique, and equal in length.",
            details={"resolved_asset_id": None, "outcomes": out_list, "asset_ids": active_ids},
        )

    norm_map = {label.strip().lower(): (label, aid) for label, aid in zip(out_list, active_ids, strict=True)}
    target_key = target_outcome.strip().lower()
    if target_key not in norm_map:
        return CheckResult(
            status="FAIL",
            code="UNKNOWN_OUTCOME_LABEL",
            summary=f"Target outcome {target_outcome!r} not present in market outcomes {out_list!r}.",
            details={"resolved_asset_id": None, "outcomes": out_list},
        )

    canonical_label, expected_id = norm_map[target_key]
    if claimed_asset_id is not None and str(claimed_asset_id) != expected_id:
        return CheckResult(
            status="FAIL",
            code="OUTCOME_TOKEN_INVERTED",
            summary=(
                f"Claimed asset {claimed_asset_id} does not match outcome {canonical_label!r} "
                f"(expected {expected_id}; check reversed outcomes ordering or index-0 assumption)."
            ),
            details={
                "resolved_asset_id": expected_id,
                "claimed_asset_id": str(claimed_asset_id),
                "outcome": canonical_label,
                "version": ver,
            },
        )

    return CheckResult(
        status="PASS",
        code="IDENTITY_OK",
        summary=f"Outcome {canonical_label!r} correctly paired to {ver.upper()} asset {expected_id}.",
        details={"resolved_asset_id": expected_id, "outcome": canonical_label, "version": ver},
    )


def check_keyset_query(
    endpoint: str,
    query_params: dict[str, Any] | None = None,
    *,
    as_of: str | int = "2026-12-24T00:00:00Z",
) -> CheckResult:
    """Audit Gamma /markets/keyset parameters for implicit V1 filtering and deprecated offset usage."""
    params = query_params or {}
    if "offset" in params:
        return CheckResult(
            status="FAIL",
            code="KEYSET_OFFSET_UNSUPPORTED",
            summary="Gamma keyset endpoints use after_cursor pagination and reject offset parameters.",
            details={"resolved_asset_id": None},
        )
    limit = params.get("limit")
    if isinstance(limit, int) and limit > 100:
        return CheckResult(
            status="WARN",
            code="KEYSET_LIMIT_TRUNCATED",
            summary=f"Gamma keyset caps responses at 100 items per page (requested limit={limit}).",
            details={"resolved_asset_id": None},
        )
    ledger = load_polymarket_ledger()
    v2_rollout_s = parse_utc_timestamp_s(ledger["protocol_milestones"]["protocol_v2_crypto_rollout"])
    if "/markets/keyset" in endpoint and parse_utc_timestamp_s(as_of) >= v2_rollout_s and "version" not in params:
        return CheckResult(
            status="WARN",
            code="KEYSET_IMPLICIT_V1_DEFAULT",
            summary="Omitting `version` on /markets/keyset after 2026-12-01 defaults to V1 and omits Protocol V2 markets.",
            details={"resolved_asset_id": None},
        )
    return CheckResult(
        status="PASS",
        code="KEYSET_QUERY_OK",
        summary="Keyset query parameters explicitly handle cursor pagination and protocol version.",
        details={"resolved_asset_id": None},
    )
