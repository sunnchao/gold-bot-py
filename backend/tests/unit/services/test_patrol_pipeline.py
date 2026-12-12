"""Phase 4 验收：巡检层六步流水线（Spec §7）

验收标准（逐步）：
步骤1 读取单活剧本：refreshing 屏障 → pause_new_entry；无剧本/已过期 → 退出
步骤2 硬失效熔断：收盘价破 invalidation_price → 仅撤挂单，严禁平已成交持仓，写记忆日志
步骤3 四重防重与保本加仓门禁：bar_close_events 幂等；orders_placed>=max_orders → 阻断；
      存活持仓未推保本 → 阻断加仓
步骤4 严格近区预筛：现价不在 [zone_low-buf, zone_high+buf] → 0 token 直接退出
步骤5 AI 决策模式：输出 schema 中无 stop_loss / take_profit 参数（完全剥夺）
步骤6 锁死 SL/TP + 实时双 R:R 验算 + 原子 CAS 下发

当前状态：backend/services/patrol/pipeline.py 尚不存在 — 所有测试均 FAIL，
直到 Phase 4 实现完成。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from backend.persistence.store import EaStore, create_in_memory_store


@pytest.fixture
async def store() -> AsyncIterator[EaStore]:
    instance = create_in_memory_store()
    yield instance
    await instance.close()


def _active_plan(
    orders_placed: int = 0,
    expires_delta: int = 3600,
    entry_zone_low: float = 2990.0,
    entry_zone_high: float = 3010.0,
    stop_loss: float = 2970.0,
    take_profit_1: float = 3060.0,
    take_profit_2: float = 3120.0,
    invalidation_price: float = 2960.0,
) -> dict:
    import time

    return {
        "plan_id": "plan_acc-1_XAUUSD_H1_123456",
        "account_id": "acc-1",
        "symbol": "XAUUSD",
        "timeframe": "H1",
        "bar_time": int(time.time()) - 3600,
        "status": "active",
        "bias": "buy",
        "confidence": 80,
        "entry_zone_low": entry_zone_low,
        "entry_zone_high": entry_zone_high,
        "allowed_order_types": ["MARKET", "BUY_LIMIT", "BUY_STOP"],
        "stop_loss": stop_loss,
        "take_profit_1": take_profit_1,
        "take_profit_2": take_profit_2,
        "invalidation_price": invalidation_price,
        "sl_basis": "swing_low @ 2970",
        "tp_basis": "resistance @ 3060",
        "max_orders": 1,
        "orders_placed": orders_placed,
        "active_tickets": [],
        "expires_at": int(__import__("time").time()) + expires_delta,
        "plan_payload_json": "{}",
    }


def make_pipeline(store: EaStore, llm_responses: list[dict] | None = None):
    from backend.services.patrol.pipeline import PatrolPipeline  # type: ignore[import]

    class FakeAI:
        def __init__(self) -> None:
            self._responses = iter(llm_responses or [{"action": "HOLD"}])
            self.calls: list[dict] = []

        async def invoke_layered(self, system_blocks: Any, user_layers: Any, opts: Any = None) -> str:
            import json

            self.calls.append({"system": system_blocks, "user": user_layers})
            resp = next(self._responses, {"action": "HOLD"})
            return json.dumps(resp)

    fake_ai = FakeAI()
    pipeline = PatrolPipeline(store=store, ai_client=fake_ai)
    return pipeline, fake_ai


# ── 步骤 1：单活剧本读取 ──────────────────────────────────────────────────────

async def test_pipeline_exits_when_no_active_plan(store: EaStore) -> None:
    """无 ACTIVE 剧本 → 返回 'no_plan'，不调 AI。"""
    pipeline, fake_ai = make_pipeline(store)
    result = await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=3000.0, closed_bar_close=3000.0,
    )
    assert result["action"] == "no_plan"
    assert fake_ai.calls == []


async def test_pipeline_exits_when_plan_expired(store: EaStore) -> None:
    """已过期剧本 → 返回 'no_plan'。"""
    plan = _active_plan(expires_delta=-60)  # 已过期
    await store.save_strategy_plan(plan)
    pipeline, fake_ai = make_pipeline(store)
    result = await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=3000.0, closed_bar_close=3000.0,
    )
    assert result["action"] == "no_plan"
    assert fake_ai.calls == []


async def test_pipeline_pause_new_entry_during_refreshing(store: EaStore) -> None:
    """refreshing 屏障存在 → pause_new_entry，不调 AI，不下单。"""
    plan = _active_plan()
    await store.save_strategy_plan(plan)
    # 设置 refreshing 屏障（实现可通过 Redis 或 store 标志）
    await store.set_plan_refreshing("acc-1", "XAUUSD", ttl_seconds=600)  # type: ignore[attr-defined]
    pipeline, fake_ai = make_pipeline(store)
    result = await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=3000.0, closed_bar_close=3000.0,
    )
    assert result["action"] == "pause_new_entry"
    assert fake_ai.calls == []


# ── 步骤 2：硬失效熔断 ───────────────────────────────────────────────────────

async def test_hard_invalidation_cancels_pending_orders_not_positions(store: EaStore) -> None:
    """收盘价破 invalidation_price → 仅对挂单发 CANCEL_PENDING，不平已成交持仓。"""
    plan = _active_plan(invalidation_price=2960.0)
    plan["active_tickets"] = [1001, 1002]  # 未成交挂单
    await store.save_strategy_plan(plan)
    pipeline, _ = make_pipeline(store)
    result = await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=2965.0,
        closed_bar_close=2958.0,  # 收盘价 < invalidation_price
        positions=[],  # 无已成交持仓
        pending_tickets=[1001, 1002],
    )
    assert result["action"] == "invalidated"
    assert set(result.get("cancelled_tickets", [])) == {1001, 1002}
    assert result.get("closed_positions", []) == [], "禁止平已成交持仓"


async def test_hard_invalidation_does_not_trigger_emergency_strategic_review(store: EaStore) -> None:
    """硬失效不触发盘中紧急战略复盘（Spec §7 步骤2）。"""
    plan = _active_plan(invalidation_price=2960.0)
    await store.save_strategy_plan(plan)
    pipeline, _ = make_pipeline(store)
    result = await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=2955.0, closed_bar_close=2955.0,
    )
    assert result.get("triggered_strategic_review") is not True


# ── 步骤 3：四重防重 ─────────────────────────────────────────────────────────

async def test_step3_idempotent_bar_close_blocks_duplicate(store: EaStore) -> None:
    """同 bar_time 二次巡检被幂等阻断（防重锁①）。"""
    plan = _active_plan()
    await store.save_strategy_plan(plan)
    pipeline, fake_ai = make_pipeline(store, [{"action": "HOLD"}, {"action": "HOLD"}])

    await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=3000.0, closed_bar_close=3000.0,
    )
    r2 = await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=3000.0, closed_bar_close=3000.0,
    )
    # 第二次应被幂等阻断（不调 AI 第二次）
    assert r2["action"] in ("skipped_idempotent", "HOLD")
    assert len(fake_ai.calls) <= 1


async def test_step3_quota_exhausted_blocks_new_order(store: EaStore) -> None:
    """orders_placed >= max_orders → 配额耗尽，阻断下单（防重锁③）。"""
    plan = _active_plan(orders_placed=1)  # max_orders=1，已满
    await store.save_strategy_plan(plan)
    pipeline, fake_ai = make_pipeline(store, [{"action": "MARKET_ORDER", "direction": "BUY"}])
    result = await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=3000.0, closed_bar_close=3000.0,
    )
    assert result["action"] not in ("MARKET_ORDER", "PENDING_ORDER"), "配额耗尽时不得下单"


async def test_step3_unprotected_position_blocks_add_on(store: EaStore) -> None:
    """存活 AI 持仓未推保本 → 禁开新单（保本加仓门禁，防重锁④）。"""
    plan = _active_plan()
    await store.save_strategy_plan(plan)
    # 存在未推保本的 BUY 持仓（sl < open_price）
    unprotected_pos = {"ticket": 999, "type": "BUY", "open_price": 3000.0, "sl": 2970.0, "source": "ai"}
    pipeline, fake_ai = make_pipeline(store, [{"action": "MARKET_ORDER", "direction": "BUY"}])
    result = await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=3000.0, closed_bar_close=3000.0,
        positions=[unprotected_pos],
    )
    assert result["action"] not in ("MARKET_ORDER", "PENDING_ORDER"), "未推保本时不得加仓"


# ── 步骤 4：近区预筛 ─────────────────────────────────────────────────────────

async def test_step4_outside_zone_skips_ai_call(store: EaStore) -> None:
    """现价远离入场区 → 0 token 直接退出，不调 AI（Spec §7 步骤4）。"""
    plan = _active_plan(entry_zone_low=2990.0, entry_zone_high=3010.0)
    await store.save_strategy_plan(plan)
    pipeline, fake_ai = make_pipeline(store)
    result = await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=3100.0,  # 远离入场区 90 点
        closed_bar_close=3100.0,
    )
    assert fake_ai.calls == [], "现价远离区间时不得调用 AI"
    assert result["action"] == "out_of_zone"


async def test_step4_inside_zone_allows_ai_call(store: EaStore) -> None:
    """现价在入场区内 → 允许调用 AI。"""
    plan = _active_plan(entry_zone_low=2990.0, entry_zone_high=3010.0)
    await store.save_strategy_plan(plan)
    pipeline, fake_ai = make_pipeline(store, [{"action": "HOLD"}])
    await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=3000.0, closed_bar_close=3000.0,
    )
    assert len(fake_ai.calls) == 1


async def test_step4_adaptive_zone_buffer_for_us100cash_and_silver(store: EaStore) -> None:
    """US100Cash# 缓冲区按指数波动自适应放大至 200 点（避免 20 点误过滤）；SILVERm# 收敛至 0.6。"""
    us_plan = {
        **_active_plan(
            entry_zone_low=25000.0,
            entry_zone_high=25100.0,
            stop_loss=24800.0,
            take_profit_1=25500.0,
            take_profit_2=25800.0,
            invalidation_price=24750.0,
        ),
        "plan_id": "plan_acc-1_US100CASH#_H1_123456",
        "symbol": "US100CASH#",
    }
    await store.save_strategy_plan(us_plan)
    pipeline, fake_ai = make_pipeline(store, [{"action": "HOLD"}])
    # 距离入场区上沿 120 点：固定 20 点会被过滤，自适应 200 点应允许进入 AI 战术判定
    res_near = await pipeline.run(
        account_id="acc-1",
        symbol="US100Cash#",
        bar_time="2026-12-01T01:15:00Z",
        current_price=25220.0,
        closed_bar_close=25220.0,
    )
    assert len(fake_ai.calls) == 1
    assert res_near["action"] == "HOLD"

    # 距离入场区上沿 300 点 (> 200) → 0 token 跳过
    res_far = await pipeline.run(
        account_id="acc-1",
        symbol="US100Cash#",
        bar_time="2026-12-01T01:30:00Z",
        current_price=25400.0,
        closed_bar_close=25400.0,
    )
    assert res_far["action"] == "out_of_zone"
    assert len(fake_ai.calls) == 1

    # SILVERm# 距离入场区 2.0 (> 0.6) → 正确触发 out_of_zone，不再被 20.0 吞掉
    ag_plan = {
        **_active_plan(
            entry_zone_low=42.5,
            entry_zone_high=43.0,
            stop_loss=42.0,
            take_profit_1=44.0,
            take_profit_2=45.0,
            invalidation_price=41.8,
        ),
        "plan_id": "plan_acc-1_SILVERM#_H1_123456",
        "symbol": "SILVERM#",
    }
    await store.save_strategy_plan(ag_plan)
    res_ag = await pipeline.run(
        account_id="acc-1",
        symbol="SILVERm#",
        bar_time="2026-12-01T01:45:00Z",
        current_price=45.0,
        closed_bar_close=45.0,
    )
    assert res_ag["action"] == "out_of_zone"


# ── 步骤 5：AI schema 无 SL/TP 参数 ─────────────────────────────────────────

def test_patrol_ai_schema_has_no_sl_tp_fields() -> None:
    """巡检层 AI 工具 schema 必须完全剥夺 stop_loss / take_profit 参数（Spec §7 步骤5）。"""
    from backend.services.patrol.pipeline import PATROL_ACTION_SCHEMA  # type: ignore[import]

    schema_str = str(PATROL_ACTION_SCHEMA).lower()
    assert "stop_loss" not in schema_str, "巡检 schema 中不得有 stop_loss 字段"
    assert "take_profit" not in schema_str, "巡检 schema 中不得有 take_profit 字段"


# ── 步骤 6：SL/TP 锁死 + R:R 验算 + 原子 CAS ─────────────────────────────────

async def test_step6_sl_tp_injected_from_plan(store: EaStore) -> None:
    """下发指令中 SL/TP 100% 来自 strategy_plans，AI 无法修改（Spec §7 步骤6①）。"""
    plan = _active_plan(stop_loss=2970.0, take_profit_1=3060.0, take_profit_2=3120.0)
    await store.save_strategy_plan(plan)
    issued: list[dict] = []

    async def capture_command(cmd: dict) -> None:
        issued.append(cmd)

    pipeline, _ = make_pipeline(store, [{"action": "MARKET_ORDER", "direction": "BUY"}])
    pipeline.on_command = capture_command  # type: ignore[attr-defined]
    await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=3000.0, closed_bar_close=3000.0,
    )
    if issued:
        cmd = issued[0]
        assert cmd.get("sl") == 2970.0, "SL 必须来自 strategy_plans"
        assert cmd.get("tp1") == 3060.0, "TP1 必须来自 strategy_plans"
        assert cmd.get("tp2") == 3120.0, "TP2 必须来自 strategy_plans"


async def test_step6_realtime_rr_check_blocks_bad_entry(store: EaStore) -> None:
    """实际入场价导致 TP1 R:R < 1.0 → 拒发（Spec §7 步骤6③）。

    入场区 2990–3010，SL=2970，TP1=3010（回报 0 点，R:R=0）→ 拒发。
    """
    plan = _active_plan(
        entry_zone_low=2990.0, entry_zone_high=3010.0,
        stop_loss=2970.0, take_profit_1=3010.0, take_profit_2=3120.0,
    )
    await store.save_strategy_plan(plan)
    pipeline, _ = make_pipeline(store, [{"action": "MARKET_ORDER", "direction": "BUY"}])
    result = await pipeline.run(
        account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
        current_price=3010.0,  # 最不利入场，TP1 恰在区间上沿 R:R=0
        closed_bar_close=3010.0,
    )
    assert result["action"] not in ("MARKET_ORDER", "PENDING_ORDER"), "实时 R:R 不达标须拒发"


async def test_step6_cas_prevents_concurrent_double_dispatch(store: EaStore) -> None:
    """原子 CAS 阻断并发双发（Spec §7 步骤6④）。"""
    import asyncio

    plan = _active_plan(orders_placed=0)
    await store.save_strategy_plan(plan)

    issued: list[dict] = []

    async def capture_command(cmd: dict) -> None:
        issued.append(cmd)

    pipeline, _ = make_pipeline(store, [
        {"action": "MARKET_ORDER", "direction": "BUY"},
        {"action": "MARKET_ORDER", "direction": "BUY"},
    ])
    pipeline.on_command = capture_command  # type: ignore[attr-defined]

    # 同时发起两次巡检（模拟多实例并发）
    r1, r2 = await asyncio.gather(
        pipeline.run(
            account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:15:00Z",
            current_price=3000.0, closed_bar_close=3000.0,
        ),
        pipeline.run(
            account_id="acc-1", symbol="XAUUSD", bar_time="2026-12-01T01:16:00Z",
            current_price=3000.0, closed_bar_close=3000.0,
        ),
    )
    orders_placed = sum(1 for r in [r1, r2] if r.get("action") in ("MARKET_ORDER", "PENDING_ORDER"))
    assert orders_placed <= 1, f"CAS 应阻断并发双发，实际成交 {orders_placed} 次"


# ── 前置闯关门禁 gate_trigger_price 与 conditions 透传测试 ────────────────────


async def test_step4_gate_trigger_touch_blocks_until_reached_then_persists_unlock(store: EaStore) -> None:
    """摸到关口激活模式 (touch)：未摸到前 0 token 等待；摸到后持久化解锁，后续回踩入场区放行给 AI。"""
    import json
    import time

    plan_ts = int(time.time()) - 1800
    plan = _active_plan(
        entry_zone_low=3746.0,
        entry_zone_high=3753.0,
        stop_loss=3685.0,
        take_profit_1=3825.0,
        take_profit_2=3865.0,
        invalidation_price=3685.0,
    )
    plan["bar_time"] = plan_ts
    plan["plan_payload_json"] = json.dumps(
        {
            "summary": "前提不破3685，摸到3754激活回踩3746-3753接多",
            "conditions": "摸到3754后回踩入场区收出下影拒绝阳线",
            "gate_trigger_price": 3754.0,
            "gate_trigger_mode": "touch",
            "gate_triggered": False,
        },
        ensure_ascii=False,
    )
    await store.save_strategy_plan(plan)

    pipeline, fake_ai = make_pipeline(
        store,
        [{"action": "MARKET_ORDER", "direction": "BUY", "reason": "闯关后回踩企稳"}],
    )

    # 1) 现价 3751 已在入场区 [3746, 3753]，但尚未摸到 3754 → 0 token 阻断抢跑
    r1 = await pipeline.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time=str(plan_ts + 900),
        current_price=3751.0,
        closed_bar_close=3751.0,
        recent_bars=[{"time": plan_ts + 900, "open": 3748.0, "high": 3752.8, "low": 3747.5, "close": 3751.0}],
    )
    assert r1["action"] == "awaiting_gate_trigger"
    assert fake_ai.calls == []

    # 2) 冲高摸到 3758 并大幅拉远至 3778（超出入场区 + buffer 20）→ 先持久化解锁门禁，再因远离入场区 0 token 退出
    r2 = await pipeline.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time=str(plan_ts + 1800),
        current_price=3778.0,
        closed_bar_close=3776.0,
        recent_bars=[{"time": plan_ts + 1800, "open": 3751.0, "high": 3779.0, "low": 3750.5, "close": 3776.0}],
    )
    assert r2["action"] == "out_of_zone"
    assert fake_ai.calls == []
    saved = await store.get_strategy_plan(plan["plan_id"])
    assert saved is not None
    saved_payload = saved["plan_payload_json"]
    if isinstance(saved_payload, str):
        saved_payload = json.loads(saved_payload)
    assert saved_payload["gate_triggered"] is True

    # 3) 随后回踩回落至 3750.5（低于 3754，但门禁已解锁）→ 放行调 AI 并透传 conditions/summary
    r3 = await pipeline.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time=str(plan_ts + 2700),
        current_price=3750.5,
        closed_bar_close=3750.5,
        recent_bars=[{"time": plan_ts + 2700, "open": 3758.0, "high": 3758.5, "low": 3748.5, "close": 3750.5}],
    )
    assert r3["action"] == "MARKET_ORDER"
    assert len(fake_ai.calls) == 1
    sent_ctx = json.loads(fake_ai.calls[0]["user"][0])
    assert sent_ctx["plan"]["conditions"] == "摸到3754后回踩入场区收出下影拒绝阳线"
    assert sent_ctx["plan"]["summary"] == "前提不破3685，摸到3754激活回踩3746-3753接多"
    assert sent_ctx["plan"]["gate_triggered"] is True


async def test_step4_gate_trigger_close_beyond_filters_wick_fakeout(store: EaStore) -> None:
    """收线越过模式 (close_beyond)：仅影线刺破但收盘退回关口下方时继续 0 token 等待，实体收上才放行。"""
    import json
    import time

    plan_ts = int(time.time()) - 1800
    plan = _active_plan(
        entry_zone_low=3748.0,
        entry_zone_high=3756.0,
        stop_loss=3685.0,
        take_profit_1=3830.0,
        take_profit_2=3870.0,
        invalidation_price=3685.0,
    )
    plan["bar_time"] = plan_ts
    plan["plan_payload_json"] = json.dumps(
        {
            "conditions": "M15 实体收稳 3754 上方再跟进",
            "gate_trigger_price": 3754.0,
            "gate_trigger_mode": "close_beyond",
            "gate_triggered": False,
        },
        ensure_ascii=False,
    )
    await store.save_strategy_plan(plan)
    pipeline, fake_ai = make_pipeline(store, [{"action": "HOLD"}])

    # 影线摸到 3757.5，但收盘砸回 3751.2 (< 3754) → 过滤假突破，不调 AI
    r1 = await pipeline.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time=str(plan_ts + 900),
        current_price=3751.2,
        closed_bar_close=3751.2,
        recent_bars=[{"time": plan_ts + 900, "open": 3750.0, "high": 3757.5, "low": 3749.0, "close": 3751.2}],
    )
    assert r1["action"] == "awaiting_gate_trigger"
    assert fake_ai.calls == []

    # 下一根实体收盘站上 3755.0 (>= 3754) → 解锁并调 AI
    r2 = await pipeline.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time=str(plan_ts + 1800),
        current_price=3755.0,
        closed_bar_close=3755.0,
        recent_bars=[{"time": plan_ts + 1800, "open": 3751.2, "high": 3756.0, "low": 3751.0, "close": 3755.0}],
    )
    assert r2["action"] == "HOLD"
    assert len(fake_ai.calls) == 1


async def test_step5_injects_candlestick_signals_and_loads_tactical_skill(
    store: EaStore, tmp_path: Any
) -> None:
    """巡检层步骤 5 应预提取确定性 K 线反转形态注入上下文，并支持战术 SKILL.md 热加载与外部覆盖。"""
    import json
    import time

    from backend.services.patrol.pipeline import (
        extract_patrol_candlestick_signals,
        load_patrol_tactical_prompt,
    )

    default_prompt = load_patrol_tactical_prompt()
    assert "巡检层（战术层）执行判定规范" in default_prompt
    assert "严禁自行计算、猜测或修改任何止损/止盈点位" in default_prompt

    custom_dir = tmp_path / "tactical-execution"
    custom_dir.mkdir()
    (custom_dir / "SKILL.md").write_text(
        "---\nname: tactical-execution\nenabled: true\n---\n# 自定义巡检战术规范\n",
        encoding="utf-8",
    )
    assert "自定义巡检战术规范" in load_patrol_tactical_prompt(extra_dir=tmp_path)

    bars = [
        {"time": 1000, "open": 3760.0, "high": 3762.0, "low": 3755.0, "close": 3756.0},
        {"time": 1900, "open": 3756.0, "high": 3757.0, "low": 3751.0, "close": 3752.0},
        {"time": 2800, "open": 3751.0, "high": 3759.0, "low": 3750.0, "close": 3758.0},  # 看涨吞没
    ]
    signals = extract_patrol_candlestick_signals(bars)
    assert any(
        item["pattern"] == "bullish_engulfing" and item["bias"] == "bullish"
        for item in signals["latest_bar"]
    )

    plan_ts = int(time.time()) - 900
    plan = _active_plan(
        entry_zone_low=3750.0,
        entry_zone_high=3760.0,
        stop_loss=3735.0,
        take_profit_1=3780.0,
        take_profit_2=3800.0,
        invalidation_price=3735.0,
    )
    plan["symbol"] = "US100CASH#"
    plan["bar_time"] = plan_ts
    await store.save_strategy_plan(plan)
    pipeline, fake_ai = make_pipeline(store, [{"action": "HOLD"}])

    res = await pipeline.run(
        account_id="acc-1",
        symbol="US100CASH#",
        bar_time=str(plan_ts + 900),
        current_price=3758.0,
        closed_bar_close=3758.0,
        recent_bars=bars,
    )
    assert res["action"] == "HOLD"
    assert len(fake_ai.calls) == 1
    sent_system = fake_ai.calls[0]["system"][0]
    sent_ctx = json.loads(fake_ai.calls[0]["user"][0])
    assert "巡检层（战术层）执行判定规范" in sent_system
    assert sent_ctx["symbol"] == "US100CASH#"
    assert any(
        item["pattern"] == "bullish_engulfing"
        for item in sent_ctx["candlestick_signals"]["latest_bar"]
    )
