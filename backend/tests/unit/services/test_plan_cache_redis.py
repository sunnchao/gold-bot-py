"""StrategyPlanStateManager Redis Write-Through 缓存与分布式锁单元测试（Spec §5.4）。"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from backend.persistence.store import EaStore, create_in_memory_store
from backend.services.strategy.plan_cache import (
    StrategyPlanStateManager,
    active_plan_key,
    plan_lock_key,
    plan_refreshing_key,
)


class FakeRedis:
    """轻量级异步 FakeRedis，支持 get/set(nx,ex)/delete/eval。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.kv: dict[str, tuple[str, int | None]] = {}
        self.last_ex: dict[str, int] = {}

    async def get(self, key: str) -> str | None:
        if self.fail:
            raise ConnectionError("redis down")
        item = self.kv.get(key)
        if item is None:
            return None
        val, expires_at = item
        if expires_at is not None and expires_at <= int(time.time()):
            del self.kv[key]
            return None
        return val

    async def set(
        self,
        key: str,
        value: str,
        *,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool:
        if self.fail:
            raise ConnectionError("redis down")
        if nx and await self.get(key) is not None:
            return False
        exp = int(time.time()) + ex if ex is not None else None
        self.kv[key] = (value, exp)
        if ex is not None:
            self.last_ex[key] = ex
        return True

    async def delete(self, key: str) -> int:
        if self.fail:
            raise ConnectionError("redis down")
        return 1 if self.kv.pop(key, None) is not None else 0

    async def eval(self, _script: str, _numkeys: int, key: str, token: str) -> int:
        if self.fail:
            raise ConnectionError("redis down")
        cur = await self.get(key)
        if cur == token:
            self.kv.pop(key, None)
            return 1
        return 0

    async def aclose(self) -> None:
        return None


@pytest.fixture
async def store() -> AsyncIterator[EaStore]:
    inst = create_in_memory_store()
    yield inst
    await inst.close()


def _sample_plan(
    *,
    plan_id: str = "plan_ACC1_XAUUSD_H1_1000",
    expires_delta: int = 3600,
    status: str = "active",
) -> dict[str, Any]:
    now = int(time.time())
    return {
        "plan_id": plan_id,
        "account_id": "acc1",
        "symbol": "xauusd",
        "timeframe": "H1",
        "bar_time": now - 3600,
        "status": status,
        "bias": "buy",
        "confidence": 85,
        "entry_zone_low": 2990.0,
        "entry_zone_high": 3010.0,
        "allowed_order_types": ["MARKET", "BUY_LIMIT"],
        "stop_loss": 2970.0,
        "take_profit_1": 3060.0,
        "take_profit_2": 3120.0,
        "invalidation_price": 2960.0,
        "sl_basis": "H1_SWING_LOW @ 2970",
        "tp_basis": "H1_SWING_HIGH @ 3060",
        "max_orders": 1,
        "orders_placed": 0,
        "active_tickets": [],
        "expires_at": now + expires_delta,
        "plan_payload_json": {},
    }


async def test_commit_new_plan_writes_redis_with_ttl_and_clears_refreshing(
    store: EaStore,
) -> None:
    redis = FakeRedis()
    manager = StrategyPlanStateManager(store, redis_client=redis)

    await manager.set_refreshing("acc1", "XAUUSD", ttl_seconds=600)
    assert await manager.is_refreshing("acc1", "XAUUSD") is True
    assert plan_refreshing_key("acc1", "XAUUSD") in redis.kv

    superseded = await manager.commit_new_plan(_sample_plan())
    assert superseded == []
    assert await manager.is_refreshing("acc1", "XAUUSD") is False

    cache_key = active_plan_key("acc1", "XAUUSD")
    assert cache_key in redis.kv
    assert redis.last_ex[cache_key] >= 3500

    cached = await manager.get_active_plan("acc1", "XAUUSD")
    assert cached is not None
    assert cached["plan_id"] == "plan_ACC1_XAUUSD_H1_1000"


async def test_redis_miss_backfills_and_expired_cache_evicts(store: EaStore) -> None:
    redis = FakeRedis()
    manager = StrategyPlanStateManager(store, redis_client=redis)
    await store.save_strategy_plan(_sample_plan())

    cache_key = active_plan_key("acc1", "XAUUSD")
    assert cache_key not in redis.kv

    loaded = await manager.get_active_plan("acc1", "XAUUSD")
    assert loaded is not None
    assert cache_key in redis.kv

    # 伪造缓存已过期条目的情况：应当自动驱逐并返回 None
    await redis.set(cache_key, '{"plan_id":"stale","status":"active","expires_at":1}')
    assert await manager.get_active_plan("acc1", "XAUUSD") is not None
    # 当 DB 中确实无有效剧本时返回 None
    await store.update_strategy_plan_status("plan_ACC1_XAUUSD_H1_1000", "invalidated")
    await redis.set(cache_key, '{"plan_id":"stale","status":"active","expires_at":1}')
    assert await manager.get_active_plan("acc1", "XAUUSD") is None
    assert cache_key not in redis.kv


async def test_distributed_lock_blocks_second_holder_and_releases(store: EaStore) -> None:
    redis = FakeRedis()
    mgr1 = StrategyPlanStateManager(store, redis_client=redis)
    mgr2 = StrategyPlanStateManager(store, redis_client=redis)
    plan_id = "plan_ACC1_XAUUSD_H1_1000"

    async with mgr1.acquire_plan_lock(plan_id, ttl_seconds=30) as got1:
        assert got1 is True
        assert plan_lock_key(plan_id) in redis.kv
        async with mgr2.acquire_plan_lock(plan_id, ttl_seconds=30) as got2:
            assert got2 is False

    # 释放后其他实例可再次抢占
    assert plan_lock_key(plan_id) not in redis.kv
    async with mgr2.acquire_plan_lock(plan_id, ttl_seconds=30) as got2_after:
        assert got2_after is True


async def test_redis_errors_fallback_gracefully_to_store(store: EaStore) -> None:
    redis = FakeRedis(fail=True)
    manager = StrategyPlanStateManager(store, redis_client=redis)
    await store.save_strategy_plan(_sample_plan())

    loaded = await manager.get_active_plan("acc1", "XAUUSD")
    assert loaded is not None
    async with manager.acquire_plan_lock("plan_ACC1_XAUUSD_H1_1000") as locked:
        assert locked is True
