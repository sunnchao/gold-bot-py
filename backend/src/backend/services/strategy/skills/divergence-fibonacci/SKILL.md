---
name: divergence-fibonacci
description: 动量顶底背离与斐波那契回撤/顺势扩展策略（RSI/MACD 双背离过滤、黄金分割 0.618-0.786 回撤接单、破历史新高/新低时的 1.272/1.618 扩展目标与枢轴/整数关口）
mode: on_demand
tools: [scan_divergence_and_fibonacci]
priority: 32
enabled: true
---

# 动量背离、斐波那契回撤/扩展与关键枢轴研判手册

调用 `scan_divergence_and_fibonacci` 获取各周期 `divergences`（RSI / MACD 顶底背离）、`stochastic`、`fibonacci`（回撤与顺势扩展）、`pivots` 及 `psychologicalLevels` 后，按以下规范构建剧本：

## 1. 破历史新高/新低趋势的合法止盈构建（核心场景）
- 当行情强势突破前期所有历史摆动高点（或跌破所有历史低点）时，传统历史波浪/中枢槽位在现价上方（或下方）出现空白。
- 此时**必须**使用本工具动态注册的顺势扩展位与高阶枢轴/整数关口构建止盈：
  - `take_profit_1`：优先对齐 `{TF}_FIB_EXT_1272`、`{TF}_PIVOT_R1/S1` 或上方/下方首个机构整数心理关口 `{SYM}_PSYCH_{idx}`（确保最不利入场边界 `>= 1.0R`）；
  - `take_profit_2`：优先对齐 `{TF}_FIB_EXT_1618`、`{TF}_FIB_EXT_2000` 或 `{TF}_PIVOT_R2/S2`（确保最不利入场边界 `>= 1.5R`）。

## 2. 黄金分割回撤接单区（Golden Pocket）
- 在明确单边波段（`impulseDirection` 与 D1/H4 同向）中：
  - 强势趋势浅回调关注 `{TF}_FIB_RET_382` ~ `{TF}_FIB_RET_500` 与前期顶底转换/FVG 共振；
  - 标准高盈亏比接单区锚定在 **`0.618 ~ 0.786` 黄金口袋**（`{TF}_FIB_RET_618` ~ `{TF}_FIB_RET_786`），`stop_loss` 必须置于该波段起点（`swingLow` / `swingHigh`）或下方/上方次级结构槽位有效外侧。

## 3. RSI / MACD 背离与 Stoch 极值反假信号过滤
- **严禁在强单边主升/主跌浪（D1/H4 ADX > 30 且无高周期阻力）仅凭单一 M30/H1 弱背离逆势摸顶抄底**：指标在强趋势中可连续多次钝化背离。
- **高胜率背离反转三要素**：
  1. 价格已触达高周期强压制/强支撑（如谐波 PRZ、SMC H4 OB、周/日级枢轴 R2/S2 或整数大关）；
  2. 同一周期同时出现 `RSI + MACD` 双背离，或 `strength` 为 `strong / moderate` 且伴随 Stochastic 超买/超卖区死叉/金叉（`bearish_cross` / `bullish_cross`）；
  3. 若逆大周期做背离回调，目标位须克制在 `{TF}_FIB_RET_382` / `{TF}_PIVOT_P`，或设 `gate_trigger_mode="close_beyond"` 等待次级结构跌破（CHoCH）后再激活。
