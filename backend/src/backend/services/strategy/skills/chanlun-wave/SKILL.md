---
name: chanlun-wave
description: 缠论与波浪理论综合策略补充（中枢 ZG/ZD/GG/DD 定位、三买/三卖与中枢震荡辨识、笔动能强弱、艾略特波浪阶段与失效位）
mode: on_demand
tools: [scan_chanlun_wave]
priority: 40
enabled: true
---

# 缠论 + 波浪理论综合策略补充

调用 `scan_chanlun_wave` 获取 D1/H4/H1 缠论中枢/笔/分型与波浪计数后，按以下规则提升方向判断与点位精度：

## 1. 缠论中枢位置分类（`priceVsLatestHub`）
- **`above_hub_zg_potential_3rd_buy` / `above_hub_gg_breakout`**：价格脱离最新中枢上沿 `ZG`，重点观察回踩不破 `ZG`（甚至不回中枢内部）的**第三类买点**，止损守在 `ZG`/`ZD` 下方对应槽位。
- **`below_hub_zd_potential_3rd_sell` / `below_hub_dd_breakdown`**：价格跌破最新中枢下沿 `ZD`，重点观察反抽不回 `ZD` 的**第三类卖点**，止损守在 `ZD`/`ZG` 上方对应槽位。
- **`inside_hub_oscillation`**：价格在中枢区间内震荡。切忌在中枢中部追单；仅在贴近 `ZD/DD`（低吸）或 `ZG/GG`（高抛）且小周期分型确认时考虑高盈亏比博弈，否则保持 `hold`。

## 2. 笔动能与背驰线索（`strokeMomentumHint`）
- 关注最新同向两笔的幅度比：若出现 `momentum_weakening`（明显缩幅）且价格正处于中枢外沿或谐波 PRZ / SMC OB 附近，警惕趋势衰竭反转；若为 `strong_extension`，切勿贸然逆势摸顶抄底。

## 3. 波浪结构印证（`elliottWave`）
- 核对 `validation` 方向、`confidence` 以及 `impulseWaves` / `correctiveWaves`：
  - 若 D1/H4 处于明确推进浪方向且与缠论离开段同向，顺势胜率最高；
  - 若 H1 处于修正浪（A-B-C），优先等待修正末端靠近高周期中枢边界或谐波 PRZ 时顺大周期布局。
- 利用已注册的波浪极值槽位（`{TF}_WAVE_HIGH_*`、`{TF}_WAVE_LOW_*`）与中枢槽位（`{TF}_HUB_ZG/ZD/GG/DD_*`、`{TF}_CHANLUN_STROKE_END_*`）作为精确的止损与两段止盈依据。
