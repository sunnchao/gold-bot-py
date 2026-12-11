"""策略剧本 Redis 状态缓存与分布式锁管理器（Spec §5.4 / §4.2）。

管理三个 Redis 键空间（未配置或不可达时平滑降级到 EaStore + 进程内 asyncio.Lock）：
- gb:plan:{ACCOUNT}:{SYMBOL}:active       String(JSON), TTL = max(60, expires_at - now)
- gb:plan_lock:{plan_id}                SET NX EX 30（Lua 比对 token 安全释放）
- gb:plan_refreshing:{ACCOUNT}:{SYMBOL} String, TTL = 600s
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from backend.persistence.records import EaRecord
from backend.persistence.store import EaStore

__all__ = [
    "StrategyPlanStateManager",
    "create_redis_client_if_configured",
]

_logger = logging.getLogger("goldbot.strategy.cache")

_REFRESHING_TTL_DEFAULT = 600
_LOCK_TTL_DEFAULT = 30
_MIN_ACTIVE_TTL = 60

_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
  return redis.call("del", KEYS[1])
end
return 0
"""


def active_plan_key(account_id: str, symbol: str) -> str:
    return f"gb:plan:{account_id.strip().upper()}:{symbol.strip().upper()}:active"


def plan_lock_key(plan_id: str) -> str:
    return f"gb:plan_lock:{plan_id.strip()}"


def plan_refreshing_key(account_id: str, symbol: str) -> str:
    return f"gb:plan_refreshing:{account_id.strip().upper()}:{symbol.strip().upper()}"


async def create_redis_client_if_configured(redis_url: str | None) -> Any | None:
    """当 redis_url 非空且可 ping 通时返回异步 Redis 客户端；否则记录警告并降级 None。"""
    url = (redis_url or "").strip()
    if not url:
        return None
    try:
        from redis.asyncio import Redis

        client = Redis.from_url(url, decode_responses=True)
        await asyncio.wait_for(client.ping(), timeout=1.0)
        return client
    except Exception as err:
        _logger.warning("Redis unavailable (%s), falling back to store/in-process locks: %s", url, err)
        return None


class StrategyPlanStateManager:
    """PG/SQLite + Redis 双写同步与分布式下单互斥锁。"""

    def __init__(self, store: EaStore, redis_client: Any = None) -> None:
        self._store = store
        self._redis = redis_client
        self._local_locks: dict[str, asyncio.Lock] = {}
        self._local_locks_mu = asyncio.Lock()

    @property
    def store(self) -> EaStore:
        return self._store

    def set_redis_client(self, redis_client: Any) -> None:
        """在异步 startup 阶段注入 Redis 连接（未连接时自动回退存储/进程内锁）。"""
        self._redis = redis_client

    # ------------------------------------------------------------------ 剧本读/写
    async def get_active_plan(self, account_id: str, symbol: str) -> EaRecord | None:
        """读取当前单活 ACTIVE 剧本：Redis 优先，miss/失效则回源 DB 并回填。"""
        now_sec = int(time.time())
        key = active_plan_key(account_id, symbol)
        if self._redis is not None:
            cached = await self._redis_get_json(key)
            if cached is not None:
                status = str(cached.get("status", "")).strip().lower()
                expires_at = _safe_int(cached.get("expires_at"))
                if status == "active" and expires_at > now_sec:
                    return cached
                await self._redis_delete(key)

        plan = await self._store.get_active_plan(account_id, symbol)
        if plan is None:
            return None
        status = str(plan.get("status", "")).strip().lower()
        expires_at = _safe_int(plan.get("expires_at"))
        if status != "active" or expires_at <= now_sec:
            return None
        await self._write_active_cache(plan)
        return plan

    async def get_current_plan_for_invalidation(self, account_id: str, symbol: str) -> EaRecord | None:
        """获取含 refreshing 在内的当前未过期剧本，供刷新窗口内硬失效撤挂单使用。"""
        now_sec = int(time.time())
        if self._redis is not None:
            cached = await self._redis_get_json(active_plan_key(account_id, symbol))
            if cached is not None:
                status = str(cached.get("status", "")).strip().lower()
                if status in ("active", "refreshing") and _safe_int(cached.get("expires_at")) > now_sec:
                    return cached
        plan = await self._store.get_active_plan(account_id, symbol)
        if plan is None:
            return None
        if str(plan.get("status", "")).strip().lower() not in ("active", "refreshing"):
            return None
        if _safe_int(plan.get("expires_at")) <= now_sec:
            return None
        return plan

    async def commit_new_plan(
        self, plan: EaRecord, *, previous_status: str = "superseded"
    ) -> list[EaRecord]:
        """事务内替换旧剧本并 Write-Through 刷新 Redis，随后清除 refreshing 屏障。"""
        superseded = await self._store.supersede_and_save_strategy_plan(
            plan, previous_status=previous_status
        )
        stored = await self._store.get_strategy_plan(str(plan["plan_id"])) or dict(plan)
        status = str(stored.get("status", "active")).strip().lower()
        if status == "active":
            await self._write_active_cache(stored)
        else:
            await self._redis_delete(active_plan_key(str(stored["account_id"]), str(stored["symbol"])))
        await self.clear_refreshing(str(stored["account_id"]), str(stored["symbol"]))
        return superseded

    async def invalidate_plan(self, account_id: str, symbol: str, plan_id: str) -> None:
        """作废剧本并同步删除 Redis active 缓存。"""
        await self._store.update_strategy_plan_status(plan_id, "invalidated")
        await self._redis_delete(active_plan_key(account_id, symbol))

    async def sync_plan(self, plan: EaRecord) -> None:
        """orders_placed / active_tickets / status 变更后 Write-Through 同步 Redis。"""
        status = str(plan.get("status", "")).strip().lower()
        account = str(plan.get("account_id", ""))
        symbol = str(plan.get("symbol", ""))
        if status == "active" and _safe_int(plan.get("expires_at")) > int(time.time()):
            await self._write_active_cache(plan)
        else:
            await self._redis_delete(active_plan_key(account, symbol))

    async def cas_increment_orders_placed(self, plan_id: str) -> EaRecord | None:
        """CAS 扣减下单配额，成功则刷新 Redis 并返回最新剧本，否则返回 None。"""
        ok = await self._store.cas_increment_orders_placed(plan_id)
        if not ok:
            return None
        updated = await self._store.get_strategy_plan(plan_id)
        if updated is not None:
            await self.sync_plan(updated)
        return updated

    # ------------------------------------------------------------------ 刷新屏障
    async def set_refreshing(
        self,
        account_id: str,
        symbol: str,
        ttl_seconds: int = _REFRESHING_TTL_DEFAULT,
    ) -> None:
        await self._store.set_plan_refreshing(account_id, symbol, ttl_seconds=ttl_seconds)
        if self._redis is not None:
            try:
                await self._redis.set(
                    plan_refreshing_key(account_id, symbol),
                    "1",
                    ex=max(1, int(ttl_seconds)),
                )
            except Exception as err:
                _logger.warning("Redis set_refreshing failed: %s", err)

    async def is_refreshing(self, account_id: str, symbol: str) -> bool:
        if self._redis is not None:
            try:
                raw = await self._redis.get(plan_refreshing_key(account_id, symbol))
                if raw is not None:
                    return True
            except Exception as err:
                _logger.warning("Redis is_refreshing failed: %s", err)
        return await self._store.is_plan_refreshing(account_id, symbol)

    async def clear_refreshing(self, account_id: str, symbol: str) -> None:
        await self._store.clear_plan_refreshing(account_id, symbol)
        await self._redis_delete(plan_refreshing_key(account_id, symbol))

    # ------------------------------------------------------------------ 分布式锁
    @asynccontextmanager
    async def acquire_plan_lock(
        self,
        plan_id: str,
        ttl_seconds: int = _LOCK_TTL_DEFAULT,
    ) -> AsyncIterator[bool]:
        """进程内 asyncio.Lock + Redis SET NX EX 30 分布式锁；未抢到返回 False。"""
        async with self._local_locks_mu:
            lock = self._local_locks.setdefault(plan_id, asyncio.Lock())

        async with lock:
            if self._redis is None:
                yield True
                return

            key = plan_lock_key(plan_id)
            token = uuid.uuid4().hex
            acquired = False
            try:
                res = await self._redis.set(key, token, nx=True, ex=max(1, int(ttl_seconds)))
                acquired = bool(res)
            except Exception as err:
                _logger.warning("Redis lock acquire failed for %s: %s", plan_id, err)
                yield True
                return

            if not acquired:
                yield False
                return

            try:
                yield True
            finally:
                await self._release_redis_lock(key, token)

    async def _release_redis_lock(self, key: str, token: str) -> None:
        if self._redis is None:
            return
        try:
            eval_fn = getattr(self._redis, "eval", None)
            if callable(eval_fn):
                await eval_fn(_RELEASE_LOCK_LUA, 1, key, token)
            else:
                current = await self._redis.get(key)
                if current == token:
                    await self._redis.delete(key)
        except Exception as err:
            _logger.warning("Redis lock release failed for %s: %s", key, err)

    # ------------------------------------------------------------------ Redis 工具
    async def _write_active_cache(self, plan: EaRecord) -> None:
        if self._redis is None:
            return
        now_sec = int(time.time())
        expires_at = _safe_int(plan.get("expires_at"))
        ttl = max(_MIN_ACTIVE_TTL, expires_at - now_sec)
        key = active_plan_key(str(plan.get("account_id", "")), str(plan.get("symbol", "")))
        try:
            await self._redis.set(key, json.dumps(plan, ensure_ascii=False, default=str), ex=ttl)
        except Exception as err:
            _logger.warning("Redis write active cache failed for %s: %s", key, err)

    async def _redis_get_json(self, key: str) -> EaRecord | None:
        if self._redis is None:
            return None
        try:
            raw = await self._redis.get(key)
        except Exception as err:
            _logger.warning("Redis get failed for %s: %s", key, err)
            return None
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    async def _redis_delete(self, key: str) -> None:
        if self._redis is None:
            return
        try:
            delete_fn = getattr(self._redis, "delete", None)
            if callable(delete_fn):
                await delete_fn(key)
        except Exception as err:
            _logger.warning("Redis delete failed for %s: %s", key, err)

    async def close(self) -> None:
        if self._redis is not None:
            aclose = getattr(self._redis, "aclose", None)
            quit_fn = getattr(self._redis, "quit", None)
            try:
                if callable(aclose):
                    await aclose()
                elif callable(quit_fn):
                    await quit_fn()
            except Exception:
                pass


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
