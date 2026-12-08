"""patrol_logs 持久层与巡检留痕/僵尸在途命令回收的回归测试。

背景（2026-12-08 生产事故）：
1. 巡检层所有"阻断/跳过"决策只返回 dict、不落库，导致 7 天一次都没下单在库里
   完全不可见（patrol_logs 最后一条停在 2026-12-02，patrol_entry 记忆日志全库为 0）。
2. 在途 SIGNAL 判定没有时间窗：EA 丢一次 ack 后，delivered 命令永久阻断该品种下单。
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


# ---------------------------------------------------------------- patrol_logs 持久层

async def test_saves_and_lists_patrol_logs_newest_first(store: EaStore) -> None:
    await store.save_patrol_log(
        {
            "account_id": "81124211",
            "symbol": "GOLDM#",
            "action_taken": "blocked_inflight_command",
            "summary": "在途 SIGNAL 阻断下单",
            "details": {"command_id": "live_x", "age_seconds": 12.0},
            "created_at": "2026-12-08T09:00:00Z",
        }
    )
    await store.save_patrol_log(
        {
            "account_id": "81124211",
            "symbol": "GOLDM#",
            "action_taken": "out_of_zone",
            "summary": "现价远离入场区",
            "created_at": "2026-12-08T09:15:00Z",
        }
    )

    rows = await store.list_patrol_logs("81124211", "GOLDM#")
    assert [r["action_taken"] for r in rows] == ["out_of_zone", "blocked_inflight_command"]
    assert rows[1]["trigger_type"] == "patrol"
    assert rows[1]["tier"] == "patrol"
    assert rows[1]["alert_level"] == "silent"
    assert "live_x" in str(rows[1].get("details_json", ""))
    assert all(r["id"] for r in rows)


async def test_patrol_logs_filter_by_symbol_and_limit(store: EaStore) -> None:
    for i, sym in enumerate(["GOLDM#", "SILVERM#", "GOLDM#"]):
        await store.save_patrol_log(
            {
                "account_id": "81124211",
                "symbol": sym,
                "action_taken": "HOLD",
                "summary": f"#{i}",
                "created_at": f"2026-12-08T09:0{i}:00Z",
            }
        )

    gold = await store.list_patrol_logs("81124211", "GOLDM#")
    assert len(gold) == 2
    assert {r["symbol"] for r in gold} == {"GOLDM#"}

    all_symbols = await store.list_patrol_logs("81124211")
    assert len(all_symbols) == 3

    limited = await store.list_patrol_logs("81124211", limit=1)
    assert len(limited) == 1
    assert limited[0]["summary"] == "#2"

    assert await store.list_patrol_logs("other-account") == []


# ---------------------------------------------------------------- 僵尸在途命令

def _active_plan() -> dict[str, Any]:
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
        "entry_zone_low": 2990.0,
        "entry_zone_high": 3010.0,
        "allowed_order_types": ["MARKET", "BUY_LIMIT", "BUY_STOP"],
        "stop_loss": 2970.0,
        "take_profit_1": 3060.0,
        "take_profit_2": 3120.0,
        "invalidation_price": 2960.0,
        "sl_basis": "swing_low @ 2970",
        "tp_basis": "resistance @ 3060",
        "max_orders": 1,
        "orders_placed": 0,
        "active_tickets": [],
        "expires_at": int(time.time()) + 3600,
        "plan_payload_json": "{}",
    }


class _FakeAI:
    def __init__(self, responses: list[dict[str, Any]] | None = None) -> None:
        self._responses = list(responses or [{"action": "HOLD"}])
        self.calls: list[dict[str, Any]] = []

    async def invoke_layered(self, system_blocks: Any, user_layers: Any, opts: Any = None) -> str:
        import json

        self.calls.append({"system": system_blocks, "user": user_layers})
        resp = self._responses.pop(0) if self._responses else {"action": "HOLD"}
        return json.dumps(resp)


def _make_pipeline(store: EaStore, responses: list[dict[str, Any]] | None = None, **kwargs: Any):
    from backend.services.patrol.pipeline import PatrolPipeline

    ai = _FakeAI(responses)
    pipeline = PatrolPipeline(store=store, ai_client=ai, **kwargs)
    return pipeline, ai


async def _seed_inflight_signal(store: EaStore, *, created_at: str, command_id: str = "live_stale") -> None:
    """造一条 delivered 未 ack 的 SIGNAL（EA 丢 ack 后的残留形态）。"""
    await store.enqueue_command(
        "acc-1",
        {
            "command_id": command_id,
            "action": "SIGNAL",
            "order_type": "market",
            "type": "BUY",
            "symbol": "XAUUSD",
            "sl": 2970.0,
            "tp": 3060.0,
            "strategy": "ai_signal",
            "account_id": "acc-1",
        },
    )
    await store.poll_commands("acc-1")
    # 直接改写内存实现里的 created_at，模拟"很久以前投递但从未 ack"
    commands = getattr(store, "_commands", None)
    assert isinstance(commands, dict), "该测试依赖 InMemoryEaStore 的命令表"
    stored = commands[command_id]
    stored["created_at"] = created_at
    assert stored["status"] == "delivered"


async def test_stale_inflight_signal_no_longer_blocks_new_order(store: EaStore) -> None:
    """超过 TTL 的 delivered 未 ack SIGNAL 必须被忽略（生产 2026-12-08 事故回归）。"""
    await store.save_strategy_plan(_active_plan())
    await _seed_inflight_signal(store, created_at="2026-10-30T15:00:51Z")
    pipeline, ai = _make_pipeline(store, [{"action": "MARKET_ORDER", "direction": "BUY"}])

    result = await pipeline.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time="2026-12-08T01:15:00Z",
        current_price=3000.0,
        closed_bar_close=3000.0,
    )

    assert result["action"] != "blocked_inflight_command"
    assert len(ai.calls) == 1, "僵尸命令不得再阻断 AI 决策"

    logs = await store.list_patrol_logs("acc-1", "XAUUSD")
    assert any(r["action_taken"] == "ignored_stale_inflight" for r in logs)


async def test_fresh_inflight_signal_still_blocks_and_is_logged(store: EaStore) -> None:
    """TTL 内的在途 SIGNAL 仍要阻断，并且必须落 patrol_logs（此前完全静默）。"""
    import datetime as dt

    fresh = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    await store.save_strategy_plan(_active_plan())
    await _seed_inflight_signal(store, created_at=fresh)
    pipeline, ai = _make_pipeline(store, [{"action": "MARKET_ORDER", "direction": "BUY"}])

    result = await pipeline.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time="2026-12-08T01:15:00Z",
        current_price=3000.0,
        closed_bar_close=3000.0,
    )

    assert result["action"] == "blocked_inflight_command"
    assert ai.calls == []

    logs = await store.list_patrol_logs("acc-1", "XAUUSD")
    blocked = [r for r in logs if r["action_taken"] == "blocked_inflight_command"]
    assert blocked, "阻断决策必须落 patrol_logs"
    assert "live_stale" in blocked[0]["summary"]


async def test_out_of_zone_is_logged(store: EaStore) -> None:
    await store.save_strategy_plan(_active_plan())
    pipeline, ai = _make_pipeline(store)

    result = await pipeline.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time="2026-12-08T01:15:00Z",
        current_price=3100.0,
        closed_bar_close=3100.0,
    )

    assert result["action"] == "out_of_zone"
    logs = await store.list_patrol_logs("acc-1", "XAUUSD")
    assert logs and logs[0]["action_taken"] == "out_of_zone"


async def test_no_plan_is_logged(store: EaStore) -> None:
    pipeline, _ = _make_pipeline(store)
    result = await pipeline.run(
        account_id="acc-1",
        symbol="XAUUSD",
        bar_time="2026-12-08T01:15:00Z",
        current_price=3000.0,
        closed_bar_close=3000.0,
    )
    assert result["action"] == "no_plan"
    logs = await store.list_patrol_logs("acc-1", "XAUUSD")
    assert logs and logs[0]["action_taken"] == "no_plan"


# ---------------------------------------------------------------- 挂单过期时间时区

async def test_pending_expiration_is_converted_to_broker_server_time(store: EaStore) -> None:
    """剧本 expires_at(UTC) 必须换算成券商服务器时间再下发给 EA。

    事故背景：XM 服务器 UTC+2，巡检剧本只有 90 分钟有效期，直接下发 UTC 时间戳
    会让挂单在"已过期"时刻挂出，EA 返回 split_all_failed（2026-12-08 GOLDM#）。
    """
    import time as _time
    from datetime import UTC, datetime

    import pytest

    from backend.services.patrol.pipeline import PatrolPipeline

    pipeline = PatrolPipeline(store=store, ai_client=_FakeAI())

    # 造一条心跳：服务器时间比 UTC 快 2 小时（四舍五入到整刻钟后仍为 +7200）
    server_now = datetime.fromtimestamp(_time.time() + 7200, UTC).strftime("%Y.%m.%d %H:%M")
    await store.save_heartbeat({"account_id": "acc-1", "server_time": server_now})

    utc_expires = int(_time.time()) + 5400  # 90 分钟后
    resolved = await pipeline._resolve_pending_expiration(  # noqa: SLF001 — 直测换算逻辑
        "acc-1", {"expires_at": utc_expires}
    )
    assert resolved == pytest.approx(utc_expires + 7200, abs=1)


async def test_pending_expiration_falls_back_to_utc_without_heartbeat(store: EaStore) -> None:
    import time as _time

    from backend.services.patrol.pipeline import PatrolPipeline

    pipeline = PatrolPipeline(store=store, ai_client=_FakeAI())
    utc_expires = int(_time.time()) + 5400
    resolved = await pipeline._resolve_pending_expiration(  # noqa: SLF001
        "acc-1", {"expires_at": utc_expires}
    )
    assert resolved >= utc_expires


async def test_pending_expiration_keeps_minimum_margin(store: EaStore) -> None:
    """剧本即将过期时也要给 EA 留出至少 5 分钟，避免刚下发就被判过期。"""
    import time as _time

    from backend.services.patrol.pipeline import PatrolPipeline

    pipeline = PatrolPipeline(store=store, ai_client=_FakeAI())
    resolved = await pipeline._resolve_pending_expiration(  # noqa: SLF001
        "acc-1", {"expires_at": int(_time.time()) - 60}
    )
    assert resolved >= int(_time.time()) + 290
