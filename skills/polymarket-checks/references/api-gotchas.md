# Polymarket API & Protocol Migration Gotchas (2026)

Check these failure modes whenever reviewing data collectors, MCP tools, or trading bots.

## 1. Three Distinct "V2" Upgrades (Do Not Confuse)

| Upgrade | Date (UTC) | What Changed | Breaking Impact |
|---|---|---|---|
| **CLOB V2** | `2026-04-28 11:00` | Matching engine & WebSocket book feed overhaul | Legacy order/feed assumptions invalidated |
| **Data API v2** | `2026-11-02` (v1 retired) | `/trades` & `/activity` return `HTTP 410 Gone` | Must use `/v2/trades` and `/v2/activity` with cursor pagination (`limit <= 1000`, `offset` rejected with `HTTP 400`) |
| **Protocol V2** | `2026-12-01 19:00` (gradual) | Gamma `version="v2"` markets expose `positionIds` (`list[str]`) | Default `/markets/keyset` without version awareness can miss or misparse V2 markets |

## 2. Safe Token / Position ID Resolution

Never write `yes_token = json.loads(m["clobTokenIds"])[0]`. Both `outcomes` ordering (`["Down", "Up"]` vs `["Up", "Down"]`) and `version` (`v1` vs `v2`) vary across markets:

```python
import json

def map_outcomes(market: dict) -> dict[str, str]:
    version = str(market.get("version") or "v1").lower()
    raw_outcomes = market["outcomes"]
    outcomes = json.loads(raw_outcomes) if isinstance(raw_outcomes, str) else list(raw_outcomes)

    if version == "v2":
        ids = list(market["positionIds"])
    else:
        raw_ids = market["clobTokenIds"]
        ids = json.loads(raw_ids) if isinstance(raw_ids, str) else list(raw_ids)

    if len(outcomes) != len(ids) or len(set(ids)) != len(ids):
        raise ValueError(f"Invalid outcome/id pairing: {outcomes} vs {ids}")
    return dict(zip(outcomes, ids, strict=True))
```

## 3. Deprecated & Misleading Endpoints

- **`GET https://clob.polymarket.com/fee-rate`**: Returns `{"base_fee": 1000}` on fee-enabled markets and `0` on fee-free markets. Deprecated on `2026-12-09`. Treating `1000` as `10%` (`1000 bps`) blows up fee estimates by `4x–40x`. Read `feeSchedule` from Gamma or `fd` (`r`, `e`, `to`) from `GET /clob-markets/{condition_id}` for live markets.
- **`GET https://data-api.polymarket.com/v2/trades`**:
  - Filter by market using `condition_id=0x...` (passing `market=` returns `HTTP 400`).
  - Maximum `limit=1000` (`limit=1001` or any `offset=` parameter returns `HTTP 400`).
  - Defaults to `taker_only=true`; fields are snake_case (`proxy_wallet`, `usdc_size`, `transaction_hash`).
  - Market-scoped queries do not enforce `start`/`end` identically to user-scoped queries—always filter timestamps client-side.
- **Taker vs Maker Attribution**: Zero USDC residual (`abs(usdc_size - shares * price) == 0`) does **not** prove a fill was Maker—all Taker fills on fee-free markets also have zero residual. Reconcile `/v2/trades?taker_only=true` against `taker_only=false` first, use fee residuals only as a consistency check on fee-bearing markets, and leave multi-leg/ambiguous tx hashes as `UNKNOWN`.
