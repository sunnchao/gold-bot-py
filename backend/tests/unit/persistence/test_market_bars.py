"""Phase 1 验收：market_bars 三层去重 + 滚动留存（Spec §3.2）

验收标准：
- migration 0019 将 market_bars 重建为整数主键表（联合主键、查询索引）
- upsert_market_bars 执行三层时间戳去重
  层1：bar.time 格式统一折算为 UTC 整秒时间戳
  层2：批内同 bar_time 后者覆盖前者
  层3：跨批 ON CONFLICT UPSERT 幂等
- 滚动留存：早于 7 天 且 不在最新 1000 根内的记录被裁剪
- get_market_bars(limit=N) 返回按 bar_time DESC 的最新 N 条

当前状态：EaStore 尚无 upsert_market_bars / get_market_bars 方法，
migration 0019 尚不存在 — 所有测试均 FAIL，直到 Phase 1 实现完成。
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import AsyncIterator, Callable

import pytest

from backend.persistence.store import EaStore, create_in_memory_store, create_sqlite_store

# ── 参数化 fixture ─────────────────────────────────────────────────────────────

STORE_FACTORIES: list[Callable[..., EaStore]] = [
    lambda _path: create_in_memory_store(),
    lambda path: create_sqlite_store(path),
]


@pytest.fixture(params=STORE_FACTORIES, ids=["in-memory", "sqlite"])
async def store(request: pytest.FixtureRequest, tmp_path) -> AsyncIterator[EaStore]:
    instance = request.param(str(tmp_path / "store.db"))
    yield instance
    await instance.close()


def _bar(bar_time: int, close: float = 2000.0) -> dict:
    return {
        "time": bar_time,
        "open": close - 1,
        "high": close + 2,
        "low": close - 2,
        "close": close,
        "volume": 100,
    }


NOW_SEC = int(time.time())
SEVEN_DAYS = 7 * 86400


# ── migration 0019 存在性（SQLite 专项） ───────────────────────────────────────

def test_migration_0019_creates_market_bars_table(tmp_path) -> None:
    """migration 0019 必须创建整数 bar_time 的 market_bars 表（Spec §3.2）。"""
    path = str(tmp_path / "m19.db")
    create_sqlite_store(path)
    conn = sqlite3.connect(path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "market_bars" in tables, "migration 0019 未创建 market_bars 表"
        cols = {r[1]: r[2] for r in conn.execute("PRAGMA table_info(market_bars)")}
        for expected in ("account_id", "symbol", "timeframe", "bar_time",
                         "open", "high", "low", "close", "volume", "payload_json", "updated_at"):
            assert expected in cols, f"market_bars 缺少字段 {expected}"
        assert cols["bar_time"].upper() == "INTEGER", "bar_time 必须是整数时间戳"
        assert "bar_time_ms" not in cols, "旧版 bar_time_ms 列必须被清理"
    finally:
        conn.close()


# ── 层 1：时间戳格式归一 ──────────────────────────────────────────────────────

async def test_upsert_normalizes_unix_millis_to_seconds(store: EaStore) -> None:
    """Unix 毫秒时间戳（>1e10）折算为整秒后写入，不产生重复记录。"""
    sec = 1_796_205_600
    millis = sec * 1000
    await store.upsert_market_bars("acc-1", "XAUUSD", "H1", [_bar(sec), _bar(millis)])
    bars = await store.get_market_bars("acc-1", "XAUUSD", "H1")
    assert len(bars) == 1, "毫秒与秒时间戳应折算为同一根 K 线"
    assert bars[0]["bar_time"] == sec


async def test_upsert_normalizes_iso8601_string_to_seconds(store: EaStore) -> None:
    """ISO8601 字符串时间戳折算为 UTC 整秒。"""
    iso = "2026-12-01T01:00:00Z"
    expected_sec = 1_796_086_800  # 2026-12-01T01:00:00 UTC
    await store.upsert_market_bars("acc-1", "XAUUSD", "H1", [
        {"time": iso, "open": 2000, "high": 2002, "low": 1998, "close": 2001, "volume": 50}
    ])
    bars = await store.get_market_bars("acc-1", "XAUUSD", "H1")
    assert len(bars) == 1
    assert bars[0]["bar_time"] == expected_sec


# ── 层 2：批内去重 ────────────────────────────────────────────────────────────

async def test_upsert_deduplicates_within_batch_last_wins(store: EaStore) -> None:
    """同批次重复 bar_time 后者覆盖前者（层 2 批内去重）。"""
    t = NOW_SEC - 3600
    b1 = _bar(t, close=2000.0)
    b2 = {**_bar(t), "close": 2010.0}  # 同 bar_time，后者 close=2010
    await store.upsert_market_bars("acc-1", "XAUUSD", "H1", [b1, b2])
    bars = await store.get_market_bars("acc-1", "XAUUSD", "H1")
    assert len(bars) == 1
    assert bars[0]["close"] == 2010.0, "批内相同 bar_time 应由后者覆盖"


# ── 层 3：跨批幂等 UPSERT ─────────────────────────────────────────────────────

async def test_upsert_is_idempotent_across_batches(store: EaStore) -> None:
    """同一根 K 线多次写入不产生重复（层 3 ON CONFLICT UPSERT）。"""
    t = NOW_SEC - 7200
    await store.upsert_market_bars("acc-1", "XAUUSD", "M15", [_bar(t, 1950.0)])
    await store.upsert_market_bars("acc-1", "XAUUSD", "M15", [_bar(t, 1950.0)])
    bars = await store.get_market_bars("acc-1", "XAUUSD", "M15")
    assert len(bars) == 1, "相同 bar_time 跨批写入不得产生重复记录"


async def test_upsert_updates_existing_bar_on_conflict(store: EaStore) -> None:
    """同一 bar_time 二次写入时 close 更新为新值（收盘实时刷新）。"""
    t = NOW_SEC - 300
    await store.upsert_market_bars("acc-1", "XAUUSD", "M15", [_bar(t, 2000.0)])
    await store.upsert_market_bars("acc-1", "XAUUSD", "M15", [_bar(t, 2005.0)])
    bars = await store.get_market_bars("acc-1", "XAUUSD", "M15")
    assert bars[0]["close"] == 2005.0


# ── 滚动留存策略 ───────────────────────────────────────────────────────────────

async def test_rolling_retention_prunes_old_bars_beyond_1000(store: EaStore) -> None:
    """超过 7 天且不在最新 1000 根内的记录被裁剪（Spec §3.2 留存策略）。"""
    old_sec = NOW_SEC - SEVEN_DAYS - 86400  # 8 天前
    recent_sec = NOW_SEC - 3600            # 1 小时前

    # 写入 1 根 8 天前旧记录 + 1 根最新记录（共 2 根 < 1000 根）
    await store.upsert_market_bars("acc-1", "XAUUSD", "H1", [_bar(old_sec), _bar(recent_sec)])
    bars = await store.get_market_bars("acc-1", "XAUUSD", "H1")

    # 旧记录 < 1000 根内，不应被裁剪（保底 1000 根原则）
    times = {b["bar_time"] for b in bars}
    assert old_sec in times, "仅 2 根时旧记录仍在最新 1000 根内，不应被裁剪"


async def test_rolling_retention_prunes_when_exceeds_1000_and_older_than_7_days(store: EaStore) -> None:
    """超过 1000 根 + 早于 7 天 → 旧记录被裁剪。"""
    old_base = NOW_SEC - SEVEN_DAYS - 86400  # 8 天前
    recent_base = NOW_SEC - 86400            # 1 天前

    # 写入 1001 根（1 根 8 天前 + 1000 根 1 天内）
    old_bars = [_bar(old_base - i * 60) for i in range(1)]
    recent_bars = [_bar(recent_base - i * 60) for i in range(1000)]
    await store.upsert_market_bars("acc-1", "XAUUSD", "M1", old_bars + recent_bars)

    bars = await store.get_market_bars("acc-1", "XAUUSD", "M1")
    times = {b["bar_time"] for b in bars}
    assert old_base not in times, "超 1000 根时 8 天前的旧记录应被裁剪"
    assert len(bars) <= 1000


# ── get_market_bars 排序与切片 ───────────────────────────────────────────────

async def test_get_market_bars_returns_descending_order(store: EaStore) -> None:
    """get_market_bars 返回按 bar_time DESC 排序的记录。"""
    times = [NOW_SEC - i * 3600 for i in range(5)]
    await store.upsert_market_bars("acc-1", "XAUUSD", "H1", [_bar(t) for t in times])
    bars = await store.get_market_bars("acc-1", "XAUUSD", "H1")
    retrieved_times = [b["bar_time"] for b in bars]
    assert retrieved_times == sorted(retrieved_times, reverse=True)


async def test_get_market_bars_respects_limit(store: EaStore) -> None:
    """get_market_bars(limit=12) 最多返回 12 条。"""
    times = [NOW_SEC - i * 900 for i in range(20)]
    await store.upsert_market_bars("acc-1", "XAUUSD", "M15", [_bar(t) for t in times])
    bars = await store.get_market_bars("acc-1", "XAUUSD", "M15", limit=12)
    assert len(bars) == 12


async def test_get_latest_tick_prefers_freshest_symbol_variant(tmp_path) -> None:
    """同一品种存在大小写变体时，get_latest_tick 必须返回最新报价。

    生产 81124211 的 ea_snapshots 同时有 GOLDM#（12-02 旧价 3611.22）和 GOLDm#
    （实时 3790.82）。旧实现按 ctid 升序命中最早一行，战略层据此判定"收线价与
    盘口严重背离"直接 hold。
    """
    store = create_sqlite_store(str(tmp_path / "tick.db"))
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "GOLDM#", "bid": 3611.22, "ask": 3611.51, "spread": 29.0}
    )
    await store.save_tick(
        {"account_id": "acc-1", "symbol": "GOLDm#", "bid": 3790.82, "ask": 3791.17, "spread": 35.0}
    )

    tick = await store.get_latest_tick("acc-1", "GOLDM#") or {}
    assert tick.get("bid") == 3790.82, tick

    tick_lower = await store.get_latest_tick("acc-1", "GOLDm#") or {}
    assert tick_lower.get("bid") == 3790.82, tick_lower
    await store.close()
