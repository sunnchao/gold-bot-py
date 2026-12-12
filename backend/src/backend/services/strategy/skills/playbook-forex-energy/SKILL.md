---
name: playbook-forex-energy
description: 外汇直盘/日元交叉盘与原油（FX & WTI/Brent）专属量能失真修正与点差防护手册
mode: always
symbols: [GBPJPY, EURJPY, USDJPY, EURUSD, GBPUSD, USDCAD, AUDUSD, USOIL, UKOIL]
priority: 15
enabled: true
---

# 外汇与能源（FX / 原油）品种专属准则
- **外汇 CFD Tick 成交量失真修正**：外汇货币对的 `volume` 为券商报价跳动次数（Tick Volume）而非真实中心化资金成交量；对外汇品种应弱化“放量/缩量”权重，重点依据多周期结构高低点、SMC 失衡区（FVG/OB）、缠论中枢与汇率整数心理关口决策。
- **交叉盘与原油点差成本控制**：日元交叉盘（如 `GBPJPY`）与原油在亚盘清淡期或每日展期窗口点差占 ATR 比例显著上升；若 `live_state.market_regime.spread_ratio > 0.8` 或处于 `session.rollover_window`，优先限定 `BUY_LIMIT / SELL_LIMIT` 或观望 `hold`。
- **汇率精度规范**：五位小数外汇直盘（如 `EURUSD 1.08450`）与三位小数日元盘（如 `USDJPY 154.250`）必须保持完整小数精度，严禁截断为整数。
