"""巡检拆单对账、Stop 挂单/保本加仓规则、平仓记忆与端到端收线闭环测试。"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from backend.agents.tools.pi_client import PiClient, PiClientConfig
from backend.api.app import create_api_app
from backend.persistence.store import EaStore, create_in_memory_store
from backend.services.ai_approve.rules import resolve_ai_approve_order_intent
from backend.services.patrol.pipeline import PatrolPipeline
from backend.services.patrol.reconcile import (
    parse_split_tickets,
    reconcile_patrol_order_result,
    record_closed_trades_to_memory,
)
from backend.services.strategy.plan_cache import StrategyPlanStateManager
from backend.services.strategy.runtime import create_dual_layer_runtime


@pytest.fixture
async def store() -> AsyncIterator[EaStore]:
    inst = create_in_memory_store()
    yield inst
    await inst.close()


def _plan(
    *,
    plan_id: str = "plan_ACC-1_XAUUSD_H4_1000",
    bias: str = "buy",
    zone_low: float = 2990.0,
    zone_high: float = 3010.0,
    sl: float = 2970.0,
    tp1: float = 3060.0,
    tp2: float = 3120.0,
    inv: float = 2960.0,
    allowed_order_types: list[str] | None = None,
) -> dict[str, Any]:
    now = int(time.time())
    return {
        "plan_id": plan_id,
        "account_id": "ACC-1",
        "symbol": "XAUUSD",
        "timeframe": "H4",
        "bar_time": now - 14400,
        "status": "active",
        "bias": bias,
        "confidence": 85,
        "entry_zone_low": zone_low,
        "entry_zone_high": zone_high,
        "allowed_order_types": allowed_order_types or ["MARKET", "BUY_LIMIT", "BUY_STOP"],
        "stop_loss": sl,
        "take_profit_1": tp1,
        "take_profit_2": tp2,
        "invalidation_price": inv,
        "sl_basis": "H4_SWING_LOW",
        "tp_basis": "H4_SWING_HIGH",
        "max_orders": 1,
        "orders_placed": 0,
        "active_tickets": [],
        "expires_at": now + 14400,
        "plan_payload_json": {},
    }


def test_parse_split_tickets_handles_market_and_pending_formats() -> None:
    assert parse_split_tickets(1001, "split;A=1001_0.06;B=1002_0.04") == [1001, 1002]
    assert parse_split_tickets(2001, "split_pending;A=2001_0.06;B=2002_0.04") == [2001, 2002]
    assert parse_split_tickets(3001, "") == [3001]


def test_rules_stop_orders_opt_in_only() -> None:
    plan = {"side": "buy", "execution_type": "stop", "requested_order_type": "BUY_STOP"}
    assert resolve_ai_approve_order_intent(plan, 3000.0, 3010.0, 10.0)["reason"] == "stop_order.disabled"
    ok = resolve_ai_approve_order_intent(plan, 3000.0, 3010.0, 10.0, allow_stop_orders=True)
    assert ok == {"accepted": True, "orderType": "BUY_STOP"}
    bad = resolve_ai_approve_order_intent(plan, 3000.0, 2995.0, 10.0, allow_stop_orders=True)
    assert bad == {"accepted": False, "reason": "stop_direction_mismatch"}


async def test_signal_failure_releases_quota_for_retry(store: EaStore) -> None:
    """下单失败（split_all_failed / risk_check_failed）必须退还 CAS 抢占的配额。

    生产事故 2026-12-08 13:30：GOLDM# patrol BUY_LIMIT 因 split_all_failed 失败，
    但 orders_placed 仍为 1/1，导致这条剧本余下 90 分钟内巡检每次都是
    quota_exhausted，永远无法重试。
    """
    mgr = StrategyPlanStateManager(store)
    plan = _plan()
    await mgr.commit_new_plan(plan)
    await mgr.cas_increment_orders_placed(plan["plan_id"])

    await store.enqueue_command(
        "acc-1",
        {
            "command_id": "cmd_fail_1",
            "action": "SIGNAL",
            "symbol": "XAUUSD",
            "plan_id": plan["plan_id"],
            "strategy": "ai_signal",
        },
    )

    res = await reconcile_patrol_order_result(
        store, mgr, "acc-1", "cmd_fail_1", "ERROR", 0, "split_all_failed"
    )
    assert res["handled"] is True
    assert res["action"] == "signal_failed_quota_released"

    stored = await store.get_strategy_plan(plan["plan_id"])
    assert stored is not None
    assert int(stored["orders_placed"]) == 0
    assert list(stored["active_tickets"] or []) == []


async def test_signal_failure_does_not_release_quota_when_tickets_exist(store: EaStore) -> None:
    """已登记 active_tickets 时不得因一次失败回报退配额（防误放已成交的单）。"""
    mgr = StrategyPlanStateManager(store)
    plan = _plan()
    await mgr.commit_new_plan(plan)
    await mgr.cas_increment_orders_placed(plan["plan_id"])
    await store.update_strategy_plan_execution(plan["plan_id"], active_tickets=[3001])

    await store.enqueue_command(
        "acc-1",
        {
            "command_id": "cmd_fail_2",
            "action": "SIGNAL",
            "symbol": "XAUUSD",
            "plan_id": plan["plan_id"],
            "strategy": "ai_signal",
        },
    )

    res = await reconcile_patrol_order_result(
        store, mgr, "acc-1", "cmd_fail_2", "ERROR", 0, "split_all_failed"
    )
    assert res["handled"] is False
    stored = await store.get_strategy_plan(plan["plan_id"])
    assert stored is not None and int(stored["orders_placed"]) == 1


async def test_cancel_ticket_is_recovered_from_command_id_when_payload_lacks_it(store: EaStore) -> None:
    """pm 指令的 payload 不带 ticket（只写在 command_id），必须从 ID 里取回。

    取不到 ticket 时 remaining 恒等于 existing，active_tickets 永远清不掉，
    同一张挂单会被每轮巡检反复取消 → EA 刷 ❌ 找不到订单 #xxx。
    """
    from backend.services.patrol.reconcile import _ticket_from_command_id

    assert _ticket_from_command_id(
        "pm_81124211_GOLDM_1241857146.0_cancel_pending_pending_tp_reached_3823_06_202612092304"
    ) == 1241857146
    assert _ticket_from_command_id("cancel_superseded_81124211_GOLDm#_1241857146_1796857456") == 1241857146
    assert _ticket_from_command_id("live_abc123") == 0

    mgr = StrategyPlanStateManager(store)
    plan = _plan()
    await mgr.commit_new_plan(plan)
    await mgr.cas_increment_orders_placed(plan["plan_id"])
    await store.update_strategy_plan_execution(plan["plan_id"], active_tickets=[7003])

    cid = "pm_acc-1_XAUUSD_7003.0_cancel_pending_pending_tp_reached_3823_06_202612092304"
    await store.enqueue_command(
        "acc-1",
        {"command_id": cid, "action": "CANCEL_PENDING", "symbol": "XAUUSD", "ticket": 0},
    )

    res = await reconcile_patrol_order_result(store, mgr, "acc-1", cid, "OK", 0, "")
    assert res["handled"] is True
    assert res["action"] == "cancelled_pending_reconciled"
    assert res["active_tickets"] == []
    assert res["quota_released"] is True
    stored = await store.get_strategy_plan(plan["plan_id"])
    assert stored is not None
    assert list(stored["active_tickets"] or []) == []
    assert int(stored["orders_placed"]) == 0


async def test_cancel_order_not_found_is_idempotent_success(store: EaStore) -> None:
    """CANCEL_PENDING 撞 order_not_found = 订单本就不在，按成功清理 ticket。

    EA 原话：❌ 取消挂单：找不到订单 #1241857146
    """
    mgr = StrategyPlanStateManager(store)
    plan = _plan()
    await mgr.commit_new_plan(plan)
    await mgr.cas_increment_orders_placed(plan["plan_id"])
    await store.update_strategy_plan_execution(plan["plan_id"], active_tickets=[7001])

    await store.enqueue_command(
        "acc-1",
        {
            "command_id": "pm_acc-1_XAUUSD_7001_cancel_pending_x_202612092304",
            "action": "CANCEL_PENDING",
            "symbol": "XAUUSD",
            "ticket": 7001,
        },
    )

    res = await reconcile_patrol_order_result(
        store, mgr, "acc-1", "pm_acc-1_XAUUSD_7001_cancel_pending_x_202612092304", "ERROR", 0, "order_not_found"
    )
    assert res["handled"] is True
    assert res["action"] == "cancelled_pending_reconciled"
    stored = await store.get_strategy_plan(plan["plan_id"])
    assert stored is not None
    assert list(stored["active_tickets"] or []) == []


async def test_cancel_of_foreign_ticket_does_not_touch_plan_quota(store: EaStore) -> None:
    """取消的 ticket 不属于本剧本时，绝不能把本剧本的配额清零（否则会重复下单）。"""
    mgr = StrategyPlanStateManager(store)
    plan = _plan()
    await mgr.commit_new_plan(plan)
    await mgr.cas_increment_orders_placed(plan["plan_id"])
    await store.update_strategy_plan_execution(plan["plan_id"], active_tickets=[7002])

    await store.enqueue_command(
        "acc-1",
        {
            "command_id": "cancel_superseded_acc-1_XAUUSD_9999_1796857456",
            "action": "CANCEL_PENDING",
            "symbol": "XAUUSD",
            "ticket": 9999,
        },
    )

    res = await reconcile_patrol_order_result(
        store, mgr, "acc-1", "cancel_superseded_acc-1_XAUUSD_9999_1796857456", "ERROR", 0, "order_not_found"
    )
    assert res["handled"] is True
    assert res["action"] == "cancelled_pending_not_tracked"
    stored = await store.get_strategy_plan(plan["plan_id"])
    assert stored is not None
    assert int(stored["orders_placed"]) == 1
    assert list(stored["active_tickets"] or []) == [7002]


async def test_reconcile_split_pending_and_tactical_cancel_vs_filled_quota(store: EaStore) -> None:
    mgr = StrategyPlanStateManager(store)
    plan = _plan()
    await mgr.commit_new_plan(plan)
    await mgr.cas_increment_orders_placed(plan["plan_id"])

    # 入队开仓命令并回报 split_pending 双腿
    await store.enqueue_command(
        "acc-1",
        {
            "command_id": "cmd_open_1",
            "action": "SIGNAL",
            "symbol": "XAUUSD",
            "plan_id": plan["plan_id"],
            "strategy": "ai_signal",
        },
    )
    await reconcile_patrol_order_result(
        store, mgr, "acc-1", "cmd_open_1", "OK", 2001, "split_pending;A=2001_0.06;B=2002_0.04"
    )
    stored = await store.get_strategy_plan(plan["plan_id"])
    assert stored is not None and stored["active_tickets"] == [2001, 2002]

    # 仅撤第一腿 → 尚有 2002 挂单，不释放配额
    for idx, tid in enumerate((2001, 2002), start=1):
        cid = f"cancel_tactical_{idx}"
        await store.enqueue_command(
            "acc-1",
            {
                "command_id": cid,
                "action": "CANCEL_PENDING",
                "symbol": "XAUUSD",
                "ticket": tid,
                "plan_id": plan["plan_id"],
                "cancel_origin": "patrol_tactical",
            },
        )
        res = await reconcile_patrol_order_result(store, mgr, "acc-1", cid, "OK", tid, "")
        if tid == 2001:
            assert res["quota_released"] is False
        else:
            assert res["quota_released"] is True

    after_cancel = await store.get_strategy_plan(plan["plan_id"])
    assert after_cancel is not None
    assert after_cancel["active_tickets"] == []
    assert after_cancel["orders_placed"] == 0

    # 若曾成交平仓，则严禁释放配额
    await mgr.cas_increment_orders_placed(plan["plan_id"])
    await store.save_closed_trade(
        {
            "account_id": "acc-1",
            "ticket": 3001,
            "symbol": "XAUUSD",
            "strategy": "ai_signal",
            "side": "BUY",
            "open_price": 3000.0,
            "close_price": 3060.0,
            "lots": 0.05,
            "profit": 300.0,
            "open_time": "2026-12-01T00:00:00Z",
            "close_time": "2026-12-01T02:00:00Z",
            "duration_min": 120,
        }
    )
    await store.update_strategy_plan_execution(plan["plan_id"], active_tickets=[3001])
    await store.enqueue_command(
        "acc-1",
        {
            "command_id": "cancel_after_fill",
            "action": "CANCEL_PENDING",
            "symbol": "XAUUSD",
            "ticket": 3001,
            "plan_id": plan["plan_id"],
            "cancel_origin": "patrol_tactical",
        },
    )
    res_filled = await reconcile_patrol_order_result(
        store, mgr, "acc-1", "cancel_after_fill", "OK", 3001, ""
    )
    assert res_filled["quota_released"] is False


async def test_patrol_hard_invalidation_runs_even_while_refreshing(store: EaStore) -> None:
    mgr = StrategyPlanStateManager(store)
    plan = _plan(inv=2960.0)
    plan["active_tickets"] = [5001, 5002]
    await mgr.commit_new_plan(plan)
    await mgr.set_refreshing("acc-1", "XAUUSD", ttl_seconds=600)

    issued: list[dict[str, Any]] = []

    class FakeAI:
        async def invoke_layered(self, *_args: Any, **_kwargs: Any) -> str:
            raise AssertionError("Should not invoke AI")

    pipeline = PatrolPipeline(store, FakeAI(), state_manager=mgr)

    async def cap(cmd: dict[str, Any]) -> None:
        issued.append(cmd)

    pipeline.on_command = cap
    res = await pipeline.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time="2026-12-01T01:00:00Z",
        current_price=2958.0,
        closed_bar_close=2957.0,
    )
    assert res["action"] == "invalidated"
    assert set(res["cancelled_tickets"]) == {5001, 5002}
    assert {c["ticket"] for c in issued if c["action"] == "CANCEL_PENDING"} == {5001, 5002}


async def test_patrol_buy_stop_clamped_expiration_and_non_overlapping_scale_in(
    store: EaStore,
) -> None:
    mgr = StrategyPlanStateManager(store)
    plan = _plan(zone_low=3010.0, zone_high=3025.0, sl=2975.0, tp1=3080.0, tp2=3130.0, inv=2970.0)
    await mgr.commit_new_plan(plan)

    class FakeAI:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.payload = payload

        async def invoke_layered(self, *_args: Any, **_kwargs: Any) -> str:
            return json.dumps(self.payload)

    # 1) 持仓已推保本但开仓价落在入场区内 → 阻断加仓
    overlapping_pos = {
        "ticket": 7001,
        "symbol": "XAUUSD",
        "type": "BUY",
        "open_price": 3015.0,
        "sl": 3016.0,
        "source": "ai",
    }
    p_block = PatrolPipeline(
        store,
        FakeAI({"action": "PENDING_ORDER", "order_type": "BUY_STOP", "entry_price": 3030.0}),
        state_manager=mgr,
    )
    r_block = await p_block.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time="t1",
        current_price=3005.0,
        closed_bar_close=3005.0,
        positions=[overlapping_pos],
    )
    assert r_block["action"] == "blocked_overlapping_zone"

    # 2) 保本且开仓价在入场区外 → 允许 BUY_STOP，且 AI 报出的 3050 被钳制到 zone_high=3025，注入 expiration
    non_overlapping_pos = {
        "ticket": 7001,
        "symbol": "XAUUSD",
        "type": "BUY",
        "open_price": 2980.0,
        "sl": 2982.0,
        "source": "ai",
    }
    p_ok = PatrolPipeline(
        store,
        FakeAI(
            {
                "action": "PENDING_ORDER",
                "direction": "BUY",
                "order_type": "BUY_STOP",
                "entry_price": 3050.0,
            }
        ),
        state_manager=mgr,
    )
    r_ok = await p_ok.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time="t2",
        current_price=3008.0,
        closed_bar_close=3008.0,
        positions=[non_overlapping_pos],
    )
    assert r_ok["action"] == "PENDING_ORDER"
    cmd = r_ok["command"]
    assert cmd["order_type"] == "BUY_STOP"
    assert cmd["entry"] == 3025.0
    assert cmd["sl"] == 2975.0
    assert cmd["tp1"] == 3080.0
    assert cmd["tp2"] == 3130.0
    assert cmd["expiration"] == plan["expires_at"]


async def test_record_closed_trades_to_memory_idempotent(store: EaStore) -> None:
    await store.save_closed_trade(
        {
            "account_id": "acc-1",
            "ticket": 9100,
            "symbol": "XAUUSD",
            "strategy": "ai_signal",
            "side": "BUY",
            "open_price": 3000.0,
            "close_price": 3050.0,
            "lots": 0.1,
            "profit": 500.0,
            "open_time": "2026-12-01T00:00:00Z",
            "close_time": "2026-12-01T01:00:00Z",
            "duration_min": 60,
        }
    )
    await store.save_closed_trade(
        {
            "account_id": "acc-1",
            "ticket": 9101,
            "symbol": "XAUUSD",
            "strategy": "pullback",
            "side": "BUY",
            "open_price": 3000.0,
            "close_price": 3010.0,
            "lots": 0.1,
            "profit": 100.0,
            "open_time": "2026-12-01T00:00:00Z",
            "close_time": "2026-12-01T01:00:00Z",
            "duration_min": 60,
        }
    )
    seen: set[tuple[str, int]] = set()
    first = await record_closed_trades_to_memory(store, "acc-1", seen)
    second = await record_closed_trades_to_memory(store, "acc-1", seen)
    # 重启丢内存 set 后仍可通过历史 summary 中的 #ticket 幂等去重
    third = await record_closed_trades_to_memory(store, "acc-1", set())
    assert first == 1
    assert second == 0
    assert third == 0
    logs = await store.get_recent_memory_logs("acc-1", "XAUUSD", limit=10)
    assert len(logs) == 1 and "#9100" in logs[0]["summary"]


async def test_record_closed_trades_to_memory_resolves_plan_older_than_40_via_signal_command(
    store: EaStore,
) -> None:
    """超过最近 40 份剧本的旧单平仓后，仍可通过 SIGNAL 指令精确回填原 plan_id 并忽略 CANCEL_PENDING。"""
    now = int(time.time())
    old_plan = _plan(plan_id="plan_very_old")
    old_plan["bar_time"] = now - 50 * 3600
    old_plan["status"] = "superseded"
    await store.save_strategy_plan(old_plan)
    await store.enqueue_command(
        "ACC-1",
        {
            "command_id": "cmd_old_sig",
            "action": "SIGNAL",
            "source": "patrol",
            "strategy": "ai_signal",
            "symbol": "XAUUSD",
            "type": "BUY",
            "plan_id": "plan_very_old",
        },
    )
    await store.poll_commands("ACC-1")
    await store.reconcile_command_result(
        "ACC-1",
        "cmd_old_sig",
        "OK",
        ticket=6001,
        error_text="split;A=6001_0.06;B=6002_0.04",
    )

    for idx in range(1, 45):
        newer = _plan(plan_id=f"plan_newer_{idx}")
        newer["bar_time"] = now - (45 - idx) * 3600
        newer["status"] = "active" if idx == 44 else "superseded"
        await store.save_strategy_plan(newer)

    # 即使更新剧本曾经对 6002 发过 CANCEL_PENDING，也不能覆盖原 SIGNAL 归因
    await store.enqueue_command(
        "ACC-1",
        {
            "command_id": "cancel_superseded_ACC-1_XAUUSD_6002_1",
            "action": "CANCEL_PENDING",
            "source": "patrol",
            "strategy": "ai_signal",
            "symbol": "XAUUSD",
            "ticket": 6002,
            "plan_id": "plan_newer_44",
        },
    )

    await store.save_closed_trade(
        {
            "account_id": "ACC-1",
            "ticket": 996002,
            "position_id": 6002,
            "symbol": "XAUUSD",
            "strategy": "ai_signal",
            "side": "BUY",
            "open_price": 3000.0,
            "close_price": 3060.0,
            "lots": 0.04,
            "profit": 240.0,
            "open_time": "2026-12-01T00:00:00Z",
            "close_time": "2026-12-03T01:00:00Z",
            "duration_min": 2940,
        }
    )

    written = await record_closed_trades_to_memory(store, "ACC-1", set())
    assert written == 1
    trades = await store.list_closed_trades("ACC-1", limit=10)
    assert trades[0]["plan_id"] == "plan_very_old"
    logs = await store.get_recent_memory_logs("ACC-1", "XAUUSD", limit=10, event_types=("trade_closed",))
    assert len(logs) == 1
    assert logs[0]["plan_id"] == "plan_very_old"


async def test_full_dual_layer_bar_close_e2e_flow(store: EaStore) -> None:
    """全链路闭环：/register(H4+M5) -> 冷启动仅落库 -> H4收线出剧本 -> M5收线发指令 -> /poll -> /order_result。"""
    strategic_calls = 0
    patrol_calls = 0

    def strategic_transport(request: httpx.Request) -> httpx.Response:
        nonlocal strategic_calls
        strategic_calls += 1
        assert request.url.path == "/v1/agent/strategic"
        return httpx.Response(
            200,
            json={
                "plan": {
                    "bias": "buy",
                    "confidence": 88,
                    "entry_zone_low": 2990.0,
                    "entry_zone_high": 3010.0,
                    "allowed_order_types": ["MARKET", "BUY_LIMIT", "BUY_STOP"],
                    "stop_loss": 2970.0,
                    "take_profit_1": 3060.0,
                    "take_profit_2": 3120.0,
                    "invalidation_price": 2960.0,
                    "sl_basis": "H4_SWING_LOW @ 2970",
                    "tp_basis": "H4_SWING_HIGH @ 3060/3120",
                    "summary": "H4 多头确立",
                },
                "terminate": True,
            },
        )

    def fast_transport(_request: httpx.Request) -> httpx.Response:
        nonlocal patrol_calls
        patrol_calls += 1
        return httpx.Response(
            200,
            json={
                "model": "deepseek-v4.1-flash",
                "content": "",
                "stopReason": "toolUse",
                "toolUse": {
                    "id": "tc_1",
                    "name": "patrol_decision",
                    "input": {
                        "action": "PENDING_ORDER",
                        "direction": "BUY",
                        "order_type": "BUY_STOP",
                        "entry_price": 3008.0,
                    },
                },
                "usage": {"inputTokens": 20, "outputTokens": 15},
            },
        )

    s_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="qwen4-max"),
        transport=httpx.MockTransport(strategic_transport),
    )
    f_client = PiClient(
        PiClientConfig(base_url="http://pi.local", main_model="deepseek-v4.1-flash"),
        transport=httpx.MockTransport(fast_transport),
    )

    runtime = create_dual_layer_runtime(
        store=store,
        env={"PI_RUNTIME_SHARED_SECRET": "x" * 32},
        strategic_pi_client=s_client,
        fast_pi_client=f_client,
    )
    token = "ea-token-e2e"
    app = create_api_app(
        {
            "store": store,
            "valid_tokens": {token},
            "token_accounts": {token: {"ACC-E2E"}},
            "admin_tokens": set(),
            "ai_architecture_mode": "dual_layer",
            "bar_close_events": runtime.router,
            "internal_router": runtime.internal_router,
            "on_trades_saved": runtime.on_trades_saved,
        }
    )
    runtime.bind_app(app)

    headers = {"X-API-Token": token}
    now = int(time.time())
    h4_closed = now - 3600
    m5_closed = now - 300

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        reg = await client.post(
            "/register",
            json={
                "account_id": "ACC-E2E",
                "strategic_timeframe": "H4",
                "patrol_timeframe": "M5",
            },
            headers=headers,
        )
        assert reg.status_code == 200

        await client.post(
            "/tick",
            json={"account_id": "ACC-E2E", "symbol": "XAUUSD", "bid": 3000.0, "ask": 3000.4},
            headers=headers,
        )

        # 1) 冷启动历史补齐（bar_close_event=False）→ 只入库不触发 AI
        cold = await client.post(
            "/bars",
            json={
                "account_id": "ACC-E2E",
                "symbol": "XAUUSD",
                "timeframe": "H4",
                "bar_close_event": False,
                "bars": [
                    {"time": h4_closed - 14400, "open": 2980, "high": 2995, "low": 2975, "close": 2990, "volume": 100},
                    {"time": h4_closed, "open": 2990, "high": 3005, "low": 2985, "close": 3000, "volume": 120},
                ],
            },
            headers=headers,
        )
        assert cold.status_code == 200
        assert strategic_calls == 0
        assert len(await store.get_market_bars("ACC-E2E", "XAUUSD", "H4")) == 2

        # 2) H4 真实收线（bar_close_event=True）→ 战略层产出单活剧本（随后 catchup 可能触发一次巡检）
        # 为了单独测试 H4 出剧本 + M5 出单，先在 M5 也投喂一根 K 线后通过 H4 触发
        h4_evt = await client.post(
            "/bars",
            json={
                "account_id": "ACC-E2E",
                "symbol": "XAUUSD",
                "timeframe": "H4",
                "bar_close_event": True,
                "closed_bar_time": h4_closed,
                "bars": [
                    {"time": h4_closed, "open": 2990, "high": 3005, "low": 2985, "close": 3000, "volume": 120},
                    {"time": h4_closed + 14400, "open": 3000, "high": 3004, "low": 2998, "close": 3001, "volume": 20},
                ],
            },
            headers=headers,
        )
        assert h4_evt.status_code == 200
        for t in list(runtime.router._tasks) + list(runtime.strategic_service._bg_tasks):
            await t
        assert strategic_calls == 1
        active_plan = await runtime.state_manager.get_active_plan("ACC-E2E", "XAUUSD")
        assert active_plan is not None and active_plan["bias"] == "buy"

        # 若 catchup 尚未下单，再由 M5 真实收线补齐下单（双路径只要下 1 单即验证去重与执行一致）
        await client.post(
            "/bars",
            json={
                "account_id": "ACC-E2E",
                "symbol": "XAUUSD",
                "timeframe": "M5",
                "bar_close_event": True,
                "closed_bar_time": m5_closed,
                "bars": [
                    {"time": m5_closed, "open": 2999, "high": 3003, "low": 2997, "close": 3002, "volume": 50},
                    {"time": m5_closed + 300, "open": 3002, "high": 3003, "low": 3000, "close": 3001, "volume": 10},
                ],
            },
            headers=headers,
        )
        for t in list(runtime.router._tasks):
            await t

        poll_resp = await client.post("/poll", json={"account_id": "ACC-E2E"}, headers=headers)
        assert poll_resp.status_code == 200
        commands = poll_resp.json()["commands"]
        assert len(commands) == 1
        cmd = commands[0]
        assert cmd["action"] == "SIGNAL"
        assert cmd["order_type"] == "BUY_STOP"
        assert cmd["sl"] == 2970.0
        assert cmd["tp1"] == 3060.0
        assert cmd["tp2"] == 3120.0
        assert patrol_calls == 1

        # 3) EA 上报 split_pending 回报，验证 active_tickets 同时收录两腿
        res_resp = await client.post(
            "/order_result",
            json={
                "account_id": "ACC-E2E",
                "command_id": cmd["command_id"],
                "result": "OK",
                "ticket": 4001,
                "error": "split_pending;A=4001_0.06;B=4002_0.04",
            },
            headers=headers,
        )
        assert res_resp.status_code == 200
        # 等待 fire-and-forget _fire_on_order_result 完成
        import asyncio as _asyncio

        await _asyncio.sleep(0.05)
        refreshed_plan = await store.get_strategy_plan(active_plan["plan_id"])
        assert refreshed_plan is not None
        assert refreshed_plan["active_tickets"] == [4001, 4002]
        assert refreshed_plan["orders_placed"] == 1

    await runtime.shutdown()
