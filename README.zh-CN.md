# polymarket-checks

[English](https://github.com/millibook/polymarket-checks/blob/main/README.md) | **简体中文**

`polymarket-checks` 是一个检查 **Polymarket 回测结果本身是否存在隐藏 Bug** 的轻量诊断工具，提供命令行和 Python 库。

[![CI](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml/badge.svg)](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/polymarket-checks.svg)](https://pypi.org/project/polymarket-checks/)
[![License: MIT](https://img.shields.io/badge/license-MIT-475569.svg)](https://github.com/millibook/polymarket-checks/blob/main/LICENSE)

## 能排查哪 5 类回测问题

写好的回测跑出漂亮收益后，把导出的交易记录丢进来，工具会离线逐笔排查以下 5 类最常见的回测失真问题：

1. **历史手续费算错**：Polymarket 多次调整过费率。例如 2026 年 8 月 BTC 5 分钟吃单实际按 `0.07` 扣费，现在查官方 Gamma 接口却返回 `0.01`，直接少算 85.7% 手续费；或者误把 `/fee-rate` 返回的开关标志 `1000` 当成费率计算。
2. **秒级数据偷看未来价格**：许多 1 秒盘口快照用整秒起点打时间戳，内部存的却是该秒结束时的盘口（中位晚 998 毫秒），导致秒初触发的信号吃到了秒末的未来报价。
3. **尾盘结算规则判反输赢**：BTC 5 分钟合约自 2026 年 8 月 14 日起改按 Chainlink 60 秒 TWAP 均价结算；尾盘窄幅波动时，按现货收盘价判定的输赢经常与官方结算相反（公开 863 场中占 8.00%）。
4. **代币方向买反**：部分市场 `outcomes` 顺序相反，或升级到了 Protocol V2（改用 `positionIds` 字段），代码写死取下标 `0` 就会买到反方向。
5. **忽略延迟后的真实挂单厚度**：只按历史成交价或 0 延迟理想挂单撮合，忽略了 200 毫秒下单延迟后卖盘已被抢空，或连续下单重复消耗同一档挂单量。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg">
  <img alt="Polymarket 回测诊断：秒级时间桶偏移、毫秒延迟衰减曲线与 60 秒 TWAP 结算反转" src="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg" width="100%">
</picture>

## 使用门槛与兼容性

- **独立轻量，不改原策略**：仅依赖 Python 3.11+ 标准库，本地离线运行。不需要修改原有的回测或机器人代码，只检查跑完导出的结果。
- **数据不全也能查**：有多少列就检查多少项。只有一张基础成交表（无订单簿），即可排查手续费、时间、资产方向和结算问题；额外提供毫秒级订单簿（自录 WebSocket 日志或 Parquet 文件均可）时，再进一步核验延迟与挂单深度。缺失字段的检查项会自动跳过并注明原因，不会报错中断。
- **直接兼容现成数据**：支持 CSV、JSONL、Parquet 文件及 Pandas、Polars、PyArrow、DuckDB 数据表；自动识别 45 个标准字段的常见列名（如 `size`、`fee`、`timestamp`）、普通浮点数、带 UTF-8 BOM 的表格与秒/毫秒/微秒/纳秒时间戳，表头不一致时支持 4 行 TOML 配置文件映射，不依赖任何特定数据源。

## 快速上手

### 10 秒看懂输入与输出

下面用两笔真实的 BTC 5 分钟市场成交演示（无需订单簿文件，直接使用常见的 `fee`、`settlement_price` 列名和普通浮点数）：

```python
import polymarket_checks as pmc

trades = [
    # 真实市场 btc-updown-5m-1786665600（2026 年 8 月 14 日）：回测按当前接口 0.01 费率只扣了 0.0375 美元
    {
        "order_id": "aug14_1",
        "category": "crypto_updown_short",
        "asset": "BTC",
        "period": "5m",
        "trade_time": "2026-08-14T00:03:00Z",
        "side": "BUY",
        "trader_side": "TAKER",
        "shares": 20,
        "price": 0.25,
        "fee": 0.0375,
    },
    # 真实市场 btc-updown-5m-1797591600（2026 年 12 月 18 日）：收盘现价 44609.36 高于开盘锚点，回测判赢（UP）
    {
        "order_id": "dec18_2",
        "category": "crypto_updown_short",
        "asset": "BTC",
        "period": "5m",
        "trade_time": "2026-12-18T11:03:44.525Z",
        "side": "BUY",
        "trader_side": "TAKER",
        "shares": 200,
        "price": 0.53,
        "fee": 2.491,
        "price_to_beat": 44581.97787573429,
        "close_spot": 44609.3571891702,
        "settlement_price": 44577.06682363082,
        "claimed_winner": "UP",
    },
]

report = pmc.check_trades(trades, requested_latency_ms=None)
for r in report.results:
    print(f"[{r.status:<4}] {r.code}: {r.summary}")
```

运行输出直接定位错误行与差额：

```text
[FAIL] HISTORICAL_FEE_MISMATCH: [aug14_1] Claimed fee $0.03750 disagrees with historical rule crypto-updown-short-pre-20261120 (rate=0.07 -> expected $0.26250, delta -0.22500 USDC / -85.7%).
[PASS] FEE_OK: [dec18_2] Fee $2.49100 matches rule btc-updown-short-20261120 (rate=0.05).
[FAIL] SPOT_VS_TWAP_SETTLEMENT_FLIP: [dec18_2] Claimed winner UP contradicts official 60s TWAP outcome DOWN (price_to_beat=44581.97787573429, settlement_price=44577.06682363082).
```

如果数据已经在 DataFrame 里，直接传入即可，不用另存 CSV：

```python
import polars as pl
import polymarket_checks as pmc

# 77 位 Polymarket 资产 ID 超出 Polars i128 范围，读取 CSV 时按字符串保留
df = pl.read_csv("examples/sample_trades.csv", infer_schema=False)
report = pmc.check_trades(df, requested_latency_ms=None)
print(report.counts)
# {'PASS': 14, 'FAIL': 4, 'WARN': 0, 'UNKNOWN': 0, 'SKIPPED': 0}
```

### 安装与命令行

```bash
# 通过 uvx 免安装直接运行
uvx polymarket-checks check my_trades.csv
uvx polymarket-checks demo                 # 查看已记录实证并现场自检 50 条回归向量

# 或通过 pip 安装（读取 Parquet 订单簿时加 [parquet]）
pip install polymarket-checks
pip install 'polymarket-checks[parquet]'
```

## 完整排查示例

`examples/sample_trades.csv` 收录了 6 笔真实的 Polymarket BTC 5 分钟市场记录（均对应公开 Gamma 市场或 2026 年 12 月 18 日 UTC 归档分区）：

| 记录 ID | 市场 slug | 日期 | 排查场景 |
|---|---|---|---|
| `mkt3555764_aug14_fee` | `btc-updown-5m-1786665600` | 2026 年 8 月 14 日 | Gamma 返回 `rate = 0.01`，实盘交割为 `0.07` |
| `mkt7890247_1s_bucket` | `btc-updown-5m-1797629400` | 2026 年 12 月 18 日 | 秒桶起点 `ts_s = 1797629400` 存的是秒末 `1797629400999` 盘口 |
| `mkt7878648_twap_flip` | `btc-updown-5m-1797591600` | 2026 年 12 月 18 日 | 收盘现价 44,609.36 高于锚点，60 秒 TWAP 44,577.07 判 `DOWN` |
| `mkt7890314_index0_bug` | `btc-updown-5m-1797629700` | 2026 年 12 月 18 日 | V2 市场目标买 `Down`，代码错取 `positionIds[0]` |
| `mkt7890344_l2_swept` | `btc-updown-5m-1797630000` | 2026 年 12 月 18 日 | 决策时刻 0.46 挂单 104 股，180 毫秒内升至 0.52 |
| `mkt7890247_clean_pass` | `btc-updown-5m-1797629400` | 2026 年 12 月 18 日 | 限价 0.57 买入 100 股，205 毫秒后深度仍充足 |

只传成交表执行核验（退出码返回 `1`）：

```bash
polymarket-checks check examples/sample_trades.csv
```

核验汇总与查出的 4 条错误：

```text
Polymarket Backtest Verification Report · rows=6 · PASS=14 FAIL=4 WARN=0 UNKNOWN=1 SKIPPED=0
Check coverage:
  input_validity  6/6  PASS   
  fees            6/6  FAIL   
  identity        4/6  FAIL   
  clocks          4/6  FAIL   
  settlement      4/6  FAIL   
  l2_execution    0/6  UNKNOWN  (Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet))
```

<details>
<summary>展开查看完整 25 行原样终端输出</summary>

```text
Polymarket Backtest Verification Report · rows=6 · PASS=14 FAIL=4 WARN=0 UNKNOWN=1 SKIPPED=0
Check coverage:
  input_validity  6/6  PASS   
  fees            6/6  FAIL   
  identity        4/6  FAIL   
  clocks          4/6  FAIL   
  settlement      4/6  FAIL   
  l2_execution    0/6  UNKNOWN  (Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet))
------------------------------------------------------------------------------
[FAIL   ] HISTORICAL_FEE_MISMATCH: [mkt3555764_aug14_fee] Claimed fee $0.03750 disagrees with historical rule crypto-updown-short-pre-20261120 (rate=0.07 -> expected $0.26250, delta -0.22500 USDC / -85.7%).
[PASS   ] IDENTITY_OK: [mkt3555764_aug14_fee] Outcome 'Up' correctly paired to V1 asset 20356824558111971780809458318199542639522366615809700941384893309703068841941.
[PASS   ] FEE_OK: [mkt7890247_1s_bucket] Fee $1.23750 matches rule btc-updown-short-20261120 (rate=0.05).
[FAIL   ] BUCKET_LABEL_LOOKAHEAD: [mkt7890247_1s_bucket] exchange_ts_ms (1797629400999) is 999.0ms after recv_ts_ns; recv_ts_ns acts as a bucket start label (leaks +949.0ms vs decision).
[PASS   ] FEE_OK: [mkt7878648_twap_flip] Fee $2.49100 matches rule btc-updown-short-20261120 (rate=0.05).
[PASS   ] CLOCK_OK: [mkt7878648_twap_flip] Observation arrived at or before decision_ts_ns.
[FAIL   ] SPOT_VS_TWAP_SETTLEMENT_FLIP: [mkt7878648_twap_flip] Claimed winner UP contradicts official 60s TWAP outcome DOWN (price_to_beat=44581.97787573429, settlement_price=44577.06682363082).
[PASS   ] FEE_OK: [mkt7890314_index0_bug] Fee $1.24800 matches rule btc-updown-short-20261120 (rate=0.05).
[FAIL   ] OUTCOME_TOKEN_INVERTED: [mkt7890314_index0_bug] Claimed asset 771301495076620825416730520647888693355158827407184816380741681498147520512 does not match outcome 'Down' (expected 771301495076620825416730520647888693355158827407184816380741681498147520513; check reversed outcomes ordering or index-0 assumption).
[PASS   ] SETTLEMENT_OK: [mkt7890314_index0_bug] Settlement matches crypto-updown-5m-twap60-20260814 (chainlink_twap, window=60s).
[PASS   ] FEE_OK: [mkt7890344_l2_swept] Fee $1.24200 matches rule btc-updown-short-20261120 (rate=0.05).
[PASS   ] IDENTITY_OK: [mkt7890344_l2_swept] Outcome 'Up' correctly paired to V2 asset 666199620850827486025005777222852713347112568184377599928942197620600733696.
[PASS   ] CLOCK_OK: [mkt7890344_l2_swept] Observation arrived at or before decision_ts_ns.
[PASS   ] SETTLEMENT_OK: [mkt7890344_l2_swept] Settlement matches crypto-updown-5m-twap60-20260814 (chainlink_twap, window=60s).
[PASS   ] FEE_OK: [mkt7890247_clean_pass] Fee $1.22550 matches rule btc-updown-short-20261120 (rate=0.05).
[PASS   ] IDENTITY_OK: [mkt7890247_clean_pass] Outcome 'Up' correctly paired to V2 asset 690518075000092047563060646196251348795614108763873862258491280818463309824.
[PASS   ] CLOCK_OK: [mkt7890247_clean_pass] Observation arrived at or before decision_ts_ns.
[PASS   ] SETTLEMENT_OK: [mkt7890247_clean_pass] Settlement matches crypto-updown-5m-twap60-20260814 (chainlink_twap, window=60s).
[UNKNOWN] MISSING_MILLISECOND_L2_BOOK: Execution feasibility at +205ms cannot be verified from trade rows or 1s snapshots alone; supply millisecond L2 events (--book-events).
```

</details>

再加上毫秒级订单簿（支持自录 JSON/JSONL 日志或 Parquet 文件），工具会按 `decision_ts_ns + 205ms` 真实到达时刻核验挂单深度：

```bash
uvx --from 'polymarket-checks[parquet]' polymarket-checks check examples/sample_trades.csv \
  --book-events book_deltas/2026-12-18.parquet \
  --latency-ms 205 \
  --order-type FOK
```

其中 4 条缺少 `token_id` 或亚秒时间的记录诚实保持 `UNKNOWN`，具备完整时间的 2 条订单返回明确结论：

```text
[PASS   ] BOOK_EXECUTION_OK: [mkt7890247_clean_pass] Order mkt7890247_clean_pass FILLED: filled 100/100 shares (fee=$1.23200).
[FAIL   ] UNFILLABLE_AT_ARRIVAL_DEPTH: [mkt7890344_l2_swept] Claimed 100 sh at limit 0.46, but only 0 sh available at +205ms (UNFILLED_FOK).
```

## 渐进核验与退出码

表格不必凑齐所有列，手头有多少字段就自动打开对应检查项：

| 手头已有列或参数 | 自动开启的检查 | 其余分组状态 |
|---|---|---|
| 最简成交列：`trade_time`、`side`、`shares`、`price` | 输入合法性（负股数、越界价格、非法方向、重复 `trade_id`、坏时间） | `SKIPPED` |
| 增加 `claimed_fee`（或 `fee`）、`asset`、`period` | 历史费率核对、`/fee-rate` 1000 误用、Maker 费率检查 | 其余 `SKIPPED` |
| 增加 `outcomes`、`target_outcome`、`clobTokenIds` / `positionIds` | V1/V2 结果与资产 ID 对齐检查 | 其余 `SKIPPED` |
| 增加 `decision_ts_ns`、`recv_ts_ns`、`exchange_ts_ms` | 六时钟因果校验、秒级桶标签偷看检测 | 其余 `SKIPPED` |
| 增加 `price_to_beat`、`official_settlement_price`、`claimed_winner` | Chainlink 现价、30 秒与 60 秒 TWAP 切换及反转检测 | 缺锚点返 `UNKNOWN` |
| 传入 `--book-events` | 延迟到达深度、自耗尽、最小价位与断号恢复 | 无 `epoch`/`seq` 的自录盘口带接收时间也可跑 |

输入一份只含基础列、缺少核验字段的 2 行精简 CSV 时，工具明确列出跳过的检查项并提示补充哪些列，同时返回退出码 `2`，防止接入 CI 后静默假绿：

```text
Polymarket Backtest Verification Report · rows=2 · PASS=0 FAIL=0 WARN=0 UNKNOWN=1 SKIPPED=0
Check coverage:
  input_validity  2/2  PASS   
  fees            0/2  SKIPPED  (Add claimed_fee, shares, price, trade_time, asset, period, trader_side (or --default-role taker))
  identity        0/2  SKIPPED  (Add outcomes, target_outcome, token_id, clobTokenIds/positionIds)
  clocks          0/2  SKIPPED  (Add decision_ts_ns and recv_ts_ns/available_ts_ns)
  settlement      0/2  SKIPPED  (Add claimed_winner, domain/category, period, price_to_beat, official_settlement_price)
  l2_execution    0/2  UNKNOWN  (Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet))
------------------------------------------------------------------------------
[UNKNOWN] MISSING_MILLISECOND_L2_BOOK: Execution feasibility at +205ms cannot be verified from trade rows or 1s snapshots alone; supply millisecond L2 events (--book-events).

No trading assumptions were verified. Add claimed_fee/asset/period, trader_side (or --default-role taker), or pass --map columns.toml (exit 2 prevents silent CI green).
```

- 退出码 `0`：无失败且至少完成 1 项交易规则核验。
- 退出码 `1`：检出错误，或未满足 `--strict`、`--require fees,clocks` 要求。
- 退出码 `2`：无失败，但没有任何交易规则完成核验。
- 支持 `--default-role taker`（行内缺 `trader_side`/`is_maker` 时显式指定角色）、`--map columns.toml` 映射自定义列名，`--json` 输出机器可读报告，`--latency-ms -1` 跳过订单簿检查。完整字段别名见 [docs/inputs.md](https://github.com/millibook/polymarket-checks/blob/main/docs/inputs.md)。

## 模块清单、Agent 规则包与测试向量

所有 CLI 检查均调用同名 Python 函数，完整接口说明见 [docs/api.md](https://github.com/millibook/polymarket-checks/blob/main/docs/api.md)：

| 模块 | 职责 | 常用入口 | 文件 |
|---|---|---|---|
| 批量核验 | 一次性跑完输入合法性与下列全部规则 | `check_trades()` | `checks.py` |
| 历史手续费 | Gamma 回填偏差、`/fee-rate` 1000 误用、Maker 误扣费、11 月 20 日后 BTC 与非 BTC 分档 | `check_fee()`、`calc_taker_fee()`、`resolve_fee_parameters()` | `fees.py` |
| V1/V2 资产配对 | `outcomes` 反转、硬取下标 0、重复 ID、V2 缺 `positionIds`、keyset 默认过滤 | `resolve_outcome_asset()`、`check_keyset_query()` | `identity.py` |
| 结算规则 | Chainlink 现价、30 秒与 60 秒 TWAP 切换边界、缺锚点返 `UNKNOWN`、结果反转 | `check_settlement()` | `settlement.py` |
| 六时钟因果 | 秒桶标签冒充接收时间、`available_ts_ns < recv_ts_ns`、时间戳单位错配、提前读结算标签 | `check_clock_causality()`、`parse_timestamp_ns()` | `clocks.py` |
| L2 订单簿回放 | 原生 `(epoch, seq)` 依赖与 `recv_ts_ns` 可见性解耦、迟到快照隔离、自耗尽与断号恢复 | `OrderBookVerifier`、`check_book_scenario()` | `book.py` |

更多可运行示例见 `examples/check_my_data.py` 与 `examples/execution_cost_matrix.py`。

`cases/` 目录提供 50 条语言无关的 JSON 测试向量（64 位纳秒值全部存为十进制字符串，避免 JS/TS `JSON.parse` 丢失精度），执行 `uvx polymarket-checks selftest --json` 即可复跑。

`skills/polymarket-checks` 提供正文不到 500 Token 的编程 Agent 规则包与 3 份参考文档：

```bash
# Claude Code
mkdir -p ~/.claude/skills && cp -r skills/polymarket-checks ~/.claude/skills/

# Codex
mkdir -p ~/.codex/skills && cp -r skills/polymarket-checks ~/.codex/skills/

# Cursor
mkdir -p .cursor/skills && cp -r skills/polymarket-checks .cursor/skills/
```

## 可选公开测试样本、能力边界与协议

核验自有回测数据不需要下载任何外部数据集。如果本地尚未录制过历史毫秒级订单簿，可以使用下面两份免费公开样本跑通 L2 回放测试：

- [polymarket-l2-starter](https://github.com/millibook/polymarket-l2-starter)：2026 年 12 月 18 日 UTC 单日 93 MiB Parquet 样本及复现脚本（MIT 代码）。
- [Hugging Face 3 天 BTC 5m 基准集](https://huggingface.co/datasets/millibook/polymarket-btc-5m-l2-3d)：2026 年 12 月 21 至 23 日 UTC 共 864 场、5.87 亿条 `book_deltas`（CC BY 4.0）。

实证覆盖范围与当前版本边界如下（复算步骤见 [docs/evidence.md](https://github.com/millibook/polymarket-checks/blob/main/docs/evidence.md)，完整边界见 [docs/limitations.md](https://github.com/millibook/polymarket-checks/blob/main/docs/limitations.md)）：

| 维度 | 公开样本现状 | 状态 |
|---|---|---|
| BTC 5m 尾盘 TWAP 分歧 | HF 三天 69/863（8.00%）；12 月 18 日 23/287（8.01%） | 已复算，合计 4 天 |
| 秒级快照时间桶偏移 | HF 518,400 行与 12 月 18 日 172,800 行中位均为 +998 毫秒 | 已核对，桶结束仅为下界 |
| 毫秒 L2 延迟衰减 | 3 场 21 个配对信号，205 毫秒下 500 美元吃单 +10 秒中间价变化 -0.86 美分/股 | 小样本演示 |
| 跨月规则与参数稳定性 | 需要跨多月、跨行情连续历史数据验证 | 3 天样本无法覆盖 |
| 被动 Maker 排队成交率 | `is_maker=true` 时返回 `UNKNOWN` | v0.1 暂不支持 |

项目由 [Millibook](https://millibook.com) 维护。跨多月历史数据归档说明与各表起点见 [millibook.com/pricing](https://millibook.com/pricing) 和 [millibook.com/quality](https://millibook.com/quality)。

发现 Bug 或 Polymarket 上游规则变更，欢迎提交 [GitHub Issue](https://github.com/millibook/polymarket-checks/issues)。代码、文档与测试向量采用 [MIT 协议](https://github.com/millibook/polymarket-checks/blob/main/LICENSE)。
