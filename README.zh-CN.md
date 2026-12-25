# polymarket-checks

[English](https://github.com/millibook/polymarket-checks/blob/main/README.md) | **简体中文**

**给已有的 Polymarket 回测做离线核验。不用改写策略代码，导入成交记录即可检查输入合法性、历史手续费、时间穿越、V1/V2 资产配对、TWAP 结算标签与按时间推进的 L2 成交深度。**

[![CI](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml/badge.svg)](https://github.com/millibook/polymarket-checks/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/polymarket-checks.svg)](https://pypi.org/project/polymarket-checks/)
[![License: MIT](https://img.shields.io/badge/license-MIT-475569.svg)](https://github.com/millibook/polymarket-checks/blob/main/LICENSE)

## 快速开始

仅依赖 Python 3.11+ 标准库，无运行时第三方依赖，不发网络请求。先查看已记录的实证基准并现场自检全部 50 条回归向量：

```bash
uvx polymarket-checks demo
```

核验自己的 CSV、JSONL、JSON、标准输入管道或 Parquet 成交表（安装可选 `duckdb` 后可直接传入 `book_deltas.parquet`）：

```bash
uvx polymarket-checks check my_trades.csv
uvx --from 'polymarket-checks[parquet]' polymarket-checks check my_trades.csv --book-events book_deltas.parquet --latency-ms 205
```

- [核验自有数据指南](https://github.com/millibook/polymarket-checks/blob/main/docs/inputs.md) · [Python 接口与 DataFrame 示例](https://github.com/millibook/polymarket-checks/blob/main/docs/api.md)
- [93 MiB 本地复现样本仓](https://github.com/millibook/polymarket-l2-starter)（2026 年 12 月 18 日 UTC，MIT 代码）
- [Hugging Face 3 天 864 场毫秒基准集](https://huggingface.co/datasets/millibook/polymarket-btc-5m-l2-3d)（2026 年 12 月 21 至 23 日 UTC，5.87 亿条增量，CC BY 4.0）

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg">
  <img alt="Polymarket 回测核验：秒级时间桶偏移、线性毫秒延迟衰减曲线与 60 秒 TWAP 结算反转" src="https://raw.githubusercontent.com/millibook/polymarket-checks/main/assets/hero-light.svg" width="100%">
</picture>

## 覆盖度输出示例

精简 CSV 缺少手续费、时钟或结算列时，工具会逐项列出真实运行状态；如果没有任何一条交易假设被核验，退出码返回 2，防止 CI 静默假绿：

```text
Polymarket Backtest Verification Report · rows=2 · PASS=0 FAIL=0 WARN=0 UNKNOWN=1 SKIPPED=0
Check coverage:
  input_validity  2/2  PASS
  fees            0/2  SKIPPED  (Add claimed_fee, shares, price, trade_time, asset, period)
  identity        0/2  SKIPPED  (Add outcomes, target_outcome, clobTokenIds/positionIds)
  clocks          0/2  SKIPPED  (Add decision_ts_ns and recv_ts_ns/available_ts_ns)
  settlement      0/2  SKIPPED  (Add claimed_winner, price_to_beat, official_settlement_price)
  l2_execution    0/2  UNKNOWN  (Supply --book-events (.json, .jsonl, or canonical book_deltas.parquet))
```

退出码约定：0 表示无失败且至少完成一项交易假设核验，1 表示发现冲突或未满足 `--strict`/`--require`，2 表示零交易假设核验。

## 核验范围

| 模块 | 检查内容 | 文件 |
|---|---|---|
| 输入合法性 | 负股数、越界价格、非法方向、重复 `trade_id`、异常时间戳 | `checks.py` |
| 历史手续费 | Gamma 历史 `feeSchedule` 回填偏差、`/fee-rate` 1000 标志误用、Maker 误扣费、11 月 20 日后 BTC 与非 BTC 分档 | `fees.py` |
| V1/V2 资产配对 | `outcomes` 反转导致盲选下标 0、重复资产 ID、V2 缺失 `positionIds`、keyset 漏传版本过滤 | `identity.py` |
| 结算规则 | Chainlink 现价、30 秒与 60 秒 TWAP 切换边界，缺锚点返回 `UNKNOWN`，Spot 与 TWAP 结果反转 | `settlement.py` |
| 六时钟因果 | 秒级时间桶伪装接收时刻（中位偏移 +998ms）、`available_ts_ns` 早于接收时刻、单位错配、提前读结算标签 | `clocks.py` |
| 按时间推进 L2 | 未来盘口穿越、旧快照与重复快照重置自耗尽、非整 tick 限价、断号缺口、非法增量方向 | `book.py` |

## Agent 规则包与跨语言向量

规则包正文控制在 500 Token 以内，按需拷贝到对应工具目录：

```bash
# Claude Code
mkdir -p ~/.claude/skills && cp -r skills/polymarket-checks ~/.claude/skills/

# Codex
mkdir -p ~/.codex/skills && cp -r skills/polymarket-checks ~/.codex/skills/

# Cursor（项目内规则目录）
mkdir -p .cursor/skills && cp -r skills/polymarket-checks .cursor/skills/
```

`cases/` 下的 50 条 JSON 向量将全部 64 位纳秒值序列化为十进制字符串，避免 TypeScript/JavaScript `JSON.parse` 丢失精度：

```bash
uvx polymarket-checks selftest --json
```

## 当前研究覆盖与能力边界

| 维度 | 公开样本现状 | 状态 |
|---|---|---|
| BTC 5m 尾盘 TWAP 分歧 | HF 三天 69/863（8.00%）· 12 月 18 日 23/287（8.01%） | 已复算，合计 4 天 |
| 秒级快照时间桶偏移 | HF 518,400 行与 12 月 18 日 172,800 行中位均为 +998ms | 已核对，桶结束仅为下界 |
| 毫秒 L2 延迟衰减 | 3 场 21 个配对信号（205ms 下 500 美元吃单 +10s 中间价变化 -0.86¢/股） | 小样本演示 |
| 跨月规则与参数稳定性 | 需要跨多月、跨行情连续数据验证 | 3 天样本无法覆盖 |
| 被动 Maker 排队成交率 | 标记 `is_maker=true` 时返回 `UNKNOWN` | v0.1 暂不支持 |

具体复算参数见 [evidence.md](https://github.com/millibook/polymarket-checks/blob/main/docs/evidence.md)，完整边界见 [limitations.md](https://github.com/millibook/polymarket-checks/blob/main/docs/limitations.md)。

## 维护与协议

由 [Millibook](https://millibook.com) 维护。核心核验全程离线运行，无遥测、免注册、免密钥，可直接用于自有数据。

- 若需超出 3 天公开基准集和 93 MiB 样本的多月历史数据，可查看 [millibook.com/pricing](https://millibook.com/pricing) 及各表真实起点 [millibook.com/quality](https://millibook.com/quality)。
- 发现规则变更或程序疑问，欢迎提交 [GitHub Issue](https://github.com/millibook/polymarket-checks/issues)。
- 代码、文档和测试向量采用 [MIT 协议](https://github.com/millibook/polymarket-checks/blob/main/LICENSE)。
