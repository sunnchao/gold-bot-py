"""DualLayerPositionMonitor 严格原剧本 TP1 保本规则单元测试与回归测试。"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from backend.persistence.store import EaStore, create_in_memory_store, create_sqlite_store
from backend.services.patrol.position_monitor import DualLayerPositionMonitor
from backend.services.strategy.plan_cache import StrategyPlanStateManager

STORE_FACTORIES: list[Callable[[str], EaStore]] = [
    lambda _path: create_in_memory_store(),
    lambda path: create_sqlite_store(path),
]


@pytest.fixture(params=STORE_FACTORIES, ids=["in-memory", "sqlite"])
async def store(request: pytest.FixtureRequest, tmp_path) -> AsyncIterator[EaStore]:
    instance = request.param(str(tmp_path / "monitor.db"))
    yield instance
    await instance.close()


def _plan(
    *,
    plan_id: str,
    account_id: str = "acc-1",
    symbol: str = "XAUUSD",
    bar_time: int,
    status: str = "superseded",
    bias: str = "buy",
    stop_loss: float = 3710.0,
    take_profit_1: float = 3771.02,
    take_profit_2: float = 3810.0,
    active_tickets: list[int] | None = None,
) -> dict[str, Any]:
    return {
        "plan_id": plan_id,
        "account_id": account_id,
        "symbol": symbol,
        "timeframe": "H1",
        "bar_time": bar_time,
        "expires_at": int(time.time()) + 3600 if status == "active" else bar_time + 5400,
        "status": status,
        "bias": bias,
        "confidence": 85,
        "entry_zone_low": 3720.0,
        "entry_zone_high": 3730.0,
        "allowed_order_types": ["MARKET", "BUY_LIMIT"],
        "stop_loss": stop_loss,
        "take_profit_1": take_profit_1,
        "take_profit_2": take_profit_2,
        "invalidation_price": stop_loss,
        "sl_basis": "H1_SWING",
        "tp_basis": "H1_RES",
        "max_orders": 1,
        "orders_placed": 1,
        "active_tickets": active_tickets if active_tickets is not None else [],
        "plan_payload_json": {},
    }


async def _record_signal_command(
    store: EaStore,
    *,
    account_id: str = "acc-1",
    symbol: str = "XAUUSD",
    command_id: str,
    plan_id: str,
    ticket: int,
    error_text: str = "",
) -> None:
    await store.enqueue_command(
        account_id,
        {
            "command_id": command_id,
            "action": "SIGNAL",
            "source": "patrol",
            "strategy": "ai_signal",
            "symbol": symbol,
            "type": "BUY",
            "plan_id": plan_id,
        },
    )
    await store.poll_commands(account_id)
    ok = await store.reconcile_command_result(
        account_id,
        command_id,
        "OK",
        ticket=ticket,
        error_text=error_text,
    )
    assert ok is True


async def test_no_breakeven_at_1r_profit_before_tp1(store: EaStore) -> None:
    """盈利 >= 1.0R 但原剧本 TP1 未触及时，严禁推保本；触及原剧本 TP1 后才发 MODIFY。"""
    now_sec = int(time.time())
    mgr = StrategyPlanStateManager(store)
    monitor = DualLayerPositionMonitor(store, mgr, cooldown_seconds=0.0)

    buy_plan = _plan(
        plan_id="plan_buy_1r",
        bar_time=now_sec - 1800,
        status="active",
        bias="buy",
        stop_loss=3710.0,
        take_profit_1=3770.0,
        take_profit_2=3800.0,
        active_tickets=[1001],
    )
    await store.save_strategy_plan(buy_plan)
    await store.save_positions(
        {
            "account_id": "acc-1",
            "symbol": "XAUUSD",
            "positions": [
                {
                    "ticket": 1001,
                    "symbol": "XAUUSD",
                    "type": "BUY",
                    "order_class": "market",
                    "lots": 0.1,
                    "open_price": 3730.0,
                    "sl": 3710.0,
                    "tp": 3800.0,
                    "profit": 250.0,
                    "strategy": "ai_signal",
                    "comment": "GB_ai_signal",
                }
            ],
        }
    )

    # 1.25R 浮盈 (3755 - 3730 = 25 >= 20 risk)，但尚未到 TP1=3770.0 -> 不得推保本
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3755.0, "ask": 3755.3}
    )
    emitted_1r = await monitor.on_positions_updated("acc-1", "XAUUSD")
    assert emitted_1r == []
    assert await store.list_patrol_logs("acc-1", "XAUUSD") == []

    # 达到原剧本 TP1=3770.0 -> 推保本
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3770.0, "ask": 3770.3}
    )
    emitted_tp1 = await monitor.on_positions_updated("acc-1", "XAUUSD")
    assert len(emitted_tp1) == 1
    assert emitted_tp1[0]["action"] == "MODIFY"
    assert emitted_tp1[0]["ticket"] == 1001
    assert emitted_tp1[0]["reason"] == "price_reached_plan_tp1"
    assert float(emitted_tp1[0]["new_sl"]) >= 3730.0

    # SELL 方向同样验证：>=1.0R 不推保本，触达原剧本 TP1 才推保本
    await store.update_strategy_plan_status("plan_buy_1r", "superseded")
    sell_plan = _plan(
        plan_id="plan_sell_1r",
        bar_time=now_sec - 900,
        status="active",
        bias="sell",
        stop_loss=3820.0,
        take_profit_1=3760.0,
        take_profit_2=3730.0,
        active_tickets=[1002],
    )
    await store.save_strategy_plan(sell_plan)
    await store.save_positions(
        {
            "account_id": "acc-1",
            "symbol": "XAUUSD",
            "positions": [
                {
                    "ticket": 1002,
                    "symbol": "XAUUSD",
                    "type": "SELL",
                    "order_class": "market",
                    "lots": 0.1,
                    "open_price": 3800.0,
                    "sl": 3820.0,
                    "tp": 3730.0,
                    "profit": 250.0,
                    "strategy": "ai_signal",
                    "comment": "GB_ai_signal",
                }
            ],
        }
    )

    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3774.7, "ask": 3775.0}
    )
    assert await monitor.on_positions_updated("acc-1", "XAUUSD") == []

    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3759.7, "ask": 3760.0}
    )
    emitted_sell_tp1 = await monitor.on_positions_updated("acc-1", "XAUUSD")
    assert len(emitted_sell_tp1) == 1
    assert emitted_sell_tp1[0]["ticket"] == 1002
    assert emitted_sell_tp1[0]["reason"] == "price_reached_plan_tp1"
    assert float(emitted_sell_tp1[0]["new_sl"]) <= 3800.0


async def test_cross_plan_resolves_original_plan_older_than_5_via_signal_command(
    store: EaStore,
) -> None:
    """跨超过 5 份 H1 剧本后，仍可通过 SIGNAL 拆单指令追溯原剧本，不被新同向剧本 TP1 误触发。"""
    now_sec = int(time.time())
    mgr = StrategyPlanStateManager(store)
    monitor = DualLayerPositionMonitor(store, mgr, cooldown_seconds=0.0)

    old_plan = _plan(
        plan_id="plan_old_10_bars_ago",
        bar_time=now_sec - 12 * 3600,
        status="superseded",
        bias="buy",
        stop_loss=3710.0,
        take_profit_1=3771.02,
        take_profit_2=3810.0,
        active_tickets=[],  # 故意清空以验证 runtime_commands 反查路径
    )
    await store.save_strategy_plan(old_plan)
    await _record_signal_command(
        store,
        command_id="patrol_plan_old_1",
        plan_id="plan_old_10_bars_ago",
        ticket=1242519731,
        error_text="split_pending;A=1242519731_0.06;B=1242519732_0.04",
    )

    for idx in range(1, 10):
        await store.save_strategy_plan(
            _plan(
                plan_id=f"plan_mid_{idx}",
                bar_time=now_sec - (12 - idx) * 3600,
                status="superseded",
                bias="buy",
                stop_loss=3715.0,
                take_profit_1=3740.0 + idx,
                take_profit_2=3780.0,
            )
        )
    new_active = _plan(
        plan_id="plan_new_active",
        bar_time=now_sec - 1800,
        status="active",
        bias="buy",
        stop_loss=3720.0,
        take_profit_1=3739.99,
        take_profit_2=3775.0,
    )
    await store.save_strategy_plan(new_active)

    await store.save_positions(
        {
            "account_id": "acc-1",
            "symbol": "XAUUSD",
            "positions": [
                {
                    "ticket": 1242519732,
                    "symbol": "XAUUSD",
                    "type": "BUY",
                    "order_class": "market",
                    "lots": 0.04,
                    "open_price": 3725.0,
                    "sl": 3710.0,
                    "tp": 3810.0,
                    "profit": 65.0,
                    "strategy": "ai_signal",
                    "comment": "GB_ai_signal_S0_B",
                }
            ],
        }
    )

    # 3741.23 已高于新剧本 TP1=3739.99 且 > 1R (16.23 > 15.0)，但未到原剧本 TP1=3771.02
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3741.23, "ask": 3741.53}
    )
    assert await monitor.on_positions_updated("acc-1", "XAUUSD") == []

    # 3771.05 触达原剧本 TP1=3771.02 -> 精确归因原剧本并推保本
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3771.05, "ask": 3771.35}
    )
    emitted = await monitor.on_positions_updated("acc-1", "XAUUSD")
    assert len(emitted) == 1
    assert emitted[0]["action"] == "MODIFY"
    assert emitted[0]["ticket"] == 1242519732
    assert emitted[0]["reason"] == "price_reached_plan_tp1"

    logs = await store.list_patrol_logs("acc-1", "XAUUSD")
    assert len(logs) == 1
    assert "plan_old_10_bars_ago" in logs[0]["details_json"]


async def test_cross_plan_resolves_original_plan_older_than_5_via_active_tickets(
    store: EaStore,
) -> None:
    """无 SIGNAL 指令记录时，也可穿透 >5 份历史剧本通过 active_tickets 精确命中原剧本。"""
    now_sec = int(time.time())
    mgr = StrategyPlanStateManager(store)
    monitor = DualLayerPositionMonitor(store, mgr, cooldown_seconds=0.0)

    await store.save_strategy_plan(
        _plan(
            plan_id="plan_old_tickets",
            bar_time=now_sec - 11 * 3600,
            status="superseded",
            bias="buy",
            stop_loss=3710.0,
            take_profit_1=3771.02,
            take_profit_2=3810.0,
            active_tickets=[1242519732],
        )
    )
    for idx in range(1, 10):
        await store.save_strategy_plan(
            _plan(
                plan_id=f"plan_newer_{idx}",
                bar_time=now_sec - (11 - idx) * 3600,
                status="active" if idx == 9 else "superseded",
                bias="buy",
                stop_loss=3720.0,
                take_profit_1=3739.99,
                take_profit_2=3780.0,
            )
        )

    await store.save_positions(
        {
            "account_id": "acc-1",
            "symbol": "XAUUSD",
            "positions": [
                {
                    "ticket": 1242519732,
                    "symbol": "XAUUSD",
                    "type": "BUY",
                    "order_class": "market",
                    "lots": 0.04,
                    "open_price": 3725.0,
                    "sl": 3710.0,
                    "tp": 3810.0,
                    "profit": 65.0,
                    "strategy": "ai_signal",
                    "comment": "GB_ai_signal_S0_B",
                }
            ],
        }
    )

    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3741.23, "ask": 3741.53}
    )
    assert await monitor.on_positions_updated("acc-1", "XAUUSD") == []

    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3771.05, "ask": 3771.35}
    )
    emitted = await monitor.on_positions_updated("acc-1", "XAUUSD")
    assert len(emitted) == 1
    assert emitted[0]["ticket"] == 1242519732
    logs = await store.list_patrol_logs("acc-1", "XAUUSD")
    assert "plan_old_tickets" in logs[0]["details_json"]


async def test_unresolvable_original_plan_never_moves_to_breakeven(store: EaStore) -> None:
    """无法追溯原剧本的孤儿单，即使现价达到同向活跃剧本 TP1 且浮盈 >= 1R 也不得推保本。"""
    now_sec = int(time.time())
    mgr = StrategyPlanStateManager(store)
    monitor = DualLayerPositionMonitor(store, mgr, cooldown_seconds=0.0)

    await store.save_strategy_plan(
        _plan(
            plan_id="plan_unrelated_active",
            bar_time=now_sec - 1800,
            status="active",
            bias="buy",
            stop_loss=3710.0,
            take_profit_1=3739.99,
            take_profit_2=3780.0,
            active_tickets=[99999],
        )
    )
    await store.save_positions(
        {
            "account_id": "acc-1",
            "symbol": "XAUUSD",
            "positions": [
                {
                    "ticket": 88888,
                    "symbol": "XAUUSD",
                    "type": "BUY",
                    "order_class": "market",
                    "lots": 0.04,
                    "open_price": 3720.0,
                    "sl": 3700.0,
                    "tp": 3800.0,
                    "profit": 250.0,
                    "strategy": "ai_signal",
                    "comment": "GB_ai_signal_S0_B",
                }
            ],
        }
    )
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3760.0, "ask": 3760.3}
    )
    assert await monitor.on_positions_updated("acc-1", "XAUUSD") == []
    assert await store.list_patrol_logs("acc-1", "XAUUSD") == []


async def test_split_leg_b_triggers_when_own_sibling_a_closed_at_tp1_even_after_pullback(
    store: EaStore,
) -> None:
    """同单 A 腿在原剧本 TP1 止盈出局后即使现价回撤且 active_tickets 已清 A 腿，B 腿仍可推保本。"""
    now_sec = int(time.time())
    mgr = StrategyPlanStateManager(store)
    monitor = DualLayerPositionMonitor(store, mgr, cooldown_seconds=0.0)

    await store.save_strategy_plan(
        _plan(
            plan_id="plan_split_orig",
            bar_time=now_sec - 9 * 3600,
            status="superseded",
            bias="buy",
            stop_loss=3710.0,
            take_profit_1=3771.02,
            take_profit_2=3810.0,
            active_tickets=[1242519732],  # A 腿 1242519731 已被 record_closed_trades_to_memory 清理
        )
    )
    await _record_signal_command(
        store,
        command_id="patrol_split_orig_1",
        plan_id="plan_split_orig",
        ticket=1242519731,
        error_text="split_pending;A=1242519731_0.06;B=1242519732_0.04",
    )
    await store.save_closed_trade(
        {
            "account_id": "acc-1",
            "ticket": 990001,
            "position_id": 1242519731,
            "comment": "GB_ai_signal_S0_A",
            "symbol": "XAUUSD",
            "strategy": "ai_signal",
            "side": "BUY",
            "open_price": 3725.0,
            "close_price": 3771.02,
            "lots": 0.06,
            "profit": 276.12,
            "open_time": "2026-12-14T01:00:00Z",
            "close_time": "2026-12-14T04:00:00Z",
            "duration_min": 180,
        }
    )
    await store.save_positions(
        {
            "account_id": "acc-1",
            "symbol": "XAUUSD",
            "positions": [
                {
                    "ticket": 1242519732,
                    "symbol": "XAUUSD",
                    "type": "BUY",
                    "order_class": "market",
                    "lots": 0.04,
                    "open_price": 3725.0,
                    "sl": 3710.0,
                    "tp": 3810.0,
                    "profit": 28.0,
                    "strategy": "ai_signal",
                    "comment": "GB_ai_signal_S0_B",
                }
            ],
        }
    )
    # 现价已回撤至 TP1 下方，但同单 A 腿明确在 TP1 止盈平仓
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3732.0, "ask": 3732.3}
    )

    emitted = await monitor.on_positions_updated("acc-1", "XAUUSD")
    assert len(emitted) == 1
    assert emitted[0]["action"] == "MODIFY"
    assert emitted[0]["ticket"] == 1242519732
    assert emitted[0]["reason"] == "split_leg_a_tp1_closed"


async def test_split_leg_b_no_breakeven_when_sibling_a_closed_early_before_tp1(
    store: EaStore,
) -> None:
    """兄弟 A 腿虽盈利平仓但平仓价未到原剧本 TP1（提前手动/信号平仓），B 腿不得推保本。"""
    now_sec = int(time.time())
    mgr = StrategyPlanStateManager(store)
    monitor = DualLayerPositionMonitor(store, mgr, cooldown_seconds=0.0)

    await store.save_strategy_plan(
        _plan(
            plan_id="plan_split_early",
            bar_time=now_sec - 3600,
            status="active",
            bias="buy",
            stop_loss=3710.0,
            take_profit_1=3771.02,
            take_profit_2=3810.0,
            active_tickets=[1242519732],
        )
    )
    await _record_signal_command(
        store,
        command_id="patrol_split_early_1",
        plan_id="plan_split_early",
        ticket=1242519731,
        error_text="split;A=1242519731_0.06;B=1242519732_0.04",
    )
    await store.save_closed_trade(
        {
            "account_id": "acc-1",
            "ticket": 990002,
            "position_id": 1242519731,
            "plan_id": "plan_split_early",
            "comment": "GB_ai_signal_S0_A",
            "symbol": "XAUUSD",
            "strategy": "ai_signal",
            "side": "BUY",
            "open_price": 3725.0,
            "close_price": 3740.0,  # 盈利但远低于 TP1=3771.02
            "lots": 0.06,
            "profit": 90.0,
            "open_time": "2026-12-14T01:00:00Z",
            "close_time": "2026-12-14T02:00:00Z",
            "duration_min": 60,
        }
    )
    await store.save_positions(
        {
            "account_id": "acc-1",
            "symbol": "XAUUSD",
            "positions": [
                {
                    "ticket": 1242519732,
                    "symbol": "XAUUSD",
                    "type": "BUY",
                    "order_class": "market",
                    "lots": 0.04,
                    "open_price": 3725.0,
                    "sl": 3710.0,
                    "tp": 3810.0,
                    "profit": 40.0,
                    "strategy": "ai_signal",
                    "comment": "GB_ai_signal_S0_B",
                }
            ],
        }
    )
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3735.0, "ask": 3735.3}
    )
    assert await monitor.on_positions_updated("acc-1", "XAUUSD") == []


async def test_split_leg_b_no_breakeven_cross_plan_sibling_a_or_bare_b_comment(
    store: EaStore,
) -> None:
    """新剧本 A 腿 TP1 止盈或仅带 _B 浮盈，均不得跨剧本触发旧剧本 B 腿保本。"""
    now_sec = int(time.time())
    mgr = StrategyPlanStateManager(store)
    monitor = DualLayerPositionMonitor(store, mgr, cooldown_seconds=0.0)

    await store.save_strategy_plan(
        _plan(
            plan_id="plan_old_b",
            bar_time=now_sec - 7200,
            status="superseded",
            bias="buy",
            stop_loss=3710.0,
            take_profit_1=3771.02,
            take_profit_2=3810.0,
            active_tickets=[1242519732],
        )
    )
    await store.save_strategy_plan(
        _plan(
            plan_id="plan_new_a",
            bar_time=now_sec - 1800,
            status="active",
            bias="buy",
            stop_loss=3720.0,
            take_profit_1=3739.99,
            take_profit_2=3775.0,
            active_tickets=[2242519732],
        )
    )
    await store.save_positions(
        {
            "account_id": "acc-1",
            "symbol": "XAUUSD",
            "positions": [
                {
                    "ticket": 1242519732,
                    "symbol": "XAUUSD",
                    "type": "BUY",
                    "order_class": "market",
                    "lots": 0.04,
                    "open_price": 3725.0,
                    "sl": 3710.0,
                    "tp": 3810.0,
                    "profit": 150.0,
                    "strategy": "ai_signal",
                    "comment": "GB_ai_signal_S0_B",
                }
            ],
        }
    )
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3738.0, "ask": 3738.3}
    )

    # 1) 没有任何平仓记录，仅靠 _B 浮盈 > 0 且无 _A 在途 -> 严禁触发
    assert await monitor.on_positions_updated("acc-1", "XAUUSD") == []

    # 2) 新剧本 plan_new_a 的 A 腿盈利平仓 -> 严禁跨剧本触发 plan_old_b 的 B 腿保本
    await store.save_closed_trade(
        {
            "account_id": "acc-1",
            "ticket": 990003,
            "position_id": 2242519731,
            "plan_id": "plan_new_a",
            "comment": "GB_ai_signal_S0_A",
            "symbol": "XAUUSD",
            "strategy": "ai_signal",
            "side": "BUY",
            "open_price": 3728.0,
            "close_price": 3740.0,
            "lots": 0.06,
            "profit": 72.0,
            "open_time": "2026-12-14T03:00:00Z",
            "close_time": "2026-12-14T03:30:00Z",
            "duration_min": 30,
        }
    )
    assert await monitor.on_positions_updated("acc-1", "XAUUSD") == []


async def test_split_leg_b_resolved_via_active_tickets_triggers_when_own_plan_a_closed_at_tp1(
    store: EaStore,
) -> None:
    """无 SIGNAL 指令记录但 active_tickets 仅剩 B 腿时，同 plan_id 的 _A 腿 TP1 平仓应触发保本。"""
    now_sec = int(time.time())
    mgr = StrategyPlanStateManager(store)
    monitor = DualLayerPositionMonitor(store, mgr, cooldown_seconds=0.0)

    await store.save_strategy_plan(
        _plan(
            plan_id="plan_tickets_only",
            bar_time=now_sec - 8 * 3600,
            status="superseded",
            bias="buy",
            stop_loss=3710.0,
            take_profit_1=3771.02,
            take_profit_2=3810.0,
            active_tickets=[1242519732],
        )
    )
    await store.save_closed_trade(
        {
            "account_id": "acc-1",
            "ticket": 990004,
            "position_id": 1242519731,
            "plan_id": "plan_tickets_only",
            "comment": "GB_ai_signal_S0_A",
            "symbol": "XAUUSD",
            "strategy": "ai_signal",
            "side": "BUY",
            "open_price": 3725.0,
            "close_price": 3771.02,
            "lots": 0.06,
            "profit": 276.12,
            "open_time": "2026-12-14T01:00:00Z",
            "close_time": "2026-12-14T02:00:00Z",
            "duration_min": 60,
        }
    )
    await store.save_positions(
        {
            "account_id": "acc-1",
            "symbol": "XAUUSD",
            "positions": [
                {
                    "ticket": 1242519732,
                    "symbol": "XAUUSD",
                    "type": "BUY",
                    "order_class": "market",
                    "lots": 0.04,
                    "open_price": 3725.0,
                    "sl": 3710.0,
                    "tp": 3810.0,
                    "profit": 40.0,
                    "strategy": "ai_signal",
                    "comment": "GB_ai_signal_S0_B",
                }
            ],
        }
    )
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3735.0, "ask": 3735.3}
    )

    emitted = await monitor.on_positions_updated("acc-1", "XAUUSD")
    assert len(emitted) == 1
    assert emitted[0]["ticket"] == 1242519732
    assert emitted[0]["reason"] == "split_leg_a_tp1_closed"


async def test_ticket_origin_lookup_is_cached_across_repeated_polls(
    store: EaStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一 ticket 在后续 5s `/positions` 轮询中命中内存缓存，不重复扫库；支持负缓存失效清理。"""
    now_sec = int(time.time())
    mgr = StrategyPlanStateManager(store)
    monitor = DualLayerPositionMonitor(
        store, mgr, cooldown_seconds=0.0, negative_cache_ttl_seconds=60.0
    )

    await store.save_strategy_plan(
        _plan(
            plan_id="plan_cached",
            bar_time=now_sec - 7200,
            status="superseded",
            bias="buy",
            stop_loss=3710.0,
            take_profit_1=3771.02,
            take_profit_2=3810.0,
            active_tickets=[1242519732],
        )
    )
    await _record_signal_command(
        store,
        command_id="patrol_cached_1",
        plan_id="plan_cached",
        ticket=1242519731,
        error_text="split_pending;A=1242519731_0.06;B=1242519732_0.04",
    )

    cmd_calls = 0
    plan_calls = 0
    orig_find_cmd = store.find_signal_command_by_ticket
    orig_find_plan = store.find_strategy_plan_by_ticket

    async def spy_find_cmd(account_id: str, ticket: int):
        nonlocal cmd_calls
        cmd_calls += 1
        return await orig_find_cmd(account_id, ticket)

    async def spy_find_plan(account_id: str, ticket: int, symbol: str = ""):
        nonlocal plan_calls
        plan_calls += 1
        return await orig_find_plan(account_id, ticket, symbol)

    monkeypatch.setattr(store, "find_signal_command_by_ticket", spy_find_cmd)
    monkeypatch.setattr(store, "find_strategy_plan_by_ticket", spy_find_plan)

    await store.save_positions(
        {
            "account_id": "acc-1",
            "symbol": "XAUUSD",
            "positions": [
                {
                    "ticket": 1242519732,
                    "symbol": "XAUUSD",
                    "type": "BUY",
                    "order_class": "market",
                    "lots": 0.04,
                    "open_price": 3725.0,
                    "sl": 3710.0,
                    "tp": 3810.0,
                    "profit": 40.0,
                    "strategy": "ai_signal",
                    "comment": "GB_ai_signal_S0_B",
                },
                {
                    "ticket": 88888,
                    "symbol": "XAUUSD",
                    "type": "BUY",
                    "order_class": "market",
                    "lots": 0.04,
                    "open_price": 3725.0,
                    "sl": 3710.0,
                    "tp": 3810.0,
                    "profit": 40.0,
                    "strategy": "ai_signal",
                    "comment": "GB_ai_signal",
                },
            ],
        }
    )
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "XAUUSD", "bid": 3735.0, "ask": 3735.3}
    )

    # 第 1 轮：1242519732 查 command 命中后缓存；88888 查 command + plan 未命中后进入负缓存
    assert await monitor.on_positions_updated("acc-1", "XAUUSD") == []
    assert cmd_calls == 2
    assert plan_calls == 1

    # 后续 3 轮：均直接命中正/负缓存，不再访问 DB 查找
    for _ in range(3):
        assert await monitor.on_positions_updated("acc-1", "XAUUSD") == []
    assert cmd_calls == 2
    assert plan_calls == 1

    # 失效清理后，88888 重新查库
    monitor.invalidate_ticket_cache("acc-1", [88888])
    assert await monitor.on_positions_updated("acc-1", "XAUUSD") == []
    assert cmd_calls == 3
    assert plan_calls == 2
