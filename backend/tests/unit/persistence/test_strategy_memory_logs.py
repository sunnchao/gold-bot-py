"""Phase 1 验收：strategy_memory_logs 滚动复盘记忆（Spec §5.2）

验收标准：
- migration 创建 strategy_memory_logs 表
- save_strategy_memory_log 保存复盘条目
- get_recent_memory_logs(account_id, symbol, limit=6) 返回按 created_at DESC 最新 N 条
- 注入规范：战略层读取最近 4–6 条，总字符数 ≤ 1500

当前状态：EaStore 尚无相关方法，migration 尚不存在 — 所有测试均 FAIL，
直到 Phase 1 实现完成。
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Callable

import pytest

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


def _log(account_id: str = "acc-1", symbol: str = "XAUUSD", n: int = 1) -> dict:
    return {
        "account_id": account_id,
        "symbol": symbol,
        "plan_id": f"plan_acc-1_XAUUSD_H1_{n}",
        "event_type": "strategic_review",
        "summary": f"复盘 #{n}：方向多头，入场区 2990–3010，SL 结构低点 2970 (review #{n})",
        "created_at": f"2026-12-01T0{n}:00:00Z",
    }


# ── migration 存在性（SQLite 专项） ───────────────────────────────────────────

def test_migration_creates_strategy_memory_logs_table(tmp_path) -> None:
    path = str(tmp_path / "ml.db")
    create_sqlite_store(path)
    conn = sqlite3.connect(path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "strategy_memory_logs" in tables, "migration 未创建 strategy_memory_logs 表"
        cols = {r[1] for r in conn.execute("PRAGMA table_info(strategy_memory_logs)")}
        for c in ("id", "account_id", "symbol", "plan_id", "event_type", "summary", "created_at"):
            assert c in cols, f"strategy_memory_logs 缺少字段 {c}"
    finally:
        conn.close()


# ── 基本 CRUD ─────────────────────────────────────────────────────────────────

async def test_save_and_retrieve_memory_log(store: EaStore) -> None:
    await store.save_strategy_memory_log(_log(n=1))
    logs = await store.get_recent_memory_logs("acc-1", "XAUUSD", limit=6)
    assert len(logs) == 1
    assert logs[0]["event_type"] == "strategic_review"
    assert "复盘" in logs[0]["summary"]


async def test_get_recent_memory_logs_returns_desc_order(store: EaStore) -> None:
    """最新条目排在最前（created_at DESC）。"""
    for i in range(1, 5):
        await store.save_strategy_memory_log(_log(n=i))
    logs = await store.get_recent_memory_logs("acc-1", "XAUUSD", limit=6)
    created_ats = [entry["created_at"] for entry in logs]
    assert created_ats == sorted(created_ats, reverse=True), "记忆日志须按 created_at DESC 排序"


async def test_get_recent_memory_logs_respects_limit(store: EaStore) -> None:
    """limit=4 时最多返回 4 条。"""
    for i in range(1, 8):
        await store.save_strategy_memory_log(_log(n=i))
    logs = await store.get_recent_memory_logs("acc-1", "XAUUSD", limit=4)
    assert len(logs) == 4


async def test_get_recent_memory_logs_isolated_by_symbol(store: EaStore) -> None:
    """不同品种的记忆日志相互隔离。"""
    await store.save_strategy_memory_log(_log(symbol="XAUUSD", n=1))
    await store.save_strategy_memory_log({**_log(symbol="XAGUSD", n=2), "symbol": "XAGUSD"})
    logs = await store.get_recent_memory_logs("acc-1", "XAUUSD", limit=6)
    assert all(entry["symbol"] == "XAUUSD" for entry in logs)
    assert len(logs) == 1


async def test_memory_log_total_chars_within_injection_budget(store: EaStore) -> None:
    """注入规范：最近 6 条 summary 总字符数 ≤ 1500（Spec §5.2）。"""
    for i in range(1, 7):
        await store.save_strategy_memory_log(_log(n=i))
    logs = await store.get_recent_memory_logs("acc-1", "XAUUSD", limit=6)
    total_chars = sum(len(entry["summary"]) for entry in logs)
    assert total_chars <= 1500, (
        f"6 条 summary 总字符数 {total_chars} 超出注入上限 1500，"
        "须在写入时截断或在查询时裁剪"
    )
