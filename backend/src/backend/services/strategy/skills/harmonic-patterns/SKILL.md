---
name: harmonic-patterns
description: 11 类经典与拓展谐波形态策略补充（已完成 + 待形成 Gartley/Bat/Alt Bat/Butterfly/Crab/Deep Crab/Shark/Cypher/5-0/Three Drives/AB=CD，制定 PRZ 埋伏或分水岭二选一剧本）
mode: on_demand
tools: [scan_harmonic_patterns]
priority: 20
enabled: true
---

# 谐波形态策略补充（11 类已完成 + 待形成）

调用 `scan_harmonic_patterns` 获取多周期已完成与待形成（`status="forming"`）谐波形态后，按以下规则融入战略剧本：

## 1. 支持的 4 大形态族与专属风控特性
1. **标准 XA 回撤/延伸族（`gartley` / `bat` / `alt_bat` / `butterfly` / `crab` / `deep_crab`）**：
   - `gartley (0.786 XA)` 与 `bat (0.886 XA)` 属于内敛回撤，止损守在 X 点及 PRZ 外侧；
   - `alt_bat (0.382 AB → 1.13 XA)` 专门捕捉刺穿 X 点猎杀常规蝙蝠止损后的假跌破/假突破反转；
   - `butterfly (1.272/1.618 XA)`、`crab / deep_crab (1.618 XA)` 属于极值延伸反转，止损紧守 PRZ 外侧槽位。
2. **XC 突破极值族（`cypher` 赛福 / `shark` 鲨鱼）**：
   - C 点已突破 A 点极值：`cypher` 回调至 `0.786 XC`（不破 X 点，止损守在 X 外侧，胜率高）；
   - `shark` 深度回撤至 `0.886 XC` 或刺穿 X 至 `1.13 XC`，属于激进均值回归，第一目标优先锁定 `0.50 CD`，不宜贪恋过远趋势目标。
3. **BC 顺势回踩族（`five_zero` 5-0 形态）**：
   - 经历 B 破 X（`1.13–1.618 XA`）与 C 破 A（`1.618–2.24 AB`）的双向扩张后，D 点回踩 **`0.50 BC` + 对等 `AB=CD`** 共振带；
   - 本质是结构转换后的**首次顺势回踩**（非摸顶抄底），止损守在 `0.618 BC` 外侧槽位，目标指向前高/前低突破延续。
4. **三推衰竭与等距族（`three_drives` 三推浪 / `abcd`）**：
   - `three_drives` 为三次对称的 `1.272 / 1.618` 推进衰竭（Drive 2 ≈ Drive 3），适合在第三推 PRZ 配合高周期阻力/支撑做反转；
   - `abcd` 提供 `1.0` 等距与 `1.272` 扩展目标，若与上述 5 点谐波形成 `abcdConfluence` 共振，则显著提高 PRZ 置信度。

## 2. 区分三种演进阶段与分水岭（`watersheds`）
- **已完成形态（`completed`）**：先核对现价是否仍在 PRZ 附近且未兑现 `target1/target2`，已走完空间的旧形态不再追单。
- **C 点已确认的待形成形态（`cConfirmed=true`，`cd_leg` / `approaching_prz`）**：
  - `distancePct <= 1.5%` 且与 SR / SMC OB / 缠论中枢共振时，可在 PRZ 规划 `BUY_LIMIT` / `SELL_LIMIT` 埋伏单；
  - 距 PRZ 较远（`> 1.5%`）且已突破 `bTriggerPrice` 时，切勿在 CD 段半路逆势摸顶抄底。
- **C 点未确认的条件候选（`cConfirmed=false`，`awaiting_c_confirm`）**：必须在 `conditions` 写明“等待当前极值受阻收线确认 C 点，且不得突破 `cInvalidationPrice`”。
- **分水岭（`watersheds`）**：当正反两个待形成形态共享关键拐点时，以 `watershedPrice` 作为多空切换开关，突破即宣告反向形态失效。

## 3. 结构槽位引用
- 工具自动将每个形态的 `PRZ_LOW / PRZ_HIGH / SL / TP1 / TP2 / B_TRIGGER / C_INV` 注册进候选结构表；提交剧本时在 `sl_basis` 与 `tp_basis` 中逐字引用对应 `structureIds` 及价位，并确保双 R:R 达标。
