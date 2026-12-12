---
name: quant-confluence
description: 道氏理论四阶段与传统量化多子策略共振裁决（融合道氏吸筹/拉升/派发/杀跌阶段与量化引擎 Pullback/Breakout-Retest/Divergence/BB 二步突破客观评分）
mode: on_demand
tools: [scan_quant_strategy_signals]
priority: 45
enabled: true
---

# 道氏市场四阶段与量化多策略共振裁决手册

当盘面多周期方向分歧、或需要传统量化因子对主观结构剧本做交叉验真时，调用 `scan_quant_strategy_signals` 获取量化引擎客观评分（`topSignal` 0~10 分与 `diagnosticLogs`），结合道氏理论四阶段裁决：

## 1. 道氏理论三级趋势与市场四阶段定位
- **吸筹期（Accumulation）**：大跌后低位宽幅箱体震荡、均线走平粘合、下破前低迅速收回（扫流动性）。策略：箱体下沿限价低吸，禁追突破市价单。
- **拉升期（Markup）**：D1/H4 高点与低点同步抬升，EMA20 > EMA50 发散。策略：顺应主趋势，优先采纳量化引擎中的 `pullback`（均线+斐波那契回踩）或 `breakout_pyramid`（H1 布林突破 + M30 确认）同向信号。
- **派发期（Distribution）**：大涨后高位滞涨、冲高回落频发、出现 H4/H1 顶背离或 CHoCH。策略：收紧多头目标或仅在跌破颈线关口（`gate_trigger_price`）后布局空单。
- **杀跌期（Markdown）**：高点与低点同步下移，反弹受制于 EMA20/50。策略：逢反弹至阻力位顺势高空，忽略低周期零星底背离抄底诱惑。

## 2. 主观结构与量化引擎投票的融合规则
- **强共振加权**：当主观结构方向（SMC / 谐波 / 阶梯 / 缠论）与 `scan_quant_strategy_signals.topSignal.side` 同向且量化 `score >= 6` 时，属于高确定性共振机会，可适当提升剧本 `confidence`（75~90）。
- **信号冲突消解**：
  - 若量化引擎报 `no_signal`，查看 `diagnosticLogs` 中的淘汰原因：若是因“价格尚未回踩到 Fib/EMA 区”，恰恰印证当前不宜市价追单，应制定等待回踩的 `BUY_LIMIT / SELL_LIMIT` 剧本；
  - 若量化引擎给出反向高分信号（`score >= 7`）或提示 H4 趋势硬过滤否决，必须重新审视当前剧本是否逆大势接飞刀——若无法找到明确高周期反转结构支撑，果断放弃开仓并输出 `bias="hold"`。
- **铁律**：量化引擎返回的 `stopLoss / tp1 / tp2` 可能基于 ATR 倍数推导，**绝不可直接照抄进战略剧本**；战略剧本的 `stop_loss / take_profit_1 / take_profit_2` 仍必须 100% 锚定已注册的候选结构槽位 ID。
