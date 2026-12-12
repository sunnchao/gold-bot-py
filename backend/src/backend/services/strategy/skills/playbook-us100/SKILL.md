---
name: playbook-us100
description: 欧美股指（纳指 US100/NAS100、道指 US30、标普 US500、德指 DE40）专属时段与趋势手册
mode: always
symbols: [US100, US30, US500, DE40]
priority: 15
enabled: true
---

# 股指（US100 / US30 / US500 / DE40）品种专属准则
- **美股现货开盘双向扫损防护**：美股开盘窗口（`13:30 / 14:30 UTC` 现货开盘及 `live_state.market_regime` 提示 `session.low_liquidity` 时）常出现剧烈双向假突破影线；颈线突破类剧本务必启用 `gate_trigger_price` + `gate_trigger_mode="close_beyond"`（要求实体收线站稳），或仅用回踩 `LIMIT` 承接。
- **强单边动量延续性**：股指在美盘主趋势确立后极少走出深幅 V 反，严禁在无 H4/H1 明确结构破位（CHoCH）的情况下逆势摸顶；破波段新高/新低时积极调用 `scan_divergence_and_fibonacci` 或 `scan_step_ladder` 获取上方/下方扩展目标槽位。
- **周末跳空防范**：若 `market_regime` 触发 `session.friday_close_window`，一律输出 `bias="hold"`，不新建跨周末剧本。
