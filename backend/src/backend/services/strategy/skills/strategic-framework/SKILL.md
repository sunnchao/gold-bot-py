---
name: strategic-framework
description: 战略层多周期复盘总框架（先评估市况与现有剧本有效性，再按需并行调用专员与扩展策略技能，经预检验算后提交高胜率共振剧本）
mode: always
tools: [diagnose_open_positions, preview_plan_validation]
priority: 10
enabled: true
---

# 战略层分析总框架

按以下五步完成单品种战略复盘，保持结构优先、宁缺毋滥：

## 1. 基础盘面、敞口与市况门禁拉取（第 1 轮并行）
- 先并行调用 `get_market_structure`、`get_live_state`（必要时附带 `get_strategy_memory`），掌握 D1/H4/H1 指标、候选结构槽位 ID、当前持仓/挂单、实时盘口与 `market_regime`。
- **检查 `live_state.market_regime`**：若触发 `session.friday_close_window` 或市场闭市，一律输出 `bias="hold"`；若处于 `session.rollover_window`、`session.low_liquidity` 或 `volatility.atr_expansion`，严禁放行无保护市价追单，优先限定结构位 `LIMIT` 或 `close_beyond` 门禁。
- **严禁考虑账户浮亏或净值回撤**：只基于市场结构、技术共振与盈亏比做交易决策。

## 2. 现有有效剧本审视（若 `ACTIVE_PLAN` 存在）
- 先核查原剧本是否在 3 个开盘日上限内，且原方向逻辑、核心结构支撑/阻力与失效位仍未破坏。
- 若存在在手 AI 持仓或挂单（`has_open_ai_positions` 或 `ai_pending_tickets` 非空），可调用只读工具 `diagnose_open_positions` 查看持仓纯技术结构健康度（保本状态、ATR 移动距离、动量衰竭或趋势反转预警）。
- **沿用**：若原剧本依然成立，直接调用 `submit_strategy_plan` 并设 `active_plan_status="keep"`，说明为何继续有效。
- **失效/切换**：若结构已破坏、方向反转或出现明显更优的反向结构，设 `active_plan_status="invalidate"` 并提交替代剧本（无高胜率机会则 `bias="hold"`）。

## 3. 按需策略技能与专员共振（第 2 轮并行 · 精准按需勿全扫）
- 结合 `market_context` 初步线索，按需并行调用专员（`run_technical_specialist` / `run_sr_specialist` / `run_risk_specialist`）以及**最契合当前盘面的 1~3 个**补充策略 Skills（可在一次 `load_skill` 中批量传入多个技能名并与对应 `scan_*` 工具并行执行）：
  - 价格创波段新高/新低导致上方/下方缺历史阻力槽位，或疑似出现 RSI/MACD 顶底背离、黄金分割 `0.618` 回撤 → `load_skill(names=["divergence-fibonacci"])` + `scan_divergence_and_fibonacci`；
  - 看到 `harmonic` 有已完成或待形成提示、或明显 X-A-B-C 摆动推进 → `load_skill(names=["harmonic-patterns"])` + `scan_harmonic_patterns`；
  - 大涨大跌后的箱体重构、关键颈线闯关、筹码密集峰边缘突破或多级波段延伸 → `load_skill(names=["step-ladder"])` + `scan_step_ladder`；
  - 识别斜向回归通道、楔形衰竭、收敛三角形破位或关键位 K 线反转组合 → `load_skill(names=["price-action-patterns"])` + `scan_price_action_patterns`；
  - 确认机构供需区、假突破扫流动性、BOS/CHoCH 结构转换 → `load_skill(names=["smc-structure"])` + `scan_smc_structure`；
  - 判定缠论中枢震荡 vs 三买/三卖突破或艾略特波浪计数 → `load_skill(names=["chanlun-wave"])` + `scan_chanlun_wave`；
  - 多周期方向分歧、需结合道氏四阶段与传统量化子策略（Pullback / 二步布林突破等）客观评分做交叉验真 → `load_skill(names=["quant-confluence"])` + `scan_quant_strategy_signals`。
- 策略扫描器算出的新结构位会自动注册进候选结构槽位表，返回的 `registered_structure_ids` 可直接引用到 `sl_basis` 与 `tp_basis`。

## 4. 剧本构建与严格门槛
- **入场区（`entry_zone_low` ~ `entry_zone_high`）**：锚定在关键结构共振带（SR 关键位、SMC OB/FVG、缠论中枢边界、通道轨、黄金分割 `0.618` 或谐波 PRZ），而非追价。
- **止损与目标**：
  - `stop_loss` 必须落在所引用结构 ID 的有效外侧；`take_profit_1` / `take_profit_2` 必须对齐明确结构位（破高/破低顺势单可引用 `{TF}_FIB_EXT_1272 / 1618`）；
  - `sl_basis` 与 `tp_basis` 必须逐字引用已注册的结构 ID 及精确价位，严禁出现 ATR、固定点数或百分比公式；
  - 入场区中点与最不利入场边界**同时**满足 `TP1 R:R >= 1.0` 且 `TP2 R:R >= 1.5`，否则必须提交 `bias="hold"`。
- **挂单类型、前置闯关门禁与条件**：在 `allowed_order_types` 明确限定 `MARKET` / `BUY_LIMIT` / `SELL_LIMIT` / `BUY_STOP` / `SELL_STOP`；若剧本属于“必须先摸到/收线越过某关键关口才允许激活入场”，设置 `gate_trigger_price` 与 `gate_trigger_mode`（`touch` 或 `close_beyond`）；在 `conditions` 写清收线确认条件与结构失效条件。

## 5. 预检试算与提交自纠错
- 对 `buy / sell` 剧本，若不确定区间最不利边界 `worst_entry` 的双 R:R 是否达标，可先调用 `preview_plan_validation` 试算（工具会返回精确 R:R 及达标所需的 `maxValidEntryZoneHigh` / `minValidEntryZoneLow` 与五维证据支撑分）。
- 最后单独调用 `submit_strategy_plan`；若 Python 验真返回报错，根据报错修正结构位或果断改报 `bias="hold"`。
