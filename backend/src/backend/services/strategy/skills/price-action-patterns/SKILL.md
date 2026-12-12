---
name: price-action-patterns
description: 几何趋势线形态与多 K 线价格行为研判（上升/下降/水平通道、楔形量能萎缩反转、收敛三角形破位及 10 种反转/延续 K 线组合）
mode: on_demand
tools: [scan_price_action_patterns]
priority: 35
enabled: true
---

# 几何趋势线形态与价格行为研判手册

调用 `scan_price_action_patterns` 获取回归通道（`channels`）、楔形（`wedges`）、收敛三角形（`triangles`）与最近收线 K 线组合（`latestCandlesticks` / `previousCandlesticks`）后，遵循以下规则：

## 1. 斜向趋势线结构槽位与剧本锚定
- **回归通道（`ascending_channel` / `descending_channel` / `horizontal_channel`）**：
  - 顺大势通道优先采用“回踩下轨（上升通道 `{TF}_CHANNEL_LOWER_1`）接多、反抽上轨（下降通道 `{TF}_CHANNEL_UPPER_1`）接空”，对侧轨道直接作为 `take_profit_2` 结构依据；
  - 严禁在上升通道上轨追多或在下降通道下轨追空。
- **楔形反转（`rising_wedge` 看跌 / `falling_wedge` 看涨）**：
  - 楔形伴随斜率收敛与动量衰减，属于高胜率衰竭反转结构；
  - 若尚未确认破位，必须将 `{TF}_WEDGE_BREAKOUT_1` 设为 `gate_trigger_price`（建议 `gate_trigger_mode="close_beyond"`），防止楔形末端最后一次延伸扫损；止损置于楔形极值外侧。
- **收敛三角形（`symmetrical` / `ascending` / `descending`）**：
  - 三角形内部末端空间收窄、盈亏比恶化时禁止在夹角中部开仓；
  - 若 `direction` 已确认 `breakout_up` / `breakout_down`，可等待回踩被突破的 `{TF}_TRIANGLE_UPPER_1`（或 `LOWER_1`）顶底转换入场；若仍处 `continuation` 收敛中，须配合 `gate_trigger_price` 锁死破位前提。

## 2. K 线组合的层级权重过滤
- **位置决定有效性**：锤子线（`hammer`）、流星线（`shooting_star`）、看涨/看跌吞没（`bullish_engulfing` / `bearish_engulfing`）、启明星/黄昏星（`morning_star` / `evening_star`）**只有出现在关键结构带（OB/FVG/中枢边界/通道轨/斐波那契 0.618）才具备战略确认权重**；悬浮在区间中部的单根 K 线形态一律忽略。
- **周期优先级**：`H4 / H1` 收线反转组合可提升剧本置信度并允许巡检层使用确认后 `MARKET`；若高周期尚未企稳、仅 `M15` 出现弱反弹 K 线，仅允许挂限价单（`LIMIT`）或保持 `hold`。
