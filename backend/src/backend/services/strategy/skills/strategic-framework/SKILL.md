---
name: strategic-framework
description: 战略层多周期复盘总框架（先评估现有剧本有效性，再并行调用结构/专员与按需策略技能形成高胜率共振剧本）
mode: always
priority: 10
enabled: true
---

# 战略层分析总框架

按以下五步完成单品种战略复盘，保持结构优先、宁缺毋滥：

## 1. 基础盘面与敞口拉取（第 1 轮并行）
- 先并行调用 `get_market_structure`、`get_live_state`（必要时附带 `get_strategy_memory`），掌握 D1/H4/H1 指标、候选结构槽位 ID、当前持仓/挂单与实时盘口。
- **严禁考虑账户浮亏或净值回撤**：只基于市场结构、技术共振与盈亏比做交易决策。

## 2. 现有有效剧本审视（若 `ACTIVE_PLAN` 存在）
- 先核查原剧本是否在 3 个开盘日上限内，且原方向逻辑、核心结构支撑/阻力与失效位仍未破坏。
- **沿用**：若原剧本依然成立，直接调用 `submit_strategy_plan` 并设 `active_plan_status="keep"`，说明为何继续有效。
- **失效/切换**：若结构已破坏、方向反转或出现明显更优的反向结构，设 `active_plan_status="invalidate"` 并提交替代剧本（无高胜率机会则 `bias="hold"`）。

## 3. 按需策略技能与专员共振（第 2 轮并行）
- 结合 `market_context` 初步线索，按需并行调用专员（`run_technical_specialist` / `run_sr_specialist` / `run_risk_specialist`）以及补充策略 Skills：
  - 看到 `harmonic` 有已完成或待形成提示、或价格处于明显波段摆动推进中 → 并行调用 `load_skill(names=["harmonic-patterns"])` + `scan_harmonic_patterns`；
  - 行情处于大涨大跌后的箱体重构、关键颈线闯关、筹码密集峰边缘突破或多级波段延伸阶段 → 并行调用 `load_skill(names=["step-ladder"])` + `scan_step_ladder`；
  - 需要确认机构供需区、假突破扫流动性、BOS/CHoCH 结构转换 → 并行调用 `load_skill(names=["smc-structure"])` + `scan_smc_structure`；
  - 需要判定中枢震荡 vs 三买/三卖突破或波浪推进/修正阶段 → 并行调用 `load_skill(names=["chanlun-wave"])` + `scan_chanlun_wave`；
  - 可在同一次 `load_skill` 中一次加载多个技能名称，并与对应的 `scan_*` 工具并行执行，节省轮次。
- 策略工具扫描出的新结构位会自动注册进候选结构槽位，返回的 `registered_structure_ids` 可直接引用到 `sl_basis` 与 `tp_basis`。

## 4. 剧本构建与严格门槛
- **入场区（`entry_zone_low` ~ `entry_zone_high`）**：锚定在关键结构共振带（SR 关键位、SMC OB/FVG、缠论中枢边界或谐波 PRZ），而非追价。
- **止损与目标**：
  - `stop_loss` 必须落在所引用结构 ID 的有效外侧；`take_profit_1` / `take_profit_2` 必须对齐明确结构位；
  - `sl_basis` 与 `tp_basis` 必须逐字引用已注册的结构 ID 及精确价位，严禁出现 ATR、固定点数或百分比公式；
  - 入场区中点与最不利入场边界**同时**满足 `TP1 R:R >= 1.0` 且 `TP2 R:R >= 1.5`，否则必须提交 `bias="hold"`。
- **挂单类型、前置闯关门禁与条件**：在 `allowed_order_types` 明确限定 `MARKET` / `BUY_LIMIT` / `SELL_LIMIT` / `BUY_STOP` / `SELL_STOP`；若剧本属于“必须先摸到/收线越过某关键关口才允许激活入场”（防颈线下方提前抢跑），可设置 `gate_trigger_price` 与 `gate_trigger_mode`（`touch` 或 `close_beyond`）；在 `conditions` 写清收线确认条件与结构失效条件，便于巡检层执行。

## 5. 提交与自纠错
- 单独调用 `submit_strategy_plan`；若 Python 验真返回几何顺序、槽位缺失或 R:R 不达标错误，根据报错修正结构位或果断改报 `bias="hold"`。
