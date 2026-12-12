---
name: playbook-metals
description: 贵金属（黄金 XAUUSD/GOLD、白银 XAGUSD/SILVER）专属流动性与时段交易手册
mode: always
symbols: [GOLD, SILVER]
priority: 15
enabled: true
---

# 贵金属（黄金 / 白银）品种专属准则
- **流动性扫荡与假突破高发**：黄金/白银在欧盘初段与美盘初段（`12:30–15:30 UTC`）极易先刺穿亚盘高低点或整数关口（如 `xx00 / xx50`）扫除止损流动性，随后走出真实趋势。入场区尽量依托扫损后的 OB/FVG 或谐波 PRZ，止损必须留出结构外侧缓冲，切忌紧贴前高前低平齐放置。
- **时段与展期防护**：若 `live_state.market_regime` 提示 `session.rollover_window`（`21:55–22:10 UTC`）或点差异常放大，禁止允许 `MARKET` 追单，仅保留结构位 `LIMIT` 挂单或 `hold`。
- **白银高弹性特征**：白银波动率与影线幅度通常高于黄金，区间边界需适度收敛最不利入场边（确保 `worst_entry` 仍严格满足 `1.0R / 1.5R`）。
