---
name: smc-structure
description: SMC 机构订单流策略补充（H4/H1/M30 趋势偏向、BOS/CHoCH 结构转换、未缓解订单块 OB、未回补 FVG 与流动性扫荡共振）
mode: on_demand
tools: [scan_smc_structure]
priority: 30
enabled: true
---

# SMC（Smart Money Concepts）策略补充

调用 `scan_smc_structure` 获取多周期机构结构后，按以下规则筛查高胜率结构交易：

## 1. 大周期定调与结构事件优先级
- 先看 H4 `trendDirection` 与最近 `recentBreaks`（`BOS` 代表趋势延续，`CHoCH` 代表结构反转）：
  - **顺势延续（高优先级）**：H4 趋势明确（`BULL`/`BEAR`）且 H1 出现同向 `BOS`，优先等待价格回踩至有效未缓解 `activeOrderBlocks` 或 `unfilledFvgs` 入场。
  - **扫流动性反转（次高优先级）**：`recentBullSweep` / `recentBearSweep` 触发且伴随同向 `CHoCH`（`hasBullChoch` / `hasBearChoch`），说明止损猎杀后完成结构转换，可布局回踩入场。
  - 若 H4 与 H1 趋势冲突且无明确扫流动性 + CHoCH，应降低置信度或选择 `hold`。

## 2. 过滤无效区域
- 只采用 `activeOrderBlocks`（未缓解且仍有效）与 `unfilledFvgs`（未完全回补），忽略已失效或距现价过远的陈旧区域。
- 若 OB 与 FVG 区间重叠（或与 SR / 谐波 PRZ / 缠论中枢边界重合），视为高概率共振入场带。

## 3. 结构位映射与槽位引用
- `scan_smc_structure` 已自动注册 OB、FVG 与 Sweep 的槽位 ID（`{TF}_SMC_OB_*`、`{TF}_SMC_FVG_*`、`{TF}_SMC_SWEEP_*`）。
- **做多**：入场区锚定在 `BUY OB` 或 `BULL FVG` 上下沿，止损放在该 OB 下沿或最近扫流动性低点（`SMC_OB_BUY_LOW` / `SMC_SWEEP`）之外，目标指向对侧 `SELL OB` / `BEAR FVG` 或高周期摆动高点。
- **做空**：入场区锚定在 `SELL OB` 或 `BEAR FVG` 区间，止损放在该 OB 上沿或扫流动性高点（`SMC_OB_SELL_HIGH` / `SMC_SWEEP`）之外，目标指向下方 `BUY OB` / `BULL FVG` 或摆动低点。
- 在 `conditions` 中明确“M15/H1 回踩入场区不破止损边并收出拒绝/吞没形态”的触发要求。
