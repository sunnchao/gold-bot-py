"""Phase 1/2 验收：BarCloseRouter 账户级动态多周期路由（Spec §4.1 / §3.1）

验收标准：
- 移除硬编码 TRIGGER_TIMEFRAME = "M15"，改为账户注册/心跳态驱动的动态路由
- 路由规则（周期阶序 M1 < M5 < M15 < M30 < H1 < H4 < D1）：
  tf == account.strategic_tf       → strategic_review（写 bar_close_events）
  tf == account.patrol_tf          → patrol_execution（写 bar_close_events）
  tf > account.strategic_tf        → htf_structure_refresh（写 bar_close_events）
  其余周期（如 M1 / 未选中分钟级）  → disabled（不写 bar_close_events）
- bar_close_event != true 时不路由（仅入库 K 线）
- 幂等：同 (account, symbol, tf, bar_time) 只 claim 一次
- 账户缺省时按全局默认 H1 + M15 兜底

当前状态：backend/services/bar_close/router.py 尚不存在 — 所有测试均 FAIL，
直到 Phase 1 实现完成。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

import pytest

from backend.persistence.store import EaStore, create_in_memory_store

Handler = Callable[[str, str, str, str], Awaitable[None]]


@pytest.fixture
async def store() -> AsyncIterator[EaStore]:
    instance = create_in_memory_store()
    yield instance
    await instance.close()


class Recorder:
    """记录各路由 handler 的调用，供断言。"""

    def __init__(self) -> None:
        self.strategic: list[tuple[str, str, str, str]] = []
        self.patrol: list[tuple[str, str, str, str]] = []
        self.htf: list[tuple[str, str, str, str]] = []

    async def on_strategic(self, account: str, symbol: str, tf: str, bar_time: str) -> None:
        self.strategic.append((account, symbol, tf, bar_time))

    async def on_patrol(self, account: str, symbol: str, tf: str, bar_time: str) -> None:
        self.patrol.append((account, symbol, tf, bar_time))

    async def on_htf(self, account: str, symbol: str, tf: str, bar_time: str) -> None:
        self.htf.append((account, symbol, tf, bar_time))


def make_router(store: EaStore, rec: Recorder):
    from backend.services.bar_close.router import BarCloseRouter  # type: ignore[import]

    return BarCloseRouter(
        store=store,
        strategic_handler=rec.on_strategic,
        patrol_handler=rec.on_patrol,
        htf_refresh_handler=rec.on_htf,
    )


async def register_account(store: EaStore, account: str, strategic_tf: str, patrol_tf: str) -> None:
    await store.save_registration({
        "account_id": account,
        "broker": "Demo",
        "strategic_timeframe": strategic_tf,
        "patrol_timeframe": patrol_tf,
    })


# ── 路由分发 ──────────────────────────────────────────────────────────────────

async def test_h1_close_routes_to_strategic(store: EaStore) -> None:
    rec = Recorder()
    router = make_router(store, rec)
    await register_account(store, "acc-1", "H1", "M15")

    route = await router.dispatch("acc-1", "XAUUSD", "H1", "2026-12-01T01:00:00Z", bar_close_event=True)
    assert route == "strategic_review"
    assert rec.strategic == [("acc-1", "XAUUSD", "H1", "2026-12-01T01:00:00Z")]


async def test_m15_close_routes_to_patrol(store: EaStore) -> None:
    rec = Recorder()
    router = make_router(store, rec)
    await register_account(store, "acc-1", "H1", "M15")

    route = await router.dispatch("acc-1", "XAUUSD", "M15", "2026-12-01T01:15:00Z", bar_close_event=True)
    assert route == "patrol_execution"
    assert rec.patrol == [("acc-1", "XAUUSD", "M15", "2026-12-01T01:15:00Z")]


async def test_h4_close_routes_to_htf_refresh_when_strategic_is_h1(store: EaStore) -> None:
    """strategic_tf=H1 时，高于战略周期的 H4 → htf_structure_refresh（纯代码，不调 LLM）。"""
    rec = Recorder()
    router = make_router(store, rec)
    await register_account(store, "acc-1", "H1", "M15")

    route = await router.dispatch("acc-1", "XAUUSD", "H4", "2026-12-01T04:00:00Z", bar_close_event=True)
    assert route == "htf_structure_refresh"
    assert rec.htf == [("acc-1", "XAUUSD", "H4", "2026-12-01T04:00:00Z")]
    assert rec.strategic == []  # 不得误触发战略层


async def test_d1_close_routes_to_htf_refresh_when_strategic_is_h1(store: EaStore) -> None:
    rec = Recorder()
    router = make_router(store, rec)
    await register_account(store, "acc-1", "H1", "M15")

    route = await router.dispatch("acc-1", "XAUUSD", "D1", "2026-12-01T00:00:00Z", bar_close_event=True)
    assert route == "htf_structure_refresh"


async def test_h1_close_routes_to_disabled_when_strategic_is_h4(store: EaStore) -> None:
    """strategic_tf=H4 时，H1 是未选中周期 → disabled。"""
    rec = Recorder()
    router = make_router(store, rec)
    await register_account(store, "acc-1", "H4", "M15")

    route = await router.dispatch("acc-1", "XAUUSD", "H1", "2026-12-01T01:00:00Z", bar_close_event=True)
    assert route == "disabled"
    assert rec.strategic == []


async def test_m1_close_always_disabled(store: EaStore) -> None:
    """M1 属未命中周期 → disabled，不写 bar_close_events（防膨胀）。"""
    rec = Recorder()
    router = make_router(store, rec)
    await register_account(store, "acc-1", "H1", "M15")

    route = await router.dispatch("acc-1", "XAUUSD", "M1", "2026-12-01T01:01:00Z", bar_close_event=True)
    assert route == "disabled"
    assert rec.strategic == [] and rec.patrol == [] and rec.htf == []


async def test_unselected_minute_timeframe_is_disabled(store: EaStore) -> None:
    """strategic=H1, patrol=M15 时，M5/M30 均为未选中周期 → disabled。"""
    rec = Recorder()
    router = make_router(store, rec)
    await register_account(store, "acc-1", "H1", "M15")

    for tf, bt in [("M5", "2026-12-01T01:05:00Z"), ("M30", "2026-12-01T01:30:00Z")]:
        route = await router.dispatch("acc-1", "XAUUSD", tf, bt, bar_close_event=True)
        assert route == "disabled", f"{tf} 应为 disabled"


# ── bar_close_event 门禁 ──────────────────────────────────────────────────────

async def test_dispatch_skips_when_bar_close_event_false(store: EaStore) -> None:
    """bar_close_event=false（冷启动 K 线同步）→ 不路由（Spec §3.1 服务端兜底）。"""
    rec = Recorder()
    router = make_router(store, rec)
    await register_account(store, "acc-1", "H1", "M15")

    route = await router.dispatch("acc-1", "XAUUSD", "H1", "2026-12-01T01:00:00Z", bar_close_event=False)
    assert route == "no_event"
    assert rec.strategic == [] and rec.patrol == []


async def test_dispatch_requires_explicit_close_event_by_default(store: EaStore, monkeypatch) -> None:
    monkeypatch.delenv("GB_BAR_CLOSE_STRICT", raising=False)
    rec = Recorder()
    router = make_router(store, rec)
    await register_account(store, "acc-1", "H1", "M15")

    route = await router.dispatch("acc-1", "XAUUSD", "H1", "2026-12-01T01:00:00Z")

    assert route == "no_event"
    assert rec.strategic == []


# ── 幂等 ─────────────────────────────────────────────────────────────────────

async def test_dispatch_is_idempotent_per_bar_close(store: EaStore) -> None:
    """同 (account, symbol, tf, bar_time) 二次分发被幂等拒绝。"""
    rec = Recorder()
    router = make_router(store, rec)
    await register_account(store, "acc-1", "H1", "M15")

    r1 = await router.dispatch("acc-1", "XAUUSD", "H1", "2026-12-01T01:00:00Z", bar_close_event=True)
    r2 = await router.dispatch("acc-1", "XAUUSD", "H1", "2026-12-01T01:00:00Z", bar_close_event=True)
    assert r1 == "strategic_review"
    assert r2 == "skipped_idempotent"
    assert len(rec.strategic) == 1


# ── 缺省兜底 ─────────────────────────────────────────────────────────────────

async def test_dispatch_defaults_to_h1_m15_for_unregistered_account(store: EaStore) -> None:
    """旧版 EA 未上报周期字段时，按全局默认 H1+M15 兜底（Spec §3.1 向后兼容）。"""
    rec = Recorder()
    router = make_router(store, rec)
    # 不注册账户 — 使用环境变量/全局默认

    route_h1 = await router.dispatch("acc-none", "XAUUSD", "H1", "2026-12-01T01:00:00Z", bar_close_event=True)
    route_m15 = await router.dispatch("acc-none", "XAUUSD", "M15", "2026-12-01T01:15:00Z", bar_close_event=True)
    assert route_h1 == "strategic_review"
    assert route_m15 == "patrol_execution"


# ── 硬编码移除守卫 ───────────────────────────────────────────────────────────

def test_trigger_timeframe_hardcode_removed() -> None:
    """bar_close/index.py 不得再导出硬编码 TRIGGER_TIMEFRAME 常量（被 router 取代）。"""
    import backend.services.bar_close.index as idx

    assert not hasattr(idx, "TRIGGER_TIMEFRAME"), (
        "TRIGGER_TIMEFRAME 硬编码已被 BarCloseRouter 动态路由取代，须删除"
    )
