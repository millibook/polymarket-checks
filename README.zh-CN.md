# polymarket-checks

[English](https://github.com/millibook/polymarket-checks/blob/main/README.md) | **简体中文**

面向已有 Polymarket 回测或实盘成交表的离线核验工具。拿你自己的 CSV、JSONL、Parquet 或 DataFrame 直接跑。不用改写策略，不用申请密钥，不联网，零运行时第三方依赖，支持 Python 3.11+。

[![CI](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml/badge.svg)](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/polymarket-checks.svg)](https://pypi.org/project/polymarket-checks/)
[![License: MIT](https://img.shields.io/badge/license-MIT-475569.svg)](https://github.com/millibook/polymarket-checks/blob/main/LICENSE)

工具不绑定任何数据源。手头有一份自己的回测成交导出就能用，无需先下载外部数据集。

```bash
# 直接核验你自己的成交导出，无需盘口文件
uvx polymarket-checks check my_trades.csv

# 查看已记录的实证基准，并现场自检全部 50 条跨语言回归向量
uvx polymarket-checks demo
```

## 真实市场排雷示例

`examples/sample_trades.csv` 收录了 6 笔真实 Polymarket BTC 5 分钟市场记录。每个 `market_id`、77 位资产 ID、时间戳、开盘锚点和官方结算价均来自公开 Gamma 市场或 2026 年 12 月 18 日 UTC 归档数据：

- 市场 `3555764`（`btc-updown-5m-1786665600`，2026 年 8 月 14 日）：Gamma 目前返回 `feeSchedule.rate = 0.01`，20 股成交价 0.25 算出的费用是 0.03750 美元。`/v2/activity` 实盘交割核验该期真实费率是 0.07，实际扣了 0.26250 美元，漏算 85.7%。
- 市场 `7890247`（`btc-updown-5m-1797629400`，2026 年 12 月 18 日）：秒级快照桶 `ts_s = 1797629400` 存的是该秒结束时的盘口，交易所时间为 `1797629400999`。若在 21:30:00.050Z 按桶起点匹配这一行，等于偷看未来 949.0 毫秒。
- 市场 `7878648`（`btc-updown-5m-1797591600`，2026 年 12 月 18 日）：收盘现价停在 44,609.36，高于开盘锚点 44,581.98。官方 Chainlink 60 秒 TWAP 结算价是 44,577.07，最终判 `DOWN`。
- 市场 `7890314`（`btc-updown-5m-1797629700`，2026 年 12 月 18 日）：V2 市场目标买入 `Down`，代码却硬取 `positionIds[0]`，买成了 `Up`。
- 市场 `7890344`（`btc-updown-5m-1797630000`，2026 年 12 月 18 日）：决策时刻卖一价 0.46 挂有 104 股，180 毫秒内被扫空跳到了 0.52。
- 市场 `7890247`（`btc-updown-5m-1797629400`，2026 年 12 月 18 日）：正常对照单，限价 0.57 买 100 股，205 毫秒后卖盘深度依然充足。

不传任何盘口文件，直接执行 `polymarket-checks check examples/sample_trades.csv`，当场抓出前 4 类错误，退出码返回 `1`：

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

再叠加上你自录的 WebSocket JSONL 盘口或 `book_deltas.parquet`，就会按真实到达时间回放盘口深度与自耗尽：

```bash
uvx --from 'polymarket-checks[parquet]' polymarket-checks check examples/sample_trades.csv \
  --book-events book_deltas/2026-12-18.parquet \
  --latency-ms 205 \
  --order-type FOK
```

接入 2026 年 12 月 18 日真实 L2 增量后，`l2_execution` 从 `UNKNOWN` 变为 `6/6 FAIL`。缺 `token_id` 或亚秒时间精度的 4 行诚实保留 `UNKNOWN`，具备完整时间的 2 行给出明确结论：

```text
[PASS   ] BOOK_EXECUTION_OK: [mkt7890247_clean_pass] Order mkt7890247_clean_pass FILLED: filled 100/100 shares (fee=$1.23200).
[FAIL   ] UNFILLABLE_AT_ARRIVAL_DEPTH: [mkt7890344_l2_swept] Claimed 100 sh at limit 0.46, but only 0 sh available at +205ms (UNFILLED_FOK).
```

在 Python 里可以直接传 Pandas、Polars、PyArrow 或 DuckDB 对象，不用落盘转成中间 CSV：

```python
import polars as pl
import polymarket_checks as pmc

# 77 位 Polymarket 资产 ID 超出 Polars i128 范围，按字符串读取
df = pl.read_csv("examples/sample_trades.csv", infer_schema=False)
report = pmc.check_trades(df, requested_latency_ms=None)
print(report.counts)
# {'PASS': 14, 'FAIL': 4, 'WARN': 0, 'UNKNOWN': 0, 'SKIPPED': 0}
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg">
  <img alt="Polymarket 回测核验：秒级时间桶偏移、线性毫秒延迟衰减曲线与 60 秒 TWAP 结算反转" src="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg" width="100%">
</picture>

## 自有数据兼容与渐进核验

表格不需要凑齐全部字段。手头有多少列，就自动打开对应的检查项：

| 现有字段 | 自动开启的检查 | 其余分组状态 |
|---|---|---|
| 最简成交表（`trade_time`、`side`、`shares`、`price`） | 输入合法性：负股数、越界价格、非法方向、重复 `trade_id`、坏时间戳 | 其余标记 `SKIPPED` |
| 增加 `claimed_fee`、`asset`、`period` | 历史真实费率核对、`/fee-rate` 1000 标志误用、Maker 误扣费 | 其余标记 `SKIPPED` |
| 增加 `outcomes`、`target_outcome`、`clobTokenIds` 或 `positionIds` | V1/V2 结果与资产 ID 对齐、重复或缺失 ID 拦截 | 其余标记 `SKIPPED` |
| 增加 `decision_ts_ns`、`recv_ts_ns`、`exchange_ts_ms` | 六时钟因果校验、秒级桶起点偷看、未来到达泄漏 | 其余标记 `SKIPPED` |
| 增加 `price_to_beat`、`official_settlement_price`、`claimed_winner` | Chainlink 现价、30 秒与 60 秒 TWAP 切换及反转检测 | 缺锚点返回 `UNKNOWN` |
| 传入 `--book-events`（JSON、JSONL 或 Parquet） | 按到达时间回放 L2 深度、自耗尽、最小价位与断号保护 | 无 `epoch`/`seq` 的自录盘口有 `recv_ts_ns` 或 `timestamp_ns` 也能跑 |

几处贴合真实工程习惯的细节：

- **多格式直入**：支持 CSV、JSONL、NDJSON、JSON 数组、标准输入管道 `check -` 和 Parquet（可选 `polymarket-checks[parquet]`）。内存里支持 `list[dict]`、Pandas、Polars、PyArrow 和 DuckDB 对象直传。
- **免改表头**：内置 38 个标准字段和常用别名，`size`、`fee`、`timestamp`、`coin`、`timeframe` 都能自动认出。表头格式特殊时，写 4 行 TOML 文件传给 `--map columns.toml` 即可。
- **类型安全转换**：读表时把普通浮点数自动转成精确的 `Decimal`，设 `allow_float=False` 可关闭。时间列自动识别 ISO-8601 和秒、毫秒、微秒、纳秒时间戳。传单场 `explicit_rate` 和 `fee_exponent` 会覆盖内置静态费率账本。
- **缺列不假绿**：精简 CSV 缺少手续费、身份、时钟和结算列时，程序如实打印哪些没跑，并返回退出码 `2`。接 CI 时加 `--strict` 或 `--require fees,clocks` 可把漏检直接拦下。

```text
Polymarket Backtest Verification Report · rows=2 · PASS=0 FAIL=0 WARN=0 UNKNOWN=1 SKIPPED=0
Check coverage:
  input_validity  2/2  PASS   
  fees            0/2  SKIPPED  (Add claimed_fee, shares, price, trade_time, asset, period)
  identity        0/2  SKIPPED  (Add outcomes, target_outcome, clobTokenIds/positionIds)
  clocks          0/2  SKIPPED  (Add decision_ts_ns and recv_ts_ns/available_ts_ns)
  settlement      0/2  SKIPPED  (Add claimed_winner, price_to_beat, official_settlement_price)
  l2_execution    0/2  UNKNOWN  (Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet))
------------------------------------------------------------------------------
[UNKNOWN] MISSING_MILLISECOND_L2_BOOK: Execution feasibility at +205ms cannot be verified from trade rows or 1s snapshots alone; supply millisecond L2 events (--book-events).

No trading assumptions were verified. Add claimed_fee/asset/period, decision_ts_ns/recv_ts_ns, or pass --map columns.toml (exit 2 prevents silent CI green).
```

退出码约定：`0` 表示无失败且至少完成一项交易假设核验，`1` 表示发现冲突或未满足 `--strict`/`--require`，`2` 表示零交易假设核验。

## 模块与独立函数

命令行和 Python 调用共用同一套函数。完整签名见 [docs/api.md](https://github.com/millibook/polymarket-checks/blob/main/docs/api.md)，全部字段别名见 [docs/inputs.md](https://github.com/millibook/polymarket-checks/blob/main/docs/inputs.md)。

| 方向 | 检查内容 | Python 入口 | 模块 |
|---|---|---|---|
| 批量核验 | 一次性跑完输入合法性与下列全部规则 | `check_trades()` | `checks.py` |
| 历史手续费 | Gamma 回填偏差、`/fee-rate` 1000 误用、Maker 误扣费、11 月 20 日后 BTC 与非 BTC 分档 | `check_fee()`、`calc_taker_fee()`、`resolve_fee_parameters()` | `fees.py` |
| V1/V2 资产配对 | `outcomes` 反转、硬取下标 0、重复 ID、V2 缺 `positionIds`、keyset 默认过滤 | `resolve_outcome_asset()`、`check_keyset_query()` | `identity.py` |
| 结算规则 | Chainlink 现价、30 秒与 60 秒 TWAP 边界、缺锚点返回 `UNKNOWN`、结果反转 | `check_settlement()` | `settlement.py` |
| 六时钟因果 | 秒级时间桶冒充接收时刻、`available_ts_ns` 早于接收时刻、单位错配、提前读结算标签 | `check_clock_causality()`、`parse_timestamp_ns()` | `clocks.py` |
| 按时间推进 L2 | 原生 `(epoch, seq)` 依赖与 `recv_ts_ns` 可见性解耦、迟到快照不回滚、自耗尽、最小价位与断号恢复 | `OrderBookVerifier`、`check_book_scenario()` | `book.py` |

独立运行示例见 `examples/check_my_data.py` 与 `examples/execution_cost_matrix.py`。

## Agent 规则包与跨语言向量

规则包正文不到 500 Token，随附三份参考文档，按需复制到对应目录：

```bash
# Claude Code
mkdir -p ~/.claude/skills && cp -r skills/polymarket-checks ~/.claude/skills/

# Codex
mkdir -p ~/.codex/skills && cp -r skills/polymarket-checks ~/.codex/skills/

# Cursor
mkdir -p .cursor/skills && cp -r skills/polymarket-checks .cursor/skills/
```

`cases/` 里的 50 条 JSON 向量把全部 64 位纳秒值存成十进制字符串，方便 TypeScript、JavaScript、Go、Rust 和 Python 实现对齐，不丢精度：

```bash
uvx polymarket-checks selftest --json
```

## 研究覆盖与能力边界

| 维度 | 公开样本现状 | 状态 |
|---|---|---|
| BTC 5m 尾盘 TWAP 分歧 | HF 三天 69/863，占 8.00%；12 月 18 日 23/287，占 8.01% | 已复算，合计 4 天 |
| 秒级快照时间桶偏移 | HF 518,400 行与 12 月 18 日 172,800 行中位均为 +998 毫秒 | 已核对，桶结束仅为下界 |
| 毫秒 L2 延迟衰减 | 3 场 21 个配对信号，205 毫秒下 500 美元吃单 +10 秒中间价变化 -0.86 美分/股 | 小样本演示 |
| 跨月规则与参数稳定性 | 需要跨多月、跨行情连续数据验证 | 3 天样本无法覆盖 |
| 被动 Maker 排队成交率 | `is_maker=true` 时返回 `UNKNOWN` | v0.1 暂不支持 |

复算参数见 [docs/evidence.md](https://github.com/millibook/polymarket-checks/blob/main/docs/evidence.md)，明确边界见 [docs/limitations.md](https://github.com/millibook/polymarket-checks/blob/main/docs/limitations.md)。

## 可选公开基准与协议

核验自有回测不需要下载任何外部数据。若本地还没录过历史毫秒级订单簿，可以拿下面两份免费公开样本跑通回放：

- [polymarket-l2-starter](https://github.com/millibook/polymarket-l2-starter)：2026 年 12 月 18 日 UTC 单日 93 MiB 样本与复现脚本，代码采用 MIT 协议。
- [Hugging Face 3 天 BTC 5m 基准集](https://huggingface.co/datasets/millibook/polymarket-btc-5m-l2-3d)：2026 年 12 月 21 至 23 日 UTC 共 864 场、5.87 亿条 `book_deltas`，CC BY 4.0。

由 [Millibook](https://millibook.com) 维护。核心核验全程离线运行，无遥测、免注册、免密钥。需要超出免费样本的多月历史归档，可查看 [millibook.com/pricing](https://millibook.com/pricing) 和各表真实起点 [millibook.com/quality](https://millibook.com/quality)。

发现规则变更或程序问题，欢迎提交 [GitHub Issue](https://github.com/millibook/polymarket-checks/issues)。代码、文档和测试向量采用 [MIT 协议](https://github.com/millibook/polymarket-checks/blob/main/LICENSE)。
