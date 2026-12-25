# Polymarket Historical Fee & Settlement Rule Cutovers (2026)

## 1. Taker Fee Formula & Rounding

- **Active formula** (`Fee Structure V2`, active since `2026-03-30T00:00:00Z`):
  ```python
  from decimal import Decimal, ROUND_HALF_UP

  def taker_fee_usdc(shares: Decimal, price: Decimal, rate: Decimal) -> Decimal:
      if rate == 0:
          return Decimal("0.00000")
      raw = shares * rate * price * (Decimal("1") - price)
      return raw.quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP)
  ```
- **Maker fee**: `0.00000 USDC` across all CLOB markets (rebates credited separately).
- **Multi-level fills**: Compute and round fees per fill slice `(shares_i, price_i)`, not on aggregate VWAP (`p * (1 - p)` is concave, so VWAP overstates multi-level fees).

## 2. Verified Fee Rate Schedule (`exponent = 1`, `takerOnly = true`)

| Category | Effective Window (UTC) | `rate` | `100 sh @ $0.50` | Notes |
|---|---|---:|---:|---|
| Crypto `5m` / `15m` Up/Down | `2026-03-30` .. `2026-11-20 23:59` | `0.07` | `1.75000 USDC` | Verified across `122` sampled August `/v2/activity` fills |
| BTC `5m` / `15m` Up/Down | `>= 2026-11-20 23:59` | `0.05` | `1.25000 USDC` | Nov 20 fee update (BTC 5m/15m only) |
| Non-BTC crypto `5m` / `15m` & other (`1h`, `4h`, `1d`) | `>= 2026-11-20 23:59` | `0.01` | `0.25000 USDC` | Per official fee schedule; cross-check live `feeSchedule` |
| Sports | `2026-03-30` .. `2026-07-09 23:59` | `0.03` | `0.75000 USDC` | Pre-July sports schedule |
| Sports | `>= 2026-07-10 00:00` | `0.05` | `1.25000 USDC` | July 10 sports update |
| Geopolitics / Free tiers | All windows | `0.00` | `0.00000 USDC` | `base_fee = 0` |

**Retroactive Gamma Metadata Trap**: Querying Gamma `GET /markets/slug/<old-slug>` today on an August 2026 BTC 5m market returns `feeSchedule.rate = 0.01` instead of `0.07` (`85.7%` understatement). Always resolve historical fees by `(category, trade_time_utc)` or corroborate via `/v2/activity` USDC residuals (`abs(usdc_size - shares * price)`).

## 3. Crypto Up/Down Settlement Regimes (UTC)

| Period | Window (UTC) | Mechanism | Tie Rule |
|---|---|---|---|
| `5m` | `<= 2026-08-06 23:59:59` | Chainlink 1s spot at `close_ts` | `final >= strike -> UP` |
| `5m` | `2026-08-07 00:00` .. `2026-08-13 23:59:59` | Chainlink `30s TWAP` | `final >= strike -> UP` |
| `5m` | `>= 2026-08-14 00:00:00` | Chainlink `60s TWAP` | `final >= strike -> UP` |
| `15m`, `4h` | `>= 2026-08-07 00:00:00` | Chainlink `60s TWAP` | `final >= strike -> UP` |

- Contract settlement moved to `60s TWAP` on `2026-08-14 00:00 UTC` (`5m`), while public per-second `twap_60s` RTDS broadcasts began `2026-09-09 13:46:47 UTC` and moved behind authenticated `POLYBOLT_CHAINLINK_TWAP60` on `2026-11-30 13:48 UTC`.
- Across `287` BTC 5m rounds on `2026-12-18 UTC`, 1s spot close flipped against official `60s TWAP` in `23/287` (`8.01%`) rounds, and `20/63` (`31.7%`) when spot finished within `<= 5 bps` of `priceToBeat`.
- Intraday ET slugs follow `America/New_York` (`EDT -> EST` on `2026-11-01`).

## 4. Price Precision & Tick Sizes

Markets quote `0.01`, `0.001`, or `0.0025` (`0.25¢`, launched `2026-07-02`). Use integer `PRICE_SCALE = 1_000_000` (`0.0025 -> 2_500`) or `Decimal`—never `1e-4` integer scaling or binary `float`.
