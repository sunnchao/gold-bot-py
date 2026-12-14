"""Phase 1 验收：strategy_plans CRUD + 单活约束 + 自适应有效期（Spec §5.1）

验收标准：
- migration 创建 strategy_plans 表（含部分唯一索引 uq_strategy_plans_single_active）
- save_strategy_plan / get_active_plan / get_strategy_plan / update_strategy_plan_status 实现
- 同 (account_id, symbol) 下同时只能有一份 active / refreshing 剧本
- expires_at 自动按战略周期计算：H1=+90m，H4=+270m，D1=+1500m
- get_active_plan 对 expired / superseded / invalidated 剧本返回 None

当前状态：EaStore 尚无相关方法，migration 尚不存在 — 所有测试均 FAIL，
直到 Phase 1 实现完成。
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import AsyncIterator, Callable

import pytest
from sqlalchemy.exc import IntegrityError

from backend.persistence.store import EaStore, create_in_memory_store, create_sqlite_store

STORE_FACTORIES: list[Callable[..., EaStore]] = [
    lambda _path: create_in_memory_store(),
    lambda path: create_sqlite_store(path),
]


@pytest.fixture(params=STORE_FACTORIES, ids=["in-memory", "sqlite"])
async def store(request: pytest.FixtureRequest, tmp_path) -> AsyncIterator[EaStore]:
    instance = request.param(str(tmp_path / "store.db"))
    yield instance
    await instance.close()


NOW_SEC = int(time.time())


def _plan(
    account_id: str = "acc-1",
    symbol: str = "XAUUSD",
    timeframe: str = "H1",
    bar_time: int | None = None,
    status: str = "active",
    **kwargs,
) -> dict:
    bt = bar_time or (NOW_SEC - 3600)
    plan_id = f"plan_{account_id}_{symbol}_{timeframe}_{bt}"
    return {
        "plan_id": plan_id,
        "account_id": account_id,
        "symbol": symbol,
        "timeframe": timeframe,
        "bar_time": bt,
        "status": status,
        "bias": "buy",
        "confidence": 75,
        "entry_zone_low": 2990.0,
        "entry_zone_high": 3010.0,
        "allowed_order_types": ["MARKET", "BUY_LIMIT"],
        "stop_loss": 2970.0,
        "take_profit_1": 3030.0,
        "take_profit_2": 3060.0,
        "invalidation_price": 2960.0,
        "sl_basis": "swing_low_2970 结构低点",
        "tp_basis": "resistance_3030 阻力带",
        "max_orders": 1,
        "orders_placed": 0,
        "active_tickets": [],
        **kwargs,
    }


# ── migration 存在性（SQLite 专项） ───────────────────────────────────────────

def test_migration_creates_strategy_plans_table(tmp_path) -> None:
    path = str(tmp_path / "sp.db")
    create_sqlite_store(path)
    conn = sqlite3.connect(path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "strategy_plans" in tables, "migration 未创建 strategy_plans 表"
        cols = {r[1] for r in conn.execute("PRAGMA table_info(strategy_plans)")}
        for c in ("plan_id", "account_id", "symbol", "timeframe", "bar_time", "status",
                  "bias", "confidence", "entry_zone_low", "entry_zone_high", "stop_loss",
                  "take_profit_1", "take_profit_2", "invalidation_price", "sl_basis",
                  "tp_basis", "max_orders", "orders_placed", "active_tickets",
                  "expires_at", "plan_payload_json", "created_at", "updated_at"):
            assert c in cols, f"strategy_plans 缺少字段 {c}"
    finally:
        conn.close()


# ── 基本 CRUD ─────────────────────────────────────────────────────────────────

async def test_save_and_get_active_plan(store: EaStore) -> None:
    plan = _plan()
    await store.save_strategy_plan(plan)
    result = await store.get_active_plan("acc-1", "XAUUSD")
    assert result is not None
    assert result["plan_id"] == plan["plan_id"]
    assert result["bias"] == "buy"


async def test_get_active_plan_returns_none_when_no_plan(store: EaStore) -> None:
    result = await store.get_active_plan("acc-1", "XAUUSD")
    assert result is None


async def test_get_strategy_plan_by_id(store: EaStore) -> None:
    plan = _plan()
    await store.save_strategy_plan(plan)
    result = await store.get_strategy_plan(plan["plan_id"])
    assert result is not None
    assert result["plan_id"] == plan["plan_id"]


async def test_get_strategy_plan_returns_none_for_missing(store: EaStore) -> None:
    assert await store.get_strategy_plan("plan_nonexistent") is None


# ── 状态流转 ──────────────────────────────────────────────────────────────────

async def test_update_strategy_plan_status_to_superseded(store: EaStore) -> None:
    plan = _plan()
    await store.save_strategy_plan(plan)
    await store.update_strategy_plan_status(plan["plan_id"], "superseded")
    result = await store.get_strategy_plan(plan["plan_id"])
    assert result["status"] == "superseded"


async def test_get_active_plan_ignores_superseded(store: EaStore) -> None:
    plan = _plan()
    await store.save_strategy_plan(plan)
    await store.update_strategy_plan_status(plan["plan_id"], "superseded")
    assert await store.get_active_plan("acc-1", "XAUUSD") is None


async def test_get_active_plan_ignores_invalidated(store: EaStore) -> None:
    plan = _plan()
    await store.save_strategy_plan(plan)
    await store.update_strategy_plan_status(plan["plan_id"], "invalidated")
    assert await store.get_active_plan("acc-1", "XAUUSD") is None


# ── 单活约束（同一 account+symbol 只允许一份 active/refreshing） ────────────────

async def test_single_active_constraint_rejects_second_active(store: EaStore) -> None:
    """同 (account_id, symbol) 下不允许同时存在两份 active 剧本（Spec §5.1 部分唯一索引）。"""
    plan1 = _plan(bar_time=NOW_SEC - 7200)
    plan2 = _plan(bar_time=NOW_SEC - 3600)
    await store.save_strategy_plan(plan1)
    with pytest.raises((ValueError, IntegrityError)):
        await store.save_strategy_plan(plan2)


async def test_single_active_allows_new_plan_after_supersede(store: EaStore) -> None:
    """旧剧本置 superseded 后可插入新 active 剧本。"""
    plan1 = _plan(bar_time=NOW_SEC - 7200)
    plan2 = _plan(bar_time=NOW_SEC - 3600)
    await store.save_strategy_plan(plan1)
    await store.update_strategy_plan_status(plan1["plan_id"], "superseded")
    await store.save_strategy_plan(plan2)  # 不应抛出
    result = await store.get_active_plan("acc-1", "XAUUSD")
    assert result["plan_id"] == plan2["plan_id"]


# ── 自适应有效期 ──────────────────────────────────────────────────────────────

async def test_expires_at_h1_is_bar_time_plus_90_min(store: EaStore) -> None:
    """H1 剧本 expires_at = bar_time + 90 分钟（Spec §5.1）。"""
    bt = NOW_SEC - 1800
    plan = _plan(timeframe="H1", bar_time=bt)
    await store.save_strategy_plan(plan)
    result = await store.get_strategy_plan(plan["plan_id"])
    # expires_at 可存为 ISO 字符串或 Unix 秒，均需满足 bar_time + 90*60
    expires = result.get("expires_at") or result.get("expires_at_sec")
    assert expires is not None, "expires_at 不得为空"
    # 解析为时间戳做比较
    import datetime
    if isinstance(expires, str):
        expires_sec = int(datetime.datetime.fromisoformat(expires.rstrip("Z")).timestamp())
    else:
        expires_sec = int(expires)
    assert expires_sec == bt + 90 * 60, f"H1 剧本 expires_at 应为 bar_time+90m，got {expires_sec}, want {bt + 5400}"


async def test_expires_at_h4_is_bar_time_plus_270_min(store: EaStore) -> None:
    bt = NOW_SEC - 3600
    plan = _plan(timeframe="H4", bar_time=bt)
    await store.save_strategy_plan(plan)
    result = await store.get_strategy_plan(plan["plan_id"])
    import datetime
    expires = result.get("expires_at")
    if isinstance(expires, str):
        expires_sec = int(datetime.datetime.fromisoformat(expires.rstrip("Z")).timestamp())
    else:
        expires_sec = int(expires)
    assert expires_sec == bt + 270 * 60


async def test_expires_at_d1_is_bar_time_plus_1500_min(store: EaStore) -> None:
    bt = NOW_SEC - 7200
    plan = _plan(timeframe="D1", bar_time=bt)
    await store.save_strategy_plan(plan)
    result = await store.get_strategy_plan(plan["plan_id"])
    import datetime
    expires = result.get("expires_at")
    if isinstance(expires, str):
        expires_sec = int(datetime.datetime.fromisoformat(expires.rstrip("Z")).timestamp())
    else:
        expires_sec = int(expires)
    assert expires_sec == bt + 1500 * 60


async def test_supersede_and_save_replaces_active_atomically(store: EaStore) -> None:
    """同事务将旧 active/refreshing 剧本置 superseded 并激活新剧本。"""
    plan1 = _plan(bar_time=NOW_SEC - 7200)
    plan1["active_tickets"] = [1001, 1002]
    await store.save_strategy_plan(plan1)
    await store.update_strategy_plan_status(plan1["plan_id"], "refreshing")

    plan2 = _plan(bar_time=NOW_SEC - 3600)
    superseded = await store.supersede_and_save_strategy_plan(plan2)

    assert len(superseded) == 1
    assert superseded[0]["plan_id"] == plan1["plan_id"]
    assert superseded[0]["active_tickets"] == [1001, 1002]

    old_after = await store.get_strategy_plan(plan1["plan_id"])
    assert old_after is not None and old_after["status"] == "superseded"

    active = await store.get_active_plan("acc-1", "XAUUSD")
    assert active is not None and active["plan_id"] == plan2["plan_id"]
    assert active["status"] == "active"


async def test_update_strategy_plan_execution_updates_tickets_and_quota(store: EaStore) -> None:
    """update_strategy_plan_execution 原子更新 active_tickets 与 orders_placed。"""
    plan = _plan()
    await store.save_strategy_plan(plan)
    assert await store.cas_increment_orders_placed(plan["plan_id"]) is True

    updated = await store.update_strategy_plan_execution(
        plan["plan_id"],
        active_tickets=[2001, 2002, 2001],
        orders_placed=0,
    )
    assert updated is not None
    assert updated["active_tickets"] == [2001, 2002]
    assert updated["orders_placed"] == 0


async def test_find_strategy_plan_by_ticket_across_history_and_exact_match(
    store: EaStore,
) -> None:
    """find_strategy_plan_by_ticket 可穿透历史 superseded 剧本并严格按整数 ticket 精确匹配。"""
    old_plan = _plan(
        bar_time=NOW_SEC - 15 * 3600,
        status="superseded",
        active_tickets=[1234, 5678],
    )
    await store.save_strategy_plan(old_plan)
    for idx in range(1, 10):
        await store.save_strategy_plan(
            _plan(
                bar_time=NOW_SEC - (15 - idx) * 3600,
                status="active" if idx == 9 else "superseded",
                active_tickets=[9000 + idx],
            )
        )

    found = await store.find_strategy_plan_by_ticket("acc-1", 5678)
    assert found is not None
    assert found["plan_id"] == old_plan["plan_id"]

    # 子串 123 / 678 不得误命中 [1234, 5678]
    assert await store.find_strategy_plan_by_ticket("acc-1", 123) is None
    assert await store.find_strategy_plan_by_ticket("acc-1", 678) is None
    assert await store.find_strategy_plan_by_ticket("acc-1", 1234, symbol="EURUSD") is None


async def test_find_signal_command_by_ticket_handles_splits_ignores_cancel_and_exact_match(
    store: EaStore,
) -> None:
    """find_signal_command_by_ticket 支持拆单 A/B、忽略 CANCEL_PENDING 且避免子串误匹配。"""
    await store.enqueue_command(
        "acc-1",
        {
            "command_id": "cmd_sig_split",
            "action": "SIGNAL",
            "source": "patrol",
            "strategy": "ai_signal",
            "symbol": "XAUUSD",
            "type": "BUY",
            "plan_id": "plan_orig_1",
        },
    )
    await store.poll_commands("acc-1")
    await store.reconcile_command_result(
        "acc-1",
        "cmd_sig_split",
        "OK",
        ticket=1242519731,
        error_text="split_pending;A=1242519731_0.06;B=1242519732_0.04",
    )

    # 同 ticket 后续若有新剧本的 CANCEL_PENDING，不得覆盖原 SIGNAL 归因
    await store.enqueue_command(
        "acc-1",
        {
            "command_id": "cancel_superseded_acc-1_XAUUSD_1242519732_1",
            "action": "CANCEL_PENDING",
            "source": "patrol",
            "strategy": "ai_signal",
            "symbol": "XAUUSD",
            "ticket": 1242519732,
            "plan_id": "plan_newer_2",
        },
    )
    await store.poll_commands("acc-1")
    await store.reconcile_command_result(
        "acc-1", "cancel_superseded_acc-1_XAUUSD_1242519732_1", "OK", ticket=1242519732
    )

    cmd_a = await store.find_signal_command_by_ticket("ACC-1", 1242519731)
    cmd_b = await store.find_signal_command_by_ticket("ACC-1", 1242519732)
    assert cmd_a is not None and cmd_a["plan_id"] == "plan_orig_1"
    assert cmd_b is not None and cmd_b["plan_id"] == "plan_orig_1"

    # 子串 124251 / 242519732 不得误匹配
    assert await store.find_signal_command_by_ticket("ACC-1", 124251) is None
    assert await store.find_signal_command_by_ticket("ACC-1", 242519732) is None
