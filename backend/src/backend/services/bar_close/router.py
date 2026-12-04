"""BarCloseRouter — 账户级动态多周期路由（Spec §4.1 / §3.1）。

取代旧 TRIGGER_TIMEFRAME 硬编码：战略/巡检周期由账户注册/心跳态驱动，
全局默认 H1 + M15（可用环境变量 GB_DEFAULT_STRATEGIC_TIMEFRAME /
GB_DEFAULT_PATROL_TIMEFRAME 覆盖兜底值）。

路由规则（周期阶序 M1 < M5 < M15 < M30 < H1 < H4 < D1）：
  tf == strategic_tf   → strategic_review      （写 bar_close_events，调战略层）
  tf == patrol_tf      → patrol_execution      （写 bar_close_events，调巡检层）
  tf >  strategic_tf   → htf_structure_refresh （写 bar_close_events，纯代码刷新）
  其余周期            → disabled              （不写，直接跳过）
bar_close_event != true 时不路由（仅入库 K 线，Spec §3.1 服务端兜底）。
当 GB_BAR_CLOSE_STRICT=false 时显式允许旧 EA 缺失该字段走兼容推断。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from collections.abc import Awaitable, Callable

from backend.persistence.store import EaStore

AnalysisTrigger = Callable[[str, str, str, str], Awaitable[None] | None]

TF_ORDER: dict[str, int] = {
    "M1": 1,
    "M5": 5,
    "M15": 15,
    "M30": 30,
    "H1": 60,
    "H4": 240,
    "D1": 1440,
}

STRATEGIC_TFS = {"H1", "H4", "D1"}
PATROL_TFS = {"M5", "M15", "M30"}

_ROUTE_STRATEGIC = "strategic_review"
_ROUTE_PATROL = "patrol_execution"
_ROUTE_HTF = "htf_structure_refresh"
_ROUTE_DISABLED = "disabled"


def _default_strategic_tf() -> str:
    return os.environ.get("GB_DEFAULT_STRATEGIC_TIMEFRAME", "H1").strip().upper() or "H1"


def _default_patrol_tf() -> str:
    return os.environ.get("GB_DEFAULT_PATROL_TIMEFRAME", "M15").strip().upper() or "M15"


class BarCloseRouter:
    """按账户 (strategic_tf, patrol_tf) 分发真实收线事件。"""

    def __init__(
        self,
        store: EaStore,
        strategic_handler: AnalysisTrigger | None = None,
        patrol_handler: AnalysisTrigger | None = None,
        htf_refresh_handler: AnalysisTrigger | None = None,
    ) -> None:
        self._store = store
        self._strategic_handler = strategic_handler
        self._patrol_handler = patrol_handler
        self._htf_refresh_handler = htf_refresh_handler
        self._tasks: set[asyncio.Future[None]] = set()
        self._logger = logging.getLogger("goldbot.bar_close.router")

    async def dispatch(
        self,
        account_id: str,
        symbol: str,
        timeframe: str,
        bar_time: str,
        bar_close_event: bool | None = None,
    ) -> str:
        """路由一次真实收线。返回路由结果字符串（见模块 docstring）。

        bar_close_event 兼容性说明（Spec §3.1 过渡期）：
        - 显式传 True  → 新版 EA 确认真实收线，直接路由。
        - 显式传 False → 仅入库，不路由（服务端零猜收线原则）。
        - 缺省 None    → 默认不路由；GB_BAR_CLOSE_STRICT=false 时兼容推断。
        """
        import os

        normalized_tf = timeframe.strip().upper()
        normalized_symbol = symbol.strip().upper()
        normalized_bar_time = bar_time.strip()

        # 解析 bar_close_event 语义
        if bar_close_event is False:
            return "no_event"
        if bar_close_event is None:
            # 旧版 EA 兼容：bar_time 存在则视为真实收线
            strict = os.environ.get("GB_BAR_CLOSE_STRICT", "true").lower() not in ("0", "false", "no")
            if strict or not normalized_bar_time:
                return "no_event"
            # 兼容模式：有 bar_time 则继续路由
        # bar_close_event is True 或兼容模式继续路由

        if normalized_tf not in TF_ORDER:
            return "disabled"

        strategic_tf, patrol_tf = await self._account_timeframes(account_id)
        route = self._resolve_route(normalized_tf, strategic_tf, patrol_tf)

        if route == _ROUTE_DISABLED:
            # 未命中周期：不写 bar_close_events，防高频膨胀（Spec §4.1）。
            return _ROUTE_DISABLED

        claimed = await self._store.claim_bar_close_event(
            account_id, normalized_symbol, normalized_tf, normalized_bar_time
        )
        if not claimed:
            return "skipped_idempotent"

        handler = self._handler_for(route)
        if handler is not None:
            try:
                pending = handler(account_id, normalized_symbol, normalized_tf, normalized_bar_time)
            except Exception:
                self._logger.exception(
                    "bar-close route %s handler failed account=%s symbol=%s tf=%s bar_time=%s",
                    route, account_id, normalized_symbol, normalized_tf, normalized_bar_time,
                )
                return route
            if inspect.isawaitable(pending):
                task = asyncio.ensure_future(pending)
                self._tasks.add(task)
                task.add_done_callback(self._on_task_done)
                # 让出一个事件循环节拍，保证后台任务已开始执行（调用方可立即断言）。
                await asyncio.sleep(0)
        return route

    async def _account_timeframes(self, account_id: str) -> tuple[str, str]:
        """读取账户注册/心跳态的战略与巡检周期；旧版 EA 缺省走全局默认。"""
        strategic_tf = ""
        patrol_tf = ""
        for getter in (self._store.get_registration, self._store.get_heartbeat):
            try:
                record = await getter(account_id)
            except Exception:
                record = None
            if not record:
                continue
            raw_strategic = str(record.get("strategic_timeframe") or "").strip().upper()
            raw_patrol = str(record.get("patrol_timeframe") or "").strip().upper()
            if not strategic_tf and raw_strategic in STRATEGIC_TFS:
                strategic_tf = raw_strategic
            if not patrol_tf and raw_patrol in PATROL_TFS:
                patrol_tf = raw_patrol
        return (
            strategic_tf or _default_strategic_tf(),
            patrol_tf or _default_patrol_tf(),
        )

    def _resolve_route(self, tf: str, strategic_tf: str, patrol_tf: str) -> str:
        if tf == strategic_tf:
            return _ROUTE_STRATEGIC
        if tf == patrol_tf:
            return _ROUTE_PATROL
        if TF_ORDER.get(tf, 0) > TF_ORDER.get(strategic_tf, 0):
            return _ROUTE_HTF
        return _ROUTE_DISABLED

    def _handler_for(self, route: str) -> AnalysisTrigger | None:
        if route == _ROUTE_STRATEGIC:
            return self._strategic_handler
        if route == _ROUTE_PATROL:
            return self._patrol_handler
        if route == _ROUTE_HTF:
            return self._htf_refresh_handler
        return None

    def _on_task_done(self, task: asyncio.Future[None]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self._logger.error("bar-close routed task failed", exc_info=error)
