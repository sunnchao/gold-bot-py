---
name: harmonic-patterns
description: 谐波形态策略补充（识别已完成与待形成 X-A-B-C → PRZ 的 Bat/Gartley/Butterfly/Crab/Shark/AB=CD，制定 PRZ 埋伏或分水岭二选一剧本）
mode: on_demand
tools: [scan_harmonic_patterns]
priority: 20
enabled: true
---

# 谐波形态策略补充（已完成 + 待形成）

调用 `scan_harmonic_patterns` 获取 H4/H1/M30 已完成与待形成（`status="forming"`）谐波形态后，按以下规则融入战略剧本：

## 1. 区分三种谐波阶段
- **已完成形态（`completed`）**：价格已落入 PRZ 且未击穿失效位。适合评估反转交易，但须先核对是否已经走出大部分空间（若已触及 `target1`/`target2` 则不再追反转）。
- **C 点已确认的待形成形态（`cConfirmed=true`，`stage="cd_leg"` 或 `"approaching_prz"`）**：
  - 若 `distancePct <= 1.5%` 且 PRZ 与大周期 SR / SMC OB / 缠论中枢共振，可直接在 PRZ 附近规划限价埋伏反转单（`BUY_LIMIT` / `SELL_LIMIT`）；
  - 若价格距离 PRZ 较远（`> 1.5%`）且已突破 `bTriggerPrice`，切忌在半路逆势抄底/摸顶——此时 CD 段推进本身往往是顺势主方向，可等进入 PRZ 再博反转，或顺势把 `abcd100Target` / PRZ 作为目标位。
- **C 点未确认的条件候选（`cConfirmed=false`，`stage="awaiting_c_confirm"`）**：
  - 绝不可提前当成已确认形态激进下单，必须在 `conditions` 写明“等待当前极值附近受阻收线确认 C 点，且不可突破 `cInvalidationPrice`”。

## 2. 分水岭规则（`watersheds`）
- 当工具返回 `watersheds`（正反两个待形成形态共享关键高低点，例如看空蝙蝠的 B 点 == 看涨加特利的 A 点）时：
  - 明确把 `watershedPrice` 作为多空分水岭：放量突破该价位则反向形态立即失效、行情推进至顺势目标/PRZ；受阻于该价位下方则转向另一侧 PRZ。
  - 若当前价格紧贴分水岭且方向未出，优先给出明确限价/突破条件，或提交 `hold` 等待收线表态。

## 3. 点位映射与槽位引用
- `scan_harmonic_patterns` 返回的每个待形成形态都已自动注册 `structureIds`（`PRZ_LOW`、`PRZ_HIGH`、`SL`、`TP1`、`TP2`、`B_TRIGGER`、`C_INV`）。
- 埋伏反转剧本：入场区对齐 `przLow ~ przHigh`，止损放在 `structureIds.stopLoss`（X 点/PRZ 外侧），第一/第二目标对齐 `target1` (0.382 AD) 与 `target2` (0.618 AD) 或更近的强结构位，并确保双 R:R 达标。
- 若存在 `abcdConfluence`（如 `0.886 XA + 1.272 AB=CD` 紧密共振），可提高该 PRZ 权重。
