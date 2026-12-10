"""双层 Pi Agent 运行时组装与生命周期接线（Spec §1 / §2 / §4 / §6 / §7）。"""

from __future__ import annotations

import inspect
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
from backend.services.patrol.reconcile import (
    reconcile_patrol_order_result,
    record_closed_trades_to_memory,
)
from backend.services.strategy.htf_cache import HtfStructureRefreshService
from backend.services.strategy.internal_routes import create_pi_internal_router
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
    router: BarCloseRouter
    internal_router: APIRouter
    strategic_pi_client: PiClient
    fast_pi_client: PiClient
    redis_url: str = ""
    seen_closed_tickets: set[tuple[str, int]] = field(default_factory=set)

    async def startup(self) -> None:
        if self.redis_url:
            client = await create_redis_client_if_configured(self.redis_url)
            if client is not None:
                self.state_manager.set_redis_client(client)

    async def shutdown(self) -> None:
        await self.state_manager.close()
        await self.strategic_pi_client.close()
        if self.fast_pi_client is not self.strategic_pi_client:
            await self.fast_pi_client.close()

    async def on_trades_saved(self, account_id: str) -> None:
        await record_closed_trades_to_memory(self.store, account_id, self.seen_closed_tickets)

    def bind_app(self, app: Any) -> None:
        """在 FastAPI 应用原有 on_order_result 之后串联巡检拆单与撤单配额对账。"""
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
            await reconcile_patrol_order_result(
                self.store,
                self.state_manager,
                account_id,
                command_id,
                result,
                ticket,
                error_text,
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
    fast_model = (source.get("PI_FAST_MODEL") or PATROL_MODEL).strip()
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
        )
    )

    state_manager = StrategyPlanStateManager(store, redis_client=redis_client)
    htf_cache = HtfStructureRefreshService(store)
    patrol_pipeline = PatrolPipeline(
        store,
        ai_client=resolved_fast_pi,
        state_manager=state_manager,
        cooldown_seconds=900,
        enqueue_commands=True,
    )

    router_holder: dict[str, BarCloseRouter] = {}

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

    return DualLayerRuntime(
        store=store,
        state_manager=state_manager,
        htf_cache=htf_cache,
        patrol_pipeline=patrol_pipeline,
        strategic_service=strategic_service,
        router=router,
        internal_router=internal_router,
        strategic_pi_client=resolved_strategic_pi,
        fast_pi_client=resolved_fast_pi,
        redis_url=redis_url,
    )
