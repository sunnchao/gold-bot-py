---
name: step-ladder
description: 阶梯闯关式复合推演策略（基于 EA 本地 K 线筹码分布 POC/VAH/VAL/LVN 真空区 + 双向 N 字波浪/斐波那契扩展 + SMC 共振，制定前置闯关触发与中途回落不改走满目标的结构剧本）
mode: on_demand
tools: [scan_step_ladder]
priority: 25
enabled: true
---

# 阶梯闯关式复合推演策略（筹码峰谷穿行 + N 字斐波那契扩展）

调用 `scan_step_ladder` 获取基于 EA 本地 K 线计算的近端/波段筹码分布（`tacticalVolumeProfile` / `swingVolumeProfile`）与正反双向三级闯关阶梯（`upwardLadder` / `downwardLadder`）后，按以下规则构建高胜率剧本：

## 1. 筹码峰谷与“80% 价值区穿行”定势
- **低成交量真空带（`lvns`）滑行效应**：当价格突破当前筹码密集峰边界（`gatePrice` / `HVN.high` 或 `HVN.low`）刺入 `lvns` 真空区时，阻力骤减，价格倾向快速穿行至下一个筹码密集区（`zoneLow ~ zoneHigh`）。
- **价值区回归穿行（80% Rule）**：当价格从 `VAL` 下方重新突破站回价值区（或从 `VAH` 上方跌回价值区内部），大概率被核心筹码峰 `POC` 磁吸并进一步测试对侧边界 `VAH`（或 `VAL`）。
- **箱体中部不追单**：若现价卡在筹码核心 `POC` 附近且距上下边界均较远、盈亏比不足，优先等待回踩承接带或提交 `hold`。

## 2. 将多级闯关阶梯映射为单活可执行剧本
- **前提防守底线（`premiseFloor` / `premiseCeiling`）**：
  - 做多剧本必须以向上阶梯的 `premiseFloor`（如二浪回踩低点 `{TF}_STEP_UP_PREMISE`）作为多头成立前提：`invalidation_price` 锚定该前提槽位（或入场结构下沿），`stop_loss` 置于该槽位有效外侧。
  - 做空剧本以 `premiseCeiling`（`{TF}_STEP_DOWN_PREMISE`）作为空头成立前提：一旦被有效突破，原向下阶梯立即作废。
- **只聚焦当前所处阶梯与前置闯关门禁（`gate_trigger_price`）**：
  - **回踩承接型**：已越过某一关口，等待回踩下方 `VAL / HVN 边沿 / OB / FVG` 企稳接单，此时无需设未触达的高位门禁，直接限定 `BUY_LIMIT` / `SELL_LIMIT` 或收线确认 `MARKET`。
  - **先摸关口确认激活型（“摸到 A 则做 B–C”）**：若上方/下方紧邻关键压制/支撑颈线（如 `STEP_UP_GATE_1` 或 `TAC_VP_VAL`），必须在确认冲破该关口后才允许入场，避免在顶盖下方提前抢跑接飞刀——此时在提交剧本时设置 `gate_trigger_price` 为该关口价，并根据假突破风险选择 `gate_trigger_mode="touch"`（摸到即解锁后续回踩/跟进）或 `"close_beyond"`（巡检周期实体收线站过关口才解锁）。
- **双目标对齐“阶段箱体/中途折返带”与“走满靶区”**：
  - `take_profit_1`：对齐当前关口解锁的目标区（`{TF}_STEP_UP_Z1_HIGH` / `Z2_LOW`）或中途折返预警区（`pullbackAlertZone` / `bounceAlertZone`，常对应一浪 `1.618` 扩展 + 大波段 `0.786` 回撤 + 整数关共振），确保 `>= 1.0R` 先落袋分批止盈并推保本。
  - `take_profit_2`：对齐更高一阶或终极“走满目标区”（`fullTargetZone`，常对应 N 字 `1.382 ~ 1.618` 扩展 / 一浪 `2.0` 扩展 / 起始对手订单块），确保 `>= 1.5R` 捕捉主升/主跌第 5 浪。

## 3. “中途折返不影响走满”的跨周期记忆与剧本延续规则
- **记录完整路线图**：提交剧本时，在 `summary` 中简明记录三级阶梯关键位与走满区（例如：`前提守3686: 破3754看3774-3791, 破3791看3822-3840(3795-3805防回踩)`），使其写入 `STRATEGY_MEMORY`。
- **区分第 4 浪洗盘与结构终结**：在后续 H1 复盘时，若发现价格在尚未触及 `fullTargetZone`（走满区下沿）之前于 `pullbackAlertZone` 发生明显回落：
  - 只要回落**未跌破**核心顶底转换颈线与 `premiseFloor`（做空同理未突破 `premiseCeiling`），应识别为**第 4 浪中途换手洗盘，上方/下方流动性尚未扫完**——若原剧本仍有效则 `active_plan_status="keep"`，或基于最新回踩支撑位顺原方向重新挂单，切忌在半路洗盘时盲目反向追单；
  - 若价格**已经进入过 `fullTargetZone`** 后再出现放量吞没反转，则视为五浪目标已“走满”，不可再按中途洗盘机械接单。
