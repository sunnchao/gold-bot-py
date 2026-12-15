"""双层 Pi Agent 运行时组装与生命周期接线（Spec §1 / §2 / §4 / §6 / §7）。"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter

from backend.agents.tools.pi_client import PiClient, PiClientConfig
from backend.persistence.store import EaStore
from backend.services.bar_close.router import BarCloseRouter
from backend.services.patrol.pipeline import PatrolPipeline
from backend.services.patrol.position_monitor import DualLayerPositionMonitor
from backend.services.patrol.reconcile import (
    reconcile_patrol_order_result,
    record_closed_trades_to_memory,
)
from backend.services.strategy.htf_cache import HtfStructureRefreshService, load_bars_ascending
from backend.services.strategy.internal_routes import create_pi_internal_router
from backend.services.strategy.macro_events import MacroEventService
from backend.services.strategy.plan_cache import (
    StrategyPlanStateManager,
    create_redis_client_if_configured,
)
from backend.services.strategy.service import StrategicReviewService

__all__ = [
    "DualLayerRuntime",
    "PATROL_MODEL",
    "STRATEGIC_MODEL",
    "create_dual_layer_runtime",
]

STRATEGIC_MODEL = "qwen4-max"
PATROL_MODEL = "deepseek-v4.1-flash"


def _parse_timeout_seconds(raw: str | None, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
        # 兼容毫秒配置（>=1000 视为 ms）与秒配置
        return value / 1000.0 if value >= 1000.0 else value
    except ValueError:
        return default


@dataclass
class DualLayerRuntime:
    """持有双层 AI 运行时各组件并提供 FastAPI 启动/关闭/回调绑定入口。"""

    store: EaStore
    state_manager: StrategyPlanStateManager
    htf_cache: HtfStructureRefreshService
    patrol_pipeline: PatrolPipeline
    strategic_service: StrategicReviewService
    position_monitor: DualLayerPositionMonitor
    macro_events: MacroEventService
    router: BarCloseRouter
    internal_router: APIRouter
    strategic_pi_client: PiClient
    fast_pi_client: PiClient
    redis_url: str = ""
    seen_closed_tickets: set[tuple[str, int]] = field(default_factory=set)
    _bg_tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    async def startup(self) -> None:
        if self.redis_url:
            client = await create_redis_client_if_configured(self.redis_url)
            if client is not None:
                self.state_manager.set_redis_client(client)

    async def shutdown(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        await self.state_manager.close()
        await self.strategic_pi_client.close()
        if self.fast_pi_client is not self.strategic_pi_client:
            await self.fast_pi_client.close()

    def _spawn_bg(self, coro: Any) -> None:
        async def _runner() -> None:
            try:
                await coro
            except Exception:
                logging.getLogger("goldbot.dual_layer.runtime").exception(
                    "dual-layer background task failed"
                )

        task = asyncio.create_task(_runner())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def on_positions_saved(self, account_id: str, symbol: str) -> None:
        """接管 `dual_layer` 模式下的 `/positions` 事件，停止旧版 `run_replay` 幽灵轮询。"""
        self._spawn_bg(self.position_monitor.on_positions_updated(account_id, symbol))

    async def on_trades_saved(self, account_id: str) -> None:
        await record_closed_trades_to_memory(
            self.store,
            account_id,
            self.seen_closed_tickets,
            self.state_manager,
        )
        for sym in await self.store.list_symbols(account_id):
            await self.position_monitor.on_positions_updated(account_id, sym)

    def bind_app(self, app: Any) -> None:
        """在 FastAPI 应用绑定双层持仓监控、事件总线与拆单配额对账。"""
        app.state.dual_runtime = self
        app.state.on_positions_saved = self.on_positions_saved
        if getattr(self.strategic_service, "_events", None) is None:
            self.strategic_service._events = getattr(app.state, "events", None)
        base_reconcile = getattr(app.state, "on_order_result", None)

        async def chained_on_order_result(
            account_id: str,
            command_id: str,
            result: str,
            ticket: int | None,
            error_text: str,
            created_at: str,
        ) -> None:
            if base_reconcile is not None:
                outcome = base_reconcile(
                    account_id, command_id, result, ticket, error_text, created_at
                )
                if inspect.isawaitable(outcome):
                    await outcome
            reconciled = await reconcile_patrol_order_result(
                self.store,
                self.state_manager,
                account_id,
                command_id,
                result,
                ticket,
                error_text,
            )
            if (
                reconciled.get("handled")
                and reconciled.get("action") == "recorded_tickets"
            ):
                self.position_monitor.invalidate_ticket_cache(
                    account_id, reconciled.get("active_tickets")
                )

        app.state.on_order_result = chained_on_order_result


def create_dual_layer_runtime(
    *,
    store: EaStore,
    env: Mapping[str, str] | None = None,
    feishu: Any = None,
    redis_client: Any = None,
    strategic_pi_client: PiClient | None = None,
    fast_pi_client: PiClient | None = None,
) -> DualLayerRuntime:
    """装配双层 AI 架构全套服务：PiClient、Redis 状态管理、战略层、巡检层与动态路由。"""
    source = env if env is not None else os.environ
    pi_url = (source.get("PI_RUNTIME_URL") or "http://pi-runtime:3000").strip()
    strategic_model = (source.get("PI_STRATEGIC_MODEL") or STRATEGIC_MODEL).strip()
    fast_model = (
        (source.get("PI_FAST_MODEL") or "").strip()
        or (source.get("LLM_TRADE_MODEL") or "").strip()
        or (source.get("LLM_SPECIALIST_MODEL") or "").strip()
        or PATROL_MODEL
    )
    shared_secret = (source.get("PI_RUNTIME_SHARED_SECRET") or "").strip()
    redis_url = (source.get("GB_REDIS_URL") or source.get("REDIS_URL") or "").strip()

    strategic_timeout_raw = source.get("PI_STRATEGIC_TIMEOUT_MS")
    strategic_timeout = (
        _parse_timeout_seconds(strategic_timeout_raw, 0.0)
        if (strategic_timeout_raw and strategic_timeout_raw.strip())
        else None
    )
    idle_timeout = _parse_timeout_seconds(
        source.get("PI_IDLE_TIMEOUT_MS") or source.get("PI_COMPLETION_TIMEOUT_MS"),
        60.0,
    )
    read_timeout = idle_timeout + 5.0

    resolved_strategic_pi = strategic_pi_client or PiClient(
        PiClientConfig(
            base_url=pi_url,
            main_model=strategic_model,
            fallback_model=source.get("LLM_FALLBACK_MODEL") or None,
            timeout_seconds=strategic_timeout,
            read_timeout_seconds=read_timeout,
        )
    )
    resolved_fast_pi = fast_pi_client or PiClient(
        PiClientConfig(
            base_url=pi_url,
            main_model=fast_model,
            fallback_model=None,
            read_timeout_seconds=read_timeout,
            thinking_disabled=True,
        )
    )

    state_manager = StrategyPlanStateManager(store, redis_client=redis_client)
    htf_cache = HtfStructureRefreshService(store)
    macro_events = MacroEventService(store)
    position_monitor = DualLayerPositionMonitor(store, state_manager)

    router_holder: dict[str, BarCloseRouter] = {}
    runtime_holder: dict[str, DualLayerRuntime] = {}
    invalidation_review_ts: dict[tuple[str, str], float] = {}
    trigger_on_invalidation = str(
        source.get("GB_PATROL_TRIGGER_REVIEW_ON_INVALIDATION", "true")
    ).strip().lower() not in {"0", "false", "no"}

    async def on_invalidation_review(account_id: str, symbol: str) -> bool:
        if not trigger_on_invalidation:
            return False
        key = (account_id.strip().upper(), symbol.strip().upper())
        now_mono = time.monotonic()
        last_mono = invalidation_review_ts.get(key)
        if last_mono is not None and (now_mono - last_mono) < 900.0:
            return False
        invalidation_review_ts[key] = now_mono

        rt = runtime_holder.get("runtime")
        router = router_holder.get("router")
        if rt is None:
            return False

        async def _run_immediate_review() -> None:
            strategic_tf = "H1"
            if router is not None:
                strategic_tf, _ = await router._account_timeframes(account_id)
            tf_bars = await load_bars_ascending(store, account_id, symbol, strategic_tf, limit=3)
            if len(tf_bars) >= 2:
                bar_ts = str(tf_bars[-2].get("bar_time") or tf_bars[-2].get("time") or int(time.time()))
            elif tf_bars:
                bar_ts = str(tf_bars[-1].get("bar_time") or tf_bars[-1].get("time") or int(time.time()))
            else:
                bar_ts = str(int(time.time()))
            await rt.strategic_service.run_review(account_id, symbol, strategic_tf, bar_ts)

        rt._spawn_bg(_run_immediate_review())
        return True

    patrol_pipeline = PatrolPipeline(
        store,
        ai_client=resolved_fast_pi,
        state_manager=state_manager,
        cooldown_seconds=900,
        enqueue_commands=True,
        position_monitor=position_monitor,
        macro_events=macro_events,
        on_invalidation_review=on_invalidation_review,
    )

    async def on_patrol_catchup(account_id: str, symbol: str) -> None:
        router = router_holder.get("router")
        patrol_tf = "M15"
        if router is not None:
            _, patrol_tf = await router._account_timeframes(account_id)
        await patrol_pipeline.run_from_store(
            account_id,
            symbol,
            patrol_tf,
            f"catchup_{int(time.time())}",
            skip_bar_claim=True,
        )

    strategic_service = StrategicReviewService(
        store=store,
        state_manager=state_manager,
        pi_client=resolved_strategic_pi,
        htf_cache=htf_cache,
        on_patrol_catchup=on_patrol_catchup,
        position_monitor=position_monitor,
        macro_events=macro_events,
        feishu=feishu,
    )

    async def handle_strategic(account_id: str, symbol: str, timeframe: str, bar_time: str) -> None:
        await strategic_service.run_review(account_id, symbol, timeframe, bar_time)

    async def handle_patrol(account_id: str, symbol: str, timeframe: str, bar_time: str) -> None:
        await patrol_pipeline.run_from_store(
            account_id, symbol, timeframe, bar_time, skip_bar_claim=True
        )

    async def handle_htf_refresh(account_id: str, symbol: str, timeframe: str, bar_time: str) -> None:
        await htf_cache.refresh_structure(
            account_id, symbol, trigger_timeframe=timeframe, bar_time=bar_time
        )

    router = BarCloseRouter(
        store,
        strategic_handler=handle_strategic,
        patrol_handler=handle_patrol,
        htf_refresh_handler=handle_htf_refresh,
    )
    router_holder["router"] = router

    internal_router = create_pi_internal_router(
        strategic_service=strategic_service,
        specialist_client=resolved_fast_pi,
        shared_secret=shared_secret,
    )

    rt_instance = DualLayerRuntime(
        store=store,
        state_manager=state_manager,
        htf_cache=htf_cache,
        patrol_pipeline=patrol_pipeline,
        strategic_service=strategic_service,
        position_monitor=position_monitor,
        macro_events=macro_events,
        router=router,
        internal_router=internal_router,
        strategic_pi_client=resolved_strategic_pi,
        fast_pi_client=resolved_fast_pi,
        redis_url=redis_url,
    )
    runtime_holder["runtime"] = rt_instance
    return rt_instance
